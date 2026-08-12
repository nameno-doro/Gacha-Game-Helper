"""UI-neutral adapter for the legacy GitHub game-script wizard."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from config_service import ConfigService
import game_wizard
import script_adapters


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
        release_installed = False
        if defaults.get("release_asset_keywords"):
            write_log("在线导入阶段：搜索 Release")
            repo_path, message = game_wizard.download_latest_release_asset(
                candidate.repository,
                list(defaults.get("release_asset_keywords", [])),
                write_log,
                download_mirror_templates=self.release_mirror_templates(),
                release_extensions=defaults.get("release_extensions"),
            )
            release_installed = repo_path is not None and not (repo_path / ".git").exists()
            if repo_path is None:
                write_log(message)
                source_allowed = defaults.get("source_allowed", not defaults.get("release_only", False))
                if not source_allowed:
                    return False, f"官方发布包下载失败，已跳过源码回退：{message}"
                write_log("在线导入阶段：Release 不可用，回退源码")
                repo_path, message = game_wizard.clone_repo_with_fallback(
                    candidate.repository,
                    self.clone_urls_for(candidate.repository),
                    write_log,
                )
        else:
            write_log("在线导入阶段：下载源码")
            repo_path, message = game_wizard.clone_repo_with_fallback(
                candidate.repository,
                self.clone_urls_for(candidate.repository),
                write_log,
            )
        if repo_path is None:
            return False, f"源码下载失败：{message}"
        write_log("在线导入阶段：扫描入口和运行时")
        probe = script_adapters.probe_project(repo_path, defaults)
        game_type = probe.legacy_game_type or game_wizard.detect_game_type(repo_path)
        scanned = game_wizard.scan_repo_config(repo_path, game_type)
        # The adapter result is authoritative for nested layouts such as
        # assets/interface.json + agent/main.py.  The old scanner remains a
        # fallback for legacy formats.
        scanned.update(probe.to_config())
        scanned["start_type"] = "gui" if probe.adapter_id == "maa" or probe.task_mode == "gui" else scanned.get("start_type", "auto")
        install_policy = str(defaults.get("dependency_policy") or scanned.get("dependency_policy") or "auto")
        should_skip_dependencies = bool(
            release_installed
            and (
                defaults.get("skip_dependency_install", False)
                or install_policy == "skip"
                or probe.adapter_id in {"standalone-exe", "embedded-runtime"}
            )
        )
        if should_skip_dependencies:
            install_message = "已使用官方发布包，跳过源码依赖安装"
            write_log(install_message)
        else:
            write_log("在线导入阶段：安装项目依赖")
            runtime = probe.runtime.executable if probe.runtime.kind in {"bundled-python", "project-venv"} else None
            installed, install_message = game_wizard.install_requirements(repo_path, write_log, runtime)
            if not installed:
                return False, f"依赖安装失败：{install_message}"

        write_log("在线导入阶段：检查运行时")
        preflight = script_adapters.preflight_project(repo_path, probe)
        integration_advice = script_adapters.project_integration_advice(repo_path, probe)
        if preflight.messages:
            for warning in preflight.messages:
                write_log(f"运行前检查：{warning}")

        write_log("在线导入阶段：生成启动配置")
        config = self.config.load_all()
        proposed_id = defaults.get("id") or game_wizard.generate_game_id(game_name)
        existing_index = self._find_existing_tracking_game(game_name, proposed_id, config["games"])
        previous_game_id = ""
        if existing_index is None:
            game_id = self._unique_game_id(proposed_id, config["games"])
            daily_order = len(config["games"]) + 1
        else:
            existing = config["games"][existing_index]
            existing_id = str(existing.get("id", "")).strip()
            previous_game_id = existing_id
            same_repository = existing.get("github_repo") == candidate.repository
            generated_id = existing_id.startswith("new-game")
            occupied_ids = {
                str(item.get("id", ""))
                for index, item in enumerate(config["games"])
                if index != existing_index
            }
            game_id = proposed_id if (generated_id or same_repository) and proposed_id not in occupied_ids else (existing_id or proposed_id)
            daily_order = existing.get("daily_order", existing_index + 1)

        launch_file = self._resolve_launch_file(repo_path, defaults, scanned)
        host_entrypoint = str(defaults.get("host_entrypoint") or scanned.get("host_entrypoint", "")).strip()
        release_probe_authoritative = release_installed and probe.adapter_id in {
            "maa", "ok-script", "python", "standalone-exe", "embedded-runtime"
        }
        adapter_id = str(
            probe.adapter_id if release_probe_authoritative else defaults.get("adapter_id") or scanned.get("adapter_id") or ""
        ).strip()
        package_kind = probe.package_kind if release_probe_authoritative else defaults.get("package_kind") or scanned.get("package_kind", "directory")
        task_mode = probe.task_mode if release_probe_authoritative else defaults.get("task_mode") or scanned.get("task_mode", "unknown")
        runtime_spec = scanned.get("runtime_spec", {}) if release_probe_authoritative else defaults.get("runtime_spec") or scanned.get("runtime_spec", {})
        entry_dependency_policy = (
            "skip"
            if release_probe_authoritative and probe.adapter_id in {"maa", "standalone-exe", "embedded-runtime"}
            else install_policy
        )
        entry = {
            "id": game_id,
            "name": game_name,
            "path": str(repo_path),
            "start_type": "gui" if release_probe_authoritative and task_mode == "gui" else defaults.get("start_type") or scanned.get("start_type", "auto"),
            "launch_file": launch_file,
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
            "adapter_id": adapter_id,
            "package_kind": package_kind,
            "host_entrypoint": host_entrypoint,
            "host_entrypoint_candidates": defaults.get("host_entrypoint_candidates") or scanned.get("host_entrypoint_candidates", []),
            "interface_path": scanned.get("interface_path", ""),
            "task_mode": task_mode,
            "runtime_spec": runtime_spec,
            "dependency_policy": entry_dependency_policy,
            "adapter_warnings": list(dict.fromkeys(
                list(defaults.get("adapter_warnings", []))
                + list(scanned.get("adapter_warnings", []))
                + preflight.messages
                + integration_advice
            )),
        }
        if existing_index is None:
            config["games"].append(entry)
        else:
            if previous_game_id and previous_game_id != game_id:
                self._migrate_game_id(config, previous_game_id, game_id)
            config["games"][existing_index] = {**config["games"][existing_index], **entry}
        self._sync_discovery_profiles(config, entry, defaults)
        report = self.config.save_all(config)
        if not report.is_healthy:
            return False, "；".join(issue.message for issue in report.issues)
        action = "已更新" if existing_index is not None else "已导入"
        advice_lines = list(defaults.get("post_import_advice", [])) if isinstance(defaults.get("post_import_advice", []), list) else []
        advice_lines.extend(preflight.messages)
        advice_lines.extend(integration_advice)
        advice = self._format_import_advice({"post_import_advice": advice_lines})
        suffix = f"\n\n建议设置：\n{advice}" if advice else ""
        status = "可运行" if preflight.ok else f"已导入，但需要配置：{preflight.status}"
        write_log("在线导入阶段：导入完成")
        return True, f"{action} {game_name}（{status}），并完成启动入口识别、依赖处理及日历/兑换码联动配置{suffix}"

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
            if item.get("id") == proposed_id:
                return index
        for index, item in enumerate(games):
            # Older online-import records used generated IDs such as
            # ``new-game``.  Matching the exact display name upgrades those
            # records in place instead of creating a duplicate stable entry.
            if item.get("name") == game_name:
                return index
        return None

    @staticmethod
    def _resolve_launch_file(repo_path: Path, defaults: dict, scanned: dict) -> str:
        """Resolve release and source entry-point names to a relative path."""
        if str(scanned.get("adapter_id", "")).strip() == "maa":
            # Maa Agent scripts are children of a host process and must never
            # become the scheduler's direct Python entry point.
            host = str(defaults.get("host_entrypoint") or scanned.get("host_entrypoint", "")).strip()
            if host:
                host_path = repo_path / host
                if host_path.is_file():
                    return str(host_path.relative_to(repo_path))
                for path in repo_path.rglob(Path(host).name):
                    if path.is_file():
                        return str(path.relative_to(repo_path))
            return ""
        preferred: list[str] = []
        explicit = str(defaults.get("launch_file", "")).strip()
        if explicit:
            preferred.append(explicit)
        candidates = defaults.get("launch_file_candidates", [])
        if isinstance(candidates, list):
            preferred.extend(str(item).strip() for item in candidates if str(item).strip())

        def existing_path(value: str) -> Path | None:
            candidate = Path(value)
            if candidate.is_absolute() and candidate.is_file():
                return candidate
            direct = repo_path / candidate
            if direct.is_file():
                return direct
            # Release archives occasionally add one product directory even
            # after flattening.  Match by filename as a final convenience.
            wanted = candidate.name.lower()
            for path in repo_path.rglob("*"):
                if path.is_file() and path.name.lower() == wanted:
                    return path
            return None

        for value in preferred:
            path = existing_path(value)
            if path:
                return str(path.relative_to(repo_path)) if path.is_relative_to(repo_path) else str(path)

        scanned_file = str(scanned.get("launch_file", "")).strip()
        if scanned_file:
            path = existing_path(scanned_file)
            if path:
                return str(path.relative_to(repo_path)) if path.is_relative_to(repo_path) else str(path)

        source_entry = str(defaults.get("source_launch_file", "")).strip()
        if source_entry:
            path = existing_path(source_entry)
            if path:
                return str(path.relative_to(repo_path)) if path.is_relative_to(repo_path) else str(path)

        return explicit or (str(candidates[0]).strip() if candidates else scanned_file)

    @staticmethod
    def _sync_discovery_profiles(config: dict, entry: dict, defaults: dict) -> None:
        """Create module profiles so imported games participate immediately."""
        game_id = str(entry.get("id", "")).strip()
        if not game_id:
            return
        aliases = defaults.get("bili_aliases", [])
        if not isinstance(aliases, list):
            aliases = []
        aliases = [str(item).strip() for item in aliases if str(item).strip()]
        name = str(entry.get("name", "")).strip()
        if name:
            aliases.insert(0, name)
        aliases = list(dict.fromkeys(aliases))

        bili = config.setdefault("bili", {})
        bili_games = bili.setdefault("games", {})
        tracker = bili_games.setdefault(game_id, {})
        tracker["name"] = name or tracker.get("name", game_id)
        if defaults.get("bili_uid") not in (None, ""):
            try:
                tracker["uid"] = int(defaults["bili_uid"])
            except (TypeError, ValueError):
                pass

        codes = config.setdefault("bili_codes", {"schema_version": 1, "global": {}, "games": {}})
        code_games = codes.setdefault("games", {})
        code_entry = code_games.setdefault(game_id, {"enabled": True})
        code_entry["enabled"] = True
        code_entry["game_aliases"] = list(dict.fromkeys(aliases + list(code_entry.get("game_aliases", []))))
        if tracker.get("uid") not in (None, ""):
            code_entry["official_uid"] = int(tracker["uid"])
        if isinstance(defaults.get("code_keywords"), list):
            code_entry["code_keywords"] = list(defaults["code_keywords"])

        guides = config.setdefault("bili_guides", {"schema_version": 1, "global": {}, "games": {}})
        guide_games = guides.setdefault("games", {})
        guide_entry = guide_games.setdefault(game_id, {"enabled": True})
        guide_entry["enabled"] = True
        guide_entry["game_aliases"] = list(dict.fromkeys(aliases + list(guide_entry.get("game_aliases", []))))
        if isinstance(defaults.get("guide_keywords"), list):
            guide_entry["guide_keywords"] = list(defaults["guide_keywords"])

    @staticmethod
    def _migrate_game_id(config: dict, old_id: str, new_id: str) -> None:
        """Move calendar/module settings when an old generated ID is upgraded."""
        bili = config.get("bili", {})
        if isinstance(bili, dict):
            for key in ("games", "events"):
                values = bili.get(key)
                if not isinstance(values, dict) or old_id not in values:
                    continue
                old_value = values.pop(old_id)
                if new_id not in values:
                    values[new_id] = old_value
                elif key == "events" and isinstance(values[new_id], dict) and isinstance(old_value, dict):
                    for list_key in ("dynamic_ids", "events"):
                        merged = list(values[new_id].get(list_key, [])) + list(old_value.get(list_key, []))
                        values[new_id][list_key] = list(dict.fromkeys(merged))

        for section in ("bili_codes", "bili_guides"):
            module = config.get(section, {})
            values = module.get("games") if isinstance(module, dict) else None
            if not isinstance(values, dict) or old_id not in values:
                continue
            old_value = values.pop(old_id)
            if new_id not in values:
                values[new_id] = old_value
            elif isinstance(values[new_id], dict) and isinstance(old_value, dict):
                values[new_id].update({key: value for key, value in old_value.items() if key not in values[new_id]})

    @staticmethod
    def _format_import_advice(defaults: dict) -> str:
        advice = defaults.get("post_import_advice", [])
        if not isinstance(advice, list):
            return ""
        lines = [str(item).strip() for item in advice if str(item).strip()]
        return "\n".join(f"- {line}" for line in lines)
