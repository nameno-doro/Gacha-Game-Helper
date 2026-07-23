"""Validated, atomic configuration storage for the control center."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any


DEFAULT_SCHEDULER = {
    "max_concurrent_scripts": 2,
    "cpu_threshold": 80,
    "ram_threshold_mb": 4096,
    "gpu_threshold": 90,
    "load_check_interval_sec": 3,
    "timeout_minutes": 10,
    "schedule_time": "",
    "auto_start_all_checked": False,
    "notify_script_log": True,
    "notify_calendar": True,
    "ai_enabled": False,
    "ai_model": "deepseek-chat",
}


DEFAULT_NETWORK = {
    # Templates must include {repo}, for example owner/project.
    "github_clone_mirrors": [
        "https://ghfast.top/https://github.com/{repo}.git",
    ],
    # Templates must include {url}, the selected GitHub release asset URL.
    "github_download_mirrors": [
        "https://ghproxy.net/{url}",
        "https://mirror.ghproxy.com/{url}",
        "https://ghfast.top/{url}",
    ],
}


@dataclass
class ValidationIssue:
    severity: str
    message: str
    path: str = ""


@dataclass
class HealthReport:
    issues: list[ValidationIssue] = field(default_factory=list)

    @property
    def is_healthy(self) -> bool:
        return not any(item.severity == "error" for item in self.issues)


class ConfigService:
    """Owns all JSON reads and writes; callers receive plain JSON data."""

    def __init__(self, base_dir: Path | str | None = None) -> None:
        self.base_dir = Path(base_dir or Path(__file__).resolve().parent)
        self.config_dir = self.base_dir / "config"
        self.backup_dir = self.config_dir / "backups"
        self.paths = {
            "games": self.config_dir / "games.json",
            "scheduler": self.config_dir / "scheduler.json",
            "state": self.config_dir / "state.json",
            "macros": self.config_dir / "macros.json",
            "bili": self.config_dir / "bili_tracker.json",
            "network": self.config_dir / "network.json",
        }

    def defaults(self) -> dict[str, Any]:
        return {
            "games": [],
            "scheduler": dict(DEFAULT_SCHEDULER),
            "state": {
                "checked_game_ids": [],
                "bili_tracker": {},
                "close_behavior": "tray",
                "boot_start": False,
                "calendar_last_sync": "",
            },
            "macros": {"schema_version": 1, "macros": []},
            "bili": {"games": {}, "events": {}, "cache": {}},
            "network": dict(DEFAULT_NETWORK),
        }

    def load_all(self) -> dict[str, Any]:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        result = self.defaults()
        for name, path in self.paths.items():
            if not path.exists():
                continue
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(value, dict) and isinstance(result[name], dict):
                    result[name].update(value)
                elif name == "games" and isinstance(value, list):
                    result[name] = value
            except (OSError, json.JSONDecodeError):
                self._quarantine_invalid(path)
        self._migrate_legacy_secrets(result)
        self._migrate_macro_sequences(result)
        return result

    def load_games(self) -> list[dict[str, Any]]:
        return self.load_all()["games"]

    def save_all(self, config: dict[str, Any]) -> HealthReport:
        report = self.validate(config)
        if not report.is_healthy:
            return report
        for name, path in self.paths.items():
            self._atomic_json_write(path, config.get(name, self.defaults()[name]))
        return report

    def save_section(self, name: str, value: Any) -> HealthReport:
        config = self.load_all()
        if name not in config:
            return HealthReport([ValidationIssue("error", "未知配置分区", name)])
        config[name] = value
        return self.save_all(config)

    def validate(self, config: dict[str, Any]) -> HealthReport:
        issues: list[ValidationIssue] = []
        games = config.get("games", [])
        if not isinstance(games, list):
            issues.append(ValidationIssue("error", "games 必须是数组", "games"))
            games = []
        ids: set[str] = set()
        for index, game in enumerate(games):
            path = f"games[{index}]"
            if not isinstance(game, dict):
                issues.append(ValidationIssue("error", "游戏条目必须是对象", path))
                continue
            game_id = str(game.get("id", "")).strip()
            if not game_id:
                issues.append(ValidationIssue("error", "缺少游戏 ID", path))
            elif game_id in ids:
                issues.append(ValidationIssue("error", "游戏 ID 重复", path + ".id"))
            else:
                ids.add(game_id)
            if game.get("tracking_only") is not True and not str(game.get("path", "")).strip():
                issues.append(ValidationIssue("warning", "未设置游戏路径", path + ".path"))
        scheduler = config.get("scheduler", {})
        if not isinstance(scheduler, dict):
            issues.append(ValidationIssue("error", "scheduler 必须是对象", "scheduler"))
        else:
            for key in ("max_concurrent_scripts", "timeout_minutes", "cpu_threshold", "gpu_threshold"):
                value = scheduler.get(key, DEFAULT_SCHEDULER[key])
                if not isinstance(value, (int, float)) or value < 1:
                    issues.append(ValidationIssue("error", f"{key} 必须是正数", "scheduler." + key))
            schedule_time = str(scheduler.get("schedule_time", ""))
            valid_time = False
            if len(schedule_time) == 5 and schedule_time[2] == ":":
                try:
                    hour, minute = (int(part) for part in schedule_time.split(":"))
                    valid_time = 0 <= hour <= 23 and 0 <= minute <= 59
                except ValueError:
                    pass
            if schedule_time and not valid_time:
                issues.append(ValidationIssue("error", "定时启动时间必须是 HH:MM", "scheduler.schedule_time"))
        macros = config.get("macros", {})
        if not isinstance(macros, dict) or not isinstance(macros.get("macros", []), list):
            issues.append(ValidationIssue("error", "宏索引格式无效", "macros"))
        network = config.get("network", {})
        templates = network.get("github_clone_mirrors", []) if isinstance(network, dict) else None
        if not isinstance(templates, list) or not all(
            isinstance(template, str)
            and template.startswith("https://")
            and "{repo}" in template
            for template in templates
        ):
            issues.append(ValidationIssue("error", "GitHub 镜像模板格式无效", "network.github_clone_mirrors"))
        download_templates = network.get("github_download_mirrors", []) if isinstance(network, dict) else None
        if not isinstance(download_templates, list) or not all(
            isinstance(template, str)
            and template.startswith("https://")
            and "{url}" in template
            for template in download_templates
        ):
            issues.append(ValidationIssue("error", "GitHub 下载镜像模板格式无效", "network.github_download_mirrors"))
        return HealthReport(issues)

    def health_check(self) -> HealthReport:
        config = self.load_all()
        report = self.validate(config)
        for macro in config["macros"].get("macros", []):
            macro_file = self.base_dir / str(macro.get("file", ""))
            if not macro_file.exists():
                report.issues.append(ValidationIssue("error", "宏文件不存在", str(macro.get("id", ""))))
        return report

    def create_backup(self, reason: str = "manual") -> Path:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = self.backup_dir / f"{timestamp}-{reason}"
        target.mkdir(parents=True, exist_ok=True)
        for path in self.paths.values():
            if path.exists():
                shutil.copy2(path, target / path.name)
        backups = sorted(self.backup_dir.glob("*"), key=lambda item: item.stat().st_mtime, reverse=True)
        for stale in backups[5:]:
            shutil.rmtree(stale, ignore_errors=True)
        return target

    def _quarantine_invalid(self, path: Path) -> None:
        invalid_dir = self.backup_dir / "invalid"
        invalid_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        try:
            shutil.move(str(path), str(invalid_dir / f"{path.stem}-{stamp}{path.suffix}"))
        except OSError:
            pass

    def _migrate_legacy_secrets(self, config: dict[str, Any]) -> None:
        """Move old plaintext AI credentials out of scheduler.json once."""
        legacy_key = str(config["scheduler"].pop("ai_api_key", "")).strip()
        if not legacy_key:
            return
        try:
            from credential_store import CredentialStore
            CredentialStore().set_secret("deepseek_api_key", legacy_key)
            self._atomic_json_write(self.paths["scheduler"], config["scheduler"])
        except Exception:
            # Never discard a value if the platform credential store rejects it.
            config["scheduler"]["ai_api_key"] = legacy_key

    @staticmethod
    def _migrate_macro_sequences(config: dict[str, Any]) -> None:
        """Give older macro entries stable per-game sequence numbers in memory."""
        macros = config.get("macros", {}).get("macros", [])
        next_order: dict[str, int] = {}
        for entry in macros:
            if not isinstance(entry, dict):
                continue
            game_id = str(entry.get("game_id", ""))
            next_order[game_id] = next_order.get(game_id, 0) + 1
            try:
                order = int(entry.get("sequence_order", 0))
            except (TypeError, ValueError):
                order = 0
            if order < 1:
                entry["sequence_order"] = next_order[game_id]
            else:
                next_order[game_id] = max(next_order[game_id], order)

    @staticmethod
    def _atomic_json_write(path: Path, value: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=path.stem + ".", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(value, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
        except Exception:
            Path(temp_name).unlink(missing_ok=True)
            raise
