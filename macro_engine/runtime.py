from __future__ import annotations

from pathlib import Path

from .player import MacroPlayer
from .storage import load_macro


class MacroTaskHandle:
    """TaskHandle-compatible wrapper used by Scheduler for a saved macro."""

    requires_foreground_input = True

    def __init__(self, macro_path: Path | str, loop_count: int = 1, speed: float = 1.0, start_pos: tuple[int, int] | None = None) -> None:
        self.macro_path = Path(macro_path)
        self.player = MacroPlayer()
        self._loop_count = loop_count
        self._speed = speed
        self._start_pos = start_pos
        self.returncode: int | None = None
        self.error_message: str | None = None

    def start(self) -> tuple[bool, str]:
        try:
            macro = load_macro(self.macro_path)
        except Exception as exc:
            self.returncode = 1
            self.error_message = str(exc)
            return False, str(exc)
        started, message = self.player.start(macro, loop_count=self._loop_count, speed=self._speed, start_pos=self._start_pos)
        if not started:
            self.returncode = 1
            self.error_message = message
        return started, message

    def poll(self) -> int | None:
        if self.player.running:
            return None
        if self.returncode is not None:
            return self.returncode
        self.returncode = 0 if self.player.completed else 1
        self.error_message = self.player.error
        return self.returncode

    def terminate(self) -> None:
        self.player.stop("调度器停止")
        self.returncode = 1
