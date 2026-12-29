from __future__ import annotations

import ctypes
import os
import re
import time
from ctypes import wintypes
from dataclasses import dataclass

from .models import WindowSignature, normalize_class_name


@dataclass
class WindowInfo:
    handle: int
    title: str
    class_name: str
    process_id: int
    process_name: str
    width: int
    height: int
    screen_width: int
    screen_height: int
    dpi: int
    # 客户区左上角在屏幕上的坐标，用于窗口相对坐标录制与还原
    window_left: int = 0
    window_top: int = 0


class WindowGuard:
    def __init__(self) -> None:
        self.user32 = ctypes.windll.user32
        self.kernel32 = ctypes.windll.kernel32

    def foreground(self) -> WindowInfo | None:
        handle = self.user32.GetForegroundWindow()
        return self.describe(handle) if handle else None

    def describe(self, handle: int) -> WindowInfo | None:
        if not handle or not self.user32.IsWindow(handle):
            return None
        length = self.user32.GetWindowTextLengthW(handle)
        title = ctypes.create_unicode_buffer(length + 1)
        self.user32.GetWindowTextW(handle, title, len(title))
        class_name = ctypes.create_unicode_buffer(256)
        self.user32.GetClassNameW(handle, class_name, len(class_name))
        pid = wintypes.DWORD()
        self.user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        rect = wintypes.RECT()
        # A window can be destroyed/recreated between IsWindow() and this call
        # (common while WeGame hands off to NIKKE).  Treat the stale handle as
        # unavailable so callers can reacquire a fresh HWND instead of using a
        # zero-sized/invalid client rectangle.
        if not self.user32.GetClientRect(handle, ctypes.byref(rect)):
            return None
        # 客户区左上角屏幕坐标：对客户区 (0,0) 调 ClientToScreen 转换。
        # 顶层窗口 GetClientRect 的 left/top 恒为 0，故直接转换原点即可。
        origin = wintypes.POINT(0, 0)
        if not self.user32.ClientToScreen(handle, ctypes.byref(origin)):
            win_left, win_top = 0, 0
        else:
            win_left, win_top = int(origin.x), int(origin.y)
        return WindowInfo(handle, title.value, class_name.value, pid.value, self._process_name(pid.value), rect.right - rect.left, rect.bottom - rect.top, self.user32.GetSystemMetrics(0), self.user32.GetSystemMetrics(1), self._dpi(handle), win_left, win_top)

    def matches(self, info: WindowInfo | None, signature: WindowSignature) -> tuple[bool, str]:
        if info is None:
            return False, "未找到前台窗口"
        if signature.process_name and info.process_name.lower() != signature.process_name.lower():
            return False, "前台进程不匹配"
        # 类名比较前先归一化：WPF 窗口类名带随实例变化的 GUID（HwndWrapper[name;;GUID]），
        # 直接严格相等会让宏永远失配（鸣潮启动宏“等待平台窗口超时”的根因）。
        if signature.class_name and normalize_class_name(info.class_name) != normalize_class_name(signature.class_name):
            return False, "前台窗口类不匹配"
        if signature.title_pattern and not re.search(signature.title_pattern, info.title, re.IGNORECASE):
            return False, "前台窗口标题不匹配"
        return True, "OK"

    def find_window(self, signature: WindowSignature) -> int:
        """按签名遍历所有顶层窗口，返回首个匹配的窗口句柄；未找到返回 0。

        匹配规则与 matches() 一致：进程名/类名/标题，空字段视为不校验。
        用于在播放宏前定位游戏窗口并自动激活，避免总控台自身占据前台导致校验失败。
        """
        matched: list[int] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def enum_proc(handle: int, _lparam: int) -> bool:
            info = self.describe(handle)
            if info is None:
                return True
            ok, _ = self.matches(info, signature)
            if ok:
                matched.append(handle)
                return False  # 找到即停止枚举
            return True

        self.user32.EnumWindows(enum_proc, 0)
        return matched[0] if matched else 0

    def _bring_to_forefront_basic(self, handle: int) -> bool:
        """把指定窗口激活到前台。返回是否成功调用了 SetForegroundWindow。

        Windows 对 SetForegroundWindow 有严格限制：只有当调用进程已在前台、
        或目标窗口属于调用线程时才允许直接切换。这里组合使用：
        1. ShowWindow(SW_RESTORE) 还原最小化的窗口
        2. BringWindowToTop 提到 Z 序顶部
        3. SetForegroundWindow 尝试激活
        即使 SetForegroundWindow 因限制失败，前两步通常也足以让窗口可见，
        随后 player.start 的前台校验有更高概率通过。
        """
        if not handle or not self.user32.IsWindow(handle):
            return False
        try:
            self.user32.ShowWindow(handle, 9)  # SW_RESTORE
            self.user32.BringWindowToTop(handle)
            # 允许 SetForegroundWindow 在受限时仍尝试（返回 0 表示未成功）
            ok = self.user32.SetForegroundWindow(handle)
            return bool(ok)
        except Exception:
            return False


    # Retrying foreground activation is shared by launch macros and per-action
    # focus recovery.
    def bring_to_forefront(self, handle: int, retries: int = 5) -> bool:
        if not handle or not self.user32.IsWindow(handle):
            return False
        for _ in range(max(1, retries)):
            attached = False
            foreground_thread = 0
            current_thread = 0
            try:
                self.user32.ShowWindow(handle, 9)
                self.user32.BringWindowToTop(handle)
                foreground = self.user32.GetForegroundWindow()
                foreground_thread = self.user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
                current_thread = self.kernel32.GetCurrentThreadId()
                if foreground_thread and foreground_thread != current_thread:
                    attached = bool(self.user32.AttachThreadInput(current_thread, foreground_thread, True))
                try:
                    activated = bool(self.user32.SetForegroundWindow(handle))
                    self.user32.SetActiveWindow(handle)
                    self.user32.SetFocus(handle)
                finally:
                    if attached:
                        self.user32.AttachThreadInput(current_thread, foreground_thread, False)
                if activated:
                    return True
                if self.user32.GetForegroundWindow() == handle:
                    return True
                self.user32.keybd_event(0x12, 0, 0, 0)
                self.user32.keybd_event(0x12, 0, 2, 0)
                self.user32.SetForegroundWindow(handle)
                if self.user32.GetForegroundWindow() == handle:
                    return True
            except Exception:
                pass
            time.sleep(0.08)
        return False

    def _process_name(self, process_id: int) -> str:
        try:
            handle = self.kernel32.OpenProcess(0x1000, False, process_id)
            if not handle:
                return ""
            try:
                buffer = ctypes.create_unicode_buffer(32768)
                size = wintypes.DWORD(len(buffer))
                if self.kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                    return os.path.basename(buffer.value)
                return ""
            finally:
                self.kernel32.CloseHandle(handle)
        except Exception:
            return ""

    def _dpi(self, handle: int) -> int:
        try:
            return self.user32.GetDpiForWindow(handle)
        except Exception:
            return 0
