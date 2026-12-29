"""宏库手动试运行通道（ManualMacroRunner）的单元测试。

重点覆盖两件事：
1. 回放控制链路正确：启动失败/成功、暂停与继续、用户停止、终态汇总，
   以及真实 MacroTaskHandle 的参数接线；
2. 关键约束：宏库手动运行不再交给 Scheduler，因此不会携带调度器的收尾清理
   （不关游戏进程、不关模拟器实例、不执行 stop_pre_launch/stop_macro），
   也就不会出现"宏跑完游戏跟着被结束"的问题。
"""
import ast
import inspect
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import manual_macro_runner
from macro_engine.models import Macro, MacroAction, MacroMeta, WindowSignature
from macro_engine.storage import save_macro
from manual_macro_runner import ManualMacroRunner


class FakePlayer:
    """假 MacroPlayer：只记录调用，不发送真实键鼠输入。"""

    def __init__(self) -> None:
        self.running = False
        self.paused = False
        self.completed = False
        self.error = None
        self.start_args = None
        self.stop_calls: list[str] = []

    def start(self, macro, loop_count=1, speed=1.0, start_pos=None):
        self.start_args = (macro, loop_count, speed, start_pos)
        self.running = True
        return True, "宏已开始"

    def pause(self) -> None:
        self.paused = True

    def resume(self) -> None:
        self.paused = False

    def stop(self, reason: str = "用户停止") -> None:
        self.stop_calls.append(reason)
        self.error = reason
        self.running = False


class FakeHandle:
    """假 MacroTaskHandle：可指定"还要轮询几次才结束"和最终退出码。"""

    def __init__(self, polls_before_done: int = 1, returncode: int = 0,
                 start_ok: bool = True, start_message: str = "宏已开始") -> None:
        self.player = FakePlayer()
        self.returncode = None
        self.error_message = None
        self.started = False
        self.terminated = 0
        self._polls_before_done = polls_before_done
        self._done_code = returncode
        self._start_ok = start_ok
        self._start_message = start_message

    def start(self):
        if not self._start_ok:
            self.returncode = 1
            self.error_message = self._start_message
            return False, self._start_message
        self.started = True
        self.player.running = True
        return True, self._start_message

    def poll(self):
        if not self.started or self.returncode is not None:
            return self.returncode
        if self._polls_before_done > 0:
            self._polls_before_done -= 1
            return None
        self.returncode = self._done_code
        self.player.running = False
        return self.returncode

    def terminate(self):
        self.terminated += 1
        self.player.stop("调度器停止")
        self.returncode = 1


class ManualMacroRunnerTests(unittest.TestCase):
    def _runner(self, handle: FakeHandle, **kwargs) -> ManualMacroRunner:
        """构造注入了假句柄的 runner，隔离真实宏引擎。"""
        return ManualMacroRunner("macros/game/demo.macro", handle_factory=lambda: handle, **kwargs)

    def test_start_failure_finishes_immediately(self):
        """启动失败（宏损坏、窗口不匹配）立即结束，不做无意义的轮询空转。"""
        handle = FakeHandle(start_ok=False, start_message="当前窗口客户区尺寸与录制环境不一致")
        runner = self._runner(handle)

        started, message = runner.start()

        self.assertFalse(started)
        self.assertIn("客户区尺寸", message)
        self.assertFalse(runner.started)
        self.assertFalse(runner.running)
        self.assertEqual(runner.result(), ("failed", "宏未启动"))

    def test_run_until_finished_returns_after_start_failure(self):
        """启动失败后调用 run_until_finished 必须立即返回，不能忙等空转。"""
        handle = FakeHandle(start_ok=False, start_message="宏 JSON 损坏")
        runner = self._runner(handle)
        runner.start()

        worker = threading.Thread(target=lambda: runner.run_until_finished(interval=0.01), daemon=True)
        worker.start()
        worker.join(2.0)

        self.assertFalse(worker.is_alive(), "启动失败后 run_until_finished 不应继续轮询")
        self.assertEqual(runner.result()[0], "failed")

    def test_successful_playback_reports_success(self):
        """回放完整跑完时终态为 success。"""
        handle = FakeHandle(polls_before_done=2, returncode=0)
        runner = self._runner(handle)

        self.assertEqual(runner.start(), (True, "宏已开始"))
        self.assertTrue(runner.running)
        runner.run_until_finished(interval=0)

        self.assertFalse(runner.running)
        self.assertEqual(runner.result(), ("success", "宏回放完成"))

    def test_incomplete_playback_reports_failure(self):
        """宏未完整跑完（返回码非 0）时报 failed，供界面提示。"""
        handle = FakeHandle(polls_before_done=1, returncode=1)
        runner = self._runner(handle)

        runner.start()
        runner.run_until_finished(interval=0)

        status, detail = runner.result()
        self.assertEqual(status, "failed")
        self.assertTrue(detail)

    def test_stop_is_reported_as_stopped(self):
        """用户停止时只停宏线程，终态为 stopped，且不产生任何进程清理。"""
        handle = FakeHandle(polls_before_done=5)
        runner = self._runner(handle)
        runner.start()
        self.assertTrue(runner.running)

        runner.stop("用户停止")

        self.assertEqual(handle.player.stop_calls, ["用户停止"])
        self.assertFalse(runner.running)
        self.assertEqual(runner.result(), ("stopped", "用户停止"))
        self.assertEqual(handle.terminated, 0)

    def test_pause_and_resume_delegate_to_player(self):
        """暂停/继续透传到 MacroPlayer，供界面按钮切换文案。"""
        handle = FakeHandle(polls_before_done=5)
        runner = self._runner(handle)
        runner.start()

        self.assertTrue(runner.pause())
        self.assertTrue(runner.paused)
        self.assertTrue(runner.resume())
        self.assertFalse(runner.paused)

    def test_playback_params_reach_real_handle(self):
        """真实 MacroTaskHandle 接线：循环次数、速度、起始坐标原样传入。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "demo.macro"
            save_macro(
                Macro(
                    MacroMeta(id="demo", name="试运行", game_id="game",
                              target=WindowSignature(title_pattern="Game")),
                    [MacroAction("key_down", 0, key=65), MacroAction("key_up", 100, key=65)],
                ),
                path,
            )
            fake_player = FakePlayer()
            with patch("macro_engine.runtime.MacroPlayer", return_value=fake_player):
                runner = ManualMacroRunner(path, loop_count=3, speed=2.0, start_pos=(10, 20))
                started, _ = runner.start()

            self.assertTrue(started)
            self.assertEqual(fake_player.start_args[1:], (3, 2.0, (10, 20)))

    def test_missing_macro_file_fails_without_exception(self):
        """宏文件缺失时返回失败原因而不是抛异常，界面可安全展示。"""
        runner = ManualMacroRunner(Path("macros/missing/demo.macro"))

        started, message = runner.start()

        self.assertFalse(started)
        self.assertTrue(message)
        self.assertEqual(runner.result()[0], "failed")

    def test_module_never_imports_cleanup_dependencies(self):
        """护栏：手动通道不得导入 process_manager / scheduler。

        一旦有人往这里补"收尾清理"，宏库手动运行就会再次关掉游戏/模拟器，
        这正是本次改造要杜绝的行为。
        """
        source = inspect.getsource(manual_macro_runner)
        imported: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")

        self.assertNotIn("process_manager", imported)
        self.assertNotIn("scheduler", imported)

    def test_macro_library_run_entry_stays_off_the_scheduler(self):
        """护栏：宏库「运行选中宏」必须走独立通道，不能改回提交给调度器。"""
        source = (Path(__file__).resolve().parent.parent / "app_ui" / "main_window.py").read_text(encoding="utf-8")
        start = source.index("def run_selected_macro")
        end = source.index("def _manual_macro_playback_busy", start)
        body = source[start:end]

        self.assertIn("_start_manual_macro_playback", body)
        self.assertNotIn("_begin_run_with_power_mode", body)
        self.assertNotIn("TaskRequest(", body)


if __name__ == "__main__":
    unittest.main()
