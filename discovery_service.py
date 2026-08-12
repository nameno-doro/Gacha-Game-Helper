"""Local-only discovery for first-run onboarding."""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

import script_adapters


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
            probe = script_adapters.probe_project(child)
            if probe.adapter_id != "unknown":
                detail = probe.host_entrypoint or probe.entrypoint
                candidates.append(DiscoveryCandidate(child.name, str(child), probe.legacy_game_type, probe.confidence, detail))
        return candidates

    def inspect_script_directory(self, directory: Path | str) -> DiscoveryCandidate | None:
        """Recognize a script folder selected outside the managed scripts directory."""
        folder = Path(directory)
        if not folder.is_dir():
            return None
        probe = script_adapters.probe_project(folder)
        if probe.adapter_id != "unknown":
            detail = probe.host_entrypoint or probe.entrypoint
            return DiscoveryCandidate(folder.name, str(folder), probe.legacy_game_type, probe.confidence, detail)
        return None

    def discover_shortcuts(self) -> list[DiscoveryCandidate]:
        results: list[DiscoveryCandidate] = []
        for folder in (Path(os.environ.get("USERPROFILE", "")) / "Desktop", Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs"):
            if folder.exists():
                for shortcut in folder.rglob("*.lnk"):
                    results.append(DiscoveryCandidate(shortcut.stem, str(shortcut), "shortcut", "low"))
        return results
