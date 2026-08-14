import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import process_manager
from task_runtime import ProcessTaskHandle


class TaskRuntimeTests(unittest.TestCase):
    @patch("process_manager.subprocess.run")
    @patch("process_manager._terminate_pid", side_effect=lambda pid: True)
    @patch("process_manager._snapshot_processes")
    def test_terminate_process_tree_walks_descendants(self, snapshot, terminate, _run):
        snapshot.return_value = [
            (100, 1, "python.exe"),
            (200, 100, "worker.exe"),
            (300, 200, "worker-child.exe"),
        ]

        killed = process_manager.terminate_process_tree(100)

        self.assertEqual(terminate.call_args_list[0].args[0], 300)
        self.assertEqual(terminate.call_args_list[-1].args[0], 100)
        self.assertIn("worker-child.exe", killed)

    def test_gui_handle_waits_for_real_process_exit(self):
        process = MagicMock()
        process.poll.side_effect = [None, None, 0]
        process._codex_started_at = None
        game = SimpleNamespace(
            task_mode="gui",
            adapter_id="",
            start_type="gui",
            launch_file="MFAAvalonia.exe",
            proxy_enabled=False,
            proxy_start_command="",
            proxy_stop_command="",
        )
        with patch("task_runtime.process_manager.launch_script", return_value=(process, "started")):
            handle = ProcessTaskHandle(game, "daily")
            started, _ = handle.start()

        self.assertTrue(started)
        self.assertTrue(handle.detached)
        self.assertIsNone(handle.poll())
        self.assertIsNone(handle.poll())
        self.assertEqual(handle.poll(), 0)

    def test_gui_handle_can_be_terminated_when_scheduler_stops(self):
        process = MagicMock()
        process.poll.return_value = None
        game = SimpleNamespace(
            task_mode="gui",
            adapter_id="",
            start_type="gui",
            launch_file="MFAAvalonia.exe",
            proxy_enabled=False,
            proxy_start_command="",
            proxy_stop_command="",
        )
        with patch("task_runtime.process_manager.launch_script", return_value=(process, "started")):
            handle = ProcessTaskHandle(game, "daily")
            handle.start()
            handle.terminate()

        process.terminate.assert_called_once_with()

    def test_manual_runtime_can_override_mumu_pre_launch(self):
        process = MagicMock()
        game = SimpleNamespace(
            task_mode="",
            adapter_id="",
            start_type="auto",
            launch_file="main.py",
            pre_launch="",
            mumu_pre_launch="mumu-cli.exe -v 0",
            proxy_enabled=False,
            proxy_start_command="",
            proxy_stop_command="",
        )
        with patch("task_runtime.process_manager.launch_script", return_value=(process, "started")) as launch:
            handle = ProcessTaskHandle(
                game,
                "daily",
                pre_launch_override=game.mumu_pre_launch,
            )
            started, _ = handle.start()

        self.assertTrue(started)
        self.assertEqual(
            launch.call_args.kwargs["pre_launch_override"],
            "mumu-cli.exe -v 0",
        )


if __name__ == "__main__":
    unittest.main()
