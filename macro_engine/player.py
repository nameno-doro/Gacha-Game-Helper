from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes

from .models import Macro, MacroAction
from .window_guard import WindowGuard


class MacroPlayer:
    """Foreground-only player. It verifies focus before every action."""

    def __init__(self, guard: WindowGuard | None = None) -> None:
        self.guard = guard or WindowGuard()
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._thread: threading.Thread | None = None
        self.error: str | None = None
        self.completed = False
        self.action_index = 0

    @property
    def paused(self) -> bool:
        return self._pause.is_set()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, macro: Macro, loop_count: int = 1, speed: float = 1.0, start_pos: tuple[int, int] | None = None) -> tuple[bool, str]:
        if self.running:
            return False, "宏已在运行"
        info, message = self._ensure_target_foreground(macro.meta.target)
        if info is None:
            return False, message
        if macro.meta.screen_width and (info.screen_width != macro.meta.screen_width or info.screen_height != macro.meta.screen_height):
            return False, "当前屏幕分辨率与录制环境不一致"
        if macro.meta.window_width and (info.width != macro.meta.window_width or info.height != macro.meta.window_height):
            return False, "当前窗口客户区尺寸与录制环境不一致"
        if macro.meta.dpi and info.dpi and info.dpi != macro.meta.dpi:
            return False, "当前窗口 DPI 与录制环境不一致"
        # 绝对模式窗口位置校验：录制用了绝对坐标且记录了窗口位置时，
        # 若当前窗口与录制时偏差过大则拒绝运行，提示用户改用窗口相对坐标录制。
        if macro.meta.coordinate_mode == "absolute" and (macro.meta.window_left or macro.meta.window_top):
            if abs(info.window_left - macro.meta.window_left) > 50 or abs(info.window_top - macro.meta.window_top) > 50:
                return False, "窗口位置已移动，请取消勾选「绝对坐标」重新录制"
        # 参数容错：0/负循环按 1 次，非正速度按 1.0
        if loop_count == 0:
            loop_count = 1
        if speed <= 0:
            speed = 1.0
        self._stop.clear()
        self.error = None
        self.completed = False
        self.action_index = 0
        self._thread = threading.Thread(target=self._play, args=(macro, loop_count, speed, start_pos), daemon=True, name="macro-player")
        self._thread.start()
        return True, "宏已开始"

    def stop(self, reason: str = "用户停止") -> None:
        self.error = reason
        self._stop.set()
        self._pause.clear()  # 解除暂停阻塞，让线程退出
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def pause(self) -> None:
        """暂停回放。对已暂停状态再次调用无副作用。"""
        self._pause.set()

    def resume(self) -> None:
        """继续回放。对非暂停状态再次调用无副作用。"""
        self._pause.clear()

    def _play(self, macro: Macro, loop_count: int = 1, speed: float = 1.0, start_pos: tuple[int, int] | None = None) -> None:
        try:
            # 可选起始坐标：回放前先把鼠标定位到指定屏幕坐标
            if start_pos is not None:
                self._move_abs(*start_pos)
            # loop_count == -1 表无限循环
            iterations = loop_count if loop_count != -1 else None
            count = 0
            while iterations is None or count < iterations:
                if self._stop.is_set():
                    return
                if self._play_single(macro, speed):
                    return
                count += 1
            self.completed = True
        except Exception as exc:
            self.error = f"回放异常: {exc}"

    def _play_single(self, macro: Macro, speed: float) -> bool:
        """执行一轮回放，返回 True 表示被中断应停止。"""
        previous_time = 0.0
        try:
            for index, action in enumerate(macro.actions):
                # 速度缩放延迟：原延迟 / speed
                delay_ms = max(0.0, (action.time_ms - previous_time) / speed)
                if self._wait_interruptible(delay_ms / 1000.0):
                    return True
                previous_time = action.time_ms
                info, message = self._ensure_target_foreground(macro.meta.target)
                if info is None:
                    self.error = "已停止：" + message
                    return True
                self._send(action, macro.meta, (info.window_left, info.window_top))
                self.action_index = index + 1
        except Exception as exc:
            self.error = f"回放异常: {exc}"
            return True
        return False

    def _ensure_target_foreground(self, signature):
        """Return the target foreground window, reclaiming focus if needed."""
        last_message = "未找到前台窗口"
        for _ in range(4):
            info = self.guard.foreground()
            matched, last_message = self.guard.matches(info, signature)
            if matched and info is not None:
                return info, last_message
            handle = self.guard.find_window(signature)
            if handle:
                try:
                    self.guard.bring_to_forefront(handle, retries=3)
                except TypeError:
                    self.guard.bring_to_forefront(handle)
                time.sleep(0.05)
        info = self.guard.foreground()
        matched, last_message = self.guard.matches(info, signature)
        return (info, last_message) if matched and info is not None else (None, last_message)

    def _wait_interruptible(self, seconds: float) -> bool:
        """Wait in short slices so ESC and pause work even during a long macro delay."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            # Pause check：暂停时阻塞，直到继续或停止
            while self._pause.is_set():
                if self._stop.wait(0.05):
                    return True
                if ctypes.windll.user32.GetAsyncKeyState(0x1B) & 0x8000:
                    self.error = "已通过 ESC 紧急停止"
                    self._stop.set()
                    return True
            if self._stop.wait(min(0.05, deadline - time.monotonic())):
                return True
            if ctypes.windll.user32.GetAsyncKeyState(0x1B) & 0x8000:
                self.error = "已通过 ESC 紧急停止"
                self._stop.set()
                return True
        return self._stop.is_set()

    @staticmethod
    def _move_abs(x: int, y: int) -> None:
        """将鼠标定位到屏幕绝对坐标（用于回放起始位置）。"""
        user32 = ctypes.windll.user32
        width, height = max(user32.GetSystemMetrics(0), 1), max(user32.GetSystemMetrics(1), 1)
        user32.mouse_event(0x8001, int(x * 65535 / width), int(y * 65535 / height), 0, 0)

    @staticmethod
    def _send(action: MacroAction, macro_meta: object | None = None, window_origin: tuple[int, int] | None = None) -> None:
        """发送一个输入事件，按 macro_meta.coordinate_mode 还原窗口相对坐标。

        - coordinate_mode == "window_relative" 且 action.relative：客户区偏移 + 当前窗口原点 → 屏幕绝对坐标
        - coordinate_mode == "absolute" 且 action.relative：旧版鼠标相对位移（MOUSEEVENTF_MOVE）
        - action.relative == False：屏幕绝对坐标（MOUSEEVENTF_ABSOLUTE）
        """
        user32 = ctypes.windll.user32
        if action.type == "key_down":
            user32.keybd_event(action.key or 0, 0, 0, 0)
        elif action.type == "key_up":
            user32.keybd_event(action.key or 0, 0, 0x0002, 0)
        elif action.type == "mouse_move":
            if macro_meta and getattr(macro_meta, "coordinate_mode", "absolute") == "window_relative" and action.relative:
                # 窗口相对坐标 → 还原为屏幕绝对坐标
                win_left, win_top = window_origin or (0, 0)
                abs_x = (action.x or 0) + win_left
                abs_y = (action.y or 0) + win_top
                width, height = max(user32.GetSystemMetrics(0), 1), max(user32.GetSystemMetrics(1), 1)
                user32.mouse_event(0x8001, int(abs_x * 65535 / width), int(abs_y * 65535 / height), 0, 0)
            elif action.relative:
                # 旧版鼠标相对位移
                user32.mouse_event(0x0001, action.x or 0, action.y or 0, 0, 0)
            else:
                width, height = max(user32.GetSystemMetrics(0), 1), max(user32.GetSystemMetrics(1), 1)
                user32.mouse_event(0x8001, int((action.x or 0) * 65535 / width), int((action.y or 0) * 65535 / height), 0, 0)
        elif action.type in ("mouse_down", "mouse_up"):
            # 窗口相对模式下，mouse_down/up 也携带客户区坐标，需先把光标定位到对应屏幕坐标
            if macro_meta and getattr(macro_meta, "coordinate_mode", "absolute") == "window_relative" and action.relative:
                win_left, win_top = window_origin or (0, 0)
                MacroPlayer._move_abs((action.x or 0) + win_left, (action.y or 0) + win_top)
            flags = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}
            user32.mouse_event(flags.get(action.button or "left", flags["left"])[0 if action.type == "mouse_down" else 1], 0, 0, 0, 0)
        elif action.type == "mouse_scroll":
            user32.mouse_event(0x0800, 0, 0, action.delta or 0, 0)
