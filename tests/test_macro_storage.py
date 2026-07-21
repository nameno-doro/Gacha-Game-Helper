import tempfile
import unittest
from pathlib import Path

from macro_engine.models import Macro, MacroAction, MacroMeta, WindowSignature
from macro_engine.storage import MacroFormatError, load_macro, macro_from_dict, save_macro
from macro_service import MacroService


class MacroStorageTests(unittest.TestCase):
    def sample(self):
        return Macro(
            MacroMeta(id="daily", name="日常", game_id="game", target=WindowSignature(title_pattern="Game", process_name="game.exe")),
            [MacroAction("key_down", 0, key=65), MacroAction("key_up", 100, key=65)],
        )

    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "daily.macro"
            save_macro(self.sample(), path)
            loaded = load_macro(path)
            self.assertEqual(loaded.meta.id, "daily")
            self.assertEqual(loaded.duration_ms, 100)

    def test_unreleased_key_is_rejected(self):
        macro = Macro(MacroMeta(id="bad", name="bad", game_id="game"), [MacroAction("key_down", 0, key=65)])
        self.assertTrue(macro.validate())

    def test_legacy_macro_requires_binding(self):
        legacy = {"version": 1, "name": "old", "target_window_title": "Game", "actions": [{"type": "key_down", "time_ms": 0, "key": 65}, {"type": "key_up", "time_ms": 5, "key": 65}]}
        with self.assertRaises(MacroFormatError):
            macro_from_dict(legacy)

    def test_scheduled_macros_follow_per_game_sequence(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MacroService(Path(directory))
            config = service.config.defaults()
            config["macros"]["macros"] = [
                {"id": "later", "game_id": "game", "name": "Later", "file": "later.macro", "enabled": True, "schedule_enabled": True, "sequence_order": 2},
                {"id": "first", "game_id": "game", "name": "First", "file": "first.macro", "enabled": True, "schedule_enabled": True, "sequence_order": 1},
            ]
            self.assertTrue(service.config.save_all(config).is_healthy)
            game = object()
            tasks = service.scheduled_task_requests({"game": game})
        self.assertEqual([task.task_id for task in tasks], ["first", "later"])

    def test_delete_macro_removes_index_and_file(self):
        """delete_macro 从配置索引移除条目并删除 .macro 文件。"""
        with tempfile.TemporaryDirectory() as directory:
            service = MacroService(Path(directory))
            macro = self.sample()
            path = service.save(macro)
            self.assertTrue(path.exists())
            # 确认已写入索引
            self.assertEqual(len(service.config.load_all()["macros"]["macros"]), 1)
            # 删除
            deleted = service.delete_macro(macro.meta.id)
            self.assertTrue(deleted)
            # 索引应清空，文件应删除
            self.assertEqual(len(service.config.load_all()["macros"]["macros"]), 0)
            self.assertFalse(path.exists())

    def test_delete_macro_unknown_id_returns_false(self):
        """delete_macro 对不存在的宏 ID 返回 False。"""
        with tempfile.TemporaryDirectory() as directory:
            service = MacroService(Path(directory))
            self.assertFalse(service.delete_macro("nonexistent"))
