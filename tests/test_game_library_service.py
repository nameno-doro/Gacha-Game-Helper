import tempfile
import unittest
from pathlib import Path

from game_library_service import GameLibraryService


class GameLibraryServiceTests(unittest.TestCase):
    def make_service(self):
        directory = tempfile.TemporaryDirectory()
        service = GameLibraryService(Path(directory.name))
        config = service.config.defaults()
        config["games"] = [
            {"id": "first", "name": "First", "path": "a", "daily_order": 1, "task_profiles": {"daily": ""}, "default_task": "daily"},
            {"id": "second", "name": "Second", "path": "b", "daily_order": 2, "task_profiles": {"weekly": ""}, "default_task": "weekly"},
        ]
        service.config.save_all(config)
        return directory, service

    def test_checked_ids_are_persisted(self):
        directory, service = self.make_service()
        with directory:
            service.set_checked("first", True)
            self.assertEqual(service.checked_ids(), {"first"})

    def test_move_and_delete_update_config_only(self):
        directory, service = self.make_service()
        with directory:
            self.assertTrue(service.move_game("second", -1))
            self.assertEqual(service.config.load_all()["games"][0]["id"], "second")
            self.assertTrue(service.delete_game("first"))
            self.assertEqual([item["id"] for item in service.config.load_all()["games"]], ["second"])

    def test_unknown_task_falls_back_to_default(self):
        class Game:
            default_task = "daily"
            task_profiles = {"daily": ""}

        self.assertEqual(GameLibraryService.resolve_task(Game(), "weekly"), ("daily", True))
