"""平台游戏宏启动（launch_macro 两阶段串联）的单元测试。

覆盖 process_manager.launch_script 在 launch_macro 非空/为空/文件不存在时的行为，
以及 _play_launch_macro 的同步等待逻辑。用 mock 隔离 subprocess 和宏引擎。
"""
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch, MagicMock

import process_manager


@dataclass
class FakeGame:
    """测试用游戏对象，字段对齐 GameEntry。"""
    id: str = "nikke"
    name: str = "胜利女神"
    path: str = "."
    start_type: str = "auto"
    launch_file: str = "main.py"
    launch_args: str = ""
    task_profiles: dict = field(default_factory=dict)
    default_task: str = "daily"
    daily_order: int = 0
    enabled: bool = True
    tracking_only: bool = False
    close_game_after: bool = False
    game_process_names: list = field(default_factory=list)
    concurrent_group: str = "客户端（独立）"
    pre_launch: str = ""
    exclusive: bool = False
    github_repo: str = ""
    update_exclude: list = field(default_factory=list)
    batch_group: str = ""
    launch_macro: str = ""
    launch_macro_retries: int = 2
    launch_macro_retry_delay_sec: float = 3.0


class LaunchMacroTests(unittest.TestCase):
    """launch_script 的宏启动两阶段串联逻辑。"""

    def test_launch_macro_empty_skips_macro_stage(self):
        """launch_macro 为空时跳过宏播放，直接启动脚本，行为与原有一致。"""
        game = FakeGame(launch_macro="", launch_file="main.py")
        fake_proc = MagicMock()
        with patch("process_manager.find_launch_target", return_value=(Path("main.py"), "configured")), \
             patch("process_manager.subprocess.Popen", return_value=fake_proc) as popen_mock, \
             patch("process_manager._play_launch_macro") as play_mock:
            proc, msg = process_manager.launch_script(game)
        self.assertIsNotNone(proc)
        # 宏播放不应被调用
        play_mock.assert_not_called()

    def test_launch_macro_file_not_exist_returns_failure(self):
        """launch_macro 文件不存在时返回失败，不继续启动脚本。"""
        game = FakeGame(launch_macro="macros/missing/launch.macro", launch_file="main.py")
        with patch("process_manager.find_launch_target", return_value=(Path("main.py"), "configured")), \
             patch("process_manager.subprocess.Popen") as popen_mock, \
             patch("process_manager._play_launch_macro") as play_mock, \
             patch("pathlib.Path.exists", return_value=False):
            proc, msg = process_manager.launch_script(game)
        self.assertIsNone(proc)
        self.assertIn("启动宏文件不存在", msg)
        play_mock.assert_not_called()
        popen_mock.assert_not_called()

    def test_launch_macro_nonempty_plays_macro_before_script(self):
        """launch_macro 非空时先播放宏再启动脚本。"""
        game = FakeGame(launch_macro="macros/nikke/launch.macro", launch_file="main.py")
        fake_proc = MagicMock()
        with patch("process_manager.find_launch_target", return_value=(Path("main.py"), "configured")), \
             patch("process_manager.subprocess.Popen", return_value=fake_proc), \
             patch("process_manager._play_launch_macro", return_value=(True, "ok")) as play_mock, \
             patch("pathlib.Path.exists", return_value=True), \
             patch("time.sleep"):
            proc, msg = process_manager.launch_script(game)
        self.assertIsNotNone(proc)
        # 宏播放应被调用一次
        play_mock.assert_called_once()

    def test_launch_macro_play_failure_returns_failure(self):
        """宏播放失败时返回失败，不继续启动脚本。"""
        game = FakeGame(launch_macro="macros/nikke/launch.macro", launch_file="main.py", launch_macro_retries=0)
        with patch("process_manager.find_launch_target", return_value=(Path("main.py"), "configured")), \
             patch("process_manager.subprocess.Popen") as popen_mock, \
             patch("process_manager._play_launch_macro", return_value=(False, "前台校验失败")), \
             patch("pathlib.Path.exists", return_value=True):
            proc, msg = process_manager.launch_script(game)
        self.assertIsNone(proc)
        self.assertIn("启动宏播放失败", msg)
        popen_mock.assert_not_called()

    def test_launch_macro_retries_transient_failure_then_succeeds(self):
        """平台窗口瞬态失败时自动重试，并在成功后停止。"""
        game = FakeGame(launch_macro="macros/nikke/launch.macro", launch_file="main.py", pre_launch="launcher.exe")
        with patch("process_manager._play_launch_macro", side_effect=[
                (False, "等待平台窗口超时，请确认前置启动命令正确且平台能正常打开"),
                (True, "启动宏播放完成"),
             ]) as play_mock, \
             patch("process_manager.subprocess.Popen") as popen_mock, \
             patch("process_manager.time.sleep"):
            ok, msg = process_manager._play_launch_macro_with_retry(
                Path("launch.macro"), game, game.pre_launch
            )
        self.assertTrue(ok)
        self.assertIn("第 2/3 次尝试成功", msg)
        self.assertEqual(play_mock.call_count, 2)
        popen_mock.assert_called_once()

    def test_launch_macro_does_not_retry_configuration_mismatch(self):
        """分辨率/尺寸等确定性配置错误不应盲目重试。"""
        game = FakeGame(launch_macro_retries=3)
        with patch("process_manager._play_launch_macro", return_value=(
                False, "当前窗口 DPI 与录制环境不一致"
             )) as play_mock, \
             patch("process_manager.time.sleep"):
            ok, msg = process_manager._play_launch_macro_with_retry(
                Path("launch.macro"), game
            )
        self.assertFalse(ok)
        self.assertEqual(play_mock.call_count, 1)
        self.assertIn("已尝试 1/4 次", msg)


    def test_legacy_explicit_entrypoint_wins_over_recursive_maa_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "interface.json").write_text('{"task": [{"name": "Daily"}]}', encoding="utf-8")
            (root / "main.py").write_text("print('legacy')", encoding="utf-8")
            game = FakeGame(path=str(root), launch_file="main.py")
            game.folder_path = lambda: root
            fake_proc = MagicMock()
            with patch("process_manager.subprocess.Popen", return_value=fake_proc) as popen_mock:
                proc, message = process_manager.launch_script(game)

        self.assertIs(proc, fake_proc)
        self.assertIn("main.py", str(popen_mock.call_args))
        self.assertNotIn("Maa GUI", message)

    def test_user_override_wins_even_when_adapter_metadata_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "interface.json").write_text('{"task": [{"name": "Daily"}]}', encoding="utf-8")
            (root / "main.py").write_text("print('legacy override')", encoding="utf-8")
            game = FakeGame(path=str(root), launch_file="main.py")
            game.adapter_id = "maa"
            game.folder_path = lambda: root
            fake_proc = MagicMock()
            with patch("process_manager.subprocess.Popen", return_value=fake_proc) as popen_mock:
                proc, message = process_manager.launch_script(game)

        self.assertIs(proc, fake_proc)
        self.assertIn("main.py", str(popen_mock.call_args))
        self.assertNotIn("启动前检查失败", message)


class PlayLaunchMacroTests(unittest.TestCase):
    """_play_launch_macro 同步等待播放完成的逻辑。"""

    def test_play_success_returns_true(self):
        """宏播放成功完成时返回 (True, 消息)。"""
        from macro_engine.models import Macro, MacroMeta, MacroAction
        macro = Macro(MacroMeta(id="l", name="l", game_id="g"),
                      [MacroAction("key_down", 0, key=65), MacroAction("key_up", 100, key=65)])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "launch.macro"
            from macro_engine.storage import save_macro
            save_macro(macro, path)
            ok, msg = process_manager._play_launch_macro(path)
        self.assertTrue(ok)

    def test_play_invalid_file_returns_false(self):
        """宏文件损坏时返回 (False, 错误消息)。"""
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "launch.macro"
            path.write_text("not json", encoding="utf-8")
            ok, msg = process_manager._play_launch_macro(path)
        self.assertFalse(ok)
        self.assertIn("宏文件加载失败", msg)

    def test_play_waits_for_platform_window_then_succeeds(self):
        """_play_launch_macro 轮询等待 target 窗口就绪后再播放。"""
        from macro_engine.models import Macro, MacroMeta, MacroAction, WindowSignature
        macro = Macro(MacroMeta(id="l", name="l", game_id="g",
                                target=WindowSignature(process_name="launcher.exe")),
                      [MacroAction("key_down", 0, key=65), MacroAction("key_up", 100, key=65)])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "launch.macro"
            from macro_engine.storage import save_macro
            save_macro(macro, path)
            # mock WindowGuard：首次前台不匹配，第二次匹配
            call_count = {"fg": 0}
            fake_info = type("Info", (), {
                "handle": 1, "title": "Launcher", "class_name": "",
                "process_id": 1, "process_name": "launcher.exe",
                "width": 800, "height": 600, "screen_width": 1920, "screen_height": 1080,
                "dpi": 96, "window_left": 0, "window_top": 0,
            })()
            other_info = type("Info", (), {
                "handle": 2, "title": "Other", "class_name": "",
                "process_id": 2, "process_name": "other.exe",
                "width": 800, "height": 600, "screen_width": 1920, "screen_height": 1080,
                "dpi": 96, "window_left": 0, "window_top": 0,
            })()
            def fake_foreground():
                call_count["fg"] += 1
                return other_info if call_count["fg"] == 1 else fake_info
            # mock MacroPlayer 避免真实播放
            fake_player = MagicMock()
            fake_player.start.return_value = (True, "宏已开始")
            fake_player.running = False
            fake_player.error = None
            with patch("macro_engine.window_guard.WindowGuard") as GuardMock, \
                 patch("macro_engine.player.MacroPlayer", return_value=fake_player):
                guard_inst = GuardMock.return_value
                guard_inst.foreground.side_effect = fake_foreground
                guard_inst.matches.side_effect = lambda info, sig: (
                    info.process_name == "launcher.exe", "OK"
                )
                guard_inst.find_window.return_value = 0
                ok, msg = process_manager._play_launch_macro(path)
        self.assertTrue(ok)
        # 至少轮询了 2 次前台（首次不匹配 + 二次匹配）
        self.assertGreaterEqual(call_count["fg"], 2)

    def test_play_timeout_waiting_for_platform_window(self):
        """平台窗口一直未就绪时返回超时失败。"""
        from macro_engine.models import Macro, MacroMeta, MacroAction, WindowSignature
        macro = Macro(MacroMeta(id="l", name="l", game_id="g",
                                target=WindowSignature(process_name="launcher.exe")),
                      [MacroAction("key_down", 0, key=65), MacroAction("key_up", 100, key=65)])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "launch.macro"
            from macro_engine.storage import save_macro
            save_macro(macro, path)
            other_info = type("Info", (), {
                "handle": 2, "title": "Other", "class_name": "",
                "process_id": 2, "process_name": "other.exe",
                "width": 800, "height": 600, "screen_width": 1920, "screen_height": 1080,
                "dpi": 96, "window_left": 0, "window_top": 0,
            })()
            # 用计数器让 monotonic 快速超过 60 秒上限
            call_count = {"m": 0}
            def fast_monotonic():
                call_count["m"] += 1
                return call_count["m"] * 61
            with patch("macro_engine.window_guard.WindowGuard") as GuardMock, \
                 patch("time.sleep"), \
                 patch("time.monotonic", side_effect=fast_monotonic):
                guard_inst = GuardMock.return_value
                guard_inst.foreground.return_value = other_info
                guard_inst.matches.return_value = (False, "前台进程不匹配")
                guard_inst.find_window.return_value = 0
                ok, msg = process_manager._play_launch_macro(path)
        self.assertFalse(ok)
        self.assertIn("等待平台窗口超时", msg)


if __name__ == "__main__":
    unittest.main()
