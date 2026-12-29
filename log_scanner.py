"""Game script log scanner: detect exceptions/errors from incremental log output.

Works with two log families:
  - ok-script系 (gf2/endfield/nte/wuthering-waves): logs/ok-script.log
    Format: "YYYY-MM-DD HH:mm:ss,SSS LEVEL Thread module:message"
    Error markers: "ERROR", "Traceback", "raised exception"

  - MaaFramework系 (mag/mcca/cw_world/doro/snowbreak): debug/maa.log or debug/maafw.log
    Format: "[YYYY-MM-DD HH:mm:ss.SSS][LVL][PxPID][TxTID][File][Lnn][Func] message"
    Error markers: "[WRN]", "[ERR]", "Node.*.Failed", "crash", "fatal exception"

Usage:
  1. record_baseline(game) -> None   # call before launching the script
  2. scan_increment(game) -> list[str]  # call after script exits, returns error lines
"""
import re
import time
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Log file resolution per game family
# ---------------------------------------------------------------------------

# ok-script系: relative log files to check (in priority order)
_OK_LOG_FILES = ["logs/ok-script.log", "logs/ok-ww_error.log"]

# MaaFramework系: relative log files to check (in priority order)
_MAA_LOG_FILES = ["debug/maa.log", "debug/maafw.log", "debug/crash.log", "debug/gui.log"]

# ---------------------------------------------------------------------------
# Error detection patterns
# ---------------------------------------------------------------------------

# ok-script error patterns: ERROR level, Traceback, raised exception
_OK_ERROR_RE = re.compile(
    r"(?:\bERROR\b|\bTraceback\b|raised exception|unhandled exception)",
    re.IGNORECASE,
)

# MaaFramework error patterns: [ERR] (not [WRN]), Node.*.Failed, crash, fatal exception
# Note: [WRN] is excluded — MaaFramework logs many benign warnings (GPU adapter skip,
# OCR cache empty, etc.) that don't indicate task failure.
_MAA_ERROR_RE = re.compile(
    r"(?:\[(?:ERR|ERROR)\]|Node\.\w+\.(?:Recognition|NextList)\.Failed"
    r"|fatal exception|access violation|crash\.log)",
    re.IGNORECASE,
)

# Max error lines to collect per game (to avoid huge messages)
MAX_ERROR_LINES = 15

# 给 AI 分析用的日志上下文行数（错误行前后的原始日志），比仅 15 条 ERROR 行有用得多
MAX_CONTEXT_LINES = 40
# 判定「脚本无响应」需要连续多少秒日志没有新增
DEFAULT_STALL_MINUTES = 5


def _resolve_log_files(game) -> list[Path]:
    """Resolve candidate log file paths for a game based on its directory structure.

    Detects family by checking which log files exist under the game folder.
    Returns list of existing log file paths.
    """
    folder = game.folder_path() if hasattr(game, "folder_path") else Path(game.path)
    candidates = []
    for rel in _OK_LOG_FILES + _MAA_LOG_FILES:
        p = folder / rel
        if p.exists() and p.is_file():
            candidates.append(p)
    return candidates


def record_baseline(game, _baseline: dict) -> None:
    """Record current file sizes as baseline before launching a script.

    Args:
        game: GameEntry with folder_path() method or path attribute.
        _baseline: dict to store baselines in (keyed by game id).
    """
    log_files = _resolve_log_files(game)
    sizes = {}
    for p in log_files:
        try:
            sizes[str(p)] = p.stat().st_size
        except OSError:
            sizes[str(p)] = 0
    _baseline[game.id] = sizes


def scan_increment(game, _baseline: dict) -> list[str]:
    """Scan log files for error lines produced since baseline was recorded.

    Args:
        game: GameEntry with id and folder_path().
        _baseline: dict containing baselines recorded by record_baseline().

    Returns:
        List of error lines (strings), capped at MAX_ERROR_LINES.
        Returns empty list if no errors found or no baseline exists.
    """
    gid = game.id
    if gid not in _baseline:
        return []

    baseline_sizes = _baseline[gid]
    log_files = _resolve_log_files(game)
    if not log_files:
        return []

    folder = game.folder_path() if hasattr(game, "folder_path") else Path(game.path)
    # Determine family by checking which log file matched
    is_ok_family = any(
        "ok-script" in p.name or "ok-ww" in p.name for p in log_files
    )
    error_re = _OK_ERROR_RE if is_ok_family else _MAA_ERROR_RE

    errors: list[str] = []
    for p in log_files:
        try:
            current_size = p.stat().st_size
        except OSError:
            continue
        base = baseline_sizes.get(str(p), 0)
        # A script may rotate/truncate its log on startup.  In that case the
        # current file is smaller than the old baseline and the whole new log
        # must be scanned instead of being silently ignored.
        if current_size == base:
            continue
        if current_size < base:
            base = 0
        # Read only the new bytes
        try:
            with p.open("r", encoding="utf-8", errors="replace") as f:
                f.seek(base)
                new_content = f.read(current_size - base)
        except OSError:
            continue
        # Scan each line for errors
        for line in new_content.splitlines():
            if error_re.search(line):
                # Trim long lines for readability
                trimmed = line.strip()[:200]
                if trimmed:
                    errors.append(trimmed)
                    if len(errors) >= MAX_ERROR_LINES:
                        return errors
    return errors


def cleanup_baseline(game, _baseline: dict) -> None:
    """Remove baseline entry for a game after scan is done.

    Args:
        game: GameEntry with id attribute.
        _baseline: dict containing baselines.
    """
    _baseline.pop(game.id, None)


# ---------------------------------------------------------------------------
# Task completion summary scanner (for AI analysis after all done)
# ---------------------------------------------------------------------------

# ok-script 系: "info_set 已失败的任务列表 [...]", "info_set 已跳过的任务列表 [...]"
#   also "info_set 已完成的任务列表 [...]"
#
# 不同 ok-script 项目写法不同（YES-BD2 用不带「的」的短格式）：
#   wuthering-waves/endfield: info_set 已完成的任务列表 快速狩猎、...
#   YES-BD2 (bd2)           : info_set 完成 快速狩猎、...
# 两种都要认，否则新项目永远读不到任务结果、被误判为 unfinished。
# 短格式必须排除「当前子任务」这类不算结果的标签，也要避免匹配到
# 「一键完成日常完成」这种以「完成」结尾的状态行。
_OK_COMPLETED_RE = re.compile(
    r"info_set\s+(?:\u5df2\u5b8c\u6210\u7684\u4efb\u52a1\u5217\u8868"
    r"|\u5b8c\u6210(?!\u65e5\u5e38|\u3002))\s+(.+)"
)
_OK_FAILED_RE = re.compile(
    r"info_set\s+(?:\u5df2\u5931\u8d25\u7684\u4efb\u52a1\u5217\u8868|\u5931\u8d25\u4efb\u52a1|\u5931\u8d25)\s+(.+)"
)
_OK_ROUND_FAILED_RE = re.compile(r"\u5931\u8d25\u4efb\u52a1\s*[:\uff1a]\s*(\[.*\])")
_OK_SKIPPED_RE = re.compile(
    r"info_set\s+(?:\u5df2\u8df3\u8fc7\u7684\u4efb\u52a1\u5217\u8868|\u8df3\u8fc7)\s+(.+)"
)
# Different ok-script projects use different success markers.  These are
# business-result markers, not low-level OCR/ERROR diagnostics.
_OK_SUCCESS_RE = re.compile(
    r"(?:Successfully Executed Task, Exiting Game and App!|"
    r"DailyTask:[^\r\n]*(?:\u65e5\u5e38\u5b8c\u6210|\u4efb\u52a1\u5b8c\u6210)|"
    r"DailyBatchTask:[^\r\n]*(?:\u4e00\u952e\u5b8c\u6210\u65e5\u5e38\u5b8c\u6210|\u5168\u90e8\u505a\u5b8c)|"
    r"info_set\s+success\s+\[)",
    re.IGNORECASE,
)
# MaaFramework 系: pipeline errors (只匹配 ERR 级别，避免 WRN 级良性警告误报)
_MAA_FAILED_RE = re.compile(
    r"(?:\[(?:ERR|ERROR)\]|Node\.\w+\.(?:Recognition|NextList)\.Failed"
    r"|fatal exception|access violation)"
)

# Maa emits both low-level pipeline diagnostics and high-level task results.
# The former (for example Node.Recognition.Failed while a recovery branch is
# being tried) is useful in the log panel, but is not a task failure by itself.
# Only these explicit result records are allowed to affect task status.
_MAA_TASK_END_RE = re.compile(
    r"task\s+end:.*?"
    r"(?:[\"']entry[\"']\s*[:=]\s*[\"']([^\"']+)[\"']|"
    r"entry\s*[:=]\s*[\"']?([^,}\]\"']+))"
    r".*?\[ret\s*=\s*(true|false)\]",
    re.IGNORECASE,
)
_MAA_TASK_EVENT_RE = re.compile(
    r"Tasker\.Task\.(Succeeded|Failed)", re.IGNORECASE
)
_MAA_ENTRY_RE = re.compile(
    r"[\"']entry[\"']\s*[:=]\s*[\"']([^\"']+)[\"']",
    re.IGNORECASE,
)

import ast


_EMPTY_LIST_MARKERS = {"-", "—", "–", "无", "none", "None", "[]", "空"}


def _parse_list_str(s: str) -> list[str]:
    """Parse Python-style list repr like ['a', 'b'] or ["a", "b"].

    也处理 ok-script 里「没有内容」的占位符：YES-BD2 会写
    ``info_set 失败 -`` 表示本次没有失败项。这类占位符必须当成空列表，
    否则会被当成一条真实的失败记录，让整个任务被误判为 failed。
    """
    try:
        value = ast.literal_eval(s)
        if isinstance(value, (list, tuple)):
            return [str(item).strip() for item in value if str(item).strip()]
        return [str(value).strip()] if str(value).strip() else []
    except (ValueError, SyntaxError):
        text = s.strip()
        if not text or text in _EMPTY_LIST_MARKERS:
            return []
        return [text]


def scan_task_summary(game, baseline_sizes: dict | None = None) -> dict:
    """Scan game log for task completion summary.

    For ok-script games, parses:
      - 已失败的任务列表 → failed items
      - 已跳过的任务列表 → skipped items
      - 已完成的任务列表 → completed items
    For MaaFramework games, detects pipeline failure markers.

    Args:
        game: GameEntry with name, id, and folder_path() or path attribute.
        baseline_sizes: Optional dict {str(filepath): int} recorded at batch start.
                        When provided, only reads log content AFTER that position,
                        avoiding false matches from historical failures.

    Returns:
        dict with keys: game_name, completed, failed, skipped.
        All lists may be empty.
    """
    from pathlib import Path
    folder = game.folder_path() if hasattr(game, "folder_path") else Path(game.path)
    result = {
        "game_name": game.name,
        "completed": [],
        "failed": [],
        "skipped": [],
        "diagnostics": [],
        "has_task_result": False,
        "family": "",
    }
    # Try ok-script log
    ok_log = folder / "logs" / "ok-script.log"
    if ok_log.exists():
        result["family"] = "ok-script"
        saw_task_result = False
        saw_success_marker = False
        try:
            text = _read_log_increment(ok_log, baseline_sizes)
            for line in text.splitlines():
                m = _OK_FAILED_RE.search(line)
                if m:
                    result["failed"] = _parse_list_str(m.group(1))
                    saw_task_result = True
                m = _OK_ROUND_FAILED_RE.search(line)
                if m:
                    result["failed"] = _parse_list_str(m.group(1))
                    saw_task_result = True
                m = _OK_SKIPPED_RE.search(line)
                if m:
                    result["skipped"] = _parse_list_str(m.group(1))
                    saw_task_result = True
                m = _OK_COMPLETED_RE.search(line)
                if m:
                    result["completed"] = _parse_list_str(m.group(1))
                    saw_task_result = True
                if _OK_SUCCESS_RE.search(line):
                    saw_success_marker = True
            result["has_task_result"] = saw_task_result
            if saw_success_marker:
                result["has_task_result"] = True
        except OSError:
            pass
    # Try MaaFramework logs
    for rel in ("debug/maa.log", "debug/maafw.log"):
        mf_log = folder / rel
        if mf_log.exists():
            result["family"] = result["family"] or "maa"
            try:
                text = _read_log_increment(mf_log, baseline_sizes)
                completed, failed, diagnostics = _parse_maa_results(text)
                result["completed"].extend(completed)
                result["failed"].extend(failed)
                result["diagnostics"].extend(diagnostics)
            except OSError:
                pass
    # Preserve ordering while avoiding duplicate records when a Maa project
    # writes the same result to both maa.log and maafw.log.
    for key in ("completed", "failed", "diagnostics"):
        result[key] = list(dict.fromkeys(result[key]))[:MAX_ERROR_LINES]
    result["has_task_result"] = result["has_task_result"] or bool(
        result["completed"] or result["failed"]
    )
    return result


def _parse_maa_results(text: str) -> tuple[list[str], list[str], list[str]]:
    """Return high-level Maa successes/failures and low-level diagnostics.

    Maa versions differ in whether the entry name is on the ``task end`` line
    or in the detail block following ``Tasker.Task.Succeeded/Failed``.  Parse
    both forms, but deliberately never promote a standalone ``[ERR]`` or
    ``Node.*.Failed`` line to a failed task.
    """
    completed: list[str] = []
    failed: list[str] = []
    diagnostics: list[str] = []
    result_records: list[tuple[str, str]] = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        end_match = _MAA_TASK_END_RE.search(line)
        if end_match:
            entry = (end_match.group(1) or end_match.group(2) or "task").strip()
            status = "succeeded" if end_match.group(3).lower() == "true" else "failed"
            result_records.append((entry, status))
            continue

        event_match = _MAA_TASK_EVENT_RE.search(line)
        if event_match:
            # The JSON detail is commonly printed on the following lines.
            window = "\n".join(lines[index:index + 8])
            entry_match = _MAA_ENTRY_RE.search(window)
            entry = entry_match.group(1).strip() if entry_match else "task"
            status = "succeeded" if event_match.group(1).lower() == "succeeded" else "failed"
            result_records.append((entry, status))
            continue

        if _MAA_ERROR_RE.search(line):
            trimmed = line.strip()[:200]
            if trimmed:
                diagnostics.append(trimmed)

    # Maa can report a failed attempt for an entry and immediately post the
    # same entry again as a recovery/retry.  The old parser kept the earlier
    # failure forever, so a later successful retry made the whole game look
    # failed.  Only an entry whose final explicit result is failed remains a
    # business failure; recovered attempts stay available as diagnostics.
    last_status: dict[str, str] = {}
    recovered: list[str] = []
    for entry, status in result_records:
        if status == "succeeded":
            completed.append(entry)
            if last_status.get(entry) == "failed":
                recovered.append(entry)
        else:
            failed.append(entry)
        last_status[entry] = status

    if recovered:
        for entry in recovered:
            diagnostics.append("Maa task recovered after retry: %s" % entry)
    failed = [entry for entry in failed if last_status.get(entry) == "failed"]
    return completed, failed, diagnostics


def _read_log_increment(log_path: Path, baseline_sizes: dict | None) -> str:
    """读取日志文件的增量内容（如果提供了基线尺寸）。

    有基线时只读新增部分；无基线时读全文（向后兼容）。
    """
    if baseline_sizes is None:
        return log_path.read_text(encoding="utf-8", errors="replace")
    path_str = str(log_path)
    base = baseline_sizes.get(path_str, 0)
    current_size = log_path.stat().st_size
    if current_size == base:
        return ""
    if current_size < base:
        base = 0
    with log_path.open("r", encoding="utf-8", errors="replace") as f:
        f.seek(base)
        return f.read(current_size - base)


# ---------------------------------------------------------------------------
# 无响应（日志停滞）检测
# ---------------------------------------------------------------------------

def latest_log_mtime(game) -> float:
    """返回该游戏日志文件的最新修改时间（epoch 秒）；取不到返回 0.0。

    用于判定脚本是否仍在产出日志：多条候选日志取最大值，避免辅助日志
    未更新时误判无响应。
    """
    latest = 0.0
    for path in _resolve_log_files(game):
        try:
            latest = max(latest, path.stat().st_mtime)
        except OSError:
            continue
    return latest


def log_stalled_seconds(game, since: float | None = None) -> float:
    """距日志最后一次更新过去了多少秒；无法判断时返回 0.0。

    Args:
        game: 游戏条目（需 id/path 或 folder_path()）。
        since: 任务启动时间（epoch 秒）。日志早于该时间视为「启动后还没写过」，
            此时按 since 计算停滞时长，避免把旧日志当成本次运行的新输出。
    """
    mtime = latest_log_mtime(game)
    now = time.time()
    if mtime <= 0:
        # 日志文件不存在（脚本可能还没开始写）：从任务启动时间开始算
        return max(0.0, now - since) if since else 0.0
    if since and mtime < since:
        return max(0.0, now - since)
    return max(0.0, now - mtime)


# ---------------------------------------------------------------------------
# AI 分析上下文：错误行 + 前后原始日志（比只给 ERROR 行有用得多）
# ---------------------------------------------------------------------------

def scan_ai_context(game, baseline_sizes: dict | None = None,
                    *, max_lines: int = MAX_CONTEXT_LINES,
                    context_before: int = 12, context_after: int = 6) -> list[str]:
    """收集给 AI 分析的日志上下文：每个 ERROR/Traceback 周围若干行原始日志。

    只给 ERROR 行会丢掉真正的原因上下文（例如异常前最后一次点击、等待超时、
    「尚未检测到…」循环），这也是此前 AI 分析不准的主要原因。

    Args:
        game: 游戏条目。
        baseline_sizes: 本轮起点（同 scan_increment），只分析新增部分。
        max_lines: 最多返回多少行。
        context_before / context_after: 错误行前后各取多少行。

    Returns:
        去重后的日志行列表（按出现顺序）；无日志或无线索时返回空列表。
    """
    log_files = _resolve_log_files(game)
    if not log_files:
        return []
    folder = game.folder_path() if hasattr(game, "folder_path") else Path(game.path)
    is_ok_family = any("ok-script" in p.name or "ok-ww" in p.name for p in log_files)
    error_re = _OK_ERROR_RE if is_ok_family else _MAA_ERROR_RE

    collected: list[str] = []
    seen: set[str] = set()
    for path in log_files:
        try:
            text = _read_log_increment(path, baseline_sizes)
        except OSError:
            continue
        lines = text.splitlines()
        hit_indexes = [i for i, line in enumerate(lines) if error_re.search(line)]
        if not hit_indexes:
            continue
        picked: list[int] = []
        for index in hit_indexes:
            picked.extend(range(max(0, index - context_before),
                                min(len(lines), index + context_after + 1)))
        for index in sorted(set(picked)):
            line = lines[index].strip()[:220]
            if line and line not in seen:
                seen.add(line)
                collected.append(line)
                if len(collected) >= max_lines:
                    return collected
    return collected


def trim_noise(lines: list[str], max_lines: int = MAX_CONTEXT_LINES) -> list[str]:
    """去掉与失败原因无关的噪声行（国际化安装、更新检查等）。

    ok-script 每次启动都会打印 `install ocr translations error` 和
    `pyappify.get_version_list failed`，它们被 ERROR 正则命中却与任务失败
    无关；保留它们会占用 AI 的上下文窗口并误导归因。
    """
    noise = re.compile(
        r"install ocr translations error|install translations error"
        r"|pyappify|does not support checking for updates"
        r"|SetProcessDpiAwarenessContext|topmost_mixin:topmost 已恢复"
        r"|WINDOWS_BUILD_NUMBER|capture_method|gpu_driver_settings"
        r"|QFont|Qt warning",
        re.IGNORECASE,
    )
    kept = [line for line in lines if not noise.search(line)]
    return kept[:max_lines]


# ---------------------------------------------------------------------------
# 脚本自己保存的错误截图（游戏窗口内画面，比全屏桌面截图更可靠）
# ---------------------------------------------------------------------------

def find_error_screenshots(game, since: float | None = None,
                           max_age_seconds: float = 7200,
                           limit: int = 2) -> list[str]:
    """找出脚本在本次运行期间自己保存的错误截图。

    ok-script 在任务异常时会保存 ``screenshots/error/`` 下的
    ``*_original.png`` / ``*_boxed.png``，画面是游戏窗口内容；总控台的全屏
    截图有时只拍到桌面或代理工具窗口，所以两者一起交给 AI 更准。

    Args:
        game: 游戏条目。
        since: 本轮起点（epoch 秒）；只取这之后保存的文件。
        max_age_seconds: since 缺失时允许的最大文件年龄。
        limit: 最多返回几个文件。
    """
    folder = game.folder_path() if hasattr(game, "folder_path") else Path(game.path)
    for rel in ("screenshots/error", "screenshots"):
        directory = Path(folder) / rel
        if not directory.is_dir():
            continue
        try:
            candidates = sorted(
                (p for p in directory.iterdir() if p.is_file() and p.suffix.lower() == ".png"),
                key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            continue
        floor = since if since else time.time() - max_age_seconds
        # _original 信息更完整（_boxed 上面画了识别框）
        chosen = [p for p in candidates
                  if p.stat().st_mtime >= floor and p.stem.endswith("_original")]
        if not chosen:
            chosen = [p for p in candidates if p.stat().st_mtime >= floor]
        if chosen:
            return [str(p) for p in chosen[:limit]]
    return []
