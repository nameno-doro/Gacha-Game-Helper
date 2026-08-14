"""AI-powered analysis using OpenAI-compatible chat-completions APIs.

Provides three analysis functions:
  - analyze_timeout(): Diagnose timeout errors with log context
  - analyze_completion(): Summarize failed/skipped tasks for manual follow-up
  - summarize_updates(): AI-summarize game update events for push notification

Requires an API key saved in Windows Credential Manager.
If the key is empty or the API call fails, returns an empty string silently.

DeepSeek remains the default.  Other providers can be selected by changing
the provider/base URL/model in scheduler settings; business-level analysis
functions below intentionally keep their existing signatures.
"""
import json
import re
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

AI_PROVIDER_PRESETS = {
    "deepseek": {
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "models": ["deepseek-chat", "deepseek-reasoner"],
    },
    "qwen": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "models": ["qwen-turbo", "qwen-plus", "qwen-max"],
    },
    "zhipu": {
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4-flash",
        "models": ["glm-4-flash", "glm-4-plus", "glm-4"],
    },
    "moonshot": {
        "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-8k",
        "models": ["moonshot-v1-8k", "moonshot-v1-32k", "moonshot-v1-128k"],
    },
    "siliconflow": {
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "Qwen/Qwen2.5-72B-Instruct",
        "models": [
            "Qwen/Qwen2.5-7B-Instruct",
            "Qwen/Qwen2.5-14B-Instruct",
            "Qwen/Qwen2.5-72B-Instruct",
        ],
    },
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "models": ["gpt-4o-mini", "gpt-4o"],
    },
    "ollama": {
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "llama3.2",
        "models": ["llama3.2", "qwen2.5"],
    },
}

GUIDE_ANALYSIS_PROMPT_VERSION = "generic-guide-v1"
VIDEO_ANALYSIS_PROMPT_VERSION = "generic-video-v1"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _load_scheduler() -> dict:
    """Load scheduler settings without exposing secrets in the JSON schema."""
    try:
        from config_service import ConfigService
        return ConfigService(Path(__file__).resolve().parent).load_all().get("scheduler", {})
    except Exception:
        return {}


def _get_provider() -> str:
    provider = str(_load_scheduler().get("ai_provider", "deepseek")).strip().lower()
    return provider or "deepseek"


def _get_api_key(provider: str | None = None) -> str:
    """Read the selected provider key from Windows Credential Manager."""
    scheduler = _load_scheduler()
    if not scheduler.get("ai_enabled", False):
        return ""
    provider = provider or str(scheduler.get("ai_provider", "deepseek")).strip().lower() or "deepseek"
    store = CredentialStore()
    names = [f"ai_api_key_{provider}", f"{provider}_api_key"]
    # Preserve the pre-provider setting and the legacy migration target.
    if provider == "deepseek":
        names.append("deepseek_api_key")
    for name in names:
        value = (store.get_secret(name) or "").strip()
        if value:
            return value
    return ""


def _get_base_url() -> str:
    scheduler = _load_scheduler()
    provider = _get_provider()
    preset = AI_PROVIDER_PRESETS.get(provider, {})
    # Known providers always use the bundled endpoint preset.  The saved URL
    # is only a compatibility fallback for an older/custom provider entry.
    base_url = str(preset.get("base_url", "") or scheduler.get("ai_base_url", "")).strip()
    if not base_url:
        base_url = AI_PROVIDER_PRESETS["deepseek"]["base_url"]
    if base_url.endswith("/chat/completions"):
        return base_url
    return base_url.rstrip("/") + "/chat/completions"


def _get_model() -> str:
    """Read selected model, falling back to the selected provider preset."""
    scheduler = _load_scheduler()
    preset = AI_PROVIDER_PRESETS.get(_get_provider(), AI_PROVIDER_PRESETS["deepseek"])
    return str(scheduler.get("ai_model", "") or preset.get("model", DEFAULT_MODEL))


def _call_llm(messages: list[dict], max_tokens: int = 800) -> str:
    """Call the selected OpenAI-compatible chat completions endpoint."""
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
        _get_base_url(),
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
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, KeyError, IndexError, TypeError, json.JSONDecodeError) as e:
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
# Guide analysis
# ---------------------------------------------------------------------------

def analyze_guide(
    video_title: str,
    bili_summary: str = "",
    outline: list[dict] | None = None,
    transcript: str = "",
    *,
    max_tokens: int = 1800,
) -> str:
    """Generate a content-adaptive guide analysis from Bilibili material."""
    if not _get_api_key():
        return ""
    outline_text = json.dumps(outline or [], ensure_ascii=False)
    system_prompt = (
        "你是游戏攻略编辑，负责把视频内容整理成可靠、易读的攻略分析。"
        "请先判断视频属于哪类内容，例如角色培养、配队/循环、活动攻略、材料资源、"
        "新手入门、系统机制、版本更新/抽取规划或其他类型；不要预设某一种游戏或攻略结构。"
        "只输出视频字幕、B站摘要和提纲中能够支持的内容，相关栏目才输出，不相关栏目直接省略。"
        "请保留游戏专有名词、角色名、道具名和数值；如果字幕疑似识别错误、名称无法确认、"
        "或内容是你的归纳推测，请明确标注。不要补写视频没有提及的事实。"
        "输出 Markdown，建议包含：攻略类型、核心结论、关键信息、按内容生成的步骤/配置/奖励/"
        "配队/资源/注意事项，以及必要的时间戳参考。最后注明：AI辅助分析，仅供参考，最终以原视频为准。"
    )
    user_prompt = (
        f"视频标题：{video_title or '(未知)'}\n\n"
        f"B站摘要：\n{bili_summary or '(无)'}\n\n"
        f"B站分段提纲：\n{outline_text}\n\n"
        f"完整字幕（仅用于分析，不要原样复述）：\n{transcript or '(无)'}"
    )
    result = _call_llm(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=max(800, int(max_tokens)),
    )
    return str(result or "").strip()


def analyze_video_content(
    video_title: str,
    bili_summary: str = "",
    outline: list[dict] | None = None,
    transcript: str = "",
    *,
    max_tokens: int = 1800,
) -> str:
    """Generate a topic-neutral analysis for an arbitrary video."""
    if not _get_api_key():
        return ""
    outline_text = json.dumps(outline or [], ensure_ascii=False)
    system_prompt = (
        "你是一个通用的视频内容分析助手，不要预设视频属于任何特定主题、领域或固定结构。"
        "请仅依据视频标题、B站摘要、分段提纲和字幕整理内容；没有证据的信息不要补写，无法确认的内容要明确标注。"
        "输出 Markdown，按内容实际情况选择相关栏目，不相关栏目直接省略。"
        "建议包含：内容主题/类型、核心结论、关键事实或观点、按时间顺序的重点、步骤或方法、争议/限制/待核实信息。"
        "如果材料中有时间戳，请保留为时间戳参考；如果没有，不要编造时间。"
        "语言简洁清晰，保留专有名词、数字和原视频的限定条件。最后注明：AI辅助分析，仅供参考，最终以原视频为准。"
    )
    user_prompt = (
        f"视频标题：{video_title or '(未知)'}\n\n"
        f"B站摘要：\n{bili_summary or '(无)'}\n\n"
        f"B站分段提纲：\n{outline_text}\n\n"
        f"完整字幕（仅用于分析，不要原样复述）：\n{transcript or '(无)'}"
    )
    result = _call_llm(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=max(800, int(max_tokens)),
    )
    return str(result or "").strip()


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


def analyze_failure_report(outcomes: list[dict]) -> str:
    """Analyze real task failures/timeouts/unfinished tasks for the aggregate push.

    Low-level Maa diagnostics are intentionally not passed here unless they
    belong to a task that already has an explicit failed/timeout result.
    """
    summaries = []
    for item in outcomes:
        status = item.get("status", "failed")
        failed = list(item.get("failed", []))
        if status == "timeout":
            failed.append("timeout: " + (item.get("task_name") or "task"))
        if not failed:
            failed = list(item.get("error_lines", []))[:10]
        summaries.append({
            "game_name": item.get("game_name", ""),
            "completed": item.get("completed", []),
            "failed": failed,
            "skipped": [],
        })
    return analyze_completion(summaries) if summaries else ""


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


def _normalize_subjects(value: object) -> list[dict[str, str]]:
    """Keep AI search subjects generic and safe to pass to guide search."""
    if not isinstance(value, list):
        return []
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in value:
        if isinstance(item, str):
            name, kind, rank, evidence, is_up = item.strip(), "", "", "", False
        elif isinstance(item, dict):
            name = str(item.get("name", "")).strip()
            kind = str(item.get("kind", "")).strip()[:24]
            rank = str(item.get("rank", "")).strip()[:16]
            evidence = str(item.get("evidence", "")).strip()[:80]
            is_up = bool(item.get("is_up", False))
        else:
            continue
        name = re.sub(r"\s+", " ", name)
        if len(name) < 2 or len(name) > 32 or name.lower() in seen:
            continue
        if re.search(r"https?://|www\.|^[0-9.]+$", name, re.IGNORECASE):
            continue
        seen.add(name.lower())
        result.append({"name": name, "kind": kind, "rank": rank, "is_up": is_up, "evidence": evidence})
    return result[:12]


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
            '  "1": {"type": "活动", "subtype": "卡池开放", "summary": "卡池活动开启", '
            '"subjects": [{"name": "示例对象", "kind": "featured", "rank": "5星", "is_up": true, "evidence": "原文明确名称"}], '
            '"start": "2026-06-21", "end": "2026-07-05"},\n'
            '  "2": {"type": "活动", "subtype": "游戏内活动", "summary": "夏日奇境活动", '
            '"start": "2026-07-27", "end": ""}\n'
            "}\n"
            "```\n"
            "注意：\n"
            "- 每条都要分析，不要遗漏\n"
            "- 日期格式用 YYYY-MM-DD，无明确日期则空字符串\n"
            "- 摘要 ≤10 字\n"
            "- 额外返回 subjects：提取原文中可直接用于攻略检索的具体对象名称。名称可以是角色、武器、干员、卡牌、装备、技能、召唤物或该游戏的其他具体对象，不要预设所有游戏都使用同一种卡池。\n"
            "- subjects 中每项格式为 {name, kind, rank, is_up, evidence}；kind 和 rank 使用简短自然语言，可为空，不要为了凑字段猜测。is_up 只有在原文明确表示 UP、限定、概率提升或同等主推关系时才为 true。evidence 简述名称在原文中的依据。\n"
            "- 只返回原文明确出现或能由明确上下文确认的名称；不要把版本号、期数、活动类型、卡池营销标题、时间、服务器、游戏名或‘角色/武器/卡池/活动’等结构词作为 subjects。\n"
            "- 如果动态只有卡池宣传名，没有明确的可检索对象，subjects 返回空数组；不要把宣传名强行当成角色或武器。\n"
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
                                "subjects": _normalize_subjects(val.get("subjects", [])),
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
