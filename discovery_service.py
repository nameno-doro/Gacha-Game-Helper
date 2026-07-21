"""Local-only discovery for first-run onboarding."""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path


@dataclass
class DiscoveryCandidate:
    name: str
    path: str
    kind: str
    confidence: str
    detail: str = ""


class DiscoveryService:
    def __init__(self, base_dir: Path | str | None = None) -> None:
        self.base_dir = Path(base_dir or Path(__file__).resolve().parent)

    def environment_status(self) -> list[DiscoveryCandidate]:
        return [
            DiscoveryCandidate("Python", shutil.which("python") or "", "runtime", "ready" if shutil.which("python") else "missing"),
            DiscoveryCandidate("Git", shutil.which("git") or "", "tool", "ready" if shutil.which("git") else "missing"),
        ]

    def discover_scripts(self) -> list[DiscoveryCandidate]:
        root = self.base_dir / "auto_mobilegame"
        if not root.exists():
            return []
        candidates: list[DiscoveryCandidate] = []
        for child in root.iterdir():
            if not child.is_dir():
                continue
            if (child / "MFAAvalonia.exe").exists():
                candidates.append(DiscoveryCandidate(child.name, str(child), "MaaFramework", "high"))
            elif (child / "main.py").exists():
                candidates.append(DiscoveryCandidate(child.name, str(child), "python-script", "high"))
            elif (child / "agent" / "main.py").exists():
                candidates.append(DiscoveryCandidate(child.name, str(child), "python-script", "high", "agent/main.py"))
            elif any(child.glob("*.bat")):
                candidates.append(DiscoveryCandidate(child.name, str(child), "batch", "medium"))
        return candidates

    def inspect_script_directory(self, directory: Path | str) -> DiscoveryCandidate | None:
        """Recognize a script folder selected outside the managed scripts directory."""
        folder = Path(directory)
        if not folder.is_dir():
            return None
        if (folder / "MFAAvalonia.exe").exists():
            return DiscoveryCandidate(folder.name, str(folder), "MaaFramework", "high")
        if (folder / "main.py").exists():
            return DiscoveryCandidate(folder.name, str(folder), "python-script", "high")
        if (folder / "agent" / "main.py").exists():
            return DiscoveryCandidate(folder.name, str(folder), "python-script", "high", "agent/main.py")
        if any(folder.glob("*.bat")):
            return DiscoveryCandidate(folder.name, str(folder), "batch", "medium")
        return None

    def discover_shortcuts(self) -> list[DiscoveryCandidate]:
        results: list[DiscoveryCandidate] = []
        for folder in (Path(os.environ.get("USERPROFILE", "")) / "Desktop", Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs"):
            if folder.exists():
                for shortcut in folder.rglob("*.lnk"):
                    results.append(DiscoveryCandidate(shortcut.stem, str(shortcut), "shortcut", "low"))
        return results
