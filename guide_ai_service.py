"""Content-adaptive AI analysis for cached Bilibili guide candidates."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import ai_analyzer
from bili_content_gateway import BiliContentGateway, BiliAiConclusion, GatewayError


@dataclass
class GuideAnalysis:
    candidate_id: str
    bvid: str
    page: int
    status: str
    content: str = ""
    provider: str = ""
    model: str = ""
    prompt_version: str = ai_analyzer.GUIDE_ANALYSIS_PROMPT_VERSION
    source_hash: str = ""
    generated_at: str = ""
    error: str = ""

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "GuideAnalysis":
        allowed = {field for field in cls.__dataclass_fields__}
        return cls(**{key: value.get(key) for key in allowed if key in value})

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class GuideAiAnalysisService:
    """Generate and cache a guide analysis without persisting source subtitles."""

    def __init__(
        self,
        base_dir: Path | str | None = None,
        gateway: BiliContentGateway | None = None,
        *,
        analysis_fn: Callable[..., str] | None = None,
        prompt_version: str | None = None,
    ) -> None:
        self.base_dir = Path(base_dir or Path(__file__).resolve().parent)
        self.cache_root = self.base_dir / "data" / "bili_guides" / "analysis"
        self.gateway = gateway
        self.analysis_fn = analysis_fn or ai_analyzer.analyze_guide
        self.prompt_version = prompt_version or ai_analyzer.GUIDE_ANALYSIS_PROMPT_VERSION

    @staticmethod
    def extract_bvid(candidate: Any) -> str:
        for value in (
            getattr(candidate, "bvid", ""),
            getattr(candidate, "source_id", ""),
            getattr(candidate, "source_url", ""),
        ):
            match = re.search(r"BV[0-9A-Za-z]+", str(value or ""))
            if match:
                return match.group(0)
        return ""

    @staticmethod
    def _page(candidate: Any) -> int:
        try:
            return max(1, int(getattr(candidate, "analysis_page", 1) or 1))
        except (TypeError, ValueError):
            return 1

    def _cache_prefix(self, bvid: str, page: int) -> str:
        return hashlib.sha256(f"{bvid}:{page}".encode("utf-8")).hexdigest()

    def _cache_path(self, analysis: GuideAnalysis) -> Path:
        prefix = self._cache_prefix(analysis.bvid, analysis.page)
        provider = re.sub(r"[^0-9A-Za-z_.-]+", "_", analysis.provider or "unknown")
        model = re.sub(r"[^0-9A-Za-z_.-]+", "_", analysis.model or "unknown")
        prompt = re.sub(r"[^0-9A-Za-z_.-]+", "_", analysis.prompt_version or "unknown")
        source = analysis.source_hash[:24] or "unknown"
        return self.cache_root / f"{prefix}_{provider}_{model}_{prompt}_{source}.json"

    def load_cached(self, candidate: Any) -> GuideAnalysis | None:
        bvid = self.extract_bvid(candidate)
        if not bvid:
            return None
        prefix = self._cache_prefix(bvid, self._page(candidate))
        matches: list[GuideAnalysis] = []
        for path in self.cache_root.glob(f"{prefix}_*.json"):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue
            if not isinstance(value, dict):
                continue
            if value.get("prompt_version") != self.prompt_version:
                continue
            if value.get("provider") != ai_analyzer._get_provider() or value.get("model") != ai_analyzer._get_model():
                continue
            analysis = GuideAnalysis.from_dict(value)
            if analysis.status == "success" and analysis.content:
                matches.append(analysis)
        if not matches:
            return None
        return max(matches, key=lambda item: item.generated_at or "")

    def _save(self, analysis: GuideAnalysis) -> None:
        self.cache_root.mkdir(parents=True, exist_ok=True)
        path = self._cache_path(analysis)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(analysis.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, path)

    def _get_gateway(self) -> BiliContentGateway:
        if self.gateway is not None:
            return self.gateway
        from bili_guide_service import GuideDiscoveryService

        self.gateway = BiliContentGateway(
            credential=GuideDiscoveryService._load_bili_credential(),
            request_interval_ms=1000,
        )
        return self.gateway

    @staticmethod
    def _timestamp(value: Any) -> str:
        try:
            total = max(0, int(float(value or 0)))
        except (TypeError, ValueError):
            total = 0
        return f"{total // 60:02d}:{total % 60:02d}"

    @classmethod
    def _transcript_text(cls, conclusion: BiliAiConclusion) -> str:
        lines: list[str] = []
        for group in conclusion.subtitle:
            parts = group.get("part_subtitle") if isinstance(group, dict) else None
            if isinstance(parts, list):
                values = parts
            elif isinstance(group, dict) and "content" in group:
                values = [group]
            else:
                values = []
            for part in values:
                if not isinstance(part, dict):
                    continue
                content = str(part.get("content") or "").strip()
                if not content:
                    continue
                start = cls._timestamp(part.get("start_timestamp", part.get("from", 0)))
                end = cls._timestamp(part.get("end_timestamp", part.get("to", 0)))
                lines.append(f"[{start}-{end}] {content}")
        return "\n".join(lines)

    @staticmethod
    def _source_hash(conclusion: BiliAiConclusion, transcript: str) -> str:
        source = json.dumps(
            {"summary": conclusion.summary, "outline": conclusion.outline, "transcript": transcript},
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(source.encode("utf-8")).hexdigest()

    async def analyze_candidate(self, candidate: Any, *, force_refresh: bool = False) -> GuideAnalysis:
        cached = None if force_refresh else self.load_cached(candidate)
        if cached is not None:
            return cached

        bvid = self.extract_bvid(candidate)
        page = self._page(candidate)
        candidate_id = str(getattr(candidate, "candidate_id", "") or "")
        if not bvid:
            return GuideAnalysis(candidate_id, "", page, "failed", error="攻略来源缺少有效 BVID")
        if not ai_analyzer._get_api_key():
            return GuideAnalysis(candidate_id, bvid, page, "not_configured", error="请先启用项目 AI 分析并配置 API Key")

        try:
            conclusion = await self._get_gateway().fetch_ai_conclusion(bvid, page)
        except GatewayError as exc:
            return GuideAnalysis(candidate_id, bvid, page, "failed", error=str(exc))
        except Exception as exc:
            return GuideAnalysis(candidate_id, bvid, page, "failed", error=f"B站 AI 内容获取失败：{str(exc)[:180]}")

        transcript = self._transcript_text(conclusion)
        if not conclusion.summary and not conclusion.outline and not transcript:
            if conclusion.code not in (0, None):
                error = (
                    f"B站 AI 接口未返回内容（code={conclusion.code}）；"
                    "该视频可能未提供 AI 总结、提纲或字幕"
                )
            else:
                error = "B站没有可用 AI 摘要、提纲或字幕"
            return GuideAnalysis(candidate_id, bvid, page, "no_source", error=error)

        title = str(getattr(candidate, "query_text", "") or getattr(candidate, "primary_subject", "") or bvid)
        try:
            content = await asyncio.to_thread(
                self.analysis_fn,
                title,
                conclusion.summary,
                conclusion.outline,
                transcript,
            )
        except Exception as exc:
            return GuideAnalysis(candidate_id, bvid, page, "failed", error=f"项目 AI 分析失败：{str(exc)[:180]}")
        if not content.strip():
            return GuideAnalysis(candidate_id, bvid, page, "failed", error="项目 AI 未返回分析内容")

        analysis = GuideAnalysis(
            candidate_id=candidate_id,
            bvid=bvid,
            page=page,
            status="success",
            content=content.strip(),
            provider=ai_analyzer._get_provider(),
            model=ai_analyzer._get_model(),
            prompt_version=self.prompt_version,
            source_hash=self._source_hash(conclusion, transcript),
            generated_at=datetime.now().replace(microsecond=0).isoformat(),
        )
        self._save(analysis)
        return analysis
