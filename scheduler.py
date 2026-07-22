'''Parallel task scheduler with load-aware concurrency control.'''
import json
import queue
import sys as _sys
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

import load_monitor
import log_scanner
import process_manager
import ai_analyzer
from task_runtime import create_task_handle

TIMEOUT_MINUTES = 10  # Default; overridden by config/scheduler.json "timeout_minutes"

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

    @property
    def display_name(self) -> str:
        return self.task_name


@dataclass
class RunningTask:
    game: object
    task_name: str
    handle: object
    kind: str = "script"
    start_time: float = field(default_factory=time.monotonic)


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


def _dbg(msg: str) -> None:
    """调度器调试日志输出。

    在 pythonw.exe（无控制台 GUI 模式）下 sys.stderr 可能为 None，
    直接调用 .write() 会抛 AttributeError 并让槽函数静默失败，
    因此这里做 None 安全处理：无可用 stderr 时静默丢弃调试输出。
    """
    err = _sys.stderr
    if err is None:
        return
    try:
        err.write("[SCHED] " + msg + "\n")
        err.flush()
    except Exception:
        # stderr 句柄已失效（例如控制台被关闭）时也不应中断调度
        pass


class Scheduler:
    def __init__(self, event_queue: queue.Queue):
        self._event_queue = event_queue
        self._pending: list[TaskRequest] = []
        self._running: list[RunningTask] = []
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._active = False
        self._completed_game_names: list[str] = []
        self._timeout_reported: set[str] = set()
        self._total_tasks: int = 0
        self._mumu_launched: bool = False
        self._games_launched: set[str] = set()  # 已完成游戏启动的游戏 ID（纯宏任务用）
        self._log_baselines: dict[str, dict] = {}  # game_id -> {logfile: size}

    @property
    def running_count(self) -> int:
        with self._lock:
            return len(self._running)

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def submit_tasks(self, tasks: list[TaskRequest]) -> None:
        with self._lock:
            self._pending.extend(tasks)
        _dbg("submit: %d tasks, pending=%d" % (len(tasks), self.pending_count))
        self._total_tasks += len(tasks)
        self._emit_event("log", message=f"提交 {len(tasks)} 个任务")

    def stop(self) -> None:
        _dbg("stop requested")
        # Stop all runtime handles. This covers child scripts and in-process macros.
        with self._lock:
            running_copy = list(self._running)
        for rt in running_copy:
            try:
                if rt.handle and rt.handle.poll() is None:
                    rt.handle.terminate()
                    _dbg("terminated %s/%s" % (rt.game.id, rt.task_name))
            except Exception:
                pass
        self._stop_event.set()
        self._emit_event("log", message="正在停止调度，已终止 %d 个子进程..." % len(running_copy))

    def is_running(self) -> bool:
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

    def start(self) -> None:
        if self._active:
            _dbg("start: already active, ignoring")
            return
        _dbg("start: creating thread")
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._active = True

    def _emit_event(self, event_type: str, **kwargs) -> None:
        event = SchedulerEvent(type=event_type, **kwargs)
        # Direct access without lock - safe under GIL for list len,
        # and callers already hold the lock when needed.
        event.running_count = len(self._running)
        event.pending_count = len(self._pending)
        try:
            self._event_queue.put_nowait(event)
        except queue.Full:
            pass

    def _run(self) -> None:
        try:
            _dbg("_run started")
            # Reset per-session state (Scheduler instance is reused across runs)
            self._mumu_launched = False
            self._games_launched = set()
            self._completed_game_names = []
            self._timeout_reported = set()
            self._log_baselines = {}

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
                        self._completed_game_names.append(rt.game.name)
                if completed:
                    _dbg("step1: %d completed" % len(completed))
                for rt in completed:
                    g = rt.game
                    self._emit_event("task_done", game_id=g.id, game_name=g.name,
                        message="[%s] %s done exit=%d" % (g.name, rt.task_name, rt.handle.returncode or 0))
                    # Scan log for errors: record in UI but don't push on normal completion
                    error_lines = [] if rt.kind == "macro" else log_scanner.scan_increment(g, self._log_baselines)
                    if rt.kind != "macro":
                        log_scanner.cleanup_baseline(g, self._log_baselines)
                    if error_lines:
                        _dbg("step1: %s has %d error lines (normal completion)" % (g.id, len(error_lines)))
                        self._emit_event("log",
                            game_id=g.id, game_name=g.name,
                            message="[%s] 检测到 %d 条异常日志（正常完成，不推送）" % (g.name, len(error_lines)),
                            error_lines=error_lines)
                    if rt.kind != "macro" and g.close_game_after and g.game_process_names:
                        killed = process_manager.kill_game_processes(g.game_process_names)
                        if killed:
                            self._emit_event("log", game_id=g.id, game_name=g.name,
                                message="[%s] closed: %s" % (g.name, ", ".join(killed)))
                        else:
                            self._emit_event("log", game_id=g.id, game_name=g.name,
                                message="[%s] no game process found" % g.name)

                # 1c. 关闭 MuMu：所有 mumu 组脚本完成后自动关闭
                if self._mumu_launched:
                    with self._lock:
                        any_mumu_running = any(
                            "mumu" in (rt.game.concurrent_group or "") for rt in self._running
                        )
                        any_mumu_pending = any(
                            "mumu" in (t.game.concurrent_group or "") for t in self._pending
                        )
                    if not any_mumu_running and not any_mumu_pending:
                        killed = process_manager.kill_mumu()
                        self._mumu_launched = False
                        if killed:
                            _dbg("step1c: MuMu killed: %s" % ", ".join(killed))
                            self._emit_event("log", message="MuMu 模拟器已关闭")
                        else:
                            _dbg("step1c: no MuMu process found")

                # 1b. Check for timeouts
                timeout_minutes = load_monitor.get_scheduler_config().get("timeout_minutes", TIMEOUT_MINUTES)
                timed_out = []
                now = time.monotonic()
                with self._lock:
                    for rt in self._running:
                        elapsed = now - rt.start_time
                        if (elapsed > timeout_minutes * 60
                                and rt.game.name not in self._timeout_reported):
                            timed_out.append(rt)
                            self._timeout_reported.add(rt.game.name)
                for rt in timed_out:
                    _dbg("timeout: %s elapsed=%.0fs" % (rt.game.name, now - rt.start_time))
                    # Scan log for errors to include in timeout notification
                    error_lines = [] if rt.kind == "macro" else log_scanner.scan_increment(rt.game, self._log_baselines)
                    # AI analysis
                    ai_diagnosis = ai_analyzer.analyze_timeout(
                        game_name=rt.game.name,
                        error_lines=error_lines,
                        task_name=rt.task_name,
                    )
                    self._emit_event("task_timeout",
                        game_id=rt.game.id, game_name=rt.game.name,
                        message="[%s] 运行超过 %d 分钟" % (rt.game.name, timeout_minutes),
                        completed_games=list(self._completed_game_names),
                        total=self._total_tasks,
                        timeout_game=rt.game.name,
                        error_lines=error_lines,
                        ai_diagnosis=ai_diagnosis)
                    # Terminate the timed-out process to avoid hanging forever
                    try:
                        if rt.handle and rt.handle.poll() is None:
                            rt.handle.terminate()
                            _dbg("timeout: terminated %s" % rt.game.name)
                    except Exception:
                        pass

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
                                        _dbg("step2: %s blocked, parallel mode")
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
                            # 负载检查失败：通知界面，避免用户看到“提交后无反应”
                            self._emit_event("log", game_id=candidate.game.id, game_name=candidate.game.name,
                                message="[%s] 等待系统负载降低：%s" % (candidate.game.name, reason))
                    if ok:
                        _dbg("step3: launching %s/%s" % (candidate.game.id, candidate.task_name))
                        # MuMu 预启动：如果第一个 mumu 任务需要 MuMu
                        g_base, _ = _parse_group_info(candidate.game)
                        if g_base == "mumu" and not self._mumu_launched:
                            if not process_manager.is_mumu_running():
                                pre_launch = candidate.game.pre_launch
                                if pre_launch:
                                    _dbg("step3: launching MuMu: %s" % pre_launch)
                                    import subprocess as _sp
                                    _sp.Popen(pre_launch, shell=True, creationflags=_sp.CREATE_NO_WINDOW)
                                    time.sleep(5)
                            self._mumu_launched = True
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
                                self._emit_event("log", game_id=candidate.game.id, game_name=candidate.game.name,
                                    message="[%s] 游戏启动失败，跳过宏任务: %s" % (candidate.game.name, launch_msg))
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
                                rt = RunningTask(game=candidate.game, task_name=candidate.task_name, handle=handle, kind=candidate.kind)
                                self._running.append(rt)
                                _dbg("step3: ok r=%d p=%d" % (len(self._running), len(self._pending)))
                                self._emit_event("task_start", game_id=candidate.game.id, game_name=candidate.game.name,
                                    message="launch [%s] %s: %s" % (candidate.game.name, candidate.task_name, msg),
                                    kind=candidate.kind)
                            else:
                                _dbg("step3: fail msg=%s" % msg)
                                self._emit_event("log", game_id=candidate.game.id, game_name=candidate.game.name,
                                    message="fail [%s] %s: %s" % (candidate.game.name, candidate.task_name, msg))

                # 4. All done?
                with self._lock:
                    if not self._pending and not self._running:
                        _dbg("step4: all done")
                        # Kill MuMu if not already killed (safety net)
                        if self._mumu_launched:
                            killed = process_manager.kill_mumu()
                            self._mumu_launched = False
                            if killed:
                                self._emit_event("log",
                                    message="MuMu 模拟器已关闭(兜底)")
                        # Emit completion BEFORE breaking so UI sees is_running=False
                        self._active = False
                        self._emit_event("schedule_complete",
                            message="所有任务已完成",
                            completed_games=list(self._completed_game_names),
                            total=self._total_tasks)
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
            self._active = False
            _dbg("_run finished")
            self._emit_event("log", message="调度器已停止")
