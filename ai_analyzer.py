"""AI-powered analysis of game script errors using DeepSeek API.

Provides three analysis functions:
  - analyze_timeout(): Diagnose timeout errors with log context
  - analyze_completion(): Summarize failed/skipped tasks for manual follow-up
  - summarize_updates(): AI-summarize game update events for push notification

Requires an API key saved in Windows Credential Manager.
If the key is empty or the API call fails, returns an empty string silently.

Uses the same API pattern as MAG-main/tools/llm_translate_ts.py:
  POST https://api.deepseek.com/v1/chat/completions
  Model: deepseek-chat
"""
import json
import sys as _sys
import urllib.request
import urllib.error
from pathlib import Path
from credential_store import CredentialStore

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
DEEPSEEK_API_URL = "https://api.deepseek.com/v1/chat/completions"
DEFAULT_MODEL = "deepseek-chat"
API_TIMEOUT_SEC = 20
CONFIG_DIR = Path(__file__).resolve().parent / "config"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_api_key() -> str:
    """Read the API key from Windows Credential Manager."""
    try:
        from config_service import ConfigService
        if not ConfigService(Path(__file__).resolve().parent).load_all()["scheduler"].get("ai_enabled", False):
            return ""
    except Exception:
        return ""
    return (CredentialStore().get_secret("deepseek_api_key") or "").strip()


def _get_model() -> str:
    """Read ai_model from config/scheduler.json, fall back to deepseek-chat."""
    try:
        cfg_path = CONFIG_DIR / "scheduler.json"
        if cfg_path.exists():
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            return cfg.get("ai_model", DEFAULT_MODEL) or DEFAULT_MODEL
    except Exception:
        pass
    return DEFAULT_MODEL


def _call_llm(messages: list[dict], max_tokens: int = 800) -> str:
    """Call DeepSeek chat completions API. Returns response text or empty string."""
    api_key = _get_api_key()
    if not api_key:
        return ""
    payload = json.dumps({
        "model": _get_model(),
        "messages": messages,
        "temperature": 0.3,
        "max_tokens": max_tokens,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        DEEPSEEK_API_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        resp = urllib.request.urlopen(req, timeout=API_TIMEOUT_SEC)
        body = json.loads(resp.read().decode("utf-8"))
        return body["choices"][0]["message"]["content"].strip()
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, KeyError, IndexError) as e:
        # pythonw.exe 下 sys.stderr 可能为 None，做 None 安全处理
        err = _sys.stderr
        if err is not None:
            try:
                err.write(f"[AI] API call failed: {e}\n")
                err.flush()
            except Exception:
                pass
        return ""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def analyze_timeout(game_name: str, error_lines: list[str], task_name: str) -> str:
    """Analyze a timeout event with error context.

    Args:
        game_name: Display name of the game (e.g. "鸣潮").
        error_lines: Error log lines collected by log_scanner.
        task_name: Name of the task that timed out.

    Returns:
        AI diagnosis string, or empty string if no API key / call fails.
    """
    api_key = _get_api_key()
    if not api_key:
        return ""
    error_text = "\n".join(error_lines[:10]) if error_lines else "(无异常日志行)"
    system_prompt = (
        "你是手游自动化脚本运维专家。"
        "根据用户提供的异常日志，简要分析可能的原因并给出建议。"
        "回复风格：简洁、结构化，不超过 200 字。"
        "如果日志不足以判断，请如实说明。"
    )
    user_prompt = (
        f"游戏「{game_name}」在执行任务「{task_name}」时超时。\n\n"
        f"异常日志行：\n{error_text}\n\n"
        f"请分析原因并给出建议。"
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    return _call_llm(messages)


def analyze_completion(games_summary: list[dict]) -> str:
    """Summarize failed/skipped tasks across all completed games.

    Args:
        games_summary: List of dicts with keys:
            game_name, completed (list), failed (list), skipped (list)

    Returns:
        AI summary string highlighting tasks that need manual follow-up.
    """
    api_key = _get_api_key()
    if not api_key:
        return ""
    # Build a structured report for the AI
    # Note: "skipped" tasks are normal (user didn't select them), not errors
    report_lines = []
    has_issues = False
    for gs in games_summary:
        name = gs.get("game_name", "?")
        failed = gs.get("failed", [])
        completed = gs.get("completed", [])
        if failed:
            has_issues = True
        report_lines.append(f"【{name}】")
        report_lines.append(f"  已完成: {', '.join(completed) if completed else '(无)'}")
        if failed:
            report_lines.append(f"  ❌ 失败: {', '.join(failed)}")
    if not has_issues:
        return ""  # No failures, no need for AI analysis
    report_text = "\n".join(report_lines)
    system_prompt = (
        "你是手游自动化脚本运维专家。"
        "根据各游戏自动化脚本的运行结果，列出需要用户手动进入游戏补做的操作。"
        "回复风格：简洁清单式，每行一条，不超过 300 字。"
        "只关注失败(❌)的任务，已完成的无须提及。"
    )
    user_prompt = (
        f"以下是自动化脚本的运行结果：\n\n{report_text}\n\n"
        f"请总结需要手动补做的操作。"
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    return _call_llm(messages)


def summarize_updates(events_data: list[dict]) -> str:
    """用 AI 对一批游戏更新事件做归类去重+精简摘要，返回 Markdown 推送内容。

    Args:
        events_data: 每个元素是 {
            "game_name": str,
            "event_type": str,   # version / maintenance / activity
            "title": str,
            "raw_text": str,
            "start_time": str,   # 可选，"YYYY-MM-DD" 或 ""
            "source_url": str,
        }

    Returns:
        AI 生成的 Markdown 文本，如果 API 不可用或出错返回空字符串。
    """
    api_key = _get_api_key()
    if not api_key:
        return ""

    # 构建输入文本
    lines = []
    for i, ev in enumerate(events_data, 1):
        gname = ev.get("game_name", "?")
        etype = ev.get("event_type", "?")
        st = ev.get("start_time", "") or ""
        text = ev.get("raw_text", "")
        if len(text) > 500:
            text = text[:500] + "…"
        lines.append(
            f"[{i}] 游戏：{gname} | 类型：{etype} | 日期：{st}\n"
            f"    原文：{text}\n"
        )
    input_text = "\n".join(lines)

    system_prompt = (
        "你是游戏版本更新汇总助手，负责将一批游戏动态整理成清晰的推送消息。"
    )
    user_prompt = (
        "以下是一批经过关键词筛选的游戏相关动态。\n"
        "请按以下要求处理，返回纯 Markdown 文本（不要包裹代码块）：\n\n"
        "### 1. 归类去重\n"
        "- 按类型分组（version / maintenance / activity）。\n"
        "- 同类型内按游戏聚合。\n"
        "- 每个游戏在同一个类型下可以有多个事件，前提是内容不重复。\n"
        "- 去除完全重复或高度相似的动态。\n\n"
        "### 2. 判断是否推送\n"
        "逐条判断：\n"
        "- **推送**：包含明确的版本更新、停服维护、大型活动信息，有具体日期或版本号。\n"
        "- **不推送**：纯角色立绘/壁纸分享、周边售卖、社区活动、问卷调研、无关互动。\n"
        "  不推送的动态直接丢弃。\n\n"
        "### 3. 精简摘要\n"
        "- 去掉开头的 #话题# 标签堆砌。\n"
        "- 提取核心信息：版本号、更新日期、维护时间、活动名称。\n"
        "- 每行控制在 40 字以内，格式：`游戏名 — 核心信息`\n\n"
        "### 4. 排序输出\n"
        "先按类型排序：version > maintenance > activity。\n"
        "同类型内按日期先后排列。\n\n"
        "### 输出格式\n\n"
        "#### 版本更新\n"
        "- 鸣潮 — 3.5 版本「遗音扶剑，荡梦而歌」7月10日\n"
        "- 深空之眼 — 5.1 版本 5月28日\n\n"
        "#### 维护公告\n"
        "- 苍雾世界 — 5月14日 06:00~12:00 停机维护\n\n"
        "#### 活动\n"
        "- 异环 — 「九百九十九夜」版本活动 7月2日~8月13日\n\n"
        "如果某一类没有事件，省略该分类标题。\n\n"
        "### 限制\n"
        "- 不要添加额外说明，只输出 Markdown 内容。\n"
        "- 如果所有动态都不需要推送，输出空字符串。\n\n"
        f"### 输入动态\n{input_text}"
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    return _call_llm(messages)


def enrich_events(events_data: list[dict], existing_ids: set[str] | None = None) -> dict[str, dict]:
    """用 AI 批量精炼事件（补日期、纠类型、加摘要）。

    Args:
        events_data: 每个元素 {
            "game_name": str,
            "dynamic_id": str,
            "event_type": str,
            "title": str,
            "raw_text": str,       # ≤500 字
            "start_time": str,     # "" 或 "YYYY-MM-DD HH:MM"
            "end_time": str,       # "" 或 "YYYY-MM-DD HH:MM"
        }
        existing_ids: 已分析过的 dynamic_id 集合，这些会被跳过

    Returns:
        {dynamic_id: {
            "type": str,           # 主类型：版本更新/维护/活动
            "subtype": str,        # 子类型：卡池开放/皮肤售卖/线下活动/…
            "summary": str,        # ≤15 字摘要
            "start": str,          # "YYYY-MM-DD" 或 ""
            "end": str,            # "YYYY-MM-DD" 或 ""
        }}
        如果 API 不可用或全部失败返回空 dict。
    """
    api_key = _get_api_key()
    if not api_key:
        return {}
    skip = existing_ids or set()

    # 过滤出未分析的事件
    todo = [d for d in events_data if d.get("dynamic_id") not in skip]
    if not todo:
        return {}

    # 分批，每批最多 20 条
    BATCH_SIZE = 20
    all_results: dict[str, dict] = {}

    for batch_start in range(0, len(todo), BATCH_SIZE):
        batch = todo[batch_start:batch_start + BATCH_SIZE]
        lines = []
        for i, ev in enumerate(batch, 1):
            gname = ev.get("game_name", "?")
            etype = ev.get("event_type", "?")
            title = ev.get("title", "")[:60]
            raw = ev.get("raw_text", "")[:300].replace("\n", " ")
            st = ev.get("start_time", "")
            et = ev.get("end_time", "")
            lines.append(
                f"[{i}] game={gname} type={etype}\n"
                f"    title={title}\n"
                f"    text={raw}\n"
                f"    st={st} et={et}\n"
            )
        input_text = "\n".join(lines)

        system_prompt = (
            "你是一个游戏动态分析专家。"
            "根据用户提供的游戏官号动态原文，逐条分析并返回结构化 JSON。"
            "请用中文回复，只返回 JSON 对象，不要加任何说明文字。"
        )

        user_prompt = (
            "以下是各游戏官号发布的动态。请逐条分析并返回 JSON。\n\n"
            "### 分析要求\n"
            "对每条动态判断：\n"
            "1. **事件主类型**（三选一）：版本更新 / 维护 / 活动\n"
            "2. **子类型**（选最匹配的）：卡池开放 / 皮肤售卖 / 线下活动(漫展/展会) / "
            "线上活动(转发/抽奖除外) / 游戏内活动(副本/BOSS/限时玩法) / "
            "福利签到 / 版本前瞻 / 赛事竞技 / 角色展示 / 周边售卖 / 其他\n"
            "3. **摘要**（≤10 字，概括核心信息，不要#话题标签）\n"
            "4. **起止日期**：原文中有明确时间则提取（YYYY-MM-DD），没有则留空字符串。"
            "识别 `YYYY年M月D日 HH:MM`、`M月D日`、`即日起至`、`更新维护结束后`、"
            "`持续N天/小时` 等写法；结束日期按活动当天包含计算。\n"
            "5. 分类只依据动态正文，不要被#版本号#或末尾固定的游戏下载/版本上线尾巴误导；"
            "角色展示、壁纸、剧情/过场动画等无活动时间的内容归为其他。\n\n"
            "### 输出格式\n"
            "返回 JSON 对象，key 为动态的 `[编号]`，每项：\n"
            "```json\n"
            "{\n"
            '  "1": {"type": "活动", "subtype": "卡池开放", "summary": "夜尽曦光卡池开启", '
            '"start": "2026-06-21", "end": "2026-07-05"},\n'
            '  "2": {"type": "活动", "subtype": "游戏内活动", "summary": "夏日奇境活动", '
            '"start": "2026-07-27", "end": ""}\n'
            "}\n"
            "```\n"
            "注意：\n"
            "- 每条都要分析，不要遗漏\n"
            "- 日期格式用 YYYY-MM-DD，无明确日期则空字符串\n"
            "- 摘要 ≤10 字\n"
            "- 起止日期是包含首尾日期的自然日范围；只知道开始日期时 end 留空\n"
            "- 如果原文是角色展示/壁纸分享/无意义互动，type 设为\"其他\"，summary 用\"角色展示\"等\n\n"
            f"### 动态列表\n{input_text}"
        )

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        resp = _call_llm(messages, max_tokens=2000)

        # 解析 JSON 响应
        try:
            json_str = resp.strip()
            if json_str.startswith("```"):
                lines_ = json_str.split("\n")
                json_str = "\n".join(l for l in lines_ if not l.startswith("```"))
            parsed = json.loads(json_str)
            if isinstance(parsed, dict):
                for key, val in parsed.items():
                    try:
                        idx = int(key) - 1
                        if 0 <= idx < len(batch):
                            dyn_id = batch[idx]["dynamic_id"]
                            all_results[dyn_id] = {
                                "type": val.get("type", ""),
                                "subtype": val.get("subtype", ""),
                                "summary": val.get("summary", ""),
                                "start": val.get("start", ""),
                                "end": val.get("end", ""),
                            }
                    except (ValueError, IndexError):
                        pass
        except (json.JSONDecodeError, AttributeError):
            err = _sys.stderr
            if err is not None:
                try:
                    err.write(f"[AI] enrich_events batch {batch_start // BATCH_SIZE + 1} JSON parse failed\n")
                except Exception:
                    pass

    return all_results
