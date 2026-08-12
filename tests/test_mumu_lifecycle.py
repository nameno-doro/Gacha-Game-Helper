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
