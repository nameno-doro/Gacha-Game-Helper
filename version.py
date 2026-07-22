"""Version auto-generated from Git tags with static fallback for packaged builds."""
import re
import subprocess
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _static_version() -> str:
    """读取打包时嵌入的 VERSION 文件（仅 PyInstaller 打包后生效）。"""
    try:
        base = Path(sys._MEIPASS)  # type: ignore[attr-defined]
    except AttributeError:
        return ""
    ver_file = base / "VERSION"
    if ver_file.exists():
        return ver_file.read_text(encoding="utf-8").strip()
    return ""


def _git_version() -> str:
    """Run 'git describe' to derive a version string.

    Formats:
      - Tagged release:       "2.0.0"          (tag is clean)
      - Commits after tag:    "2.0.0-3-gabc123" (3 commits after tag)
      - Uncommitted changes:  "2.0.0-dirty"    (or "2.0.0-3-gabc123-dirty")
      - No tags at all:       "0.0.0-gabc123"  (fallback commit hash)
    """
    try:
        out = subprocess.run(
            ["git", "describe", "--tags", "--dirty", "--always"],
            capture_output=True, text=True, timeout=5,
            cwd=_HERE,
        )
        raw = out.stdout.strip()
        if not raw:
            return "0.0.0"
        # Strip leading 'v' if present (e.g. "v2.0.0" -> "2.0.0")
        if raw.startswith("v") and raw[1:2].isdigit():
            raw = raw[1:]
        return raw
    except Exception:
        return "0.0.0"


def _parse_version_tuple(v: str) -> tuple:
    """Extract numeric parts for programmatic comparison."""
    parts = re.findall(r"\d+", v)
    return tuple(int(x) for x in parts) if parts else (0,)


# -- Public API -----------------------------------------------------------

# 优先级：静态版本（打包后） > git 版本（开发时） > "dev"
__version__ = _static_version() or _git_version() or "dev"
__version_info__ = _parse_version_tuple(__version__)

# Friendly UI label (e.g. "v2.0.0")
VERSION_LABEL = f"v{__version__}" if __version__ != "dev" else __version__
