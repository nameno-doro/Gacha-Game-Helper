"""Best-effort full-screen captures for diagnosing failed automation tasks."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re

try:
    from PIL import ImageGrab
except Exception:  # pragma: no cover - Pillow is an optional runtime fallback
    ImageGrab = None


_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def _safe_component(value: object, fallback: str) -> str:
    text = str(value or "").strip()
    text = _INVALID_FILENAME_CHARS.sub("_", text).strip("._")
    return text[:80] or fallback


def capture_full_screen(
    game_id: object,
    game_name: object = "",
    reason: str = "failure",
    *,
    root_dir: str | Path | None = None,
    now: datetime | None = None,
) -> str:
    """Capture all monitors and return the saved path, or ``""`` on failure.

    The capture is deliberately best-effort: a screenshot must never stop
    timeout cleanup or failure reporting.  ``all_screens=True`` includes the
    complete Windows virtual desktop, which is useful when the game/platform
    window is outside the primary monitor.
    """
    if ImageGrab is None:
        return ""

    timestamp = now or datetime.now()
    base = Path(root_dir) if root_dir else Path(__file__).resolve().parent / "outputs" / "debug_screenshots"
    folder = base / timestamp.strftime("%Y-%m-%d")
    try:
        folder.mkdir(parents=True, exist_ok=True)
        filename = "{}_{}_{}_{}.png".format(
            timestamp.strftime("%H-%M-%S-%f")[:-3],
            _safe_component(game_id, "game"),
            _safe_component(game_name, "unknown"),
            _safe_component(reason, "failure"),
        )
        target = folder / filename
        try:
            image = ImageGrab.grab(all_screens=True)
        except TypeError:  # Older Pillow versions do not accept all_screens.
            image = ImageGrab.grab()
        image.save(target, format="PNG")
        return str(target)
    except Exception:
        return ""
