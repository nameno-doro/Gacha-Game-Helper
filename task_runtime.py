"""Runtime adapters that give scripts and macros one scheduler contract."""
from __future__ import annotations

import time
from pathlib import Path

import process_manager
from macro_engine.runtime import MacroTaskHandle


class ProcessTaskHandle:
    requires_foreground_input = False

    def __init__(self, game: object, task_name: str, pre_launch_override: str | None = None) -> None:
        self.game = game
        self.task_name = task_name
        self.pre_launch_override = pre_launch_override
        self.process = None
        self.error_message: str | None = None
        self.detached = False
        self.proxy = process_manager.ProxyLifecycle(game)

    @property
    def returncode(self) -> int | None:
        return self.process.returncode if self.process is not None else 1

    def start(self) -> tuple[bool, str]:
        proxy_ok, proxy_message = self.proxy.start()
        if not proxy_ok:
            self.error_message = proxy_message
            return False, proxy_message
        self.process, message = process_manager.launch_script(
            self.game,
            self.task_name,
            pre_launch_override=self.pre_launch_override,
        )
        if self.process is None:
            self.proxy.stop()
            self.error_message = message
            return False, message
        self.detached = (
            getattr(self.game, "task_mode", "") == "gui"
            or getattr(self.game, "adapter_id", "") in {"maa", "standalone-exe", "embedded-runtime"}
            or (
                getattr(self.game, "start_type", "") == "gui"
                and str(getattr(self.game, "launch_file", "")).casefold().endswith((".exe", ".bat", ".cmd"))
            )
        )
        if self.proxy.enabled:
            self.detached = False
        return True, message

    def poll(self) -> int | None:
        if self.process is None:
            return 1
        result = self.process.poll()
        if result is not None:
            # The top-level Python process may have left worker Python
            # processes behind. Reap the whole process tree before reporting
            # the task as finished.
            process_manager.terminate_process_tree(self.process)
            self.proxy.stop()
        if result is not None and self.error_message is None:
            started_at = getattr(self.process, "_codex_started_at", None)
            if started_at is not None and time.monotonic() - started_at <= 5:
                output = list(getattr(self.process, "_codex_startup_output", []))
                summary = "；".join(output[-8:])
                detail = f"：{summary}" if summary else ""
                self.error_message = f"启动后立即退出（退出码 {result}）{detail}"
        return result

    def terminate(self) -> None:
        try:
            if self.process is not None and self.process.poll() is None:
                killed = process_manager.terminate_process_tree(self.process)
                if not killed and self.process.poll() is None:
                    # Keep compatibility with test doubles and platforms where
                    # the Win32 tree operation is unavailable.
                    self.process.terminate()
        finally:
            self.proxy.stop()


def create_task_handle(task: object):
    if getattr(task, "kind", "script") == "macro":
        return MacroTaskHandle(
            Path(str(getattr(task, "macro_path", ""))),
            loop_count=int(getattr(task, "loop_count", 1)),
            speed=float(getattr(task, "speed", 1.0)),
            start_pos=getattr(task, "start_pos", None),
        )
    return ProcessTaskHandle(task.game, task.task_name)
