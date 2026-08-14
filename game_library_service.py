"""Game library mutations shared by the Fluent UI and tests."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from config_service import ConfigService


class GameLibraryService:
    def __init__(self, base_dir: Path | str | None = None) -> None:
        self.config = ConfigService(base_dir)

    def checked_ids(self) -> set[str]:
        state = self.config.load_all()["state"]
        return {str(item) for item in state.get("checked_game_ids", [])}

    def set_checked(self, game_id: str, checked: bool) -> None:
        config = self.config.load_all()
        ids = {str(item) for item in config["state"].get("checked_game_ids", [])}
        if checked:
            ids.add(game_id)
        else:
            ids.discard(game_id)
        config["state"]["checked_game_ids"] = sorted(ids)
        self._save(config)

    def update_game(self, game_id: str, changes: dict[str, Any]) -> None:
        config = self.config.load_all()
        game = self._find(config["games"], game_id)
        allowed = {
            "name", "path", "start_type", "launch_file", "launch_args", "task_profiles",
            "default_task", "close_game_after", "keep_pre_launch_after", "tracking_only", "game_process_names",
            "timeout_minutes",
            "concurrent_group", "pre_launch", "stop_pre_launch", "mumu_pre_launch", "exclusive", "github_repo", "update_exclude",
            "script_version", "script_latest_version", "script_version_status", "script_version_checked_at",
            "enabled", "batch_group", "launch_macro", "launch_macro_retries", "launch_macro_retry_delay_sec",
            "stop_macro", "adapter_id", "package_kind",
            "host_entrypoint", "host_entrypoint_candidates", "interface_path", "task_mode", "runtime_spec",
            "dependency_policy", "adapter_warnings",
            "proxy_enabled", "proxy_start_command", "proxy_stop_command",
        }
        for key, value in changes.items():
            if key in allowed:
                game[key] = value
        self._save(config)

    def update_version_info(self, updates: dict[str, dict[str, Any]]) -> None:
        """Persist version-check results for multiple games in one atomic save."""
        config = self.config.load_all()
        games_by_id = {str(item.get("id", "")): item for item in config["games"]}
        allowed = {
            "script_version",
            "script_latest_version",
            "script_version_status",
            "script_version_checked_at",
        }
        for game_id, values in updates.items():
            game = games_by_id.get(str(game_id))
            if game is None or not isinstance(values, dict):
                continue
            for key, value in values.items():
                if key in allowed:
                    game[key] = value
        self._save(config)

    def move_game(self, game_id: str, direction: int) -> bool:
        config = self.config.load_all()
        games = sorted(config["games"], key=lambda item: int(item.get("daily_order", 0)))
        index = next((i for i, item in enumerate(games) if item.get("id") == game_id), -1)
        target = index + direction
        if index < 0 or target < 0 or target >= len(games):
            return False
        games[index], games[target] = games[target], games[index]
        for order, game in enumerate(games, start=1):
            game["daily_order"] = order
        config["games"] = games
        self._save(config)
        return True

    def delete_game(self, game_id: str) -> bool:
        config = self.config.load_all()
        games = config["games"]
        if not any(item.get("id") == game_id for item in games):
            return False
        config["games"] = [item for item in games if item.get("id") != game_id]
        config["state"]["checked_game_ids"] = [item for item in config["state"].get("checked_game_ids", []) if item != game_id]
        config["macros"]["macros"] = [item for item in config["macros"].get("macros", []) if item.get("game_id") != game_id]
        config["bili"].get("games", {}).pop(game_id, None)
        config["bili"].get("events", {}).pop(game_id, None)
        # Discovery history is deliberately not deleted with a game.  Keep
        # the independent module entries as orphaned/disabled so users can
        # review or clean them explicitly later.
        for section in ("bili_codes", "bili_guides"):
            entry = config.get(section, {}).get("games", {}).get(game_id)
            if isinstance(entry, dict):
                entry["orphaned"] = True
                entry["enabled"] = False
        for order, game in enumerate(config["games"], start=1):
            game["daily_order"] = order
        self._save(config)
        return True

    @staticmethod
    def task_options(games: list[object]) -> list[str]:
        options = {"使用游戏默认任务"}
        for game in games:
            options.update(str(name) for name in getattr(game, "task_profiles", {}).keys() if name)
            if getattr(game, "default_task", ""):
                options.add(str(game.default_task))
        return ["使用游戏默认任务", *sorted(options - {"使用游戏默认任务"})]

    @staticmethod
    def resolve_task(game: object, requested: str) -> tuple[str, bool]:
        requested = (requested or "使用游戏默认任务").strip()
        profiles = getattr(game, "task_profiles", {}) or {}
        if requested == "使用游戏默认任务" or requested in profiles:
            return (getattr(game, "default_task", "daily") if requested == "使用游戏默认任务" else requested, False)
        return getattr(game, "default_task", "daily") or "daily", True

    @staticmethod
    def _find(games: list[dict], game_id: str) -> dict:
        game = next((item for item in games if item.get("id") == game_id), None)
        if game is None:
            raise KeyError(game_id)
        return game

    def _save(self, config: dict) -> None:
        report = self.config.save_all(config)
        if not report.is_healthy:
            raise ValueError("; ".join(issue.message for issue in report.issues))
