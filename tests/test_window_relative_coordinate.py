"""窗口相对坐标改造的单元测试。

覆盖设计稿一（window-relative-coordinate-design v2）的核心逻辑：
- MacroMeta 新增字段向后兼容
- record_mouse 窗口相对坐标分支
- compress_mouse_moves 按坐标语义分支
- Player._send 窗口相对坐标还原 + 旧版鼠标位移回落
- Player.start 绝对模式窗口位置校验
- MacroEditorDialog 参数列按坐标语义显示
"""
import json
import ctypes
import tempfile
import unittest
from ctypes import wintypes
from pathlib import Path
from unittest.mock import MagicMock, patch

from macro_engine.models import Macro, MacroAction, MacroMeta, WindowSignature
from macro_engine.storage import load_macro, save_macro, macro_from_dict


class CoordinateModeModelTests(unittest.TestCase):
    """MacroMeta 新增字段的默认值与序列化兼容性。"""

    def test_default_fields(self):
        """新建 MacroMeta 时三个新字段取默认值。"""
        meta = MacroMeta(id="m", name="m", game_id="g")
        self.assertEqual(meta.window_left, 0)
        self.assertEqual(meta.window_top, 0)
        self.assertEqual(meta.coordinate_mode, "absolute")

    def test_legacy_macro_without_new_fields_loads(self):
        """旧 .macro 文件无 window_left/top/coordinate_mode 时加载成功，回落默认值。"""
        raw = {
            "version": 2,
            "meta": {
                "id": "old",
                "name": "old",
                "game_id": "g",
                "target": {"title_pattern": "Game", "process_name": "g.exe"},
            },
            "actions": [
                {"type": "key_down", "time_ms": 0, "key": 65},
                {"type": "key_up", "time_ms": 100, "key": 65},
            ],
        }
        macro = macro_from_dict(raw)
        self.assertEqual(macro.meta.coordinate_mode, "absolute")
        self.assertEqual(macro.meta.window_left, 0)
        self.assertEqual(macro.meta.window_top, 0)

    def test_round_trip_preserves_window_relative_fields(self):
        """新字段往返序列化后保持不变。"""
        macro = Macro(
            MacroMeta(
                id="wr", name="wr", game_id="g",
                target=WindowSignature(title_pattern="G", process_name="g.exe"),
                window_left=200, window_top=150,
                coordinate_mode="window_relative",
            ),
            [MacroAction("mouse_down", 0, x=50, y=30, button="left", relative=True)],
        )
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "wr.macro"
            save_macro(macro, path)
            loaded = load_macro(path)
        self.assertEqual(loaded.meta.window_left, 200)
        self.assertEqual(loaded.meta.window_top, 150)
        self.assertEqual(loaded.meta.coordinate_mode, "window_relative")


class RecordMouseWindowRelativeTests(unittest.TestCase):
    """record_mouse 在窗口相对坐标模式下的存储逻辑。"""

    def _make_recorder(self):
        from macro_engine.recorder import MacroRecorder
        r = MacroRecorder()
        r.recording = True
        r.paused = False
        r._start_time = 0.0
        r._total_paused_time = 0.0
        return r

    def test_window_relative_stores_client_area_offset(self):
        """非绝对模式 + window_origin 注入 → 存客户区偏移（screen - origin）。"""
        r = self._make_recorder()
        r.absolute_mode = False
        r.window_origin = (200, 150)
        r._previous = (200, 150)
        # 屏幕坐标 (320, 200) → 客户区 (120, 50)
        r.record_mouse("mouse_down", 320, 200, button="left")
        self.assertEqual(len(r.actions), 1)
        a = r.actions[0]
        self.assertTrue(a.relative)
        self.assertEqual(a.x, 120)
        self.assertEqual(a.y, 50)

    def test_absolute_mode_stores_screen_coords(self):
        """绝对模式 → 存屏幕绝对坐标，relative=False。"""
        r = self._make_recorder()
        r.absolute_mode = True
        r._previous = (0, 0)
        r.record_mouse("mouse_down", 1200, 800, button="left")
        a = r.actions[0]
        self.assertFalse(a.relative)
        self.assertEqual(a.x, 1200)
        self.assertEqual(a.y, 800)

    def test_absolute_mode_records_smooth_mouse_moves(self):
        """绝对模式必须保留小幅连续移动，轨迹体积由停止时压缩控制。"""
        r = self._make_recorder()
        r.absolute_mode = True
        r.record_mouse_move = True
        r._previous = (100, 100)
        r.record_mouse("mouse_move", 103, 102)
        self.assertEqual(len(r.actions), 1)
        r.record_mouse("mouse_move", 120, 115)
        self.assertEqual(len(r.actions), 2)
        self.assertFalse(r.actions[1].relative)
        self.assertEqual(r.actions[1].x, 120)
        self.assertEqual(r.actions[1].y, 115)

    def test_move_not_recorded_when_disabled(self):
        """record_mouse_move=False 时 mouse_move 不被记录（mouse_proc 早退路径）。"""
        r = self._make_recorder()
        r.absolute_mode = False
        r.record_mouse_move = False
        r.window_origin = (200, 150)
        r._previous = (300, 200)
        r.record_mouse("mouse_move", 310, 210)
        self.assertEqual(len(r.actions), 0)
        # mouse_down 仍应正常记录
        r.record_mouse("mouse_down", 310, 210, button="left")
        self.assertEqual(len(r.actions), 1)

    def test_no_origin_falls_back_to_mouse_delta(self):
        """非绝对模式但 window_origin=(0,0) → 回落为鼠标相对位移（历史行为）。"""
        r = self._make_recorder()
        r.absolute_mode = False
        r.window_origin = (0, 0)
        r._previous = (100, 100)
        # mouse_move 位移 (20, 30)，超过抖动阈值 8
        r.record_mouse("mouse_move", 120, 130)
        a = r.actions[0]
        self.assertTrue(a.relative)
        self.assertEqual(a.x, 20)
        self.assertEqual(a.y, 30)

    def test_window_relative_move_jitter_filtered(self):
        """窗口相对模式按累计位移采样，平滑移动不会被永久过滤。"""
        r = self._make_recorder()
        r.absolute_mode = False
        r.window_origin = (200, 150)
        r._previous = (320, 200)
        r.record_mouse_move = True
        # 位移仅 (3, 2)，小于阈值 8，应被过滤
        r.record_mouse("mouse_move", 323, 202)
        self.assertEqual(len(r.actions), 0)
        # 相对最后一次已记录位置累计超过阈值后应记录。
        r.record_mouse("mouse_move", 329, 205)
        self.assertEqual(len(r.actions), 1)
        self.assertEqual((r.actions[0].x, r.actions[0].y), (129, 55))

    def test_start_resets_window_origin(self):
        """start() 重置 window_origin 为 (0,0)，避免上次录制残留。"""
        from macro_engine.recorder import MacroRecorder
        r = MacroRecorder()
        r.window_origin = (200, 150)
        # mock _hook_loop 避免真实起线程
        r._hook_loop = lambda: None
        with patch("macro_engine.recorder.time.perf_counter", return_value=0.0), \
             patch("macro_engine.recorder.MacroRecorder._cursor", return_value=(0, 0)):
            r.start()
        self.assertEqual(r.window_origin, (0, 0))


class BeginRecordingInjectionTests(unittest.TestCase):
    """MacroService.begin_recording → recorder.start 集成路径：window_origin 注入时序。

    回归 review 发现的阻断性 bug：begin_recording 在 start() 之前设 window_origin，
    会被 start() 内部重置清空，导致窗口相对功能失效。
    """

    def test_begin_recording_injects_origin_after_start(self):
        """begin_recording 注入的 window_origin 在 start() 之后仍保留。"""
        import macro_service as ms_mod
        from macro_engine.recorder import MacroRecorder

        service = ms_mod.MacroService(base_dir=Path(tempfile.mkdtemp()))
        # 构造一个带 window_left/top 的 WindowInfo 替代真实前台窗口
        fake_info = type("Info", (), {
            "handle": 1, "title": "G", "class_name": "", "process_id": 1,
            "process_name": "g.exe", "width": 800, "height": 600,
            "screen_width": 1920, "screen_height": 1080, "dpi": 96,
            "window_left": 200, "window_top": 150,
        })()
        service.guard.foreground = lambda: fake_info
        service.guard.describe = lambda h: fake_info
        # mock recorder.start 避免真实起钩子线程
        recorder = service.recorder
        recorder._hook_loop = lambda: None
        recorder._keyboard_hook = 1
        recorder._mouse_hook = 1
        ok, msg = service.begin_recording()
        self.assertTrue(ok)
        # 核心断言：start() 之后注入的原点未被重置清空
        self.assertEqual(recorder.window_origin, (200, 150))

    def test_begin_recording_uses_explicit_target_handle(self):
        """UI 锁定窗口句柄后，录制服务不应再次读取其它前台窗口。"""
        import macro_service as ms_mod

        service = ms_mod.MacroService(base_dir=Path(tempfile.mkdtemp()))
        selected = type("Info", (), {
            "handle": 42, "title": "Game", "class_name": "GameClass", "process_id": 1,
            "process_name": "game.exe", "width": 800, "height": 600,
            "screen_width": 1920, "screen_height": 1080, "dpi": 96,
            "window_left": 100, "window_top": 80,
        })()
        calls = []
        service.guard.describe = lambda handle: calls.append(handle) or selected
        service.guard.foreground = lambda: (_ for _ in ()).throw(AssertionError("不应读取未锁定的前台窗口"))
        recorder = service.recorder
        recorder.start = lambda: None
        recorder._keyboard_hook = 1
        recorder._mouse_hook = 1
        ok, _ = service.begin_recording(target_handle=42)
        self.assertTrue(ok)
        self.assertEqual(calls, [42])


class HookCleanupTests(unittest.TestCase):
    """录制器多次 start/stop 循环的钩子清理。"""

    def test_double_start_stop_cleans_hooks(self):
        """两次连续录制后钩子句柄清空，无泄漏。"""
        from macro_engine.recorder import MacroRecorder
        r = MacroRecorder()
        for _ in range(2):
            r._hook_loop = lambda: None  # 避免真实钩子
            r._keyboard_hook = 123  # 模拟钩子句柄
            r._mouse_hook = 456
            r._thread_id = 999
            r._unhook()
            self.assertIsNone(r._keyboard_hook)
            self.assertIsNone(r._mouse_hook)
            self.assertEqual(r._thread_id, 0)

    def test_stop_after_start_cleans_hooks(self):
        """真实 start() 后 stop() 清理钩子句柄（mock 钩子安装避免真实安装）。"""
        from macro_engine.recorder import MacroRecorder
        r = MacroRecorder()
        # mock _hook_loop 安装"钩子"然后循环等待 recording 变 False
        def fake_hook_loop():
            r._keyboard_hook = 0xFFFF
            r._mouse_hook = 0xFFFE
            r._thread_id = 888
            while r.recording:
                import time
                time.sleep(0.001)
        r._hook_loop = fake_hook_loop
        from unittest.mock import patch
        with patch("macro_engine.recorder.time.perf_counter", return_value=0.0), \
             patch("macro_engine.recorder.MacroRecorder._cursor", return_value=(0, 0)):
            r.start()
        self.assertTrue(r.recording)
        r.stop()
        self.assertIsNone(r._keyboard_hook)
        self.assertIsNone(r._mouse_hook)
        self.assertEqual(r._thread_id, 0)


class HookApiSignatureTests(unittest.TestCase):
    """64-bit hook pointers must not be narrowed by ctypes defaults."""

    def test_call_next_hook_ex_uses_pointer_sized_signature(self):
        from macro_engine.recorder import _configure_hook_api

        user32 = type("FakeUser32", (), {})()
        user32.CallNextHookEx = MagicMock()

        _configure_hook_api(user32)

        self.assertEqual(
            user32.CallNextHookEx.argtypes,
            [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM],
        )
        self.assertIs(user32.CallNextHookEx.restype, wintypes.LPARAM)
        self.assertEqual(ctypes.sizeof(wintypes.LPARAM), ctypes.sizeof(ctypes.c_void_p))


class CompressMouseMovesTests(unittest.TestCase):
    """compress_mouse_moves 按坐标语义分支。"""

    def test_mouse_delta_accumulates(self):
        """旧版鼠标相对位移：相邻帧累加 dx/dy。"""
        from macro_engine.recorder import MacroRecorder
        actions = [
            MacroAction("mouse_move", 0, x=10, y=5, relative=True),
            MacroAction("mouse_move", 10, x=20, y=10, relative=True),
        ]
        result = MacroRecorder.compress_mouse_moves(actions)
        # 合并为一条：x=30, y=15
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].x, 30)
        self.assertEqual(result[0].y, 15)

    def test_window_relative_keeps_all_frames(self):
        """窗口相对模式：不压缩，保留全部帧。"""
        from macro_engine.recorder import MacroRecorder
        actions = [
            MacroAction("mouse_move", 0, x=100, y=200, relative=True),
            MacroAction("mouse_move", 10, x=105, y=210, relative=True),
            MacroAction("mouse_move", 20, x=110, y=220, relative=True),
        ]
        result = MacroRecorder.compress_mouse_moves(actions, window_relative=True)
        self.assertEqual(len(result), 3)
        # 坐标不应被累加
        self.assertEqual(result[2].x, 110)
        self.assertEqual(result[2].y, 220)

    def test_absolute_overwrites_last_frame(self):
        """绝对坐标：相邻帧取最后一帧覆盖。"""
        from macro_engine.recorder import MacroRecorder
        actions = [
            MacroAction("mouse_move", 0, x=100, y=200, relative=False),
            MacroAction("mouse_move", 10, x=300, y=400, relative=False),
        ]
        result = MacroRecorder.compress_mouse_moves(actions)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].x, 300)
        self.assertEqual(result[0].y, 400)


class PlayerSendWindowRelativeTests(unittest.TestCase):
    """Player._send 按坐标语义还原。"""

    def _make_meta(self, mode="absolute"):
        return MacroMeta(id="m", name="m", game_id="g", coordinate_mode=mode)

    def test_window_relative_restores_to_screen(self):
        """窗口相对坐标 → action.x + win_left 还原为屏幕绝对坐标。"""
        from macro_engine.player import MacroPlayer
        action = MacroAction("mouse_move", 0, x=120, y=50, relative=True)
        meta = self._make_meta("window_relative")
        calls = []
        with patch("macro_engine.player.ctypes.windll.user32") as u32:
            u32.GetSystemMetrics.side_effect = [1920, 1080]
            # 记录 mouse_event 调用参数
            u32.mouse_event.side_effect = lambda *a: calls.append(a)
            MacroPlayer._send(action, meta, (200, 150))
        self.assertTrue(calls)
        # abs_x = 120+200=320, abs_y=50+150=200 → 归一化 320*65535/1920
        flags, nx, ny, _, _ = calls[0]
        self.assertEqual(flags, 0x8001)
        self.assertAlmostEqual(nx, int(320 * 65535 / 1920))
        self.assertAlmostEqual(ny, int(200 * 65535 / 1080))

    def test_window_relative_mouse_down_positions_cursor(self):
        """窗口相对模式下 mouse_down 先定位光标到屏幕坐标。"""
        from macro_engine.player import MacroPlayer
        action = MacroAction("mouse_down", 0, x=120, y=50, button="left", relative=True)
        meta = self._make_meta("window_relative")
        move_calls = []
        with patch("macro_engine.player.ctypes.windll.user32") as u32:
            u32.GetSystemMetrics.side_effect = [1920, 1080]
            def fake_move_abs(x, y):
                move_calls.append((x, y))
            with patch.object(MacroPlayer, "_move_abs", staticmethod(fake_move_abs)):
                MacroPlayer._send(action, meta, (200, 150))
        # 光标应被定位到 (320, 200)
        self.assertEqual(move_calls, [(320, 200)])

    def test_legacy_mouse_delta_uses_move_flag(self):
        """旧版鼠标位移（coordinate_mode=absolute + relative=True）→ MOUSEEVENTF_MOVE。"""
        from macro_engine.player import MacroPlayer
        action = MacroAction("mouse_move", 0, x=10, y=-5, relative=True)
        meta = self._make_meta("absolute")
        calls = []
        with patch("macro_engine.player.ctypes.windll.user32") as u32:
            u32.mouse_event.side_effect = lambda *a: calls.append(a)
            MacroPlayer._send(action, meta, (200, 150))
        flags, dx, dy, _, _ = calls[0]
        self.assertEqual(flags, 0x0001)  # MOUSEEVENTF_MOVE
        self.assertEqual(dx, 10)
        self.assertEqual(dy, -5)

    def test_absolute_non_relative_unchanged(self):
        """绝对坐标 relative=False → 行为不变。"""
        from macro_engine.player import MacroPlayer
        action = MacroAction("mouse_move", 0, x=1200, y=800, relative=False)
        meta = self._make_meta("absolute")
        calls = []
        with patch("macro_engine.player.ctypes.windll.user32") as u32:
            u32.GetSystemMetrics.side_effect = [1920, 1080]
            u32.mouse_event.side_effect = lambda *a: calls.append(a)
            MacroPlayer._send(action, meta, (200, 150))
        flags, nx, ny, _, _ = calls[0]
        self.assertEqual(flags, 0x8001)
        self.assertAlmostEqual(nx, int(1200 * 65535 / 1920))


class PlayerStartWindowPositionCheckTests(unittest.TestCase):
    """Player.start 绝对模式窗口位置校验。"""

    def _info(self, **kw):
        defaults = dict(screen_width=1920, screen_height=1080, width=800, height=600,
                        dpi=96, title="G", process_name="g.exe", class_name="",
                        window_left=200, window_top=150)
        defaults.update(kw)
        return type("Info", (), defaults)()

    def test_absolute_mode_blocks_when_window_moved(self):
        """绝对模式 + 窗口移动 > 50px → 拒绝运行。"""
        from macro_engine.player import MacroPlayer
        player = MacroPlayer()
        # 录制时窗口在 (200,150)，现在在 (500,150) → 偏移 300px
        player.guard.foreground = lambda: self._info(window_left=500, window_top=150)
        player.guard.matches = lambda info, target: (True, "")
        meta = MacroMeta(id="m", name="m", game_id="g",
                         coordinate_mode="absolute",
                         window_left=200, window_top=150)
        macro = Macro(meta, [MacroAction("key_down", 0, key=65), MacroAction("key_up", 100, key=65)])
        ok, msg = player.start(macro)
        self.assertFalse(ok)
        self.assertIn("窗口位置已移动", msg)

    def test_absolute_mode_allows_within_threshold(self):
        """绝对模式 + 窗口移动 < 50px → 允许运行。"""
        from macro_engine.player import MacroPlayer
        player = MacroPlayer()
        # 录制时 (200,150)，现在 (230,160) → 偏移 30px/10px，均在阈值内
        player.guard.foreground = lambda: self._info(window_left=230, window_top=160)
        player.guard.matches = lambda info, target: (True, "")
        meta = MacroMeta(id="m", name="m", game_id="g",
                         coordinate_mode="absolute",
                         window_left=200, window_top=150)
        macro = Macro(meta, [MacroAction("key_down", 0, key=65), MacroAction("key_up", 100, key=65)])
        player._play_single = lambda m, s: False
        ok, _ = player.start(macro)
        self.assertTrue(ok)
        if player._thread:
            player._thread.join(timeout=1.0)

    def test_window_relative_mode_skips_position_check(self):
        """窗口相对模式不做窗口位置校验（窗口移动是允许的）。"""
        from macro_engine.player import MacroPlayer
        player = MacroPlayer()
        player.guard.foreground = lambda: self._info(window_left=999, window_top=999)
        player.guard.matches = lambda info, target: (True, "")
        meta = MacroMeta(id="m", name="m", game_id="g",
                         coordinate_mode="window_relative",
                         window_left=200, window_top=150)
        macro = Macro(meta, [MacroAction("key_down", 0, key=65), MacroAction("key_up", 100, key=65)])
        player._play_single = lambda m, s: False
        ok, _ = player.start(macro)
        self.assertTrue(ok)
        if player._thread:
            player._thread.join(timeout=1.0)

    def test_absolute_mode_without_recorded_position_skips_check(self):
        """绝对模式但无 window_left/top（旧文件）→ 跳过位置校验，保持原行为。"""
        from macro_engine.player import MacroPlayer
        player = MacroPlayer()
        player.guard.foreground = lambda: self._info(window_left=999, window_top=999)
        player.guard.matches = lambda info, target: (True, "")
        meta = MacroMeta(id="m", name="m", game_id="g", coordinate_mode="absolute")
        macro = Macro(meta, [MacroAction("key_down", 0, key=65), MacroAction("key_up", 100, key=65)])
        player._play_single = lambda m, s: False
        ok, _ = player.start(macro)
        self.assertTrue(ok)
        if player._thread:
            player._thread.join(timeout=1.0)


class EditorFormatParamsTests(unittest.TestCase):
    """MacroEditorDialog 参数列按坐标语义显示。"""

    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
            cls.app = QApplication.instance() or QApplication([])
        except Exception:
            cls.app = None

    def test_window_relative_shows_plain_coords(self):
        """窗口相对模式 + relative → 显示 (x, y) 不带 dx 前缀。"""
        if self.app is None:
            self.skipTest("无 Qt 环境")
        from app_ui.macro_editor_dialog import MacroEditorDialog
        action = MacroAction("mouse_move", 0, x=120, y=300, relative=True)
        dialog = MacroEditorDialog([action], coordinate_mode="window_relative")
        text = dialog._format_params(action)
        self.assertIn("(120, 300)", text)
        self.assertNotIn("dx", text)

    def test_legacy_mouse_delta_shows_dx_dy(self):
        """旧文件 absolute + relative=True → 显示 dx=.., dy=..。"""
        if self.app is None:
            self.skipTest("无 Qt 环境")
        from app_ui.macro_editor_dialog import MacroEditorDialog
        action = MacroAction("mouse_move", 0, x=10, y=-5, relative=True)
        dialog = MacroEditorDialog([action], coordinate_mode="absolute")
        text = dialog._format_params(action)
        self.assertIn("dx=10", text)
        self.assertIn("dy=-5", text)

    def test_absolute_shows_plain_coords(self):
        """绝对坐标 relative=False → 显示 (x, y)。"""
        if self.app is None:
            self.skipTest("无 Qt 环境")
        from app_ui.macro_editor_dialog import MacroEditorDialog
        action = MacroAction("mouse_down", 0, x=1200, y=800, button="left", relative=False)
        dialog = MacroEditorDialog([action], coordinate_mode="absolute")
        text = dialog._format_params(action)
        self.assertIn("(1200, 800)", text)


class WindowFindAndActivateTests(unittest.TestCase):
    """WindowGuard.find_window / bring_to_forefront 的匹配与激活逻辑。"""

    def _info(self, handle, process_name="g.exe", class_name="GameCls", title="Game"):
        return type("Info", (), {
            "handle": handle, "title": title, "class_name": class_name,
            "process_id": 1, "process_name": process_name,
            "width": 800, "height": 600, "screen_width": 1920, "screen_height": 1080,
            "dpi": 96, "window_left": 0, "window_top": 0,
        })()

    def test_find_window_matches_by_process_name(self):
        """find_window 按进程名匹配到目标窗口句柄。"""
        from macro_engine.window_guard import WindowGuard
        from macro_engine.models import WindowSignature
        guard = WindowGuard()
        # mock describe：handle=100 是目标游戏，handle=200 是其他程序
        def fake_describe(h):
            if h == 100:
                return self._info(100, process_name="game.exe", title="Game")
            if h == 200:
                return self._info(200, process_name="other.exe", title="Other")
            return None
        guard.describe = fake_describe
        # mock EnumWindows：回调两个窗口
        def fake_enum(callback, lparam):
            callback(200, lparam)
            callback(100, lparam)
            return True
        guard.user32.EnumWindows = fake_enum
        sig = WindowSignature(process_name="game.exe")
        self.assertEqual(guard.find_window(sig), 100)

    def test_find_window_no_match_returns_zero(self):
        """find_window 未匹配时返回 0。"""
        from macro_engine.window_guard import WindowGuard
        from macro_engine.models import WindowSignature
        guard = WindowGuard()
        guard.describe = lambda h: self._info(h, process_name="other.exe")
        guard.user32.EnumWindows = lambda cb, lp: cb(300, lp)
        sig = WindowSignature(process_name="game.exe")
        self.assertEqual(guard.find_window(sig), 0)

    def test_find_window_matches_by_title_pattern(self):
        """find_window 按标题正则匹配。"""
        from macro_engine.window_guard import WindowGuard
        from macro_engine.models import WindowSignature
        guard = WindowGuard()
        guard.describe = lambda h: self._info(h, title="胜利女神: 甜蜜假期")
        guard.user32.EnumWindows = lambda cb, lp: cb(400, lp)
        sig = WindowSignature(title_pattern="胜利女神")
        self.assertEqual(guard.find_window(sig), 400)

    def test_find_window_empty_signature_matches_any(self):
        """空签名（无任何字段）匹配首个可见窗口。"""
        from macro_engine.window_guard import WindowGuard
        from macro_engine.models import WindowSignature
        guard = WindowGuard()
        guard.describe = lambda h: self._info(h)
        guard.user32.EnumWindows = lambda cb, lp: cb(500, lp)
        self.assertEqual(guard.find_window(WindowSignature()), 500)

    def test_bring_to_forefront_invalid_handle_returns_false(self):
        """bring_to_forefront 对无效句柄返回 False。"""
        from macro_engine.window_guard import WindowGuard
        guard = WindowGuard()
        guard.user32.IsWindow = lambda h: 0
        self.assertFalse(guard.bring_to_forefront(0))
        self.assertFalse(guard.bring_to_forefront(999))

    def test_bring_to_forefront_calls_activation_apis(self):
        """bring_to_forefront 对有效句柄调用 ShowWindow/BringWindowToTop/SetForegroundWindow。"""
        from macro_engine.window_guard import WindowGuard
        guard = WindowGuard()
        guard.user32.IsWindow = lambda h: 1
        called = []
        guard.user32.ShowWindow = lambda h, cmd: called.append(("show", h, cmd))
        guard.user32.BringWindowToTop = lambda h: called.append(("top", h))
        guard.user32.SetForegroundWindow = lambda h: called.append(("fg", h)) or 1
        self.assertTrue(guard.bring_to_forefront(123))
        actions = [c[0] for c in called]
        self.assertIn("show", actions)
        self.assertIn("top", actions)
        self.assertIn("fg", actions)


class PlayerStartWindowSizeToleranceTests(unittest.TestCase):
    """Player.start 窗口尺寸校验的容差放宽（±10%）。

    背景：旧逻辑要求窗口客户区与录制尺寸像素级相等，窗口被意外拖动/拉伸后
    （如雷神加速器 1533×957 → 1530×957）宏会彻底无法运行。
    """

    def _info(self, width=1533, height=957):
        return type("Info", (), dict(
            screen_width=2560, screen_height=1600, width=width, height=height,
            dpi=144, title="雷神加速器", process_name="leigod.exe",
            class_name="Chrome_WidgetWin_1", window_left=0, window_top=0,
        ))()

    def _player(self, info):
        from macro_engine.player import MacroPlayer
        player = MacroPlayer()
        player.guard.foreground = lambda: info
        player.guard.matches = lambda i, t: (True, "")
        player._play_single = lambda m, s: False
        return player

    def _macro(self, width=1533, height=957):
        meta = MacroMeta(id="m", name="m", game_id="bd2",
                         coordinate_mode="window_relative",
                         window_width=width, window_height=height,
                         screen_width=2560, screen_height=1600, dpi=144)
        return Macro(meta, [MacroAction("mouse_down", 0, x=10, y=10, button="left", relative=True)])

    def _run(self, player, macro):
        ok, msg = player.start(macro)
        if player._thread:
            player._thread.join(timeout=1.0)
        return ok, msg

    def test_exact_size_allowed(self):
        """尺寸完全一致 → 允许运行。"""
        player = self._player(self._info(1533, 957))
        ok, _ = self._run(player, self._macro())
        self.assertTrue(ok)

    def test_small_deviation_allowed(self):
        """宽度少 3px（1530 vs 1533，偏差 0.2%）→ 允许运行，不再拒绝。"""
        player = self._player(self._info(1530, 957))
        ok, _ = self._run(player, self._macro())
        self.assertTrue(ok)

    def test_within_tolerance_boundary_allowed(self):
        """偏差约 9.9%（1533 → 1685）→ 仍在 ±10% 内，允许运行。"""
        player = self._player(self._info(1685, 957))
        ok, _ = self._run(player, self._macro())
        self.assertTrue(ok)

    def test_exceeds_tolerance_blocked(self):
        """宽度超出 10%（1533 → 1700，偏差 10.9%）→ 拒绝并提示重录。"""
        player = self._player(self._info(1700, 957))
        ok, msg = self._run(player, self._macro())
        self.assertFalse(ok)
        self.assertIn("偏差超过", msg)
        self.assertIn("1700x957", msg)

    def test_missing_recorded_size_skips_check(self):
        """录制尺寸缺失（旧宏文件 window_width=0）→ 跳过校验，保持旧行为。"""
        player = self._player(self._info(1024, 768))
        ok, _ = self._run(player, self._macro(width=0, height=0))
        self.assertTrue(ok)


class ScalePointTests(unittest.TestCase):
    """_scale_point：窗口尺寸变化时窗口相对坐标的等比映射。"""

    def _meta(self, mode="window_relative", w=1533, h=957):
        return MacroMeta(id="m", name="m", game_id="g",
                         coordinate_mode=mode, window_width=w, window_height=h)

    def test_same_size_returns_original(self):
        """尺寸一致 → 原样返回，不做任何取整误差引入。"""
        from macro_engine.player import MacroPlayer
        action = MacroAction("mouse_down", 0, x=433, y=498, relative=True)
        self.assertEqual(MacroPlayer._scale_point(action, self._meta(), (1533, 957)), (433, 498))

    def test_scales_proportionally(self):
        """尺寸放大一倍 → 坐标等比放大一倍。"""
        from macro_engine.player import MacroPlayer
        action = MacroAction("mouse_down", 0, x=400, y=300, relative=True)
        self.assertEqual(MacroPlayer._scale_point(action, self._meta(w=1000, h=1000), (2000, 2000)), (800, 600))

    def test_small_deviation_scales_slightly(self):
        """宽 1533 → 1530（-3px）→ x 坐标按比例微缩。"""
        from macro_engine.player import MacroPlayer
        action = MacroAction("mouse_down", 0, x=433, y=498, relative=True)
        sx, sy = MacroPlayer._scale_point(action, self._meta(), (1530, 957))
        self.assertEqual(sx, round(433 * 1530 / 1533))
        self.assertEqual(sy, 498)

    def test_absolute_mode_not_scaled(self):
        """绝对坐标模式不缩放（坐标语义是屏幕像素，与窗口尺寸无关）。"""
        from macro_engine.player import MacroPlayer
        action = MacroAction("mouse_move", 0, x=400, y=300, relative=False)
        self.assertEqual(MacroPlayer._scale_point(action, self._meta(mode="absolute"), (2000, 2000)), (400, 300))

    def test_missing_size_returns_original(self):
        """录制尺寸或当前尺寸缺失 → 原样返回，避免除零。"""
        from macro_engine.player import MacroPlayer
        action = MacroAction("mouse_down", 0, x=400, y=300, relative=True)
        self.assertEqual(MacroPlayer._scale_point(action, self._meta(w=0, h=0), (2000, 2000)), (400, 300))
        self.assertEqual(MacroPlayer._scale_point(action, self._meta(), None), (400, 300))


if __name__ == "__main__":
    unittest.main()
