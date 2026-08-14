import queue
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import process_manager
from scheduler import Scheduler, TaskRequest


class MumuLifecycleTests(unittest.TestCase):
    def test_parse_mumu_instance_keeps_cli_path(self):
        instance, cli_path = process_manager.parse_mumu_instance(
            r'D:\mumu\MuMuPlayer\nx_main\mumu-cli control -v 1 launch'
        )
        self.assertEqual(instance, 1)
        self.assertEqual(cli_path.lower(), r'd:\mumu\mumuplayer\nx_main\mumu-cli.exe')

    @patch("process_manager.time.sleep")
    @patch("process_manager.subprocess.run")
    def test_show_mumu_instance_targets_exact_index(self, run_mock, _sleep):
        run_mock.return_value = MagicMock(returncode=0)

        ok, message = process_manager._show_mumu_instance(
            2, r"D:\mumu\MuMuPlayer\nx_main\mumu-cli.exe"
        )

        self.assertTrue(ok)
        self.assertIn("2", message)
        self.assertEqual(
            run_mock.call_args.args[0],
            [
                r"D:\mumu\MuMuPlayer\nx_main\mumu-cli.exe",
                "control", "-v", "2", "show_window",
            ],
        )

    @patch("process_manager._bring_process_window_to_foreground")
    @patch("process_manager._show_mumu_instance", return_value=(False, "show failed"))
    def test_mumu_foreground_falls_back_to_mumu_window(self, show, bring_window):
        bring_window.return_value = (True, "foreground window: MuMuNxMain.exe")
        game = SimpleNamespace(
            concurrent_group="mumu模拟器（并行）",
            mumu_pre_launch=r"D:\mumu\MuMuPlayer\nx_main\mumu-cli control -v 3 launch",
            pre_launch="",
        )

        ok, message = process_manager.bring_game_or_emulator_to_foreground(game)

        self.assertTrue(ok)
        self.assertIn("MuMuNxMain.exe", message)
        show.assert_called_once_with(3, r"D:\mumu\MuMuPlayer\nx_main\mumu-cli.exe")
        bring_window.assert_called_once_with(
            process_prefixes=process_manager.MUMU_WINDOW_PROCESS_PREFIXES,
        )

    @patch("process_manager._bring_process_window_to_foreground")
    def test_desktop_foreground_uses_configured_game_processes(self, bring_window):
        bring_window.return_value = (True, "foreground window: game.exe")
        game = SimpleNamespace(
            concurrent_group="客户端（并行）",
            game_process_names=["game.exe", "launcher.exe"],
        )

        self.assertTrue(process_manager.bring_game_or_emulator_to_foreground(game)[0])
        bring_window.assert_called_once_with(["game.exe", "launcher.exe"])

    @patch("process_manager.subprocess.run")
    def test_kill_mumu_instance_uses_shutdown_and_exact_cli(self, run_mock):
        run_mock.return_value = MagicMock(returncode=0)

        result = process_manager.kill_mumu_instance(
            1, r'D:\mumu\MuMuPlayer\nx_main\mumu-cli.exe'
        )

        self.assertEqual(result, ["mumu-v1"])
        args, kwargs = run_mock.call_args
        self.assertEqual(
            args[0],
            [r'D:\mumu\MuMuPlayer\nx_main\mumu-cli.exe', "control", "-v", "1", "shutdown"],
        )
        self.assertFalse(kwargs["shell"])

    @patch("scheduler.process_manager.kill_mumu")
    @patch("scheduler.process_manager.kill_mumu_instance")
    def test_scheduler_cleanup_passes_saved_cli_path_and_falls_back(self, kill_instance, kill_all):
        scheduler = Scheduler(queue.Queue())
        scheduler._mumu_instance_refs = {1: -1}
        scheduler._mumu_instance_cli_paths = {1: r'D:\mumu\mumu-cli.exe'}
        kill_instance.return_value = []
        kill_all.return_value = ["mumuremotebackend.exe"]

        scheduler._cleanup_mumu_instances()

        kill_instance.assert_called_once_with(1, r'D:\mumu\mumu-cli.exe')
        kill_all.assert_called_once_with()
        self.assertFalse(scheduler._mumu_instance_refs)
        self.assertFalse(scheduler._mumu_instance_cli_paths)

    @patch("scheduler.process_manager.kill_mumu")
    def test_scheduler_final_cleanup_kills_all_mumu_processes(self, kill_all):
        scheduler = Scheduler(queue.Queue())
        scheduler._mumu_used = True
        kill_all.return_value = ["MuMuPlayer.exe", "MumuVMMHeadless.exe"]

        scheduler._cleanup_all_mumu_processes()

        kill_all.assert_called_once_with()
        self.assertFalse(scheduler._mumu_used)

    def test_instance_refs_include_pending_tasks_sharing_one_instance(self):
        scheduler = Scheduler(queue.Queue())
        game_a = SimpleNamespace(
            id="a", name="交错战线", concurrent_group="mumu模拟器（并行）",
            mumu_pre_launch=r"D:\mumu\MuMuPlayer\nx_main\mumu-cli control -v 0 launch",
            pre_launch="", daily_order=1,
        )
        game_b = SimpleNamespace(
            id="b", name="苍雾世界", concurrent_group="mumu模拟器（并行）",
            mumu_pre_launch=r"D:\mumu\MuMuPlayer\nx_main\mumu-cli control -v 0 launch",
            pre_launch="", daily_order=2,
        )

        self.assertTrue(scheduler._accept_tasks_locked([
            TaskRequest(game_a, "daily"), TaskRequest(game_b, "daily")
        ]))
        self.assertEqual(scheduler._mumu_instance_refs, {0: 2})


if __name__ == "__main__":
    unittest.main()
