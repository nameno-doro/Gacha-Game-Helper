"""UI-neutral adapter for the legacy GitHub game-script wizard."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from config_service import ConfigService
import game_wizard


@dataclass
class RepositoryCandidate:
    repository: str
    description: str = ""
    source: str = "github"
    defaults: dict = field(default_factory=dict)
    stars: int = 0

    @property
    def label(self) -> str:
        """格式化的仓库标签，描述截断至 60 字符避免 UI 溢出。"""
        desc = self.description or ""
        if len(desc) > 60:
            desc = desc[:60] + "…"
        suffix = f" - {desc}" if desc else ""
        return f"{self.repository}  ★ {self.stars:,}{suffix}"


class OnlineImportService:
    """Reuses the mature repository scanner without creating a Tk dialog."""

    def __init__(self, base_dir: Path | str | None = None) -> None:
        self.base_dir = Path(base_dir or Path(__file__).resolve().parent)
        self.config = ConfigService(self.base_dir)

    def find_candidates(self, game_name: str) -> list[RepositoryCandidate]:
        registry_hits = game_wizard.search_registry(game_name)
        candidates = [
            RepositoryCandidate(item[1].get("github_repo", ""), "本地注册表推荐", "registry", item[1])
            for item in registry_hits if item[1].get("github_repo")
        ]
        if candidates:
            return sorted(candidates, key=lambda item: item.stars, reverse=True)
        candidates = [
            RepositoryCandidate(item["full_name"], item.get("description") or "", "github", {}, int(item.get("stars", 0) or 0))
            for item in game_wizard.search_github(game_name) if item.get("full_name")
        ]
        return sorted(candidates, key=lambda item: item.stars, reverse=True)

    def import_repository(self, game_name: str, candidate: RepositoryCandidate, log: Callable[[str], None] | None = None) -> tuple[bool, str]:
        def write_log(message: str) -> None:
            if log:
                log(message)

        defaults = candidate.defaults or {}
        if defaults.get("release_asset_keywords"):
            repo_path, message = game_wizard.download_latest_release_asset(
                candidate.repository,
                list(defaults.get("release_asset_keywords", [])),
                write_log,
                download_mirror_templates=self.release_mirror_templates(),
            )
            if repo_path is None:
                write_log(message)
                repo_path, message = game_wizard.clone_repo_with_fallback(
                    candidate.repository,
                    self.clone_urls_for(candidate.repository),
                    write_log,
                )
        else:
            repo_path, message = game_wizard.clone_repo_with_fallback(
                candidate.repository,
                self.clone_urls_for(candidate.repository),
                write_log,
            )
        if repo_path is None:
            return False, message
        game_type = game_wizard.detect_game_type(repo_path)
        scanned = game_wizard.scan_repo_config(repo_path, game_type)
        installed, install_message = game_wizard.install_requirements(repo_path, write_log)
        if not installed:
            return False, install_message

        config = self.config.load_all()
        proposed_id = defaults.get("id") or game_wizard.generate_game_id(game_name)
        existing_index = self._find_existing_tracking_game(game_name, proposed_id, config["games"])
        if existing_index is None:
            game_id = self._unique_game_id(proposed_id, config["games"])
            daily_order = len(config["games"]) + 1
        else:
            existing = config["games"][existing_index]
            game_id = existing.get("id") or proposed_id
            daily_order = existing.get("daily_order", existing_index + 1)

        entry = {
            "id": game_id,
            "name": game_name,
            "path": str(repo_path),
            "start_type": defaults.get("start_type") or scanned.get("start_type", "auto"),
            "launch_file": defaults.get("launch_file") or scanned.get("launch_file", ""),
            "launch_args": defaults.get("launch_args") or scanned.get("launch_args", ""),
            "task_profiles": defaults.get("task_profiles") or scanned.get("task_profiles", {}),
            "default_task": defaults.get("default_task") or scanned.get("default_task", "daily"),
            "daily_order": daily_order,
            "enabled": True,
            "tracking_only": False,
            "close_game_after": defaults.get("close_game_after", scanned.get("close_game_after", False)),
            "game_process_names": defaults.get("game_process_names") or scanned.get("game_process_names", []),
            "concurrent_group": defaults.get("concurrent_group", "客户端（并行）"),
            "pre_launch": "",
            "exclusive": False,
            "github_repo": candidate.repository,
            "update_exclude": defaults.get("update_exclude", []),
            "batch_group": "",
        }
        if existing_index is None:
            config["games"].append(entry)
        else:
            config["games"][existing_index] = {**config["games"][existing_index], **entry}
        report = self.config.save_all(config)
        if not report.is_healthy:
            return False, "；".join(issue.message for issue in report.issues)
        action = "已更新" if existing_index is not None else "已导入"
        advice = self._format_import_advice(defaults)
        suffix = f"\n\n建议设置：\n{advice}" if advice else ""
        return True, f"{action} {game_name}，并完成脚本扫描和依赖安装{suffix}"

    def clone_urls_for(self, repository: str) -> list[str]:
        """Return GitHub first, then valid user-configured clone mirrors."""
        direct = f"https://github.com/{repository}.git"
        network = self.config.load_all().get("network", {})
        templates = network.get("github_clone_mirrors", []) if isinstance(network, dict) else []
        urls = [direct]
        for template in templates:
            if not isinstance(template, str):
                continue
            try:
                url = template.format(repo=repository)
            except (KeyError, ValueError):
                continue
            if url.startswith("https://") and url not in urls:
                urls.append(url)
        return urls

    def release_mirror_templates(self) -> list[str]:
        """Return configured templates for GitHub release asset downloads."""
        network = self.config.load_all().get("network", {})
        templates = network.get("github_download_mirrors", []) if isinstance(network, dict) else []
        return [template for template in templates if isinstance(template, str)]

    @staticmethod
    def _unique_game_id(proposed: str, games: list[dict]) -> str:
        existing = {item.get("id") for item in games}
        game_id = proposed or "new-game"
        base = game_id
        suffix = 2
        while game_id in existing:
            game_id = f"{base}-{suffix}"
            suffix += 1
        return game_id

    @staticmethod
    def _find_existing_tracking_game(game_name: str, proposed_id: str, games: list[dict]) -> int | None:
        for index, item in enumerate(games):
            if item.get("tracking_only") is not True:
                continue
            if item.get("id") == proposed_id or item.get("name") == game_name:
                return index
        return None

    @staticmethod
    def _format_import_advice(defaults: dict) -> str:
        advice = defaults.get("post_import_advice", [])
        if not isinstance(advice, list):
            return ""
        lines = [str(item).strip() for item in advice if str(item).strip()]
        return "\n".join(f"- {line}" for line in lines)
