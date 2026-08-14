"""MCP server exposing the project's Bilibili access layer to agents.

The server intentionally uses the MCP stdio JSON-RPC transport directly so it
does not add another runtime dependency. It reuses BiliContentGateway and the
existing Windows Credential Manager cookie loading path.
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from bili_content_gateway import BiliContentGateway, BiliAiConclusion, GatewayError
from bili_guide_service import GuideDiscoveryService


PROJECT_DIR = Path(__file__).resolve().parent
BV_RE = re.compile(r"(?i)(BV[0-9A-Za-z]{6,})")
AV_RE = re.compile(r"(?i)(?:[/?]av|aid=)(\d+)")
MAX_SUBTITLE_SEGMENTS = 2000
MAX_SUBTITLE_CHARS = 120_000


TOOLS: list[dict[str, Any]] = [
    {
        "name": "bilibili_get_video_info",
        "description": "获取 B站视频的公开元数据：标题、UP主、简介、时长、封面、发布时间和 BV/AV 标识。",
        "inputSchema": {
            "type": "object",
            "properties": {"video": {"type": "string", "description": "B站视频链接、BV号或AV号"}},
            "required": ["video"],
            "additionalProperties": False,
        },
    },
    {
        "name": "bilibili_get_video_parts",
        "description": "获取 B站视频的分P列表和每P时长。",
        "inputSchema": {
            "type": "object",
            "properties": {"video": {"type": "string", "description": "B站视频链接、BV号或AV号"}},
            "required": ["video"],
            "additionalProperties": False,
        },
    },
    {
        "name": "bilibili_get_video_subtitles",
        "description": "获取 B站视频指定分P的 AI 摘要、分段提纲和带时间戳字幕。字幕接口不可用时会返回清晰错误。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "video": {"type": "string", "description": "B站视频链接、BV号或AV号"},
                "page": {"type": "integer", "minimum": 1, "maximum": 999, "default": 1, "description": "分P页码"},
                "max_chars": {"type": "integer", "minimum": 1000, "maximum": MAX_SUBTITLE_CHARS, "default": 120000, "description": "字幕文本最大字符数"},
            },
            "required": ["video"],
            "additionalProperties": False,
        },
    },
]


def _error_text(exc: Exception) -> str:
    return str(exc)[:500] or exc.__class__.__name__


def parse_video_reference(raw: str) -> tuple[str, str]:
    """Return the SDK identifier and a canonical Bilibili URL."""
    value = str(raw or "").strip()
    if not value:
        raise ValueError("video is required")
    if re.fullmatch(r"(?i)av\d+", value):
        aid = value[2:]
        return f"av{aid}", f"https://www.bilibili.com/video/av{aid}"
    if value.isdigit():
        return f"av{value}", f"https://www.bilibili.com/video/av{value}"
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("video must be a Bilibili URL, BV号 or AV号")
    host = (parsed.hostname or "").lower().rstrip(".")
    if host != "bilibili.com" and not host.endswith(".bilibili.com"):
        raise ValueError("video URL must belong to bilibili.com")
    match = BV_RE.search(value)
    if match:
        bvid = "BV" + match.group(1)[2:]
        return bvid, f"https://www.bilibili.com/video/{bvid}"
    match = AV_RE.search(value)
    if match:
        aid = match.group(1)
        return f"av{aid}", f"https://www.bilibili.com/video/av{aid}"
    raise ValueError("could not find a BV号 or AV号; expand short links before calling this tool")


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value or default)
    except (TypeError, ValueError):
        return default


def _timestamp(value: Any) -> str:
    total = max(0, _int(value))
    return f"{total // 60:02d}:{total % 60:02d}"


def _subtitle_segments(conclusion: BiliAiConclusion) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for group in conclusion.subtitle:
        if not isinstance(group, dict):
            continue
        parts = group.get("part_subtitle")
        values = parts if isinstance(parts, list) else ([group] if "content" in group else [])
        for part in values:
            if not isinstance(part, dict):
                continue
            content = str(part.get("content") or "").strip()
            if not content:
                continue
            start_value = part.get("start_timestamp", part.get("from", 0))
            end_value = part.get("end_timestamp", part.get("to", 0))
            output.append(
                {
                    "start": _timestamp(start_value),
                    "end": _timestamp(end_value),
                    "start_seconds": _int(start_value),
                    "end_seconds": _int(end_value),
                    "content": content,
                }
            )
            if len(output) >= MAX_SUBTITLE_SEGMENTS:
                return output
    return output


def _public_video_info(bvid_or_av: str, canonical_url: str, info: dict[str, Any]) -> dict[str, Any]:
    owner = info.get("owner") if isinstance(info.get("owner"), dict) else {}
    pages = info.get("pages") if isinstance(info.get("pages"), list) else []
    raw_tags = info.get("tag", "")
    if isinstance(raw_tags, str):
        tags = [item.strip() for item in raw_tags.split(",") if item.strip()]
    elif isinstance(raw_tags, list):
        tags = [str(item).strip() for item in raw_tags if str(item).strip()]
    else:
        tags = []
    return {
        "bvid": str(info.get("bvid") or (bvid_or_av if bvid_or_av.upper().startswith("BV") else "")),
        "aid": _int(info.get("aid")),
        "title": str(info.get("title") or ""),
        "description": str(info.get("desc") or info.get("description") or ""),
        "uploader": {
            "name": str(owner.get("name") or info.get("author") or ""),
            "mid": _int(owner.get("mid") or info.get("mid")),
        },
        "duration_seconds": _int(info.get("duration")),
        "published_at": _int(info.get("pubdate")),
        "cover": str(info.get("pic") or info.get("cover") or ""),
        "url": canonical_url,
        "tags": tags,
        "page_count": len(pages),
    }


class BilibiliMcpService:
    def __init__(self) -> None:
        credential = GuideDiscoveryService._load_bili_credential()
        self.gateway = BiliContentGateway(credential=credential, request_interval_ms=1200)

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        video = arguments.get("video")
        identifier, canonical_url = parse_video_reference(video)
        if name == "bilibili_get_video_info":
            info = await self.gateway.fetch_video_info(identifier)
            data = _public_video_info(identifier, canonical_url, info)
            return _tool_success(data, json.dumps(data, ensure_ascii=False, indent=2))
        if name == "bilibili_get_video_parts":
            parts = await self.gateway.fetch_video_parts(identifier)
            data = {
                "video": identifier,
                "url": canonical_url,
                "parts": [{"page": item.page, "title": item.title, "duration_seconds": item.duration} for item in parts],
            }
            return _tool_success(data, json.dumps(data, ensure_ascii=False, indent=2))
        if name == "bilibili_get_video_subtitles":
            page = max(1, min(999, _int(arguments.get("page"), 1)))
            max_chars = max(1000, min(MAX_SUBTITLE_CHARS, _int(arguments.get("max_chars"), MAX_SUBTITLE_CHARS)))
            conclusion = await self.gateway.fetch_ai_conclusion(identifier, page)
            segments = _subtitle_segments(conclusion)
            used = 0
            trimmed: list[dict[str, Any]] = []
            for segment in segments:
                content = str(segment["content"])
                if used + len(content) > max_chars:
                    break
                trimmed.append(segment)
                used += len(content)
            data = {
                "bvid": identifier,
                "page": page,
                "url": canonical_url,
                "code": conclusion.code,
                "result_type": conclusion.result_type,
                "summary": conclusion.summary,
                "outline": conclusion.outline,
                "subtitle": trimmed,
                "subtitle_count": len(trimmed),
                "subtitle_truncated": len(trimmed) < len(segments) or used >= max_chars,
            }
            text = json.dumps(data, ensure_ascii=False, indent=2)
            return _tool_success(data, text)
        raise ValueError(f"unknown tool: {name}")


def _tool_success(data: dict[str, Any], text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "structuredContent": data}


def _tool_error(message: str) -> dict[str, Any]:
    return {"isError": True, "content": [{"type": "text", "text": message[:500]}]}


async def handle_request(service: BilibiliMcpService, request: dict[str, Any]) -> dict[str, Any] | None:
    method = str(request.get("method") or "")
    request_id = request.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "bilibili-content", "version": "1.0.0"},
            },
        }
    if method in {"notifications/initialized", "notifications/cancelled"}:
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method != "tools/call":
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    params = request.get("params") if isinstance(request.get("params"), dict) else {}
    name = str(params.get("name") or "")
    arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    if name not in {tool["name"] for tool in TOOLS}:
        result = _tool_error(f"Unknown tool: {name}")
    else:
        try:
            result = await service.call(name, arguments)
        except (ValueError, GatewayError) as exc:
            result = _tool_error(_error_text(exc))
        except Exception as exc:
            print(f"[bilibili-mcp] {type(exc).__name__}: {_error_text(exc)}", file=sys.stderr, flush=True)
            result = _tool_error("B站请求失败，请稍后重试")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def main() -> int:
    service = BilibiliMcpService()
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("request must be a JSON object")
            response = asyncio.run(handle_request(service, request))
            if response is not None:
                sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
                sys.stdout.flush()
        except Exception as exc:
            print(f"[bilibili-mcp] invalid request: {_error_text(exc)}", file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
