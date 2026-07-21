"""WeChat Work (企业微信) bot push notification for automation reports."""
import json
import time
import urllib.request
import urllib.error
from credential_store import CredentialStore

TIMEOUT_SEC = 10
MAX_RETRIES = 2


def _send_markdown(content: str) -> bool:
    """Send a markdown message to the WeChat Work bot with retry."""
    # 截断超长内容（企业微信限制 4096 字节）
    encoded = content.encode("utf-8")
    if len(encoded) > 4000:
        content = content[:3500] + "\n\n> ...（内容已截断）"
        encoded = content.encode("utf-8")

    webhook_url = CredentialStore().get_secret("wecom_webhook")
    if not webhook_url:
        return False
    payload = json.dumps({
        "msgtype": "markdown",
        "markdown": {"content": content},
    }, ensure_ascii=False).encode("utf-8")

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            req = urllib.request.Request(
                webhook_url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            resp = urllib.request.urlopen(req, timeout=TIMEOUT_SEC)
            body = json.loads(resp.read().decode("utf-8"))
            if body.get("errcode") == 0:
                return True
            print(f"[WeComBot] API error (attempt {attempt}): {body}")
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, json.JSONDecodeError) as e:
            print(f"[WeComBot] Network error (attempt {attempt}): {e}")
            if attempt < MAX_RETRIES:
                time.sleep(1)
    return False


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
