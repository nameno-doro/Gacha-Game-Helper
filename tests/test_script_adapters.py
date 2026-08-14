import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import game_wizard
import script_adapters


class ScriptAdapterTests(unittest.TestCase):
    def test_nested_maa_agent_is_not_a_python_entrypoint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "assets").mkdir()
            (root / "agent").mkdir()
            (root / "assets" / "interface.json").write_text(
                json.dumps({"task": [{"name": "Daily"}, {"entry": "Battle"}]}),
                encoding="utf-8",
            )
            (root / "agent" / "main.py").write_text(
                "from maa.agent.agent_server import AgentServer\nsocket_id = sys.argv[-1]\n",
                encoding="utf-8",
            )
            result = script_adapters.probe_project(root)

        self.assertEqual(result.adapter_id, "maa")
        self.assertEqual(result.interface_path, "assets/interface.json")
        self.assertEqual(set(result.task_profiles), {"Daily", "Battle"})
        self.assertEqual(result.entrypoint, "")
        self.assertIn("不能直接作为独立脚本启动", "；".join(result.warnings))
        self.assertFalse(script_adapters.preflight_project(root, result).ok)

    def test_maa_host_builds_detached_gui_spec(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "interface.json").write_text('{"task": [{"name": "Daily"}]}', encoding="utf-8")
            (root / "MFAAvalonia.exe").write_text("", encoding="utf-8")
            game = SimpleNamespace(
                path=str(root), launch_file="MFAAvalonia.exe", host_entrypoint="",
                task_profiles={"Daily": "--task Daily"}, launch_args="--task Daily", adapter_id="maa",
                runtime_spec={}, default_task="Daily",
            )
            spec = script_adapters.build_launch_spec(game, "Daily")

        self.assertTrue(spec.ready)
        self.assertEqual(spec.wait_mode, "detached_gui")
        self.assertTrue(spec.program.casefold().endswith("mfaavalonia.exe"))
        self.assertEqual(spec.arguments, [])

    def test_ok_script_does_not_invent_default_task_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "main.py").write_text(
                "import argparse\np=argparse.ArgumentParser()\np.add_argument('--task')\n",
                encoding="utf-8",
            )
            result = script_adapters.probe_project(root)

        self.assertEqual(result.adapter_id, "ok-script")
        self.assertEqual(result.entrypoint, "main.py")
        self.assertEqual(result.task_profiles, {})
        self.assertEqual(result.default_task, "")

    def test_project_task_map_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "main.py").write_text("print('ok')", encoding="utf-8")
            (root / "config.py").write_text(
                "TASK_NAMES = {'daily': '-t 1 -e', 'battle': '-t 6 -e'}\n",
                encoding="utf-8",
            )
            result = script_adapters.probe_project(root)

        self.assertEqual(result.adapter_id, "ok-script")
        self.assertEqual(result.task_profiles["battle"], "-t 6 -e")
        self.assertEqual(result.default_task, "daily")

    def test_import_advice_covers_ok_script_lifecycle_without_editing_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            main = root / "main.py"
            config = root / "config.py"
            main.write_text("print('ok')", encoding="utf-8")
            config.write_text(
                "TASK_NAMES = {'daily': '-t 1 -e'}\n",
                encoding="utf-8",
            )
            before = (main.read_bytes(), config.read_bytes())
            result = script_adapters.probe_project(root)
            advice = script_adapters.project_integration_advice(root, result)

        self.assertTrue(any("启动时自动运行任务" in item for item in advice))
        self.assertTrue(any("完成后自动退出" in item for item in advice))
        self.assertEqual(before[0], b"print('ok')")
        self.assertIn(b"TASK_NAMES", before[1])

    def test_import_advice_is_empty_for_an_unrecognized_empty_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = script_adapters.probe_project(root)

        self.assertEqual(script_adapters.project_integration_advice(root, result), [])

    def test_dotnet_release_is_detected_without_installing_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "SRA.exe").write_text("", encoding="utf-8")
            (root / "SRA.runtimeconfig.json").write_text(
                json.dumps({"runtimeOptions": {"framework": {"name": "Microsoft.WindowsDesktop.App", "version": "10.0.0"}}}),
                encoding="utf-8",
            )
            result = script_adapters.probe_project(root)

        self.assertEqual(result.adapter_id, "standalone-exe")
        self.assertEqual(result.runtime.kind, "dotnet")
        self.assertEqual(result.runtime.minimum_version, "10.0.0")

    def test_dotnet_preflight_checks_minimum_version(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "SRA.exe").write_bytes(b"")
            (root / "SRA.runtimeconfig.json").write_text(json.dumps({
                "runtimeOptions": {
                    "framework": {
                        "name": "Microsoft.WindowsDesktop.App",
                        "version": "10.0.0",
                    }
                }
            }), encoding="utf-8")
            probe = script_adapters.probe_project(root)
            with patch("script_adapters.shutil.which", return_value="dotnet"), patch(
                "script_adapters.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=0,
                    stdout="Microsoft.WindowsDesktop.App 8.0.0 [C:/dotnet]",
                ),
            ):
                report = script_adapters.preflight_project(root, probe)
            self.assertFalse(report.ok)
            self.assertIn("10.0.0", report.status)

    def test_embedded_python_runtime_is_selected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "python").mkdir()
            (root / "python" / "python.exe").write_text("", encoding="utf-8")
            (root / "Alas.exe").write_text("", encoding="utf-8")
            result = script_adapters.probe_project(root)

        self.assertEqual(result.adapter_id, "embedded-runtime")
        self.assertEqual(result.runtime.kind, "bundled-python")
        self.assertEqual(result.dependency_policy, "skip")

    def test_pyappify_launcher_requires_embedded_app_installation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "data" / "apps" / "ok-gi").mkdir(parents=True)
            (root / "ok-gi.exe").write_bytes(b"")
            (root / "data" / "apps" / "ok-gi" / "app.json").write_text(
                json.dumps({"installed": False, "profiles": [{"main_script": "main.py"}]}),
                encoding="utf-8",
            )
            result = script_adapters.probe_project(root)
            report = script_adapters.preflight_project(root, result)

        self.assertEqual(result.adapter_id, "standalone-exe")
        self.assertEqual(result.managed_app_state, "not-installed")
        self.assertFalse(report.ok)
        self.assertEqual(report.status, "需要安装内置应用")

    def test_release_asset_selection_prefers_windows_x64_and_excludes_source(self):
        release = {
            "assets": [
                {"name": "project-source.zip"},
                {"name": "project-linux-x86_64.zip"},
                {"name": "project-win-x86_64.zip"},
            ]
        }
        selected = game_wizard._select_release_asset(release, ["project"], [".zip"])
        self.assertEqual(selected["name"], "project-win-x86_64.zip")

    def test_7z_bcj2_falls_back_to_native_7z(self):
        class UnsupportedPy7zr:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                raise RuntimeError("BCJ2 filter is not supported by py7zr")

            def __exit__(self, *args):
                return False

        fake_py7zr = SimpleNamespace(SevenZipFile=UnsupportedPy7zr)
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            return SimpleNamespace(
                returncode=0,
                stdout="Path = archive\nType = 7z\n----------\nPath = safe.txt\n",
                stderr="",
            )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "archive.7z"
            target = root / "out"
            archive.write_bytes(b"placeholder")
            target.mkdir()
            with patch.dict(sys.modules, {"py7zr": fake_py7zr}), patch(
                "game_wizard.shutil.which", return_value="7z.exe"
            ), patch("game_wizard.subprocess.run", side_effect=fake_run):
                game_wizard._extract_7z_safely(archive, target)

        self.assertEqual([command[1] for command in calls], ["l", "t", "x"])
        self.assertTrue(all(command[0] == "7z.exe" for command in calls))


if __name__ == "__main__":
    unittest.main()
