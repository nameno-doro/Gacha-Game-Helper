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
        if current_size <= base:
            continue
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
_OK_FAILED_RE = re.compile(r"info_set\s+已失败的任务列表\s+(.+)")
_OK_SKIPPED_RE = re.compile(r"info_set\s+已跳过的任务列表\s+(.+)")
_OK_COMPLETED_RE = re.compile(r"info_set\s+已完成的任务列表\s+(.+)")
# MaaFramework 系: pipeline errors (只匹配 ERR 级别，避免 WRN 级良性警告误报)
_MAA_FAILED_RE = re.compile(
    r"(?:\[(?:ERR|ERROR)\]|Node\.\w+\.(?:Recognition|NextList)\.Failed"
    r"|fatal exception|access violation)"
)

import ast


def _parse_list_str(s: str) -> list[str]:
    """Parse Python-style list repr like ['a', 'b'] or [\"a\", \"b\"]."""
    try:
        return ast.literal_eval(s)
    except (ValueError, SyntaxError):
        return [s]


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
    }
    # Try ok-script log
    ok_log = folder / "logs" / "ok-script.log"
    if ok_log.exists():
        try:
            text = _read_log_increment(ok_log, baseline_sizes)
            for line in text.splitlines():
                m = _OK_FAILED_RE.search(line)
                if m:
                    result["failed"] = _parse_list_str(m.group(1))
                m = _OK_SKIPPED_RE.search(line)
                if m:
                    result["skipped"] = _parse_list_str(m.group(1))
                m = _OK_COMPLETED_RE.search(line)
                if m:
                    result["completed"] = _parse_list_str(m.group(1))
        except OSError:
            pass
    # Try MaaFramework logs
    for rel in ("debug/maa.log", "debug/maafw.log"):
        mf_log = folder / rel
        if mf_log.exists():
            try:
                text = _read_log_increment(mf_log, baseline_sizes)
                for line in text.splitlines():
                    if _MAA_FAILED_RE.search(line):
                        # Extract task/error name if possible
                        result["failed"].append(line.strip()[:120])
            except OSError:
                pass
    return result


def _read_log_increment(log_path: Path, baseline_sizes: dict | None) -> str:
    """读取日志文件的增量内容（如果提供了基线尺寸）。

    有基线时只读新增部分；无基线时读全文（向后兼容）。
    """
    if baseline_sizes is None:
        return log_path.read_text(encoding="utf-8", errors="replace")
    path_str = str(log_path)
    base = baseline_sizes.get(path_str, 0)
    current_size = log_path.stat().st_size
    if current_size <= base:
        return ""
    with log_path.open("r", encoding="utf-8", errors="replace") as f:
        f.seek(base)
        return f.read(current_size - base)
