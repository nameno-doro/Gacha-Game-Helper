'''Parallel task scheduler with load-aware concurrency control.'''
import json
import queue
import sys as _sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

import load_monitor
import log_scanner
import process_manager
import ai_analyzer
import debug_capture
from task_runtime import create_task_handle

TIMEOUT_MINUTES = 10  # Default; overridden by config/scheduler.json "timeout_minutes"


def effective_timeout_minutes(game: object, scheduler_config: dict | None = None) -> int:
    """Return a game's timeout override, falling back to the global value."""
    config = scheduler_config or load_monitor.get_scheduler_config()
    try:
        global_timeout = int(config.get("timeout_minutes", TIMEOUT_MINUTES))
    except (TypeError, ValueError):
        global_timeout = TIMEOUT_MINUTES
    try:
        game_timeout = int(getattr(game, "timeout_minutes", 0) or 0)
    except (TypeError, ValueError):
        game_timeout = 0
    return game_timeout if game_timeout > 0 else max(1, global_timeout)


def effective_stall_minutes(scheduler_config: dict | None = None) -> int:
    """返回「脚本无响应」判定阈值（分钟，日志多久没有新增就判定卡住）。

    0 表示关闭该检测（只依赖整体超时）。默认 log_scanner.DEFAULT_STALL_MINUTES。
    """
    config = scheduler_config or load_monitor.get_scheduler_config()
    try:
        value = int(config.get("stall_timeout_minutes", log_scanner.DEFAULT_STALL_MINUTES))
    except (TypeError, ValueError):
        value = log_scanner.DEFAULT_STALL_MINUTES
    return max(0, value)


def classify_task_result(returncode: int | None, startup_error: str | None,
                         summary: dict | None) -> str:
    """Classify a finished task without treating process exit as business success.

    ok-script projects expose their business result in the task summary.  A
    clean process exit without that summary means the script stopped before it
    reported a result (for example, while restarting a game), so it is kept as
    unfinished and can be retried on the next automatic run.
    """
    summary = summary or {}
    if startup_error or returncode not in (None, 0):
        return "failed"
    if summary.get("failed"):
        return "failed"
    if summary.get("family") == "ok-script" and not summary.get("has_task_result"):
        return "unfinished"
    return "success"

# ---------------------------------------------------------------------------
# Group / concurrency helpers
# ---------------------------------------------------------------------------

def _parse_group_info(game) -> tuple[str, bool]:
    """从 concurrent_group 解析 (base_group, is_parallel).

    base_group: "mumu" | "client" | "unknown"
    is_parallel: True=并行 (同组可并行), False=独立 (同组仅一个)
    """
    cg = getattr(game, "concurrent_group", "") or ""
    if "mumu" in cg:
        base = "mumu"
    elif "客户端" in cg or "client" in cg:
        base = "client"
    else:
        base = "unknown"
    is_parallel = "并行" in cg or "parallel" in cg
    return base, is_parallel


def _group_sort_key(game) -> tuple[int, int]:
    """调度排序键：(组优先级, daily_order)，组优先级 mumu=0 < client=1 < 其他=2。"""
    base, _ = _parse_group_info(game)
    priority = {"mumu": 0, "client": 1}.get(base, 2)
    return (priority, getattr(game, "daily_order", 0) or 0)


@dataclass
class TaskRequest:
    game: object
    task_name: str
    kind: str = "script"
    macro_path: str = ""
    task_id: str = ""
    # 手动试运行时可指定的回放参数；调度任务默认单次、1.0 倍速
    loop_count: int = 1
    speed: float = 1.0
    start_pos: tuple[int, int] | None = None
    request_key: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def display_name(self) -> str:
        return self.task_name


@dataclass
class RunningTask:
    game: object
    task_name: str
    handle: object
    kind: str = "script"
    request_key: str = ""
    start_time: float = field(default_factory=time.monotonic)
    # epoch 秒：用于和日志文件的 mtime 比较，判定脚本是否还在产出日志
    started_epoch: float = field(default_factory=time.time)


@dataclass
class SchedulerEvent:
    type: str
    game_id: str = ""
    game_name: str = ""
    message: str = ""
    running_count: int = 0
    pending_count: int = 0
    completed_games: list[str] = field(default_factory=list)
    total: int = 0
    timeout_game: str = ""
    error_lines: list[str] = field(default_factory=list)
    ai_diagnosis: str = ""
    kind: str = ""
    run_id: int = 0
    succeeded_tasks: list[dict] = field(default_factory=list)
    failed_tasks: list[dict] = field(default_factory=list)
    timeout_tasks: list[dict] = field(default_factory=list)
    unfinished_tasks: list[dict] = field(default_factory=list)
    diagnostic_tasks: list[dict] = field(default_factory=list)
    diagnostic_messages: list[str] = field(default_factory=list)
    debug_screenshot: str = ""


def _dbg(msg: str) -> None:
    """调度器调试日志输出（带时间戳）。

    在 pythonw.exe（无控制台 GUI 模式）下 sys.stderr 可能为 None，
    直接调用 .write() 会抛 AttributeError 并让槽函数静默失败，
    因此这里做 None 安全处理：无可用 stderr 时静默丢弃调试输出。
    """
    err = _sys.stderr
    if err is None:
        return
    try:
        stamp = time.strftime("%H:%M:%S")
        err.write(f"[SCHED][{stamp}] {msg}\n")
        err.flush()
    except Exception:
        # stderr 句柄已失效（例如控制台被关闭）时也不应中断调度
        pass


class Scheduler:
    def __init__(self, event_queue: queue.Queue):
        self._event_queue = event_queue
        self._pending: list[TaskRequest] = []
        self._running: list[RunningTask] = []
        # Some launch-failure paths finalize an outcome while updating the
        # pending/running collections.  A re-entrant lock prevents that
        # bookkeeping from deadlocking the scheduler thread.
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._active = False
        self._completed_game_names: list[str] = []
        self._timeout_reported: set[str] = set()
        self._total_tasks: int = 0
        self._games_launched: set[str] = set()  # 已完成游戏启动的游戏 ID（纯宏任务用）
        self._log_baselines: dict[str, dict] = {}  # game_id -> {logfile: size}
        # 负载检查退避：记录连续失败次数和上次通知时间，避免死循环刷屏
        self._load_fail_count: int = 0
        self._last_load_fail_report: float = 0.0
        # MuMu 实例引用计数 {实例索引: 引用数}，用于每个 mumu 游戏完成后只关自己的实例
        self._mumu_instance_refs: dict[int, int] = {}
        self._mumu_instance_cli_paths: dict[int, str] = {}
        self._mumu_instance_started: set[int] = set()
        self._mumu_keep_instances: set[int] = set()
        self._mumu_used = False
        self._run_id = 0
        self._outcomes: dict[str, dict] = {}

    @property
    def running_count(self) -> int:
        with self._lock:
            return len(self._running)

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def _accept_tasks_locked(self, tasks: list[TaskRequest]) -> bool:
        old_thread_alive = self._thread is not None and self._thread.is_alive()
        if self._active or self._pending or self._running or old_thread_alive:
            return False
        self._pending = list(tasks)
        self._pending.sort(key=lambda t: _group_sort_key(t.game))
        # 引用计数按本轮所有任务建立，而不是等任务进入 running 后才增加。
        # 这样同一实例的后续 pending 任务仍会阻止实例被提前关闭。
        self._mumu_instance_refs = {}
        self._mumu_instance_cli_paths = {}
        self._mumu_instance_started = set()
        self._mumu_keep_instances = set()
        for task in self._pending:
            game = task.game
            if "mumu" not in (getattr(game, "concurrent_group", "") or ""):
                continue
            pre_launch = getattr(game, "mumu_pre_launch", "") or getattr(game, "pre_launch", "")
            inst_idx, cli_path = process_manager.parse_mumu_instance(pre_launch)
            if inst_idx is None:
                continue
            self._mumu_instance_refs[inst_idx] = self._mumu_instance_refs.get(inst_idx, 0) + 1
            if getattr(game, "keep_pre_launch_after", False):
                self._mumu_keep_instances.add(inst_idx)
            if cli_path:
                self._mumu_instance_cli_paths[inst_idx] = cli_path
        self._total_tasks = len(self._pending)
        self._completed_game_names = []
        self._timeout_reported = set()
        self._outcomes = {}
        self._run_id += 1
        return bool(self._pending)

    def submit_tasks(self, tasks: list[TaskRequest]) -> bool:
        tasks = list(tasks)
        with self._lock:
            accepted = self._accept_tasks_locked(tasks)
        if not accepted:
            _dbg("submit: rejected because scheduler has an active/pending run")
            return False
        with self._lock:
            # 按并发组优先级（mumu < client < 其他）+ daily_order 排序，
            # 确保先调度 MuMu 模拟器组，再调度客户端组。
            self._pending.sort(key=lambda t: _group_sort_key(t.game))
        _dbg("submit: %d tasks, pending=%d" % (len(tasks), self.pending_count))
        self._total_tasks = len(self._pending)
        self._emit_event("log", message=f"提交 {len(tasks)} 个任务")

        return True

    def begin_run(self, tasks: list[TaskRequest]) -> bool:
        """Atomically accept and start one run; used by the UI."""
        tasks = list(tasks)
        with self._lock:
            if not self._accept_tasks_locked(tasks):
                _dbg("begin_run: rejected because scheduler has an active/pending run")
                return False
            self._stop_event.clear()
            self._active = True
            thread = threading.Thread(target=self._run, daemon=True)
            self._thread = thread
        _dbg("begin_run: accepted %d tasks, run_id=%d" % (len(tasks), self._run_id))
        self._emit_event("log", message=f"submitted {len(tasks)} tasks")
        try:
            thread.start()
        except Exception:
            with self._lock:
                self._active = False
                self._thread = None
                self._pending.clear()
            raise
        return True

    def stop(self) -> None:
        _dbg("stop requested")
        # Stop all runtime handles. This covers child scripts and in-process macros.
        with self._lock:
            running_copy = list(self._running)
            pending_copy = list(self._pending)
            self._pending.clear()
            # Preserve tasks that never got a chance to start in the terminal report.
            # A timeout normally leaves the queue intact; these are only marked
            # unfinished when the scheduler is stopped/interrupted while pending.
            for task in pending_copy:
                if task.request_key not in self._outcomes:
                    self._outcomes[task.request_key] = self._make_outcome(
                        task,
                        "unfinished",
                        error_lines=["未启动：调度器在任务启动前被停止"],
                    )
        for rt in running_copy:
            try:
                if rt.handle and rt.handle.poll() is None:
                    rt.handle.terminate()
                    _dbg("terminated %s/%s" % (rt.game.id, rt.task_name))
            except Exception:
                pass
        self._stop_event.set()
        self._emit_event("log", message="正在停止调度，已终止 %d 个子进程..." % len(running_copy))

    def wait(self, timeout: float = 5.0) -> bool:
        """Wait for the scheduler cleanup thread to finish."""
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.0, timeout))
        return thread is None or not thread.is_alive()

    def is_running(self) -> bool:
        with self._lock:
            return self._active

    def _foreach_macro(self, fn, action_name="") -> bool:
        """Find the first running macro task and call fn(handle.player). Returns True if found."""
        with self._lock:
            for rt in list(self._running):
                if rt.kind == "macro":
                    try:
                        fn(rt.handle.player)
                        return True
                    except Exception:
                        _dbg("macro %s: %s failed" % (action_name, rt.task_name))
        return False

    def pause_macro(self) -> bool:
        return self._foreach_macro(lambda p: p.pause(), "pause")

    def resume_macro(self) -> bool:
        return self._foreach_macro(lambda p: p.resume(), "resume")

    def is_macro_paused(self) -> bool:
        with self._lock:
            for rt in list(self._running):
                if rt.kind == "macro":
                    return rt.handle.player.paused
        return False

    def stop_macro(self) -> bool:
        """Stop the first running macro task. Other (script) tasks continue."""
        with self._lock:
            for rt in list(self._running):
                if rt.kind == "macro":
                    try:
                        rt.handle.terminate()
                        return True
                    except Exception:
                        pass
        return False

    def start(self) -> bool:
        with self._lock:
            if self._active or not self._pending or self._running:
                _dbg("start: already active or no pending run, ignoring")
                return False
            _dbg("start: creating thread")
            self._stop_event.clear()
            self._active = True
            thread = threading.Thread(target=self._run, daemon=True)
            self._thread = thread
        try:
            thread.start()
        except Exception:
            with self._lock:
                self._active = False
                self._thread = None
            raise
        return True

    def _emit_event(self, event_type: str, **kwargs) -> None:
        kwargs.setdefault("run_id", self._run_id)
        event = SchedulerEvent(type=event_type, **kwargs)
        # Direct access without lock - safe under GIL for list len,
        # and callers already hold the lock when needed.
        event.running_count = len(self._running)
        event.pending_count = len(self._pending)
        try:
            self._event_queue.put_nowait(event)
        except queue.Full:
            pass

    def _make_outcome(self, rt_or_task, status: str, *, error_lines=None,
                      summary=None, debug_screenshot: str = "") -> dict:
        game = rt_or_task.game
        task_name = getattr(rt_or_task, "task_name", "")
        return {
            "game_id": getattr(game, "id", ""),
            "game_name": getattr(game, "name", ""),
            "task_name": task_name,
            "kind": getattr(rt_or_task, "kind", "script"),
            "status": status,
            "error_lines": list(error_lines or []),
            "completed": list((summary or {}).get("completed", [])),
            "failed": list((summary or {}).get("failed", [])),
            "diagnostics": list((summary or {}).get("diagnostics", []))
            + list(error_lines or []),
            "debug_screenshot": debug_screenshot,
            # 脚本自己在游戏窗口内保存的错误截图（比全屏桌面截图更贴近现场）
            "extra_screenshots": [],
        }

    @staticmethod
    def _debug_capture_enabled() -> bool:
        try:
            return bool(load_monitor.get_scheduler_config().get(
                "debug_capture_on_failure", True))
        except Exception:
            return True

    def _capture_debug_screenshot(self, rt_or_task, reason: str) -> str:
        """Foreground the game/emulator, then capture before cleanup changes it."""
        if not self._debug_capture_enabled():
            return ""
        game = getattr(rt_or_task, "game", None)
        if game is None:
            return ""
        try:
            foreground_ok, foreground_message = process_manager.bring_game_or_emulator_to_foreground(game)
        except Exception as exc:
            foreground_ok, foreground_message = False, f"foreground attempt failed: {exc}"
        _dbg("debug foreground %s: %s" % (
            "ok" if foreground_ok else "failed", foreground_message))
        self._emit_event(
            "log",
            game_id=getattr(game, "id", ""),
            game_name=getattr(game, "name", ""),
            message="[%s] debug foreground %s: %s" % (
                getattr(game, "name", ""),
                "completed" if foreground_ok else "not available",
                foreground_message,
            ),
        )
        path = debug_capture.capture_full_screen(
            getattr(game, "id", "game"),
            getattr(game, "name", ""),
            reason,
        )
        if path:
            _dbg("debug screenshot: %s" % path)
            self._emit_event(
                "log",
                game_id=getattr(game, "id", ""),
                game_name=getattr(game, "name", ""),
                message="[%s] debug screenshot: %s" % (getattr(game, "name", ""), path),
            )
        else:
            _dbg("debug screenshot failed: %s" % getattr(game, "id", "game"))
        return path

    def _handle_stuck_task(self, rt, status: str, message: str, *,
                           reason_detail: str = "", now: float | None = None) -> None:
        """处理卡住的任务（整体超时或日志长时间无新增）。

        顺序很重要：先抓截图（此时画面还是卡住那一刻），再收集日志上下文并让 AI
        结合截图诊断，最后才终结进程。终结只杀脚本进程，不动游戏窗口，方便用户
        接管排查。
        """
        game = rt.game
        now = time.monotonic() if now is None else now
        # 1. 先截图：owner 冻结的画面就是用户要看的现场
        debug_screenshot = self._capture_debug_screenshot(rt, status)
        # 2. 收集日志：错误行 + 错误前后的原始上下文（后者才是 AI 能读懂的部分）
        error_lines: list[str] = []
        log_context: list[str] = []
        if getattr(rt, "kind", "script") != "macro":
            error_lines = log_scanner.scan_increment(game, self._log_baselines)
            try:
                raw_context = log_scanner.scan_ai_context(
                    game, self._log_baselines.get(game.id, {}))
                log_context = log_scanner.trim_noise(raw_context)
            except Exception:
                log_context = []
        # 3. 让 AI 看截图 + 日志，给出卡在哪、为什么、怎么办。
        # 总控台的全屏截图可能只拍到桌面，脚本自己保存的窗口内截图更可靠，一起给。
        ai_diagnosis = ""
        screenshots = [debug_screenshot] if debug_screenshot else []
        try:
            for path in log_scanner.find_error_screenshots(
                    game, since=getattr(rt, "started_epoch", None)):
                if path not in screenshots:
                    screenshots.append(path)
        except Exception:
            pass
        try:
            ai_diagnosis = ai_analyzer.analyze_timeout(
                game.name, error_lines, rt.task_name,
                context_lines=log_context,
                screenshot_paths=screenshots or None,
            )
        except Exception:
            ai_diagnosis = ""
        outcome = self._make_outcome(
            rt, status, error_lines=error_lines,
            debug_screenshot=debug_screenshot,
        )
        outcome["ai_diagnosis"] = ai_diagnosis
        outcome["log_context"] = log_context
        outcome["extra_screenshots"] = [path for path in screenshots[1:]]
        self._record_outcome(rt.request_key, outcome)
        self._emit_event("task_timeout",
            game_id=game.id, game_name=game.name,
            message="[%s] %s" % (game.name, message),
            completed_games=list(self._completed_game_names),
            total=self._total_tasks,
            timeout_game=game.name,
            error_lines=error_lines,
            ai_diagnosis=ai_diagnosis,
            timeout_tasks=[outcome],
            diagnostic_messages=error_lines,
            debug_screenshot=debug_screenshot)
        # 4. 最后才终结脚本进程，避免把它卡在错误界面白等整体超时
        try:
            if rt.handle and rt.handle.poll() is None:
                rt.handle.terminate()
                _dbg("timeout: terminated %s%s" % (
                    game.name, f" ({reason_detail})" if reason_detail else ""))
        except Exception:
            pass
        # 5. 按 close_game_after 清理游戏与启动器进程，避免超时后残留占着下一个任务
        try:
            self._run_post_task_lifecycle(game)
        except Exception:
            pass

    def _run_post_task_lifecycle(self, game) -> None:
        """Run configured end-process startup and end macro for any terminal task."""
        stop_macro = str(getattr(game, "stop_macro", "") or "").strip()
        stop_pre_launch = str(getattr(game, "stop_pre_launch", "") or "").strip()
        # A configured end macro replaces process killing so a GUI proxy can
        # close itself cleanly instead of being terminated underneath it.
        if not stop_macro and game.close_game_after and game.game_process_names:
            killed = process_manager.kill_game_processes(game.game_process_names)
            if killed:
                self._emit_event(
                    "log", game_id=game.id, game_name=game.name,
                    message="[%s] closed: %s" % (game.name, ", ".join(killed)),
                )
            else:
                self._emit_event(
                    "log", game_id=game.id, game_name=game.name,
                    message="[%s] no game process found" % game.name,
                )
        if stop_pre_launch and not getattr(game, "keep_pre_launch_after", False):
            stop_pre_ok, stop_pre_msg = process_manager.run_lifecycle_pre_launch(stop_pre_launch)
            self._emit_event(
                "log", game_id=game.id, game_name=game.name,
                message="[%s] stop pre-launch %s: %s" % (
                    game.name, "started" if stop_pre_ok else "failed", stop_pre_msg),
            )
        elif stop_pre_launch:
            self._emit_event(
                "log", game_id=game.id, game_name=game.name,
                message="[%s] keep pre-launch enabled; stop command skipped" % game.name,
            )
        if stop_macro:
            stop_path = process_manager.Path(__file__).resolve().parent / stop_macro
            if stop_path.exists():
                stop_ok, stop_msg = process_manager.play_lifecycle_macro(stop_path)
                self._emit_event(
                    "log", game_id=game.id, game_name=game.name,
                    message="[%s] stop macro %s: %s" % (
                        game.name, "completed" if stop_ok else "failed", stop_msg),
                )
            else:
                self._emit_event(
                    "log", game_id=game.id, game_name=game.name,
                    message="[%s] stop macro not found: %s" % (game.name, stop_macro),
                )

    def _record_outcome(self, request_key: str, outcome: dict) -> bool:
        """Record one terminal task result; return False for duplicates."""
        with self._lock:
            if request_key in self._outcomes:
                return False
            self._outcomes[request_key] = outcome
            if outcome["status"] == "success":
                if outcome["game_name"] not in self._completed_game_names:
                    self._completed_game_names.append(outcome["game_name"])
            return True

    def _terminal_result(self) -> tuple[list[dict], list[dict], list[dict], list[str]]:
        with self._lock:
            outcomes = list(self._outcomes.values())
        succeeded = [item for item in outcomes if item["status"] == "success"]
        failed = [item for item in outcomes if item["status"] == "failed"]
        timed_out = [item for item in outcomes if item["status"] == "timeout"]
        diagnostics = []
        for item in outcomes:
            diagnostics.extend(item.get("diagnostics", []))
        return succeeded, failed, timed_out, list(dict.fromkeys(diagnostics))

    def _cleanup_mumu_instances(self) -> None:
        """关闭本次调度器实际使用过的 MuMu 实例。

        MuMu 的后台服务通常会常驻，不能用“是否存在 MuMu 进程”判断实例
        是否已经启动。这里使用候选任务解析出的同一个 mumu-cli 路径，
        先精确关闭实例；CLI 不可用时再回退到全量进程清理。
        """
        refs = dict(self._mumu_instance_refs)
        cli_paths = dict(self._mumu_instance_cli_paths)
        for inst_idx in refs:
            if inst_idx in self._mumu_keep_instances:
                self._emit_event("log", message="MuMu 实例 %d 已按配置保留" % inst_idx)
                continue
            killed = process_manager.kill_mumu_instance(inst_idx, cli_paths.get(inst_idx))
            if killed:
                _dbg("cleanup: MuMu instance %d closed: %s" % (inst_idx, ", ".join(killed)))
                self._emit_event("log", message="MuMu 模拟器实例 %d 已关闭" % inst_idx)
            else:
                fallback = process_manager.kill_mumu()
                _dbg("cleanup: MuMu instance %d CLI failed, fallback killed=%s" % (inst_idx, fallback))
                self._emit_event("log", message="MuMu 模拟器已执行全量清理（实例 %d CLI 失败）" % inst_idx)
        self._mumu_instance_refs.clear()
        self._mumu_instance_cli_paths.clear()
        self._mumu_instance_started.clear()

    def _release_mumu_task(self, game) -> None:
        """Release one task's claim on its MuMu instance.

        Claims are created for all pending tasks at run acceptance, so an
        instance is closed only after every task assigned to it reaches a
        terminal state.
        """
        if "mumu" not in (getattr(game, "concurrent_group", "") or ""):
            return
        pre_launch = getattr(game, "mumu_pre_launch", "") or getattr(game, "pre_launch", "")
        inst_idx, cli_path = process_manager.parse_mumu_instance(pre_launch)
        if inst_idx is None or inst_idx not in self._mumu_instance_refs:
            return
        cli_path = cli_path or self._mumu_instance_cli_paths.get(inst_idx)
        self._mumu_instance_refs[inst_idx] -= 1
        _dbg("release: mumu instance %d ref->%d" % (inst_idx, self._mumu_instance_refs[inst_idx]))
        if self._mumu_instance_refs[inst_idx] > 0:
            return
        if inst_idx in self._mumu_keep_instances:
            self._emit_event("log", message="MuMu 实例 %d 已按配置保留" % inst_idx)
            del self._mumu_instance_refs[inst_idx]
            self._mumu_instance_cli_paths.pop(inst_idx, None)
            self._mumu_instance_started.discard(inst_idx)
            return
        killed = process_manager.kill_mumu_instance(inst_idx, cli_path)
        if killed:
            _dbg("release: MuMu instance %d closed: %s" % (inst_idx, ", ".join(killed)))
            self._emit_event("log", message="MuMu 模拟器实例 %d 已关闭" % inst_idx)
            del self._mumu_instance_refs[inst_idx]
            self._mumu_instance_cli_paths.pop(inst_idx, None)
            self._mumu_instance_started.discard(inst_idx)
        else:
            # 保留引用供最终兜底清理重试。
            self._mumu_instance_refs[inst_idx] = -1
            _dbg("release: MuMu instance %d quit failed, kept for final cleanup" % inst_idx)

    def _cleanup_all_mumu_processes(self) -> None:
        """Remove every MuMu process after this scheduler session is done."""
        if not self._mumu_used:
            return
        if self._mumu_keep_instances:
            self._emit_event("log", message="MuMu 实例按配置保留，跳过全量清理")
            self._mumu_used = False
            self._mumu_keep_instances.clear()
            return
        killed = process_manager.kill_mumu()
        self._emit_event("log", message=(
            "MuMu 模拟器已执行全量进程清理：%s" % ", ".join(killed)
            if killed else "MuMu 模拟器未发现残留进程"
        ))
        self._mumu_used = False

    def _run(self) -> None:
        try:
            _dbg("_run started")
            # Reset per-session state
            self._games_launched = set()
            self._completed_game_names = []
            self._timeout_reported = set()
            self._log_baselines = {}
            self._load_fail_count = 0
            self._last_load_fail_report = 0.0
            self._mumu_used = False

            self._emit_event("log", message="??????")
            load_monitor.get_cpu_percent()
            interval = load_monitor.get_scheduler_config().get("load_check_interval_sec", 1)
            _dbg("interval=%s" % interval)

            it = 0
            while not self._stop_event.is_set():
                it += 1
                r = self.running_count
                p = self.pending_count
                _dbg("iter %d running=%d pending=%d" % (it, r, p))

                # 1. Poll running
                completed = []
                with self._lock:
                    for rt in self._running:
                        ret = rt.handle.poll()
                        if ret is not None:
                            completed.append(rt)
                    for rt in completed:
                        self._running.remove(rt)
                if completed:
                    _dbg("step1: %d completed" % len(completed))
                for rt in completed:
                    g = rt.game
                    completion_message = "[%s] %s done exit=%d" % (g.name, rt.task_name, rt.handle.returncode or 0)
                    startup_error = getattr(rt.handle, "error_message", None)
                    if startup_error:
                        completion_message += f"；{startup_error}"
                    returncode = rt.handle.returncode
                    error_lines = [] if rt.kind == "macro" else log_scanner.scan_increment(g, self._log_baselines)
                    summary = {} if rt.kind == "macro" else log_scanner.scan_task_summary(
                        g, baseline_sizes=self._log_baselines.get(g.id, {})
                    )
                    # 在清理基线之前抓日志上下文：失败/未完成时让 AI 结合截图诊断原因
                    log_context: list[str] = []
                    if rt.kind != "macro" and classify_task_result(returncode, startup_error, summary) in ("failed", "unfinished"):
                        try:
                            log_context = log_scanner.trim_noise(
                                log_scanner.scan_ai_context(g, self._log_baselines.get(g.id, {})))
                        except Exception:
                            log_context = []
                    if rt.kind != "macro":
                        log_scanner.cleanup_baseline(g, self._log_baselines)
                    status = classify_task_result(returncode, startup_error, summary)
                    task_failed = status == "failed"
                    task_unfinished = status == "unfinished"
                    already_timed_out = self._outcomes.get(rt.request_key, {}).get("status") == "timeout"
                    debug_screenshot = ""
                    if task_failed or task_unfinished:
                        debug_screenshot = self._capture_debug_screenshot(rt, status)
                    if not already_timed_out:
                        outcome = self._make_outcome(
                            rt, status,
                            error_lines=([completion_message] if task_failed else []) + error_lines,
                            summary=summary,
                            debug_screenshot=debug_screenshot,
                        )
                        outcome["log_context"] = log_context
                        if task_failed or task_unfinished:
                            try:
                                outcome["extra_screenshots"] = log_scanner.find_error_screenshots(
                                    g, since=getattr(rt, "started_epoch", None))
                            except Exception:
                                outcome["extra_screenshots"] = []
                        self._record_outcome(rt.request_key, outcome)
                        self._emit_event(
                            "task_failed" if (task_failed or task_unfinished) else "task_done",
                            game_id=g.id, game_name=g.name,
                            message=completion_message,
                            error_lines=outcome["error_lines"],
                            completed_games=list(self._completed_game_names),
                            total=self._total_tasks,
                            failed_tasks=[outcome] if task_failed else [],
                            unfinished_tasks=[outcome] if task_unfinished else [],
                            succeeded_tasks=[outcome] if not task_failed and not task_unfinished else [],
                            diagnostic_messages=summary.get("diagnostics", []),
                            debug_screenshot=debug_screenshot,
                            kind=rt.kind,
                        )
                    # Preserve diagnostics for the terminal report.  They do
                    # not trigger automatic retry unless the task also has a
                    # failed/unfinished business result.
                    if error_lines:
                        _dbg("step1: %s has %d error lines" % (g.id, len(error_lines)))
                        self._emit_event("log",
                            game_id=g.id, game_name=g.name,
                            message="[%s] 检测到 %d 条异常日志，将在本轮终态通知中提示" % (g.name, len(error_lines)),
                            error_lines=error_lines,
                            diagnostic_messages=error_lines)
                    if summary.get("diagnostics"):
                        self._emit_event(
                            "log", game_id=g.id, game_name=g.name,
                            message="[%s] Maa diagnostics: %d messages (not a task result)" % (
                                g.name, len(summary["diagnostics"])),
                            error_lines=summary["diagnostics"],
                            diagnostic_messages=summary["diagnostics"],
                        )
                    # 超时/无响应的任务已在 _handle_stuck_task 里清理过进程，避免重复清理
                    if not already_timed_out:
                        self._run_post_task_lifecycle(g)
                    # 1c. 只有该实例关联的所有 pending/running 任务都结束后
                    # 才释放实例；不能按单个已完成游戏直接关闭共享实例。
                    self._release_mumu_task(g)

                # 1b. Check for timeouts and stalled (no log output) scripts
                timeout_config = load_monitor.get_scheduler_config()
                timed_out = []
                stalled = []
                now = time.monotonic()
                stall_minutes = effective_stall_minutes(timeout_config)
                with self._lock:
                    for rt in self._running:
                        elapsed = now - rt.start_time
                        timeout_minutes = effective_timeout_minutes(rt.game, timeout_config)
                        if (elapsed > timeout_minutes * 60
                                and rt.request_key not in self._timeout_reported):
                            timed_out.append((rt, timeout_minutes))
                            self._timeout_reported.add(rt.request_key)
                            continue
                        # 脚本持续无响应：日志文件长时间没有新增，判定卡死在错误界面
                        # （例如抛异常后 GUI 停在错误框，不会自行退出）。
                        if stall_minutes and rt.kind == "script" and rt.request_key not in self._timeout_reported:
                            stall_seconds = log_scanner.log_stalled_seconds(
                                rt.game, since=getattr(rt, "started_epoch", None))
                            if stall_seconds > stall_minutes * 60:
                                stalled.append((rt, stall_minutes, stall_seconds))
                                self._timeout_reported.add(rt.request_key)
                for rt, timeout_minutes in timed_out:
                    _dbg("timeout: %s elapsed=%.0fs" % (rt.game.name, now - rt.start_time))
                    self._handle_stuck_task(rt, "timeout", "运行超过 %d 分钟" % timeout_minutes,
                                            reason_detail="", now=now)
                for rt, stall_minutes_used, stall_seconds in stalled:
                    _dbg("stalled: %s no log output for %.0fs (limit %d min)"
                         % (rt.game.name, stall_seconds, stall_minutes_used))
                    self._handle_stuck_task(
                        rt, "timeout",
                        "日志 %d 分钟没有新增，判定无响应" % stall_minutes_used,
                        reason_detail="stalled %.0fs" % stall_seconds, now=now)

                # 2. Pick candidate
                candidate = None
                with self._lock:
                    for task in self._pending:
                        if self._stop_event.is_set():
                            break
                        g = task.game
                        cfg = load_monitor.get_scheduler_config()
                        mc = cfg.get("max_concurrent_scripts", 2)
                        if len(self._running) >= mc:
                            _dbg("step2: max_concurrent %d >= %d" % (len(self._running), mc))
                            break
                        g_base, g_parallel = _parse_group_info(g)
                        # 1. 全局组互斥：4 个组之间全部互斥
                        blocked = False
                        # Any foreground macro owns the input stream and is globally exclusive.
                        if task.kind == "macro" and self._running:
                            blocked = True
                        for rt in self._running:
                            if rt.kind == "macro":
                                blocked = True
                                break
                            if rt.game.concurrent_group != g.concurrent_group:
                                _dbg("step2: %s blocked, group=%s running, want=%s" % (
                                    g.id, rt.game.concurrent_group, g.concurrent_group))
                                blocked = True
                                break
                        if not blocked:
                            # 2. 组内独立模式：同组最多运行一个
                            if not g_parallel:
                                for rt in self._running:
                                    if rt.game.concurrent_group == g.concurrent_group:
                                        _dbg("step2: %s blocked, parallel mode" % g.id)
                                        blocked = True
                                        break
                        # 3. 防重入：同 game_id 已经在运行则跳过（防止 _pending 重复导致双启动）
                        if not blocked:
                            for rt in self._running:
                                if rt.game.id == g.id:
                                    _dbg("step2: %s blocked, already running (duplicate guard)" % g.id)
                                    blocked = True
                                    break
                        if not blocked:
                            candidate = task
                            _dbg("step2: pick %s/%s" % (g.id, task.task_name))
                            break
                if candidate is None:
                    _dbg("step2: no candidate")

                # 3. Load check + launch
                if candidate and not self._stop_event.is_set():
                    # 宏任务是轻量键鼠回放，不消耗 CPU/内存/GPU 资源，
                    # 跳过负载检查避免因内存不足等误判而永远无法播放。
                    if candidate.kind == "macro":
                        ok, reason = True, "宏回放跳过负载检查"
                    else:
                        _dbg("step3: load check for %s" % candidate.game.id)
                        ok, reason = load_monitor.can_start()
                        _dbg("step3: load=%s reason=%s" % (ok, reason))
                        if not ok:
                            self._load_fail_count += 1
                            now = time.monotonic()
                            # 负载检查失败：首次 + 每 10 次通知界面，避免刷屏
                            if self._load_fail_count == 1 or self._load_fail_count % 10 == 0:
                                self._emit_event("log", game_id=candidate.game.id, game_name=candidate.game.name,
                                    message="[%s] 等待系统负载降低(%d次)：%s" % (
                                        candidate.game.name, self._load_fail_count, reason))
                                self._last_load_fail_report = now
                            # 长时间无法满足负载时发送更明显的警告（约 3 分钟 = 60 次）
                            if self._load_fail_count >= 60 and self._load_fail_count % 60 == 0:
                                self._emit_event("log", game_id=candidate.game.id, game_name=candidate.game.name,
                                    message="[%s] ⚠️ 负载检查已阻塞 %d 次(%d 分钟)，建议手动释放内存后重试" % (
                                        candidate.game.name, self._load_fail_count,
                                        self._load_fail_count * 3 // 60))
                    if ok:
                        self._load_fail_count = 0
                        _dbg("step3: launching %s/%s" % (candidate.game.id, candidate.task_name))
                        # MuMu 实例管理：引用计数 + 按实例预启动
                        g_base, _ = _parse_group_info(candidate.game)
                        if g_base == "mumu":
                            self._mumu_used = True
                            # 解析实例索引；引用计数已在本轮任务接收时按
                            # pending + running 总任务数建立，这里只负责首次启动。
                            mumu_pre_launch = getattr(candidate.game, "mumu_pre_launch", "") or candidate.game.pre_launch
                            inst_idx, cli_path = process_manager.parse_mumu_instance(mumu_pre_launch)
                            if inst_idx is not None:
                                if cli_path:
                                    self._mumu_instance_cli_paths[inst_idx] = cli_path
                                if inst_idx not in self._mumu_instance_started:
                                    # 首次使用该实例：确保模拟器已启动
                                    pre_launch = mumu_pre_launch
                                    if pre_launch:
                                        _dbg("step3: launching MuMu instance %d: %s" % (inst_idx, pre_launch))
                                        import subprocess as _sp
                                        _sp.Popen(pre_launch, shell=True, creationflags=_sp.CREATE_NO_WINDOW)
                                        time.sleep(5)
                                    self._mumu_instance_started.add(inst_idx)
                                _dbg("step3: mumu instance %d ref=%d" % (
                                    inst_idx, self._mumu_instance_refs.get(inst_idx, 0)))
                        # Record log baseline before launching scripts; macros have no log file.
                        if candidate.kind != "macro":
                            log_scanner.record_baseline(candidate.game, self._log_baselines)
                        # 【纯宏任务游戏启动】第一个宏任务执行游戏的前置启动和启动宏
                        if candidate.kind == "macro" and candidate.game.id not in self._games_launched:
                            _dbg("step3: launching game %s for macro task" % candidate.game.id)
                            launch_ok, launch_msg = process_manager.launch_game(candidate.game)
                            # 无论成功与否都标记已尝试，避免后续宏任务反复重试
                            self._games_launched.add(candidate.game.id)
                            if not launch_ok:
                                _dbg("step3: game launch failed: %s" % launch_msg)
                                failure_message = "[%s] 游戏启动失败，跳过宏任务: %s" % (
                                    candidate.game.name, launch_msg)
                                debug_screenshot = self._capture_debug_screenshot(candidate, "launch-failed")
                                self._emit_event("log", game_id=candidate.game.id, game_name=candidate.game.name,
                                    message=failure_message)
                                outcome = self._make_outcome(
                                    candidate, "failed", error_lines=[launch_msg],
                                    debug_screenshot=debug_screenshot,
                                )
                                self._record_outcome(candidate.request_key, outcome)
                                self._emit_event("task_failed", game_id=candidate.game.id,
                                    game_name=candidate.game.name, message=failure_message,
                                    error_lines=[launch_msg],
                                    completed_games=list(self._completed_game_names),
                                    total=self._total_tasks, kind=candidate.kind,
                                    failed_tasks=[outcome],
                                    debug_screenshot=debug_screenshot)
                                self._run_post_task_lifecycle(candidate.game)
                                self._release_mumu_task(candidate.game)
                                with self._lock:
                                    if candidate in self._pending:
                                        self._pending.remove(candidate)
                                continue
                            _dbg("step3: game %s launched OK" % candidate.game.id)
                        handle = create_task_handle(candidate)
                        started, msg = handle.start()
                        with self._lock:
                            if candidate in self._pending:
                                self._pending.remove(candidate)
                            if started:
                                rt = RunningTask(
                                    game=candidate.game,
                                    task_name=candidate.task_name,
                                    handle=handle,
                                    kind=candidate.kind,
                                    request_key=candidate.request_key,
                                )
                                self._running.append(rt)
                                _dbg("step3: ok r=%d p=%d" % (len(self._running), len(self._pending)))
                                self._emit_event("task_start", game_id=candidate.game.id, game_name=candidate.game.name,
                                    message="launch [%s] %s: %s" % (candidate.game.name, candidate.task_name, msg),
                                    kind=candidate.kind)
                            else:
                                _dbg("step3: fail msg=%s" % msg)
                                failure_message = "fail [%s] %s: %s" % (candidate.game.name, candidate.task_name, msg)
                                debug_screenshot = self._capture_debug_screenshot(candidate, "launch-failed")
                                self._emit_event("log", game_id=candidate.game.id, game_name=candidate.game.name,
                                    message=failure_message)
                                outcome = self._make_outcome(
                                    candidate, "failed", error_lines=[msg],
                                    debug_screenshot=debug_screenshot,
                                )
                                self._record_outcome(candidate.request_key, outcome)
                                self._emit_event("task_failed", game_id=candidate.game.id,
                                    game_name=candidate.game.name, message=failure_message,
                                    error_lines=[msg],
                                    completed_games=list(self._completed_game_names),
                                    total=self._total_tasks, kind=candidate.kind,
                                    failed_tasks=[outcome],
                                    debug_screenshot=debug_screenshot)
                        if not started:
                            self._run_post_task_lifecycle(candidate.game)
                            self._release_mumu_task(candidate.game)

                # 4. All done?
                with self._lock:
                    if not self._pending and not self._running:
                        _dbg("step4: all done")
                        # 先按实例关闭，再确认本次调度器已经没有 MuMu 任务后清理所有 MuMu 进程。
                        if self._mumu_instance_refs:
                            for inst_idx in list(self._mumu_instance_refs.keys()):
                                if inst_idx in self._mumu_keep_instances:
                                    self._emit_event("log",
                                        message="MuMu 实例 %d 已按配置保留(兜底)" % inst_idx)
                                    continue
                                killed = process_manager.kill_mumu_instance(
                                    inst_idx, self._mumu_instance_cli_paths.get(inst_idx))
                                if killed:
                                    self._emit_event("log",
                                        message="MuMu 模拟器实例 %d 已关闭(兜底)" % inst_idx)
                                else:
                                    # mumu-cli quit 失败时回退到全杀
                                    process_manager.kill_mumu()
                                    self._emit_event("log",
                                        message="MuMu 模拟器已关闭(兜底-全杀)")
                                    break
                            self._mumu_instance_refs.clear()
                            self._mumu_instance_cli_paths.clear()
                        self._cleanup_all_mumu_processes()
                        # Emit completion BEFORE breaking so UI sees is_running=False
                        self._active = False
                        outcomes = list(self._outcomes.values())
                        succeeded = [x for x in outcomes if x["status"] == "success"]
                        failed = [x for x in outcomes if x["status"] == "failed"]
                        timed_out = [x for x in outcomes if x["status"] == "timeout"]
                        unfinished = [x for x in outcomes if x["status"] == "unfinished"]
                        diagnostics = []
                        for item in outcomes:
                            diagnostics.extend(item.get("diagnostics", []))
                        diagnostic_tasks = [
                            item for item in outcomes
                            if item.get("diagnostics")
                            and item.get("status") not in {"failed", "timeout", "unfinished"}
                        ]
                        # Ordinary diagnostic/error lines from a task that has
                        # otherwise produced a successful business result do
                        # not make the schedule fail.  They are retained on
                        # the event for local diagnostics, but must not cause
                        # a retry or a failure notification.
                        terminal_type = (
                            "schedule_failed"
                            if (failed or timed_out or unfinished)
                            else "schedule_complete"
                        )
                        self._emit_event(terminal_type,
                            message="所有任务已完成",
                            completed_games=list(self._completed_game_names),
                            total=self._total_tasks,
                            succeeded_tasks=succeeded,
                            failed_tasks=failed,
                            timeout_tasks=timed_out,
                            unfinished_tasks=unfinished,
                            diagnostic_tasks=diagnostic_tasks,
                            diagnostic_messages=list(dict.fromkeys(diagnostics)))
                        break

                # Sleep (interruptible)
                sc = int(interval * 2)
                _dbg("sleep %d steps (%.1fs), stop=%s" % (sc, sc * 0.5, self._stop_event.is_set()))
                for __ in range(sc):
                    if self._stop_event.is_set():
                        _dbg("sleep interrupted by stop")
                        break
                    time.sleep(0.5)
                _dbg("sleep done, thread alive")
        except Exception as exc:
            import traceback
            # 与 _dbg 相同的 None 安全处理：pythonw 下 sys.stderr 可能为 None
            err = _sys.stderr
            if err is not None:
                try:
                    err.write("[SCHEDULER CRASH] %s\n%s\n" % (exc, traceback.format_exc()))
                    err.flush()
                except Exception:
                    pass
            try:
                self._emit_event("log", message="调度器异常: %s" % exc)
            except Exception:
                pass
        finally:
            # 用户手动停止、启动异常或任务句柄未正常回收时，也必须释放
            # 本次调度器启动过的 MuMu 实例。
            self._cleanup_mumu_instances()
            self._cleanup_all_mumu_processes()
            with self._lock:
                self._active = False
            _dbg("_run finished")
            self._emit_event("log", message="调度器已停止")
