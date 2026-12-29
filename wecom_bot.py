"""Backward-compatible notification facade.

Historically this module was the enterprise-WeChat-only sender.  The public
push functions remain unchanged, while ``_send_markdown`` now dispatches via
the domestic provider service so existing scheduler call sites automatically
support multiple configured Chinese channels.
"""
import time
from pathlib import Path

from notification_service import MAX_RETRIES, TIMEOUT_SEC, send_domestic_notification_result

TIMEOUT_SEC = 10
MAX_RETRIES = 2
_last_notification_failure = ""


def _send_markdown(content: str, attachments: list[str] | None = None) -> bool:
    """Send Markdown through all configured domestic providers."""
    global _last_notification_failure
    result = send_domestic_notification_result(content, attachments=attachments)
    _last_notification_failure = "; ".join(
        f"{name}: {reason}" for name, reason in result.failed.items()
    )
    if _last_notification_failure:
        print(f"[WeComBot] notification failure detail: {_last_notification_failure}")
    return result.ok


def last_notification_failure() -> str:
    """Return the latest redacted provider failure for UI diagnostics."""
    return _last_notification_failure


def push_start(total: int, game_list: str) -> bool:
    """Push a notification when the scheduler starts running.

    Format:
        ## 每日游戏自动化日志-2026/7/7 18:30
        今日游戏脚本待运行 (0/9)

        > 清单如下：
        > 深空之眼；交错战线；...
    """
    date_str = time.strftime("%Y/%#m/%#d %H:%M")
    content = (
        f"## 每日游戏自动化日志-{date_str}\n"
        f"今日游戏脚本待运行 (0/{total})\n\n"
        f"> 清单如下：\n"
        f"> {game_list}\n"
    )
    ok = _send_markdown(content)
    print(f"[WeComBot] start push {'OK' if ok else 'FAILED'}")
    return ok


def push_start_with_exclusions(
    total: int,
    game_list: str,
    excluded: list[dict[str, str]] | None = None,
) -> bool:
    """推送启动通知，包含因版本更新/维护而自动跳过的游戏。

    在 push_start 的基础上追加排除说明段落。

    Args:
        total: 总游戏数（含排除）。
        game_list: 实际运行的游戏列表（; 分隔）。
        excluded: 被排除的游戏列表，每项含 game_name 和 event_title。

    Format:
        ## 每日游戏自动化日志-2026/7/16 18:30
        今日游戏脚本待运行 (0/9)

        > 清单如下：
        > 深空之眼；交错战线；...

        ⚠️ 因版本更新/维护已跳过：
        > 鸣潮：1.5版本停服维护
        > 尘白禁区：2.3版本更新
    """
    date_str = time.strftime("%Y/%#m/%#d %H:%M")
    content = (
        f"## 每日游戏自动化日志-{date_str}\n"
        f"今日游戏脚本待运行 (0/{total})\n\n"
        f"> 清单如下：\n"
        f"> {game_list}\n"
    )
    if excluded:
        skip_lines = "\n".join(
            f"> {item['game_name']}：{item.get('event_title', '未知事件')}"
            for item in excluded
        )
        content += (
            f"\n⚠️ 因版本更新/维护已跳过：\n{skip_lines}\n"
        )
    ok = _send_markdown(content)
    print(f"[WeComBot] start_with_exclusions push {'OK' if ok else 'FAILED'}")
    return ok


def push_completion(completed_games: list[str], total: int, ai_summary: str = "") -> bool:
    """Push a completion report when all selected games are done.
    
    Format:
        ## 每日游戏自动化日志-2026/7/7 19:05
        今日游戏脚本已完成 **9/9**

        > 清单如下：
        > xxx游戏；xxx游戏；...

        > AI 总结：
        > 需要手动补做：商店购买、送礼...
    """
    try:
        date_str = time.strftime("%Y/%#m/%#d %H:%M")
        game_list = "；".join(completed_games)
        content = (
            f"## 每日游戏自动化日志-{date_str}\n"
            f"今日游戏脚本已完成 **{total}/{total}**\n\n"
            f"> 清单如下：\n"
            f"> {game_list}\n"
        )
        if ai_summary:
            # AI 总结可能有多行，每行加上 >
            summary_lines = ai_summary.strip().split("\n")
            quoted = "\n".join(f"> {l}" for l in summary_lines if l.strip())
            content += f"\n> AI 总结：\n{quoted}\n"
        ok = _send_markdown(content)
        print(f"[WeComBot] completion push {'OK' if ok else 'FAILED'}")
        return ok
    except Exception as exc:
        print(f"[WeComBot] push_completion failed: {exc}")
        return False


def push_timeout(
    completed_games: list[str],
    total: int,
    timeout_game: str,
    error_lines: list[str] | None = None,
    ai_diagnosis: str = "",
) -> bool:
    """Push a timeout alert when a game script runs longer than expected.
    
    If error_lines is provided, includes exception details from the game log.
    If ai_diagnosis is provided, appends AI analysis after the error block.

    Format:
        ## 每日游戏自动化日志-2026/6/28 18:30
        今日游戏脚本已完成 **5/9**

        > 清单如下：
        > xxx游戏；xxx游戏；...

        **<font color="warning">错误：鸣潮 脚本发生异常需要用户手动介入</font>**

        > 异常详情（共 3 条）：
        > ERROR TaskExecutor CombatCheck:target_enemy failed
        > ...

        > AI 分析：
        > 战斗脚本检测到目标敌人失败，可能是...
    """
    date_str = time.strftime("%Y/%#m/%#d %H:%M")
    done_count = len(completed_games)
    game_list = "；".join(completed_games) if completed_games else "无"
    content = (
        f"## 每日游戏自动化日志-{date_str}\n"
        f"今日游戏脚本已完成 **{done_count}/{total}**\n\n"
        f"> 清单如下：\n"
        f"> {game_list}\n\n"
        f"**<font color=\"warning\">错误：{timeout_game} 脚本发生异常需要用户手动介入</font>**\n"
    )
    # Append error detail block if available
    if error_lines:
        error_block = "\n".join(f"> {line}" for line in error_lines)
        content += (
            f"\n> 异常详情（共 {len(error_lines)} 条）：\n"
            f"{error_block}\n"
        )
    # Append AI diagnosis if available
    if ai_diagnosis:
        content += f"\n> AI 分析：\n> {ai_diagnosis}\n"
    ok = _send_markdown(content)
    print(f"[WeComBot] timeout push {'OK' if ok else 'FAILED'}")
    return ok


def push_failure(
    succeeded_games: list[str],
    total: int,
    failed_tasks: list[dict] | None = None,
    timeout_tasks: list[dict] | None = None,
    ai_diagnosis: str = "",
    unfinished_tasks: list[dict] | None = None,
    diagnostic_tasks: list[dict] | None = None,
    ai_enabled: bool | None = None,
) -> bool:
    """Send one aggregate failure/timeout/unfinished/diagnostic notification.

    ai_enabled: 是否启用 AI 分析（None = 按 ai_diagnosis 是否为空推断）。
        启用时推送只带截图附件 + AI 结论，不再附带日志原文；未启用时保留日志行。
    """
    failed_tasks = list(failed_tasks or [])
    timeout_tasks = list(timeout_tasks or [])
    unfinished_tasks = list(unfinished_tasks or [])
    diagnostic_tasks = list(diagnostic_tasks or [])
    if ai_enabled is None:
        ai_enabled = bool(ai_diagnosis)
    lines = []
    screenshot_paths: list[str] = []

    def screenshot_suffix(item: dict) -> str:
        """把该任务的截图路径收进附件列表；返回写进正文的文件名。"""
        names: list[str] = []
        candidates = [item.get("debug_screenshot", "")]
        candidates.extend(item.get("extra_screenshots", []) or [])
        for raw in candidates:
            path = str(raw or "").strip()
            if not path:
                continue
            if path not in screenshot_paths:
                screenshot_paths.append(path)
            names.append(Path(path).name)
        return f"; screenshot: {', '.join(names)}" if names else ""

    for item in failed_tasks:
        name = item.get("game_name", "unknown")
        task = item.get("task_name", "task")
        detail = item.get("failed") or item.get("error_lines") or ["process failed"]
        detail_text = "; ".join(str(value).strip() for value in detail[:3] if str(value).strip())
        if ai_enabled:
            # 启用 AI 分析时不再把日志原文推给用户，只留截图附件 + AI 分析
            lines.append(f"> {name} / {task}: failed{screenshot_suffix(item)}")
        else:
            lines.append(f"> {name} / {task}: {detail_text or 'process failed'}{screenshot_suffix(item)}")
    for item in timeout_tasks:
        name = item.get("game_name", "unknown")
        task = item.get("task_name", "task")
        detail = item.get("failed") or item.get("error_lines") or []
        detail_text = "; ".join(str(value).strip() for value in detail[:3] if str(value).strip())
        if ai_enabled:
            lines.append(f"> {name} / {task}: timeout{screenshot_suffix(item)}")
        else:
            suffix = f"; log: {detail_text}" if detail_text else ""
            lines.append(f"> {name} / {task}: timeout{suffix}{screenshot_suffix(item)}")
    for item in unfinished_tasks:
        detail = item.get("error_lines") or item.get("diagnostics") or []
        detail_text = "; ".join(str(value).strip() for value in detail[:3] if str(value).strip())
        head = (f"> {item.get('game_name', 'unknown')} / {item.get('task_name', 'task')}: "
                f"not completed")
        if ai_enabled:
            lines.append(f"{head}{screenshot_suffix(item)}")
        else:
            suffix = f"; log: {detail_text}" if detail_text else " (not started)"
            lines.append(f"{head}{suffix}{screenshot_suffix(item)}")
    if not lines:
        lines.append("> unknown task failure")
    diagnosis_lines = ""
    if ai_diagnosis:
        quoted = "\n".join(
            f"> {line}" for line in str(ai_diagnosis).strip().splitlines() if line.strip()
        )
        diagnosis_lines = f"\n\n> AI 诊断：\n{quoted}"
    content = (
        f"## Daily game script failure report {time.strftime('%Y/%m/%d')}\n"
        f"Completed: **{len(succeeded_games)}/{total}**\n\n"
        f"**<font color=\"warning\">Failure, timeout, unfinished, or log anomaly</font>**\n"
        + "\n".join(lines)
        + diagnosis_lines
    )
    ok = _send_markdown(content, attachments=screenshot_paths)
    task_names = [
        f"{item.get('game_name', 'unknown')}/{item.get('task_name', 'task')}"
        for item in failed_tasks + timeout_tasks + unfinished_tasks
    ]
    print(
        f"[WeComBot] failure push {'OK' if ok else 'FAILED'} "
        f"completed={len(succeeded_games)}/{total} "
        f"items={', '.join(task_names) if task_names else 'none'}"
    )
    return ok


def push_error(
    game_name: str,
    error_lines: list[str],
    completed_games: list[str],
    total: int,
) -> bool:
    """Push an error alert when a game script's log contains exceptions.

    Format:
        ## 每日游戏自动化日志-2026/6/28
        今日游戏脚本已完成 **5/9**

        > 清单如下：
        > xxx游戏；xxx游戏；...

        **<font color="warning">鸣潮 脚本检测到异常</font>**
        > ERROR TaskExecutor CombatCheck:target_enemy failed
        > Traceback (most recent call last):
        > ...
    """
    date_str = time.strftime("%Y/%#m/%#d")
    done_count = len(completed_games)
    game_list = "；".join(completed_games) if completed_games else "无"
    # Build error detail block (enterprise WeChat markdown supports > quotes)
    error_block = "\n".join(f"> {line}" for line in error_lines)
    content = (
        f"## 每日游戏自动化日志-{date_str}\n"
        f"今日游戏脚本已完成 **{done_count}/{total}**\n\n"
        f"> 清单如下：\n"
        f"> {game_list}\n\n"
        f"**<font color=\"warning\">{game_name} 脚本检测到异常</font>**\n\n"
        f"> 异常详情（共 {len(error_lines)} 条）：\n"
        f"{error_block}\n"
    )
    ok = _send_markdown(content)
    print(f"[WeComBot] error push {'OK' if ok else 'FAILED'}")
    return ok


def push_maintenance_found(
    game_name: str,
    title: str,
    start_time: str,
    end_time: str,
    source_url: str,
) -> bool:
    """推送维护公告通知

    格式：
        ## 📢 游戏维护通知

        **🔧 鸣潮**
        > 1.5版本停服维护
        > 🕐 7月10日 06:00 - 12:00
        > [查看详情](source_url)
    """
    content = (
        f"## 游戏维护通知\n\n"
        f"**{game_name}**\n"
        f"> {title}\n"
        f"> 时间: {start_time} - {end_time}\n"
        f"> [查看详情]({source_url})\n"
    )
    ok = _send_markdown(content)
    print(f"[WeComBot] maintenance push {'OK' if ok else 'FAILED'}")
    return ok


def push_update_found(
    game_name: str,
    title: str,
    date: str,
    source_url: str,
) -> bool:
    """推送版本更新预告

    格式：
        ## 📢 版本更新预告

        **🎮 鸣潮**
        > 1.5版本即将上线
        > 🗓️ 预计 7月10日
        > [查看详情](source_url)
    """
    content = (
        f"## 版本更新预告\n\n"
        f"**{game_name}**\n"
        f"> {title}\n"
        f"> 预计 {date}\n"
        f"> [查看详情]({source_url})\n"
    )
    ok = _send_markdown(content)
    print(f"[WeComBot] update push {'OK' if ok else 'FAILED'}")
    return ok


def push_today_update(game_name: str, title: str, source_url: str) -> bool:
    """推送今日更新提醒

    当游戏在今天有版本更新/维护时推送提醒。

    格式：
        ## 今日更新提醒

        **鸣潮**
        > 3.5版本「遗音扶剑，荡梦而歌」
        > 今天就要更新啦，别忘了手动更新哦！
        > [查看详情](source_url)
    """
    content = (
        f"## 今日更新提醒\n\n"
        f"**{game_name}**\n"
        f"> {title}\n"
        f"> 今天就要更新啦，别忘了手动更新哦！\n"
        f"> [查看详情]({source_url})\n"
    )
    ok = _send_markdown(content)
    print(f"[WeComBot] today update push {'OK' if ok else 'FAILED'}")
    return ok
