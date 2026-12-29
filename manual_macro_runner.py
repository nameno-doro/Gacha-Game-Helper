"""宏库「手动试运行」通道：直接驱动宏回放，不交给 Scheduler 管理。

设计动机
--------
Scheduler 在任务结束后会执行一整套收尾动作（`_run_post_task_lifecycle`、
`_release_mumu_task`、`_cleanup_all_mumu_processes` 等）：按配置关闭游戏进程、
关闭 MuMu 实例、执行 stop_pre_launch / stop_macro。这套逻辑对"每日自动调度"
是必要的，但宏库里的手动试运行只是临时回放几段前台操作，跑完却把游戏或
模拟器一起关掉会很难受。

因此宏库的手动运行不再把宏包成 TaskRequest 提交给调度器，而是用本模块
直连 `MacroTaskHandle`：只负责前台宏回放本身，回放结束后游戏保持原状，
交还给用户接管。

约束
----
本模块刻意不导入 process_manager / scheduler：任何"收尾清理"都不应该从这条
通道里发生。`tests/test_manual_macro_runner.py` 里有对应的护栏测试，防止后续
改动把清理动作误加进来。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from macro_engine.runtime import MacroTaskHandle


class ManualMacroRunner:
    """一次手动宏回放的运行体：可启动、可等待结束、可暂停、可停止。

    典型用法（UI 侧）：
    - 后台线程调用 ``start()``，失败立即拿到原因；成功则继续
      ``run_until_finished()`` 阻塞轮询，结束后用 ``result()`` 取终态；
    - UI 线程随时可以调用 ``pause()`` / ``resume()`` / ``stop()``。

    线程安全说明：``handle`` 只在 ``start()`` 中赋值一次，其它读取都是
    属性访问；暂停/停止最终落到 MacroPlayer 自身的 Event，天然线程安全。
    """

    # 轮询间隔：宏回放是前台输入操作，200ms 足以反映结束/停止状态，
    # 又不会给 UI 线程造成明显负担。
    POLL_INTERVAL_SEC = 0.2

    def __init__(
        self,
        macro_path: Path | str,
        loop_count: int = 1,
        speed: float = 1.0,
        start_pos: tuple[int, int] | None = None,
        handle_factory=None,
    ) -> None:
        self.macro_path = Path(macro_path)
        self.loop_count = int(loop_count)
        self.speed = float(speed)
        self.start_pos = start_pos
        # 允许测试注入假句柄；生产路径使用与调度器同款的 MacroTaskHandle
        self._handle_factory = handle_factory or self._build_handle
        self.handle = None
        self._done = threading.Event()
        self._stop_requested = False
        self._stop_reason = ""

    def _build_handle(self) -> MacroTaskHandle:
        """构造默认宏回放句柄：复用调度器同款的 MacroTaskHandle。

        这样宏录制格式、窗口校验、速度/循环参数与自动调度完全一致，
        区别只在于后续是否执行收尾清理。
        """
        return MacroTaskHandle(
            self.macro_path,
            loop_count=self.loop_count,
            speed=self.speed,
            start_pos=self.start_pos,
        )

    def start(self) -> tuple[bool, str]:
        """创建句柄并启动宏回放，返回 (是否启动成功, 说明文案)。"""
        handle = self._handle_factory()
        started, message = handle.start()
        if started:
            self.handle = handle
        else:
            # 启动失败（宏文件损坏、窗口不匹配等）直接标记结束，
            # 避免调用方 run_until_finished() 空转。
            self._done.set()
        return started, message

    @property
    def started(self) -> bool:
        """句柄是否已成功创建（不代表回放仍在进行）。"""
        return self.handle is not None

    @property
    def running(self) -> bool:
        """回放线程是否仍在进行；未启动、已结束、已停止都返回 False。"""
        handle = self.handle
        if handle is None or self._done.is_set():
            return False
        return handle.poll() is None

    @property
    def paused(self) -> bool:
        """当前是否处于暂停状态（供 UI 切换按钮文案）。"""
        player = self._player()
        return bool(player is not None and getattr(player, "paused", False))

    def _player(self):
        """取内部 MacroPlayer；注入的假句柄没有 player 时返回 None。"""
        return getattr(self.handle, "player", None)

    def poll(self) -> int | None:
        """轮询回放状态；返回非 None 表示已结束（值为退出码）。

        句柄未创建（启动失败）但已标记结束时返回 1，确保调用方不会空转。
        """
        handle = self.handle
        if handle is None:
            return 1 if self._done.is_set() else None
        result = handle.poll()
        if result is not None:
            self._done.set()
        return result

    def run_until_finished(self, interval: float | None = None) -> None:
        """阻塞轮询直到回放结束，供后台线程调用。

        同时兼顾两种终止条件：句柄报出退出码，或已调用过 stop()/
        启动失败标记结束（避免启动失败时在此处忙等）。
        """
        delay = self.POLL_INTERVAL_SEC if interval is None else interval
        while self.poll() is None and not self._done.is_set():
            time.sleep(delay)

    def pause(self) -> bool:
        """暂停回放；返回 False 表示当前没有可暂停的句柄。"""
        player = self._player()
        if player is None:
            return False
        player.pause()
        return True

    def resume(self) -> bool:
        """继续回放；返回 False 表示当前没有可继续的句柄。"""
        player = self._player()
        if player is None:
            return False
        player.resume()
        return True

    def stop(self, reason: str = "用户停止") -> None:
        """停止回放：只终止宏线程本身，不触碰游戏或模拟器进程。"""
        self._stop_requested = True
        self._stop_reason = reason
        handle = self.handle
        if handle is None:
            self._done.set()
            return
        player = self._player()
        if player is not None:
            player.stop(reason)
        else:
            # 兜底：句柄没有 player 时退回通用 terminate
            try:
                handle.terminate()
            except Exception:
                pass
        self._done.set()

    def result(self) -> tuple[str, str]:
        """汇总终态，返回 (状态, 说明)；状态为 success / failed / stopped。

        说明：手动通道不判定业务结果，只按宏回放是否完整跑完给出结论。
        """
        if self.handle is None:
            return "failed", self._stop_reason or "宏未启动"
        if self._stop_requested:
            return "stopped", self._stop_reason or "已停止回放"
        message = str(getattr(self.handle, "error_message", "") or "")
        if self.handle.returncode == 0:
            return "success", "宏回放完成"
        return "failed", message or "宏回放未完成"
