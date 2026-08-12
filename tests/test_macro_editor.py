"""宏动作表格编辑器与录制器暂停/继续逻辑的单元测试。

编辑器对话框依赖 Qt 事件循环，这里只测它对 list[MacroAction] 的
增删改移操作逻辑（直接调用方法，不启动事件循环）。
录制器暂停/继续用 mock 时间验证时间戳连续性。
"""

import unittest
from unittest.mock import patch

from macro_engine.models import MacroAction


class EditorLogicTests(unittest.TestCase):
    """测试 MacroEditorDialog 对动作列表的增删改移逻辑。

    不启动 Qt 事件循环，仅验证操作直接作用于传入的 list[MacroAction]。
    需要 QApplication 实例才能构造 QWidget，用 QApplication.instance()
    兜底创建。
    """

    @classmethod
    def setUpClass(cls) -> None:
        # 延迟导入，避免无显示环境无法创建 QApplication
        try:
            from PySide6.QtWidgets import QApplication
            cls.app = QApplication.instance() or QApplication([])
        except Exception:
            cls.app = None

    def _make_dialog(self, actions: list[MacroAction]):
        from app_ui.macro_editor_dialog import MacroEditorDialog
        return MacroEditorDialog(actions)

    def test_add_action_appends_to_list(self) -> None:
        if self.app is None:
            self.skipTest("无 Qt 环境")
        actions = [MacroAction("key_down", 0, key=65), MacroAction("key_up", 100, key=65)]
        dialog = self._make_dialog(actions)
        dialog._add_action()
        # _add_action 追加 key_down + key_up 一对，避免未释放按键校验失败
        self.assertEqual(len(actions), 4)
        self.assertEqual(actions[-2].type, "key_down")
        self.assertEqual(actions[-1].type, "key_up")
        self.assertEqual(actions[-2].key, 65)
        self.assertEqual(actions[-1].key, 65)
        self.assertGreater(actions[-1].time_ms, actions[-2].time_ms)

    def test_delete_selected_removes_rows(self) -> None:
        if self.app is None:
            self.skipTest("无 Qt 环境")
        actions = [MacroAction("key_down", i * 100, key=65) for i in range(5)]
        dialog = self._make_dialog(actions)
        # 模拟多选第 1、3 行：用 SelectionModel 直接选中
        from PySide6.QtWidgets import QTableWidgetSelectionRange
        dialog._table.setRangeSelected(QTableWidgetSelectionRange(1, 0, 1, 5), True)
        dialog._table.setRangeSelected(QTableWidgetSelectionRange(3, 0, 3, 5), True)
        dialog._delete_selected()
        self.assertEqual(len(actions), 3)
        # 剩余应是第 0、2、4 个
        self.assertEqual([a.time_ms for a in actions], [0, 200, 400])

    def test_move_up_swaps_rows(self) -> None:
        if self.app is None:
            self.skipTest("无 Qt 环境")
        actions = [MacroAction("key_down", 0, key=65), MacroAction("mouse_down", 100, button="left")]
        dialog = self._make_dialog(actions)
        dialog._table.selectRow(1)
        dialog._move_up()
        self.assertEqual(actions[0].type, "mouse_down")
        self.assertEqual(actions[1].type, "key_down")

    def test_move_down_swaps_rows(self) -> None:
        if self.app is None:
            self.skipTest("无 Qt 环境")
        actions = [MacroAction("key_down", 0, key=65), MacroAction("mouse_down", 100, button="left")]
        dialog = self._make_dialog(actions)
        dialog._table.selectRow(0)
        dialog._move_down()
        self.assertEqual(actions[0].type, "mouse_down")
        self.assertEqual(actions[1].type, "key_down")

    def test_delete_row_by_column(self) -> None:
        if self.app is None:
            self.skipTest("无 Qt 环境")
        actions = [MacroAction("key_down", 0, key=65), MacroAction("key_up", 100, key=65)]
        dialog = self._make_dialog(actions)
        # 点击第 0 行的删除列（列索引 5）
        dialog._on_click(0, 5)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].type, "key_up")

    def test_cancel_keeps_original_list(self) -> None:
        """不调 accept（即取消）时，已做的增删改动仍作用于列表，
        因为编辑器直接操作引用。但 _add_action 等是即时生效的——
        这验证编辑器持有同一引用。"""
        if self.app is None:
            self.skipTest("无 Qt 环境")
        actions = [MacroAction("key_down", 0, key=65)]
        dialog = self._make_dialog(actions)
        # 不调用 accept，直接验证引用一致
        self.assertIs(dialog._actions, actions)

    def test_accept_converts_step_delay_to_absolute_timestamp(self) -> None:
        """accept() 将步间延迟累积回写为绝对时间戳，保证单调递增。"""
        if self.app is None:
            self.skipTest("无 Qt 环境")
        # 原始：t=0 key_down, t=100 key_up（步间延迟 0, 100）
        actions = [MacroAction("key_down", 0, key=65), MacroAction("key_up", 100, key=65)]
        dialog = self._make_dialog(actions)
        # 模拟用户把第二行的步间延迟从 100 改成 200
        dialog._table.item(1, 1).setText("200")
        dialog.accept()
        # 第一行步间延迟 0 → 绝对 0；第二行步间延迟 200 → 绝对 200
        self.assertAlmostEqual(actions[0].time_ms, 0.0, places=1)
        self.assertAlmostEqual(actions[1].time_ms, 200.0, places=1)

    def test_accept_negative_delay_clamped_to_zero(self) -> None:
        """负步间延迟被钳为 0，保证时间戳不倒退。"""
        if self.app is None:
            self.skipTest("无 Qt 环境")
        actions = [MacroAction("key_down", 0, key=65), MacroAction("key_up", 100, key=65)]
        dialog = self._make_dialog(actions)
        dialog._table.item(1, 1).setText("-50")
        dialog.accept()
        # 步间延迟 -50 → 钳为 0 → 绝对时间戳 = 0 + 0 = 0
        self.assertAlmostEqual(actions[1].time_ms, 0.0, places=1)


class RecorderPauseTests(unittest.TestCase):
    """测试 MacroRecorder 暂停/继续的时间戳连续性（mock 时间）。"""

    def test_pause_blocks_recording(self) -> None:
        from macro_engine.recorder import MacroRecorder
        recorder = MacroRecorder()
        recorder.recording = True
        recorder._start_time = 0.0
        recorder._total_paused_time = 0.0
        # 暂停
        recorder.paused = True
        recorder._pause_start_time = 0.0
        # 暂停期间记录按键应被忽略
        recorder.record_key(65, True)
        self.assertEqual(len(recorder.actions), 0)

    def test_resume_makes_timestamps_continuous(self) -> None:
        from macro_engine.recorder import MacroRecorder
        recorder = MacroRecorder()
        recorder.recording = True
        recorder.paused = False
        recorder._start_time = 0.0
        recorder._total_paused_time = 0.0
        # mock perf_counter：pause 在 t=1，resume 在 t=3。
        # pause() 内部调用一次 perf_counter；resume() 内部调用一次。
        # 提供足够的时间值，避免迭代器耗尽。
        call_count = [0]
        def fake_perf():
            call_count[0] += 1
            # pause() 是第 1 次调用 → t=1；resume() 是第 2 次 → t=3
            return 1.0 if call_count[0] == 1 else 3.0
        with patch("macro_engine.recorder.time.perf_counter", side_effect=fake_perf):
            recorder.pause()  # t=1，记录 _pause_start_time=1.0
            recorder.resume()  # t=3，累计暂停 = 3 - 1 = 2 秒
        # _total_paused_time 应为 2.0
        self.assertAlmostEqual(recorder._total_paused_time, 2.0, places=1)
        # t=4 时 _elapsed 应 = (4 - 0 - 2) * 1000 = 2000ms
        with patch("macro_engine.recorder.time.perf_counter", side_effect=lambda: 4.0):
            elapsed = recorder._elapsed()
        self.assertAlmostEqual(elapsed, 2000.0, places=1)

    def test_resume_with_sync_actions_replaces_list(self) -> None:
        from macro_engine.recorder import MacroRecorder
        recorder = MacroRecorder()
        recorder.recording = True
        recorder.paused = True
        recorder._pause_start_time = 0.0
        recorder._total_paused_time = 0.0
        original = [MacroAction("key_down", 0, key=65)]
        recorder.actions = original
        synced = [MacroAction("mouse_down", 50, button="left")]
        # resume() 内部调用一次 perf_counter 计算 _total_paused_time
        with patch("macro_engine.recorder.time.perf_counter", side_effect=lambda: 0.0):
            recorder.resume(sync_actions=synced)
        self.assertEqual(len(recorder.actions), 1)
        self.assertEqual(recorder.actions[0].type, "mouse_down")


class PlayerParamsTests(unittest.TestCase):
    """测试 MacroPlayer.start 的循环/速度参数逻辑（mock 前台校验与发送）。"""

    def test_start_accepts_loop_speed_params(self) -> None:
        from macro_engine.player import MacroPlayer
        from macro_engine.models import Macro, MacroMeta
        player = MacroPlayer()
        # mock 前台校验全部通过
        player.guard.foreground = lambda: type("Info", (), {"screen_width": 0, "screen_height": 0, "width": 0, "height": 0, "dpi": 0, "title": "G", "process_name": "g.exe", "class_name": ""})()
        player.guard.matches = lambda info, target: (True, "")
        macro = Macro(MacroMeta(id="m", name="m", game_id="g"), [MacroAction("key_down", 0, key=65), MacroAction("key_up", 100, key=65)])
        # mock _play_single 避免真实发送
        player._play_single = lambda m, s: False
        ok, msg = player.start(macro, loop_count=3, speed=2.0)
        self.assertTrue(ok)
        # 等待线程执行完毕
        if player._thread:
            player._thread.join(timeout=1.0)
        self.assertTrue(player.completed)

    def test_default_params_match_original_behavior(self) -> None:
        """不传 loop/speed 时行为应与原 start(macro) 一致（单次、1.0x）。"""
        from macro_engine.player import MacroPlayer
        from macro_engine.models import Macro, MacroMeta
        player = MacroPlayer()
        player.guard.foreground = lambda: type("Info", (), {"screen_width": 0, "screen_height": 0, "width": 0, "height": 0, "dpi": 0, "title": "G", "process_name": "g.exe", "class_name": ""})()
        player.guard.matches = lambda info, target: (True, "")
        macro = Macro(MacroMeta(id="m", name="m", game_id="g"), [MacroAction("key_down", 0, key=65)])
        player._play_single = lambda m, s: False
        ok, _ = player.start(macro)
        self.assertTrue(ok)
        if player._thread:
            player._thread.join(timeout=1.0)
        self.assertTrue(player.completed)

    def test_play_single_scales_delay_by_speed(self) -> None:
        """_play_single 按 speed 缩放步间延迟：原延迟 / speed。"""
        from macro_engine.player import MacroPlayer
        from macro_engine.models import Macro, MacroMeta
        player = MacroPlayer()
        # 动作：t=0 key_down, t=100 key_up（步间延迟 100ms）
        macro = Macro(MacroMeta(id="m", name="m", game_id="g"), [
            MacroAction("key_down", 0, key=65),
            MacroAction("key_up", 100, key=65),
        ])
        # 记录 _wait_interruptible 收到的秒数（即缩放后的延迟）
        delays: list[float] = []
        player.guard.foreground = lambda: type("Info", (), {"screen_width": 0, "screen_height": 0, "width": 0, "height": 0, "dpi": 0, "title": "G", "process_name": "g.exe", "class_name": "", "window_left": 0, "window_top": 0})()
        player.guard.matches = lambda info, target: (True, "")
        player._wait_interruptible = lambda seconds: delays.append(seconds) or False
        player._send = lambda *a, **k: None
        # 2x 速度：100ms 延迟应缩放为 50ms = 0.05s
        player._play_single(macro, speed=2.0)
        # 第一个动作延迟 0/2=0，第二个动作延迟 100/2=50ms=0.05s
        self.assertAlmostEqual(delays[0], 0.0, places=4)
        self.assertAlmostEqual(delays[1], 0.05, places=4)

    def test_play_single_negative_delay_clamped_to_zero(self) -> None:
        """非单调时间戳产生的负延迟被 max(0.0,...) 钳为 0，不回放时间倒退。"""
        from macro_engine.player import MacroPlayer
        from macro_engine.models import Macro, MacroMeta
        player = MacroPlayer()
        # 构造非单调时间戳：t=100 key_down, t=50 key_up（时间倒退）
        macro = Macro(MacroMeta(id="m", name="m", game_id="g"), [
            MacroAction("key_down", 100, key=65),
            MacroAction("key_up", 50, key=65),
        ])
        delays: list[float] = []
        player.guard.foreground = lambda: type("Info", (), {"screen_width": 0, "screen_height": 0, "width": 0, "height": 0, "dpi": 0, "title": "G", "process_name": "g.exe", "class_name": "", "window_left": 0, "window_top": 0})()
        player.guard.matches = lambda info, target: (True, "")
        player._wait_interruptible = lambda seconds: delays.append(seconds) or False
        player._send = lambda *a, **k: None
        player._play_single(macro, speed=1.0)
        # 第一个动作延迟 100ms=0.1s；第二个动作 50-100=-50 → max(0,...) = 0
        self.assertAlmostEqual(delays[0], 0.1, places=4)
        self.assertAlmostEqual(delays[1], 0.0, places=4)

    def test_focus_is_reclaimed_when_another_window_interferes(self) -> None:
        from macro_engine.player import MacroPlayer
        from macro_engine.models import WindowSignature

        target = type("Info", (), {"handle": 10, "window_left": 0, "window_top": 0})()
        other = type("Info", (), {"handle": 20, "window_left": 0, "window_top": 0})()
        player = MacroPlayer()
        current = [other]
        player.guard.foreground = lambda: current[0]
        player.guard.matches = lambda info, _sig: (info is target, "focus lost")
        player.guard.find_window = lambda _sig: 10

        def reclaim(_handle, **_kwargs):
            current[0] = target
            return True

        player.guard.bring_to_forefront = reclaim
        info, message = player._ensure_target_foreground(WindowSignature(process_name="game.exe"))

        self.assertIs(info, target)
        self.assertEqual(message, "focus lost")


class TaskRequestParamsTests(unittest.TestCase):
    """测试 TaskRequest 回放参数默认值。"""

    def test_default_params(self) -> None:
        from scheduler import TaskRequest
        req = TaskRequest(game=object(), task_name="t", kind="macro", macro_path="x.macro", task_id="x")
        self.assertEqual(req.loop_count, 1)
        self.assertEqual(req.speed, 1.0)
        self.assertIsNone(req.start_pos)

    def test_custom_params(self) -> None:
        from scheduler import TaskRequest
        req = TaskRequest(game=object(), task_name="t", kind="macro", macro_path="x.macro", task_id="x", loop_count=-1, speed=2.0, start_pos=(100, 200))
        self.assertEqual(req.loop_count, -1)
        self.assertEqual(req.speed, 2.0)
        self.assertEqual(req.start_pos, (100, 200))


if __name__ == "__main__":
    unittest.main()
