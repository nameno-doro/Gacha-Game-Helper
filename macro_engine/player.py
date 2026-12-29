from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes

from .models import Macro, MacroAction
from .window_guard import WindowGuard


# 窗口尺寸容差：当前窗口客户区与录制尺寸的相对偏差在 ±10% 内即允许回放，
# 回放时把窗口相对坐标按「当前尺寸 / 录制尺寸」等比映射到新窗口上。
# 动机：窗口被意外拖动/拉伸后尺寸对不上（如雷神加速器 1533×957 → 1530×957），
# 旧逻辑要求像素级完全相等，会让宏彻底无法运行。
WINDOW_SIZE_TOLERANCE = 0.10


def _relative_deviation(recorded: int, current: int) -> float:
    """返回当前尺寸相对录制尺寸的偏差比例（变大为正），录制值缺失时返回 0.0。"""
    if recorded <= 0:
        return 0.0
    return (current - recorded) / recorded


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
        # 窗口尺寸校验：录入尺寸仅作基准，允许 ±WINDOW_SIZE_TOLERANCE 的相对偏差。
        # 偏差在容差内时由 _send 把窗口相对坐标等比映射到当前尺寸；
        # 超出容差说明窗口比例变化过大，等比映射会点错位置，仍拒绝运行并提示重录。
        if macro.meta.window_width and macro.meta.window_height:
            dev_w = _relative_deviation(macro.meta.window_width, info.width)
            dev_h = _relative_deviation(macro.meta.window_height, info.height)
            if max(abs(dev_w), abs(dev_h)) > WINDOW_SIZE_TOLERANCE:
                return False, (
                    "当前窗口尺寸 %dx%d 与录制尺寸 %dx%d 偏差超过 %d%%，请重新录制宏"
                    % (info.width, info.height, macro.meta.window_width,
                       macro.meta.window_height, int(WINDOW_SIZE_TOLERANCE * 100))
                )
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
                self._send(action, macro.meta, (info.window_left, info.window_top), (info.width, info.height))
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
    def _scale_point(action: MacroAction, macro_meta: object | None, window_size: tuple[int, int] | None) -> tuple[int, int]:
        """把录制的客户区坐标按当前窗口尺寸等比映射，返回新的客户区坐标。

        仅对「窗口相对坐标」生效；录制尺寸缺失或与当前尺寸一致时原样返回。
        映射公式：new = old × 当前尺寸 / 录制尺寸，用于窗口被拖动/拉伸后
        点击位置仍落在同一相对位置上（UI 内容随窗口等比重排的场景）。
        """
        x, y = action.x or 0, action.y or 0
        if not window_size or not macro_meta:
            return x, y
        if getattr(macro_meta, "coordinate_mode", "absolute") != "window_relative":
            return x, y
        rec_w = int(getattr(macro_meta, "window_width", 0) or 0)
        rec_h = int(getattr(macro_meta, "window_height", 0) or 0)
        cur_w, cur_h = int(window_size[0] or 0), int(window_size[1] or 0)
        if rec_w <= 0 or rec_h <= 0 or cur_w <= 0 or cur_h <= 0:
            return x, y
        if (cur_w, cur_h) == (rec_w, rec_h):
            return x, y
        return round(x * cur_w / rec_w), round(y * cur_h / rec_h)

    @staticmethod
    def _send(action: MacroAction, macro_meta: object | None = None, window_origin: tuple[int, int] | None = None, window_size: tuple[int, int] | None = None) -> None:
        """发送一个输入事件，按 macro_meta.coordinate_mode 还原窗口相对坐标。

        - coordinate_mode == "window_relative" 且 action.relative：客户区偏移 + 当前窗口原点 → 屏幕绝对坐标
          （窗口尺寸与录制尺寸不一致时先经 _scale_point 等比映射）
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
                # 窗口相对坐标 → 先等比映射到当前尺寸，再加窗口原点还原为屏幕坐标
                win_left, win_top = window_origin or (0, 0)
                scaled_x, scaled_y = MacroPlayer._scale_point(action, macro_meta, window_size)
                abs_x = scaled_x + win_left
                abs_y = scaled_y + win_top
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
                scaled_x, scaled_y = MacroPlayer._scale_point(action, macro_meta, window_size)
                MacroPlayer._move_abs(scaled_x + win_left, scaled_y + win_top)
            flags = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}
            user32.mouse_event(flags.get(action.button or "left", flags["left"])[0 if action.type == "mouse_down" else 1], 0, 0, 0, 0)
        elif action.type == "mouse_scroll":
            user32.mouse_event(0x0800, 0, 0, action.delta or 0, 0)
