from datetime import datetime
from pathlib import Path

import debug_capture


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

    assert path.endswith("2026-08-07/06-56-43-557_endfield_终末地_timeout.png")
    assert Path(path).read_bytes() == b"PNG"
    assert calls == [{"all_screens": True}]
