import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import process_manager
import load_monitor


class ProxyLifecycleTests(unittest.TestCase):
    def test_disabled_does_nothing(self):
        lifecycle = process_manager.ProxyLifecycle(SimpleNamespace(proxy_enabled=False))
        self.assertEqual(lifecycle.start(), (True, ""))

    def test_start_and_stop_use_user_commands_once(self):
        game = SimpleNamespace(
            proxy_enabled=True,
            proxy_start_command="proxy.exe --start",
            proxy_stop_command="proxy.exe --stop",
        )
        with patch.object(process_manager.subprocess, "Popen") as popen, \
             patch.object(process_manager.subprocess, "run") as run:
            lifecycle = process_manager.ProxyLifecycle(game)
            self.assertEqual(lifecycle.start(), (True, "代理已开启"))
            lifecycle.stop()
            lifecycle.stop()
            popen.assert_called_once()
            run.assert_called_once_with(
                "proxy.exe --stop", shell=True, check=False, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

    def test_enabled_without_start_command_allows_gui_macro_path(self):
        lifecycle = process_manager.ProxyLifecycle(SimpleNamespace(proxy_enabled=True))
        self.assertEqual(lifecycle.start(), (True, "等待前置启动/启动宏完成代理开启"))

    def test_global_commands_are_used_when_configured(self):
        game = SimpleNamespace(
            proxy_enabled=True,
            proxy_start_command="legacy-start",
            proxy_stop_command="legacy-stop",
        )
        with patch.object(load_monitor, "get_scheduler_config", return_value={
            "proxy_start_command": "global-start",
            "proxy_stop_command": "global-stop",
        }), patch.object(process_manager.subprocess, "Popen") as popen, \
             patch.object(process_manager.subprocess, "run") as run:
            lifecycle = process_manager.ProxyLifecycle(game)
            self.assertEqual(lifecycle.start(), (True, "代理已开启"))
            lifecycle.stop()
            popen.assert_called_once_with(
                "global-start", shell=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            run.assert_called_once_with(
                "global-stop", shell=True, check=False, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )


if __name__ == "__main__":
    unittest.main()
