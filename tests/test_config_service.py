import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from config_service import ConfigService


class ConfigServiceTests(unittest.TestCase):
    def test_default_config_can_be_saved_and_loaded(self):
        with tempfile.TemporaryDirectory() as directory:
            service = ConfigService(directory)
            report = service.save_all(service.defaults())
            self.assertTrue(report.is_healthy)
            self.assertEqual(service.load_all()["games"], [])
            self.assertTrue((Path(directory) / "config" / "scheduler.json").exists())

    def test_ai_analysis_is_opt_in_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(ConfigService(directory).defaults()["scheduler"]["ai_enabled"])

    def test_close_behavior_defaults_to_tray(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(ConfigService(directory).defaults()["state"]["close_behavior"], "tray")

    def test_game_timeout_override_is_optional_and_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            service = ConfigService(directory)
            config = service.defaults()
            config["games"] = [{"id": "game", "name": "测试", "path": "x", "timeout_minutes": 3}]
            self.assertTrue(service.validate(config).is_healthy)
            config["games"][0]["timeout_minutes"] = 0
            self.assertTrue(service.validate(config).is_healthy)
            config["games"][0]["timeout_minutes"] = 1441
            self.assertFalse(service.validate(config).is_healthy)
            config["games"][0]["timeout_minutes"] = None
            self.assertTrue(service.validate(config).is_healthy)

    def test_launch_macro_retry_settings_are_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            service = ConfigService(directory)
            config = service.defaults()
            config["games"] = [{"id": "game", "name": "测试", "path": "x"}]
            self.assertTrue(service.validate(config).is_healthy)
            config["games"][0]["launch_macro_retries"] = 6
            self.assertFalse(service.validate(config).is_healthy)
            config["games"][0]["launch_macro_retries"] = 2
            config["games"][0]["launch_macro_retry_delay_sec"] = 61
            self.assertFalse(service.validate(config).is_healthy)

    def test_invalid_json_is_quarantined(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config"
            config.mkdir()
            (config / "games.json").write_text("{ invalid", encoding="utf-8")
            service = ConfigService(root)
            self.assertEqual(service.load_games(), [])
            self.assertFalse((config / "games.json").exists())
            self.assertTrue(list((config / "backups" / "invalid").glob("games-*.json")))

    def test_duplicate_game_id_blocks_save(self):
        with tempfile.TemporaryDirectory() as directory:
            service = ConfigService(directory)
            config = service.defaults()
            config["games"] = [{"id": "same", "name": "A", "path": "a"}, {"id": "same", "name": "B", "path": "b"}]
            report = service.save_all(config)
            self.assertFalse(report.is_healthy)
            self.assertTrue(any("重复" in issue.message for issue in report.issues))

    def test_legacy_ai_key_is_migrated_out_of_json(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config"
            config.mkdir()
            (config / "scheduler.json").write_text(json.dumps({"ai_api_key": "secret", "timeout_minutes": 10}), encoding="utf-8")
            with patch("credential_store.CredentialStore.set_secret") as set_secret:
                loaded = ConfigService(root).load_all()
            self.assertNotIn("ai_api_key", loaded["scheduler"])
            set_secret.assert_called_once_with("deepseek_api_key", "secret")
            stored = json.loads((config / "scheduler.json").read_text(encoding="utf-8"))
            self.assertNotIn("ai_api_key", stored)

    def test_invalid_schedule_time_blocks_save(self):
        with tempfile.TemporaryDirectory() as directory:
            service = ConfigService(directory)
            config = service.defaults()
            config["scheduler"]["schedule_time"] = "25:99"
            report = service.save_all(config)
            self.assertFalse(report.is_healthy)
            self.assertTrue(any(issue.path == "scheduler.schedule_time" for issue in report.issues))
