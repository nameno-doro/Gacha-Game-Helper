"""Validated, atomic configuration storage for the control center."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any


# 配置读写串行化锁。
# Windows 上 ``os.replace`` 与另一线程正在读取同一文件会抛
# ``PermissionError``（文件被占用），并发保存不同分区时互相撕裂。
# 配置写入本身是毫秒级操作，用一把模块级可重入锁串行化读写代价可忽略，
# 却能保证「并发写串行化」这一契约。
_CONFIG_IO_LOCK = threading.RLock()


DEFAULT_SCHEDULER = {
    "max_concurrent_scripts": 2,
    "cpu_threshold": 80,
    "ram_threshold_mb": 4096,
    "gpu_threshold": 90,
    "load_check_interval_sec": 3,
    "timeout_minutes": 10,
    # 日志多久（分钟）没有新增就判定「脚本无响应」，先截图再终结；0 = 关闭该检测
    "stall_timeout_minutes": 5,
    "proxy_start_command": "",
    "proxy_stop_command": "",
    "schedule_time": "",
    "auto_start_all_checked": False,
    "retry_failed_on_next_auto_start": False,
    "shutdown_after_schedule": False,
    "mechrevo_power_mode_enabled": False,
    "calendar_exclude_scheduling": True,
    "calendar_auto_code_scan": True,
    "calendar_auto_guide_search": True,
    "notify_script_log": True,
    "debug_capture_on_failure": True,
    "notify_calendar": True,
    # Domestic notification provider IDs.  The default preserves the legacy
    # enterprise-WeChat-only behavior for existing installations.
    "notification_channels": ["wecom"],
    "ai_enabled": False,
    "ai_provider": "deepseek",
    "ai_base_url": "https://api.deepseek.com/v1",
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


DEFAULT_BILI_CODES = {
    "schema_version": 1,
    "global": {
        "enabled": True,
        "request_concurrency": 1,
        "request_interval_ms": 2000,
        "comment_page_limit": 2,
        "comment_post_limit": 12,
        "search_page_limit": 1,
        "lookback_days": 14,
        "retention_days": 14,
        "scan_interval_hours": 6,
    },
    "games": {},
}


DEFAULT_BILI_GUIDES = {
    "schema_version": 1,
    "global": {
        "enabled": True,
        "comment_page_limit": 2,
        "comment_post_limit": 12,
        "max_image_results": 4,
        "search_page_limit": 3,
        "video_frame_fallback": True,
        "cache_max_mb": 512,
        "cache_ttl_days": 30,
    },
    "games": {},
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
            "bili_codes": self.config_dir / "bili_codes.json",
            "bili_guides": self.config_dir / "bili_guides.json",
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
                "theme_mode": "dark",
                "calendar_last_sync": "",
            },
            "macros": {"schema_version": 1, "macros": []},
            "bili": {"games": {}, "events": {}, "cache": {}},
            "network": dict(DEFAULT_NETWORK),
            "bili_codes": json.loads(json.dumps(DEFAULT_BILI_CODES)),
            "bili_guides": json.loads(json.dumps(DEFAULT_BILI_GUIDES)),
        }

    def load_all(self) -> dict[str, Any]:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        result = self.defaults()
        with _CONFIG_IO_LOCK:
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
        # Proxy GUI macros were an experimental, non-generic path. Keep old
        # config files loadable while removing those fields from the schema.
        for game in result.get("games", []):
            if isinstance(game, dict):
                game.pop("proxy_start_macro", None)
                game.pop("proxy_stop_macro", None)
        return result

    def load_games(self) -> list[dict[str, Any]]:
        return self.load_all()["games"]

    def save_all(self, config: dict[str, Any]) -> HealthReport:
        report = self.validate(config)
        if not report.is_healthy:
            return report
        with _CONFIG_IO_LOCK:
            for name, path in self.paths.items():
                self._atomic_json_write(path, config.get(name, self.defaults()[name]))
        return report

    def save_section(self, name: str, value: Any) -> HealthReport:
        # 读-改-写必须整体持有串行化锁，否则两个并发 save_section 会基于
        # 同一份旧快照互相覆盖（丢失更新）。
        with _CONFIG_IO_LOCK:
            config = self.load_all()
            if name not in config:
                return HealthReport([ValidationIssue("error", "未知配置分区", name)])
            config[name] = value
            report = self.validate(config)
            if not report.is_healthy:
                return report
            # Section saves are intentionally isolated.  The discovery modules
            # have independent enable/disable and migration lifecycles; saving a
            # code setting must not rewrite guide settings (or vice versa).
            self._atomic_json_write(self.paths[name], value)
        return report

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
        for index, game in enumerate(games):
            if not isinstance(game, dict):
                continue
            retries = game.get("launch_macro_retries", 2)
            try:
                retries_value = int(retries)
            except (TypeError, ValueError):
                retries_value = -1
            if retries_value < 0 or retries_value > 5:
                issues.append(ValidationIssue(
                    "error", "启动宏重试次数必须是 0-5 次",
                    f"games[{index}].launch_macro_retries",
                ))
            retry_delay = game.get("launch_macro_retry_delay_sec", 3.0)
            try:
                retry_delay_value = float(retry_delay)
            except (TypeError, ValueError):
                retry_delay_value = -1
            if retry_delay_value < 0 or retry_delay_value > 60:
                issues.append(ValidationIssue(
                    "error", "启动宏重试间隔必须是 0-60 秒",
                    f"games[{index}].launch_macro_retry_delay_sec",
                ))
            game_timeout = game.get("timeout_minutes")
            if game_timeout in (None, ""):
                continue
            try:
                game_timeout_value = int(game_timeout)
            except (TypeError, ValueError):
                game_timeout_value = 0
            if game_timeout_value < 0 or game_timeout_value > 1440:
                issues.append(ValidationIssue(
                    "error", "娓告垙涓撳睘瓒呮椂蹇呴』鏄?0-1440 鍒嗛挓",
                    f"games[{index}].timeout_minutes",
                ))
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
            channels = scheduler.get("notification_channels", ["wecom"])
            if not isinstance(channels, list) or not all(
                isinstance(channel, str) and channel in {
                    "wecom", "dingtalk", "feishu", "wxpusher", "serverchan", "qmsg", "email"
                }
                for channel in channels
            ):
                issues.append(ValidationIssue("error", "通知渠道必须是国内渠道 ID 数组", "scheduler.notification_channels"))
            if not isinstance(scheduler.get("ai_provider", "deepseek"), str):
                issues.append(ValidationIssue("error", "AI 供应商必须是字符串", "scheduler.ai_provider"))
            if not isinstance(scheduler.get("ai_base_url", ""), str):
                issues.append(ValidationIssue("error", "AI Base URL 必须是字符串", "scheduler.ai_base_url"))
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
        self._validate_discovery_config(config.get("bili_codes"), "bili_codes", issues, include_uid=True)
        self._validate_discovery_config(config.get("bili_guides"), "bili_guides", issues, include_uid=False)
        return HealthReport(issues)

    @staticmethod
    def _validate_discovery_config(
        value: Any,
        section: str,
        issues: list[ValidationIssue],
        *,
        include_uid: bool,
    ) -> None:
        """Validate the two discovery sections without coupling their state.

        Discovery results live under ``data/``; these sections only contain
        user-editable configuration.  Keeping validation here makes malformed
        settings fail closed while preserving the existing config service
        backup/atomic-write behavior.
        """
        if not isinstance(value, dict):
            issues.append(ValidationIssue("error", f"{section} 必须是对象", section))
            return
        try:
            schema_version = int(value.get("schema_version", 1))
        except (TypeError, ValueError):
            schema_version = 0
        if schema_version != 1:
            issues.append(ValidationIssue("error", f"{section}.schema_version 无效", f"{section}.schema_version"))
        global_config = value.get("global", {})
        if not isinstance(global_config, dict):
            issues.append(ValidationIssue("error", f"{section}.global 必须是对象", f"{section}.global"))
            global_config = {}
        positive_fields = {
            "comment_page_limit": (1, 20),
            "comment_post_limit": (0, 50),
            "search_page_limit": (1, 3),
        }
        if section == "bili_codes":
            positive_fields.update({"request_concurrency": (1, 1), "request_interval_ms": (2000, 60000), "lookback_days": (1, 365), "retention_days": (1, 365), "scan_interval_hours": (1, 168)})
        else:
            positive_fields.update({"max_image_results": (1, 50), "cache_max_mb": (16, 10240), "cache_ttl_days": (1, 3650)})
        for key, (minimum, maximum) in positive_fields.items():
            if key not in global_config:
                continue
            try:
                numeric = int(global_config[key])
            except (TypeError, ValueError):
                numeric = minimum - 1
            if not minimum <= numeric <= maximum:
                issues.append(ValidationIssue("error", f"{section}.global.{key} 超出范围", f"{section}.global.{key}"))
        games = value.get("games", {})
        if not isinstance(games, dict):
            issues.append(ValidationIssue("error", f"{section}.games 必须是对象", f"{section}.games"))
            return
        for game_id, game in games.items():
            if not isinstance(game, dict):
                issues.append(ValidationIssue("error", "游戏发现配置必须是对象", f"{section}.games.{game_id}"))
                continue
            if include_uid and game.get("official_uid") not in (None, ""):
                try:
                    if int(game["official_uid"]) < 1:
                        raise ValueError
                except (TypeError, ValueError):
                    issues.append(ValidationIssue("error", "official_uid 必须是正整数", f"{section}.games.{game_id}.official_uid"))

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
        with _CONFIG_IO_LOCK:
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
        with _CONFIG_IO_LOCK:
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
