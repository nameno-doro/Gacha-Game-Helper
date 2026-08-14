from datetime import datetime
from pathlib import Path
import queue
from types import SimpleNamespace

import debug_capture
import scheduler as scheduler_module


class _FakeImage:
    def save(self, path, format=None):
        Path(path).write_bytes(b"PNG")


def test_capture_full_screen_writes_timestamped_png(tmp_path, monkeypatch):
    calls = []

    class _FakeGrab:
        @staticmethod
        def grab(**kwargs):
            calls.append(kwargs)
            return _FakeImage()

    monkeypatch.setattr(debug_capture, "ImageGrab", _FakeGrab)
    path = debug_capture.capture_full_screen(
        "endfield", "明日方舟：终末地", "timeout",
        root_dir=tmp_path,
        now=datetime(2026, 8, 7, 6, 56, 43, 557000),
    )

    assert Path(path).name == "06-56-43-557_endfield_明日方舟：终末地_timeout.png"
    assert Path(path).read_bytes() == b"PNG"
    assert calls == [{"all_screens": True}]


def test_scheduler_foregrounds_target_before_debug_capture(monkeypatch):
    scheduler = scheduler_module.Scheduler(queue.Queue())
    scheduler._debug_capture_enabled = lambda: True
    task = SimpleNamespace(game=SimpleNamespace(id="game", name="测试游戏"))
    calls = []

    monkeypatch.setattr(
        scheduler_module.process_manager,
        "bring_game_or_emulator_to_foreground",
        lambda game: calls.append(("foreground", game.id)) or (True, "activated"),
    )
    monkeypatch.setattr(
        scheduler_module.debug_capture,
        "capture_full_screen",
        lambda game_id, game_name, reason: calls.append(("capture", game_id, reason)) or "shot.png",
    )

    assert scheduler._capture_debug_screenshot(task, "timeout") == "shot.png"
    assert calls == [("foreground", "game"), ("capture", "game", "timeout")]
