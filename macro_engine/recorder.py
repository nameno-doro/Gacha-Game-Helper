from __future__ import annotations

import ctypes
import os
import threading
import time
from ctypes import wintypes

from .models import MacroAction

# 录制器诊断日志：直接用文件写，避免 logging 模块的缓存问题。
# 路径：总控台根目录/recorder.log（相对于 macro_engine/..）
_DIAG_LOG_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "recorder.log")
)

def _diag(msg: str, *args) -> None:
    """写入诊断日志，每次调用都 flush 确保不丢失。"""
    try:
        if args:
            msg = msg % args
        ts = time.perf_counter()
        with open(_DIAG_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{ts:.3f} [{threading.current_thread().name}] {msg}\n")
            f.flush()
    except Exception:
        pass

# 低级鼠标钩子消息 → (事件名, 按钮) 映射。
# 提到模块级常量，避免每次 mouse_proc 回调都重建字典——
# WH_MOUSE_LL 回调耗时过长（>~300ms）会被 Windows 自动摘除钩子，
# 表现为鼠标卡死。录制启动宏时平台窗口鼠标移动事件密度高，
# 回调内重建字典会放大单帧耗时，触发超时摘除。
_MOUSE_MESSAGE_MAP = {
    0x0200: ("mouse_move", None),
    0x0201: ("mouse_down", "left"),
    0x0202: ("mouse_up", "left"),
    0x0204: ("mouse_down", "right"),
    0x0205: ("mouse_up", "right"),
    0x0207: ("mouse_down", "middle"),
    0x0208: ("mouse_up", "middle"),
}


def _configure_hook_api(user32) -> None:
    """Declare pointer-sized ctypes signatures used by low-level hooks."""
    # Without argtypes ctypes treats Python integers as 32-bit c_int values.
    # lParam is an address to KBDLLHOOKSTRUCT/MSLLHOOKSTRUCT, so forwarding a
    # hook event on 64-bit Windows otherwise raises OverflowError and prevents
    # the event from reaching the rest of the hook chain.
    user32.CallNextHookEx.argtypes = [
        wintypes.HHOOK,
        ctypes.c_int,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.CallNextHookEx.restype = wintypes.LPARAM


class MacroRecorder:
    """Windows low-level keyboard/mouse recorder with F6/F7 reserved."""

    def __init__(self) -> None:
        self.actions: list[MacroAction] = []
        self.recording = False
        self.absolute_mode = True
        self.record_mouse_move = True
        self._start_time = 0.0
        self._previous = (0, 0)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._keyboard_proc = None
        self._mouse_proc = None
        self._keyboard_hook = None
        self._mouse_hook = None
        self.stop_requested = False
        # 钩子安装失败标志：界面据此判断录制是否真正就绪
        self.hook_failed = False
        self.hook_error = ""
        # 暂停/继续状态：暂停期间不记录事件，恢复后时间戳连续
        self.paused = False
        self._pause_start_time = 0.0
        self._total_paused_time = 0.0
        # 窗口相对坐标模式的原点（客户区左上角屏幕坐标），由 MacroService.begin_recording 注入。
        # (0, 0) 表示未注入，此时非绝对模式回落为鼠标相对位移（保持历史行为）。
        self.window_origin: tuple[int, int] = (0, 0)

    def start(self) -> None:
        if self.recording:
            return
        # 防御性清理：确保没有残留钩子。如果上一次 stop() 因异常等原因
        # 没有走到 _unhook()，旧钩子会残留在系统中，导致第二次录制时
        # 钩子链加倍 → 回调耗时翻倍 → 鼠标卡死。
        self._unhook()
        self.actions = []
        self.recording = True
        self.stop_requested = False
        self.hook_failed = False
        self.hook_error = ""
        self._start_time = time.perf_counter()
        self._previous = self._cursor()
        self.paused = False
        self._pause_start_time = 0.0
        self._total_paused_time = 0.0
        # 重置窗口原点，避免上一次录制的原点残留；由 begin_recording 重新注入
        self.window_origin = (0, 0)
        # 主动触发垃圾回收并临时禁用：第一次录制后产生的 MacroAction 等垃圾
        # 会在第二次录制期间触发 Python GC Stop-The-World 暂停，
        # 导致 WH_MOUSE_LL 回调拿不到 GIL → 鼠标光标冻结。
        # 录制只在几个到几十秒内，禁用 GC 不会造成内存问题。
        import gc
        gc.collect()
        gc.disable()
        self._thread = threading.Thread(target=self._hook_loop, daemon=True, name="macro-recorder")
        self._thread.start()
        _diag("start() ok, recording=%s thread=%s", self.recording, self._thread.ident)

    def pause(self) -> None:
        """暂停录制：暂停期间不记录事件，恢复后时间戳保持连续。

        同时清理暂停触发瞬间可能误录的尾随鼠标按下/抬起事件。
        """
        if not self.recording or self.paused:
            return
        self.paused = True
        self._pause_start_time = time.perf_counter()
        # 清理尾随的误触鼠标按下/抬起事件（200ms 内的）
        with self._lock:
            elapsed_now = self._elapsed()
            for i in range(len(self.actions) - 1, -1, -1):
                a = self.actions[i]
                if a.type in ("mouse_down", "mouse_up") and elapsed_now - a.time_ms < 200.0:
                    self.actions.pop(i)
                else:
                    break

    def resume(self, sync_actions: list[MacroAction] | None = None) -> None:
        """继续录制：累计暂停时长，使恢复后的时间戳连续。

        若 *sync_actions* 非空（例如界面在暂停期间编辑了动作列表），
        则用它替换内部动作列表，避免编辑内容在 stop() 时丢失。
        """
        if not self.recording or not self.paused:
            return
        self._total_paused_time += time.perf_counter() - self._pause_start_time
        self.paused = False
        if sync_actions is not None:
            with self._lock:
                self.actions = list(sync_actions)

    def stop(self) -> list[MacroAction]:
        self.recording = False
        # 恢复垃圾回收（录制期间禁用以防止 STW 暂停冻鼠标）
        import gc
        gc.enable()
        if self._thread_id:
            ctypes.windll.user32.PostThreadMessageW(self._thread_id, 0x0012, 0, 0)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._unhook()
        self._thread = None
        _diag("stop() complete, actions=%d, recording=%s", len(self.actions), self.recording)
        with self._lock:
            # 窗口相对模式下 mouse_move 不压缩，保留全部客户区坐标帧
            win_left, win_top = self.window_origin
            is_wrel = not self.absolute_mode and (win_left != 0 or win_top != 0)
            return self.compress_mouse_moves(list(self.actions), window_relative=is_wrel)

    def record_key(self, key: int, down: bool) -> None:
        if key == 0x76 and down:
            _diag("F7 pressed, stop_requested=True recording=False, thread=%s",
                            threading.current_thread().name)
            self.stop_requested = True
            self.recording = False
            return
        if self.recording and not self.paused and key not in (0x75, 0x76, 0x1B):
            self._append(MacroAction("key_down" if down else "key_up", self._elapsed(), key=key))

    def record_mouse(self, event: str, x: int, y: int, button: str | None = None, delta: int | None = None) -> None:
        """记录鼠标事件，按 absolute_mode 与 window_origin 选择坐标语义。

        - absolute_mode=True：存屏幕绝对像素（relative=False）
        - absolute_mode=False 且 window_origin 非零：存窗口客户区相对坐标（relative=True）
        - absolute_mode=False 且 window_origin 为零：存鼠标相对位移 dx/dy（relative=True，历史行为）
        """
        if not self.recording or self.paused:
            return
        win_left, win_top = self.window_origin
        # 窗口相对坐标模式：原点已注入（非零），此时存客户区像素偏移
        window_relative = not self.absolute_mode and (win_left != 0 or win_top != 0)
        if event == "mouse_move" and not self.record_mouse_move:
            self._previous = (x, y)
            return
        if window_relative:
            rel_x = x - win_left
            rel_y = y - win_top
            # mouse_move 保留抖动过滤，避免事件暴增（按相邻帧位移阈值判断）
            if event == "mouse_move":
                dx, dy = x - self._previous[0], y - self._previous[1]
                if abs(dx) < 8 and abs(dy) < 8:
                    self._previous = (x, y)
                    return
            self._previous = (x, y)
            self._append(MacroAction(event, self._elapsed(), x=rel_x, y=rel_y, button=button, delta=delta, relative=True))
        elif event == "mouse_move" and not self.absolute_mode:
            # 旧版鼠标相对位移（无窗口原点时的兜底，保持历史行为）
            dx, dy = x - self._previous[0], y - self._previous[1]
            self._previous = (x, y)
            if abs(dx) < 8 and abs(dy) < 8:
                return
            self._append(MacroAction(event, self._elapsed(), x=dx, y=dy, relative=True))
        else:
            # 绝对坐标逻辑：mouse_move 同样需要抖动过滤，避免事件暴增导致
            # WH_MOUSE_LL 回调耗时累积触发 Windows 钩子超时摘除（鼠标卡死）
            if event == "mouse_move":
                dx, dy = x - self._previous[0], y - self._previous[1]
                self._previous = (x, y)
                if abs(dx) < 8 and abs(dy) < 8:
                    return
            else:
                self._previous = (x, y)
            self._append(MacroAction(event, self._elapsed(), x=x, y=y, button=button, delta=delta, relative=False))

    def _append(self, action: MacroAction) -> None:
        with self._lock:
            self.actions.append(action)

    def _elapsed(self) -> float:
        """从录制开始至今的毫秒数，扣除累计暂停时长。"""
        return (time.perf_counter() - self._start_time - self._total_paused_time) * 1000.0

    @staticmethod
    def compress_mouse_moves(actions: list[MacroAction], max_interval_ms: float = 16.0, window_relative: bool = False) -> list[MacroAction]:
        """压缩连续 mouse_move，按坐标语义采用不同策略。

        - 旧版鼠标相对位移（relative=True，非窗口相对）：相邻帧累加 dx/dy，保留合并结果
        - 窗口相对坐标模式（window_relative=True）：mouse_move 不压缩，保留全部帧，
          避免把客户区绝对像素当位移累加导致坐标错误
        - 绝对坐标（relative=False）：相邻帧取最后一帧覆盖前帧
        """
        result: list[MacroAction] = []
        for action in actions:
            previous = result[-1] if result else None
            is_mergeable_move = (
                action.type == "mouse_move"
                and previous is not None
                and previous.type == "mouse_move"
                and action.time_ms - previous.time_ms <= max_interval_ms
            )
            if is_mergeable_move and not window_relative and action.relative and previous.relative:
                # 旧版鼠标相对位移：累加 dx/dy
                previous.x = (previous.x or 0) + (action.x or 0)
                previous.y = (previous.y or 0) + (action.y or 0)
                previous.time_ms = action.time_ms
            elif is_mergeable_move and not (action.relative and previous.relative):
                # 绝对坐标：相邻帧取最后一帧覆盖
                previous.x = action.x
                previous.y = action.y
                previous.time_ms = action.time_ms
            else:
                # 窗口相对模式（window_relative=True）或其它情况：保留全部帧
                result.append(action)
        return result

    @staticmethod
    def _cursor() -> tuple[int, int]:
        point = ctypes.wintypes.POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(point))
        return point.x, point.y

    def _hook_loop(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = kernel32.GetCurrentThreadId()
        callback_type = ctypes.WINFUNCTYPE(wintypes.LPARAM, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        _configure_hook_api(user32)

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_void_p)]

        class POINT(ctypes.Structure):
            _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

        class MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("pt", POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_void_p)]

        def key_proc(code, message, address):
            if code >= 0 and self.recording and not self.paused:
                data = ctypes.cast(address, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if message in (0x0100, 0x0104):
                    self.record_key(int(data.vkCode), True)
                elif message in (0x0101, 0x0105):
                    self.record_key(int(data.vkCode), False)
            return user32.CallNextHookEx(None, code, message, address)

        # mouse_move 节流计数器：高频鼠标移动（虚幻引擎等游戏可达 1000Hz）下，
        # 每帧进入 Python 处理会导致光标视觉卡顿。每 _MOVE_THROTTLE 帧才处理一次，
        # 其余直接返回，把 Python 侧处理频率降到 ~100Hz，足够录制又不卡光标。
        _move_counter = [0]
        _MOVE_THROTTLE = 8

        def mouse_proc(code, message, address):
            if code >= 0 and self.recording and not self.paused:
                # mouse_move 的快速路径：尽量减少 Python 操作，避免高频鼠标移动
                # 下回调耗时累积导致光标视觉卡顿（虚幻引擎等游戏鼠标事件密度高）。
                if message == 0x0200:
                    if not self.record_mouse_move:
                        # 不记录移动时跳过 cast 和 record_mouse
                        return user32.CallNextHookEx(None, code, message, address)
                    # 节流：每 N 帧才处理一次，其余直接放行不进 Python 逻辑
                    _move_counter[0] += 1
                    if _move_counter[0] % _MOVE_THROTTLE != 0:
                        return user32.CallNextHookEx(None, code, message, address)
                    data = ctypes.cast(address, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    x, y = int(data.pt.x), int(data.pt.y)
                    # 内联抖动过滤，避免调 record_mouse 的函数开销
                    px, py = self._previous
                    if abs(x - px) < 8 and abs(y - py) < 8:
                        self._previous = (x, y)
                        return user32.CallNextHookEx(None, code, message, address)
                    self._previous = (x, y)
                    # 超过阈值才进 record_mouse 走坐标转换分支
                    self.record_mouse("mouse_move", x, y)
                    return user32.CallNextHookEx(None, code, message, address)
                data = ctypes.cast(address, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                if message == 0x020A:
                    delta = ctypes.c_short(data.mouseData >> 16).value
                    self.record_mouse("mouse_scroll", int(data.pt.x), int(data.pt.y), delta=delta)
                else:
                    mapped = _MOUSE_MESSAGE_MAP.get(message)
                    if mapped is not None:
                        event, button = mapped
                        self.record_mouse(event, int(data.pt.x), int(data.pt.y), button=button)
            return user32.CallNextHookEx(None, code, message, address)

        self._keyboard_proc = callback_type(key_proc)
        self._mouse_proc = callback_type(mouse_proc)
        # 关键：64 位 Python 下必须显式声明 GetModuleHandleW 的返回值类型为
        # HMODULE（64 位指针），否则 ctypes 默认按 c_int（32 位）截断句柄，
        # 导致 SetWindowsHookExW 拿到错误的模块句柄，返回 0 并报
        # ERROR_MOD_NOT_FOUND(126) —— 这正是“钩子被拦截”假象的真实根因。
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        user32.SetWindowsHookExW.restype = wintypes.HHOOK
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, callback_type, wintypes.HMODULE, wintypes.DWORD]
        module = kernel32.GetModuleHandleW(None)
        self._keyboard_hook = user32.SetWindowsHookExW(13, self._keyboard_proc, module, 0)
        self._mouse_hook = user32.SetWindowsHookExW(14, self._mouse_proc, module, 0)
        if not self._keyboard_hook or not self._mouse_hook:
            # 钩子安装失败：记录失败原因供界面查询，而非静默退出
            err = kernel32.GetLastError()
            failed = []
            if not self._keyboard_hook:
                failed.append("键盘钩子")
            if not self._mouse_hook:
                failed.append("鼠标钩子")
            self.hook_failed = True
            self.hook_error = "安装 %s 失败（GetLastError=%d）。常见原因：权限不足、安全软件拦截，或 64 位模块句柄截断。" % ("、".join(failed), err)
            self.recording = False
            self._unhook()
            return
        _diag("_hook_loop 钩子安装成功 kb=0x%x mh=0x%x thread_id=%d",
                        self._keyboard_hook, self._mouse_hook, self._thread_id)
        message = wintypes.MSG()
        while self.recording:
            # 一次性 pump 完所有积压消息，避免鼠标移动密集时消息队列积压。
            # 钩子回调在 DispatchMessageW 里同步执行，若 pump 不及时，
            # Windows 会认为低级钩子无响应（LowTimeroutHooks ~300ms）而摘除钩子，
            # 表现为鼠标卡死。PM_REMOVE 表示取出后移除。
            pumped = 0
            while user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 1) and pumped < 64:
                user32.DispatchMessageW(ctypes.byref(message))
                pumped += 1
            if pumped == 0:
                # 无消息时短暂让出 CPU；MsgWaitForMultipleObjects 比 sleep 更及时，
                # 但 ctypes 调用不释放 GIL，这里用极短 sleep 保证钩子线程能快速响应
                time.sleep(0.001)

    def _unhook(self) -> None:
        user32 = ctypes.windll.user32
        # 声明 UnhookWindowsHookEx 的 argtypes，否则 ctypes 默认按 c_int（32 位）
        # 传递参数，64 位 HHOOK 句柄高 32 位被截断导致卸载静默失败。
        # 残留的旧钩子会与新钩子组成双倍钩子链，每帧回调耗时翻倍，
        # 触发 Windows 低级钩子超时摘除机制，表现为二次录制必然卡死。
        user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        kh, mh = self._keyboard_hook, self._mouse_hook
        if kh or mh:
            _diag("_unhook() keyboard=%s mouse=%s",
                           hex(kh) if kh else 0, hex(mh) if mh else 0)
        for hook in (kh, mh):
            if hook:
                user32.UnhookWindowsHookEx(hook)
        self._keyboard_hook = None
        self._mouse_hook = None
        self._thread_id = 0
        if kh or mh:
            _diag("_unhook() complete (keyboard=None mouse=None)")
