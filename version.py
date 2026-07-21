"""Version auto-generated from Git tags with static fallback."""
import subprocess
import re
from pathlib import Path

_HERE = Path(__file__).resolve().parent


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

# If git is available, use it; otherwise fall back to a static default
__version__ = _git_version()
__version_info__ = _parse_version_tuple(__version__)

# Friendly UI label (e.g. "v2.0.0")
VERSION_LABEL = f"v{__version__}"
