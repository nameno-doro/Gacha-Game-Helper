"""Runtime adapters that give scripts and macros one scheduler contract."""
from __future__ import annotations

from pathlib import Path

import process_manager
from macro_engine.runtime import MacroTaskHandle


class ProcessTaskHandle:
    requires_foreground_input = False

    def __init__(self, game: object, task_name: str) -> None:
        self.game = game
        self.task_name = task_name
        self.process = None
        self.error_message: str | None = None

    @property
    def returncode(self) -> int | None:
        return self.process.returncode if self.process is not None else 1

    def start(self) -> tuple[bool, str]:
        self.process, message = process_manager.launch_script(self.game, self.task_name)
        if self.process is None:
            self.error_message = message
            return False, message
        return True, message

    def poll(self) -> int | None:
        return self.process.poll() if self.process is not None else 1

    def terminate(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()


def create_task_handle(task: object):
    if getattr(task, "kind", "script") == "macro":
        return MacroTaskHandle(
            Path(str(getattr(task, "macro_path", ""))),
            loop_count=int(getattr(task, "loop_count", 1)),
            speed=float(getattr(task, "speed", 1.0)),
            start_pos=getattr(task, "start_pos", None),
        )
    return ProcessTaskHandle(task.game, task.task_name)
