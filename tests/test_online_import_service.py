import tempfile
import unittest
import json
import io
from pathlib import Path
from unittest.mock import patch

import game_wizard
from online_import_service import OnlineImportService, RepositoryCandidate


class OnlineImportServiceTests(unittest.TestCase):
    def test_unique_game_id_preserves_existing_entries(self):
        games = [{"id": "game"}, {"id": "game-2"}]
        self.assertEqual(OnlineImportService._unique_game_id("game", games), "game-3")

    def test_empty_id_uses_stable_default(self):
        self.assertEqual(OnlineImportService._unique_game_id("", []), "new-game")

    def test_clone_urls_puts_configured_mirror_after_github(self):
        with tempfile.TemporaryDirectory() as directory:
            service = OnlineImportService(Path(directory))
            urls = service.clone_urls_for("owner/project")
        self.assertEqual(urls[0], "https://github.com/owner/project.git")
        self.assertIn("https://ghfast.top/https://github.com/owner/project.git", urls)

    def test_release_download_mirrors_are_configured_separately(self):
        with tempfile.TemporaryDirectory() as directory:
            service = OnlineImportService(Path(directory))
            templates = service.release_mirror_templates()
        self.assertIn("https://ghfast.top/{url}", templates)

    def test_clone_fallback_cleans_partial_directory_before_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            auto_dir = Path(directory) / "auto_mobilegame"
            auto_dir.mkdir()
            calls = []

            class FakeProcess:
                def __init__(self, returncode):
                    self.stdout = io.StringIO("")
                    self.returncode = returncode

                def poll(self):
                    return self.returncode

                def kill(self):
                    self.returncode = -9

                def wait(self, timeout=None):
                    return self.returncode

            def fake_popen(command, **_kwargs):
                calls.append(command)
                target = Path(command[-1])
                if len(calls) == 1:
                    target.mkdir()
                    return FakeProcess(1)
                self.assertFalse(target.exists())
                target.mkdir()
                return FakeProcess(0)

            with patch.object(game_wizard, "AUTO_MOBILEGAME_DIR", auto_dir), patch.object(game_wizard.subprocess, "Popen", side_effect=fake_popen):
                repo_path, message = game_wizard.clone_repo_with_fallback(
                    "owner/project",
                    ["https://github.com/owner/project.git", "https://mirror.example/owner/project.git"],
                )

            self.assertEqual(repo_path, auto_dir / "project")
            self.assertEqual(message, "Clone completed")
            self.assertEqual(len(calls), 2)

    def test_registry_hit_returns_xingta_candidate(self):
        candidates = OnlineImportService().find_candidates("星塔旅人")
        self.assertGreaterEqual(len(candidates), 1)
        self.assertEqual(candidates[0].repository, "MaaStellaSora/MaaStellaSora")
        self.assertEqual(candidates[0].source, "registry")
        self.assertEqual(candidates[0].defaults["launch_file"], "MFAAvalonia.exe")
        self.assertIn("release_asset_keywords", candidates[0].defaults)
        self.assertIn("post_import_advice", candidates[0].defaults)

    def test_registry_contains_runtime_aware_profiles_for_target_games(self):
        expected = {
            "原神": ("genshin", True, ".7z"),
            "星穹铁道": ("starrail", False, ".7z"),
            "绝区零": ("zzz", True, ".zip"),
            "碧蓝航线": ("azurlane", True, ".7z"),
        }
        for name, (game_id, release_only, extension) in expected.items():
            candidates = OnlineImportService().find_candidates(name)
            self.assertTrue(candidates, name)
            defaults = candidates[0].defaults
            self.assertEqual(defaults["id"], game_id)
            self.assertEqual(defaults["release_only"], release_only)
            self.assertIn(extension, defaults["release_extensions"])

    def test_import_upgrades_stale_entry_and_seeds_discovery_profiles(self):
        with tempfile.TemporaryDirectory() as directory:
            base_dir = Path(directory)
            repo_path = base_dir / "auto_mobilegame" / "better-genshin-impact"
            repo_path.mkdir(parents=True)
            (repo_path / "BetterGI.exe").write_text("", encoding="utf-8")
            config_dir = base_dir / "config"
            config_dir.mkdir()
            (config_dir / "games.json").write_text(
                json.dumps([{
                    "id": "new-game",
                    "name": "原神",
                    "path": "C:/old/source",
                    "daily_order": 4,
                    "enabled": True,
                    "tracking_only": False,
                }], ensure_ascii=False),
                encoding="utf-8",
            )
            service = OnlineImportService(base_dir)
            candidate = RepositoryCandidate(
                "babalae/better-genshin-impact",
                defaults={
                    "id": "genshin",
                    "bili_uid": 401742377,
                    "bili_aliases": ["原神", "Genshin Impact"],
                    "launch_file": "BetterGI.exe",
                    "start_type": "gui",
                    "task_profiles": {"daily": ""},
                },
            )

            with patch.object(game_wizard, "clone_repo_with_fallback", return_value=(repo_path, "ok")), \
                    patch.object(game_wizard, "install_requirements", return_value=(True, "ok")):
                ok, message = service.import_repository("原神", candidate)

            self.assertTrue(ok, message)
            config = service.config.load_all()
            self.assertEqual(len(config["games"]), 1)
            self.assertEqual(config["games"][0]["id"], "genshin")
            self.assertEqual(config["games"][0]["launch_file"], "BetterGI.exe")
            self.assertEqual(config["bili"]["games"]["genshin"]["uid"], 401742377)
            self.assertEqual(config["bili_codes"]["games"]["genshin"]["official_uid"], 401742377)
            self.assertIn("Genshin Impact", config["bili_guides"]["games"]["genshin"]["game_aliases"])

    def test_import_repository_upgrades_existing_tracking_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            base_dir = Path(directory)
            repo_path = base_dir / "auto_mobilegame" / "MaaStellaSora"
            repo_path.mkdir(parents=True)
            (repo_path / "interface.json").write_text('{"task": [{"name": "Daily"}]}', encoding="utf-8")
            config_dir = base_dir / "config"
            config_dir.mkdir()
            (config_dir / "games.json").write_text(
                json.dumps([
                    {
                        "id": "xingta",
                        "name": "星塔旅人",
                        "path": "C:/dummy/xingta",
                        "daily_order": 3,
                        "enabled": False,
                        "tracking_only": True
                    }
                ], ensure_ascii=False),
                encoding="utf-8",
            )
            service = OnlineImportService(base_dir)

            with patch.object(game_wizard, "clone_repo_with_fallback", return_value=(repo_path, "ok")), \
                    patch.object(game_wizard, "install_requirements", return_value=(True, "ok")):
                ok, message = service.import_repository(
                    "星塔旅人",
                    RepositoryCandidate(
                        "MaaStellaSora/MaaStellaSora",
                        source="registry",
                        defaults={
                            "id": "xingta",
                            "start_type": "gui",
                            "launch_file": "MFAAvalonia.exe",
                            "concurrent_group": "客户端（独立）",
                            "post_import_advice": ["确认启动后操作"],
                        },
                    ),
                )

            self.assertTrue(ok, message)
            self.assertIn("建议设置", message)
            self.assertIn("确认启动后操作", message)
            games = json.loads((config_dir / "games.json").read_text(encoding="utf-8"))
            self.assertEqual(len(games), 1)
            self.assertFalse(games[0]["tracking_only"])
            self.assertTrue(games[0]["enabled"])
            self.assertEqual(games[0]["launch_file"], "")
            self.assertEqual(games[0]["adapter_id"], "maa")
            self.assertEqual(games[0]["task_mode"], "unavailable")
            self.assertEqual(games[0]["daily_order"], 3)

    def test_registry_import_prefers_release_asset(self):
        with tempfile.TemporaryDirectory() as directory:
            base_dir = Path(directory)
            repo_path = base_dir / "auto_mobilegame" / "MaaStellaSora"
            repo_path.mkdir(parents=True)
            (repo_path / "MFAAvalonia.exe").write_text("", encoding="utf-8")
            service = OnlineImportService(base_dir)

            with patch.object(game_wizard, "download_latest_release_asset", return_value=(repo_path, "ok")) as download, \
                    patch.object(game_wizard, "clone_repo_with_fallback") as clone, \
                    patch.object(game_wizard, "install_requirements", return_value=(True, "ok")):
                ok, message = service.import_repository(
                    "星塔旅人",
                    RepositoryCandidate(
                        "MaaStellaSora/MaaStellaSora",
                        source="registry",
                        defaults={
                            "id": "xingta",
                            "release_asset_keywords": ["maastellasora", "win", "x86_64"],
                            "launch_file": "MFAAvalonia.exe",
                        },
                    ),
                )

            self.assertTrue(ok, message)
            download.assert_called_once()
            clone.assert_not_called()
