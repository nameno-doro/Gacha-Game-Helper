"""WPF 动态窗口类名的匹配与录制回归测试。

背景：鸣潮启动器（launcher_main.exe）是 WPF 程序，窗口类名形如
``HwndWrapper[launcher_main;;{GUID}]``，其中 GUID 由 WPF 在每个进程实例里
重新生成。历史实现里 recorder 把该值原样写进 ``macro.meta.target.class_name``，
而 ``WindowGuard.matches`` 对类名做严格相等比较，于是宏永远匹配不到窗口，
播放启动宏时表现为"等待平台窗口超时"（重试 3 次后失败）。

根治策略：
1. ``normalize_class_name`` 把动态类名折叠成与 GUID 无关的形式，匹配时忽略易失部分；
2. 录制保存时不再写入动态类名（留空即不校验该类名），避免再生产脏数据。
"""
import unittest
from unittest import mock

from macro_engine.models import WindowSignature, is_volatile_class_name, normalize_class_name
from macro_engine.window_guard import WindowGuard

# 两个不同进程实例采集到的 WPF 类名（真实值取自鸣潮启动器）
GUID_RECORDED = "b76923f6-6e8f-4164-bdae-342ea01cf4d9"
GUID_RUNTIME = "805c3eb7-f8e1-4ae2-b79b-13182f46a3a2"


def _info(handle=1, process_name="launcher_main.exe", class_name=None, title="鸣潮"):
    """构造 WindowInfo 形状的替身对象，用于绕过真实窗口枚举。"""
    if class_name is None:
        class_name = f"HwndWrapper[launcher_main;;{GUID_RUNTIME}]"
    return type("Info", (), {
        "handle": handle, "title": title, "class_name": class_name,
        "process_id": 1, "process_name": process_name,
        "width": 1961, "height": 1176, "screen_width": 2560, "screen_height": 1600,
        "dpi": 144, "window_left": 300, "window_top": 176,
    })()


class NormalizeClassNameTests(unittest.TestCase):
    """normalize_class_name / is_volatile_class_name 的行为。"""

    def test_wpf_dynamic_class_name_ignores_guid(self):
        """同一 WPF 窗口的两个不同 GUID 应归一化为同一个值。"""
        recorded = f"HwndWrapper[launcher_main;;{GUID_RECORDED}]"
        runtime = f"HwndWrapper[launcher_main;;{GUID_RUNTIME}]"
        self.assertEqual(normalize_class_name(recorded), normalize_class_name(runtime))

    def test_fixed_class_name_left_untouched(self):
        """固定类名（Flutter / Unreal）保持原样，不参与归一化。"""
        self.assertEqual(normalize_class_name("UnrealWindow"), "UnrealWindow")
        self.assertEqual(normalize_class_name("FLUTTER_RUNNER_WIN32_WINDOW"), "FLUTTER_RUNNER_WIN32_WINDOW")

    def test_empty_and_none_class_name(self):
        """空类名（不校验）归一化后仍为空。"""
        self.assertEqual(normalize_class_name(""), "")
        self.assertEqual(normalize_class_name(None), "")
        self.assertEqual(normalize_class_name("   "), "")

    def test_is_volatile_class_name(self):
        """只有带 GUID 的 WPF 类名被判为易失。"""
        self.assertTrue(is_volatile_class_name(f"HwndWrapper[launcher_main;;{GUID_RECORDED}]"))
        self.assertFalse(is_volatile_class_name("UnrealWindow"))
        self.assertFalse(is_volatile_class_name("HwndWrapper[launcher_main]"))
        self.assertFalse(is_volatile_class_name(""))


class MatchesDynamicClassNameTests(unittest.TestCase):
    """WindowGuard.matches 在动态类名下的比较语义。"""

    def setUp(self):
        self.guard = WindowGuard()

    def test_matches_stale_recorded_guid(self):
        """宏里存的是录制时 GUID，实机是另一个 GUID，仍应匹配。"""
        sig = WindowSignature(
            title_pattern="鸣潮",
            process_name="launcher_main.exe",
            class_name=f"HwndWrapper[launcher_main;;{GUID_RECORDED}]",
        )
        ok, message = self.guard.matches(_info(), sig)
        self.assertTrue(ok, message)

    def test_matches_dynamic_class_name_ignores_name_case(self):
        """WPF 类名里的进程名大小写差异不应导致失配。"""
        sig = WindowSignature(process_name="launcher_main.exe",
                              class_name=f"HwndWrapper[LAUNCHER_MAIN;;{GUID_RECORDED}]")
        ok, _ = self.guard.matches(_info(), sig)
        self.assertTrue(ok)

    def test_matches_still_rejects_different_fixed_class_name(self):
        """固定类名之间的比较不能被放松（防止把校验退化成通配）。"""
        sig = WindowSignature(process_name="launcher_main.exe", class_name="OtherCls")
        ok, message = self.guard.matches(_info(), sig)
        self.assertFalse(ok)
        self.assertEqual(message, "前台窗口类不匹配")

    def test_matches_still_rejects_dynamic_versus_fixed(self):
        """动态类名与另一个固定类名不应互相匹配。"""
        sig = WindowSignature(process_name="launcher_main.exe", class_name="UnrealWindow")
        ok, _ = self.guard.matches(_info(), sig)
        self.assertFalse(ok)

    def test_matches_empty_class_name_skips_check(self):
        """空类名（不校验）仍然匹配任意窗口类名。"""
        sig = WindowSignature(process_name="launcher_main.exe")
        ok, _ = self.guard.matches(_info(), sig)
        self.assertTrue(ok)


class FindWindowDynamicClassNameTests(unittest.TestCase):
    """find_window 在动态类名下同样应能定位窗口（播放宏的入口）。"""

    def test_find_window_with_stale_guid(self):
        guard = WindowGuard()
        # 0x9999 是另一个进程的窗口，不应被选中
        guard.describe = lambda h: (_info(h) if h == 0x1A2B else
                                    _info(h, process_name="other.exe", title="其他") if h == 0x9999 else None)
        guard.user32.EnumWindows = lambda cb, lp: (cb(0x9999, lp), cb(0x1A2B, lp), True)[-1]
        sig = WindowSignature(process_name="launcher_main.exe",
                              class_name=f"HwndWrapper[launcher_main;;{GUID_RECORDED}]")
        self.assertEqual(guard.find_window(sig), 0x1A2B)


class FinishRecordingSanitizeTests(unittest.TestCase):
    """录制结束保存时不应写入易失类名（从源头阻断脏数据）。"""

    def _service(self, target):
        from macro_service import MacroService
        service = MacroService.__new__(MacroService)
        service.recorder = mock.Mock()
        service.recorder.stop.return_value = []
        service.recorder.absolute_mode = False
        service._target = target
        return service

    def test_finish_recording_clears_volatile_class_name(self):
        """WPF 动态类名不写入宏签名（留空 → 不参与类名校验）。"""
        service = self._service(_info())
        macro = service.finish_recording("wuthering-waves", "launch")
        self.assertEqual(macro.meta.target.class_name, "")
        self.assertEqual(macro.meta.target.process_name, "launcher_main.exe")
        self.assertTrue(macro.meta.target.title_pattern)

    def test_finish_recording_keeps_fixed_class_name(self):
        """固定类名（Flutter / Unreal）仍旧照常写入。"""
        service = self._service(_info(process_name="lmclient.exe",
                                      class_name="FLUTTER_RUNNER_WIN32_WINDOW", title="BD2"))
        macro = service.finish_recording("bd2", "launch")
        self.assertEqual(macro.meta.target.class_name, "FLUTTER_RUNNER_WIN32_WINDOW")


if __name__ == "__main__":
    unittest.main()
