"""Watch the ok-sp Hilbert hotel multi-round run and push WeCom notifications.

Run with:  python -u hotel_watch.py
Writes compact events to stdout and hotel_watch_events.jsonl.
Notifies via yue's wecom_bot on: all rounds finished, a round aborted / task
raised, or the HotelTask log has gone quiet for STALL_SEC seconds.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import datetime
import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

LOG = (
    Path(__file__).resolve().parent
    / "auto_mobilegame"
    / "ok-sp-main"
    / "logs"
    / "ok-script.log"
)
EVENTS = HERE / "hotel_watch_events.jsonl"
STALL_SEC = 180
POLL_SEC = 10
NOTIFY = "--no-notify" not in sys.argv
QUIET_START = "--quiet-start" in sys.argv
STOP_RUN_ROUND = 0
if "--stop-run-round" in sys.argv:
    STOP_RUN_ROUND = int(sys.argv[sys.argv.index("--stop-run-round") + 1])

STALLED = False


def emit(kind: str, **kw) -> None:
    rec = {"t": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "kind": kind, **kw}
    try:
        with open(EVENTS, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass
    print(f"[{rec['t']}] {kind}: " + " ".join(f"{k}={v}" for k, v in kw.items()), flush=True)


def notify(title: str, lines: list[str]) -> bool:
    if not NOTIFY:
        emit("notify_skipped", title=title)
        return False
    try:
        import wecom_bot

        body = "## " + title + "\n" + "\n".join(lines)
        ok = wecom_bot._send_markdown(body)
        if not ok:
            emit("notify_failed", title=title, detail=wecom_bot.last_notification_failure()[:300])
        else:
            emit("notified", title=title)
        return ok
    except Exception as exc:  # pragma: no cover
        emit("notify_exception", title=title, detail=repr(exc)[:300])
        return False


def pid_alive(pid: int) -> bool:
    try:
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = wt.DWORD()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    except Exception:
        return True


def stop_task_via_f10(hold_sec: float = 1.8) -> None:
    """Hold F10 long enough for ok-sp task to see it. Game window must be foreground."""
    user32 = ctypes.windll.user32
    VK_F10 = 0x79
    user32.keybd_event(VK_F10, 0, 0, 0)
    try:
        time.sleep(hold_sec)
    finally:
        user32.keybd_event(VK_F10, 0, 2, 0)


def ts_from_line(line: str) -> str:
    return line[11:19] if len(line) >= 19 else ""


def short(text: str, n: int = 230) -> str:
    text = text.strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def main() -> int:
    global STALLED
    raw = LOG.read_text(encoding="utf-8", errors="replace")
    lines = raw.splitlines()
    start = None
    for i in range(len(lines) - 1, -1, -1):
        if "旅馆轮次 1/" in lines[i] and "HotelTask" in lines[i]:
            start = i
            break
    if start is None:
        for i in range(len(lines) - 1, -1, -1):
            if "queued onetime_task 希尔伯特旅馆" in lines[i]:
                start = i
                break
    if start is None:
        emit("no_run_found")
        return 1

    st = {
        "idx": len(lines),
        "raw_len": len(raw),
        "round": 0,
        "total": 0,
        "pid": 0,
        "last_info": "",
        "last_info_ts": "",
        "finished": False,
        "outcome": "",
        "stopping": False,
    }
    for line in lines:
        m = re.search(r"pid=(\d+)", line)
        if m and "ok:OK start" in line:
            st["pid"] = int(m.group(1))

    last_activity = time.time()

    def handle(line: str, live: bool) -> None:
        nonlocal last_activity
        if "HotelTask" not in line:
            return
        last_activity = time.time()
        m = re.search(r"旅馆轮次 (\d+)/(\d+)", line)
        if m:
            r, t = int(m.group(1)), int(m.group(2))
            st["round"], st["total"] = r, t
            if live:
                emit("round_started", round=r, total=t)
                if STOP_RUN_ROUND and r > STOP_RUN_ROUND and not st["stopping"]:
                    st["stopping"] = True
                    emit("target_rounds_done", run_round=STOP_RUN_ROUND, total=t)
                    stop_task_via_f10()
                    notify(
                        "✅ 希尔伯特旅馆 · 十把已打完",
                        [
                            f"- 完成时间：{datetime.datetime.now():%H:%M:%S}",
                            f"- 本次任务已完整打完第 {STOP_RUN_ROUND} 轮（本轮刷取目标已达成）。",
                            "- 已按住 F10 停止后续轮次，脚本不会再开下一把。",
                        ],
                    )
                    st["finished"] = True
                    st["outcome"] = "stopped_at_target"
            return
        text = ""
        if "info_set " in line:
            text = line.split("info_set ", 1)[1].strip()
            st["last_info"] = text
            st["last_info_ts"] = ts_from_line(line)
            return
        if "exception stopped" in line:
            st["finished"] = True
            st["outcome"] = "exception"
            st["last_info"] = line.split("TaskExecutor ", 1)[-1].strip()
            emit("task_exception", detail=short(st["last_info"]))
            return
        if "TaskExecutor HotelTask:" in line:
            text = line.split("TaskExecutor HotelTask:", 1)[1].strip()
            st["finished"] = True
            if "已完成" in text and "轮旅馆" in text:
                st["outcome"] = "completed"
            elif "轮中止" in text:
                st["outcome"] = "aborted"
            elif "本轮结束" in text:
                st["outcome"] = "single_round"
            else:
                st["outcome"] = "other"
            st["last_info"] = text
            emit("task_finished", outcome=st["outcome"], detail=short(text, 400))

    for line in lines[start:]:
        if "HotelTask" in line:
            handle(line, live=False)

    emit("watch_started", round=st["round"], total=st["total"], pid=st["pid"], finished=st["finished"], outcome=st["outcome"])

    if not st["finished"] and not QUIET_START:
        r = st["round"]
        t = st["total"]
        notify(
            f"希尔伯特旅馆 · 已开始连刷 {t} 轮",
            [
                f"- {datetime.datetime.now():%H:%M} 第 {r}/{t} 轮进行中",
                "- 已把「刷取次数」设为 %d 并启动；成功后会自动连打下一把。" % t,
                "- 全部打完或中途卡住时会再通知你。",
            ],
        )

    while not st["finished"]:
        time.sleep(POLL_SEC)
        try:
            raw = LOG.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            emit("log_read_error", detail=repr(exc)[:200])
            continue
        new_lines = raw.splitlines()
        if len(raw) < st["raw_len"] or len(new_lines) < st["idx"]:
            # log rotated/truncated: process from the beginning
            st["idx"] = 0
        for line in new_lines[st["idx"]:]:
            handle(line, live=True)
        st["idx"] = len(new_lines)
        st["raw_len"] = len(raw)

        if st["finished"]:
            break

        age = time.time() - last_activity
        if age >= STALL_SEC:
            if not STALLED:
                STALLED = True
                mins = int(age // 60)
                emit("stalled", round=st["round"], total=st["total"], age_s=int(age), last_info=short(st["last_info"], 160))
                notify(
                    "⚠️ 希尔伯特旅馆 · 疑似卡住",
                    [
                        f"- 进度：第 {st['round']}/{st['total']} 轮",
                        f"- 已 {mins} 分钟没有新的脚本进度（最后更新 {st['last_info_ts']}）",
                        f"- 最后状态：{short(st['last_info'], 100)}",
                        "- 请尽快检查游戏/脚本窗口；我会继续观察。",
                    ],
                )
        else:
            if STALLED:
                STALLED = False
                emit("resumed", round=st["round"], age_s=int(age))

        if st["pid"] and age > 30 and not pid_alive(st["pid"]):
            emit("process_exited", pid=st["pid"], round=st["round"], total=st["total"])
            st["finished"] = True
            st["outcome"] = "process_exited"
            notify(
                "⚠️ 希尔伯特旅馆 · 脚本进程退出",
                [
                    f"- 进度：第 {st['round']}/{st['total']} 轮",
                    f"- 脚本进程 pid={st['pid']} 在任务结束前退出，最后一轮未确认完成。",
                    "- 需要重新打开 ok-sp 后继续。",
                ],
            )
            break

    if st["outcome"] == "completed":
        notify(
            f"希尔伯特旅馆 · {st['total']} 轮已全部打完",
            [
                f"- 完成时间：{datetime.datetime.now():%H:%M:%S}",
                f"- 结果：{short(st['last_info'], 180)}",
                "- 脚本已按设置退出结算页并停止，可以上游戏领取/确认代币奖励。",
            ],
        )
    elif st["outcome"] in ("aborted", "exception", "other"):
        notify(
            "⚠️ 希尔伯特旅馆 · 中途停止",
            [
                f"- 停在：第 {st['round']}/{st['total']} 轮",
                f"- 时间：{datetime.datetime.now():%H:%M:%S}",
                f"- 原因：{short(st['last_info'], 180)}",
                "- 没有继续连刷；请检查后再决定是否重开。",
            ],
        )
    emit("watch_done", outcome=st["outcome"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
