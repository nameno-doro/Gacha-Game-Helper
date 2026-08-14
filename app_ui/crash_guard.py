"""全局崩溃兜底：让所有未捕获异常都可见，不再被 pythonw 静默吞掉。

本模块在 launcher 启动最早期调用 install()，一次性完成：
1. 把 sys.stderr / sys.stdout 重定向到 crash.log 文件 + 内存缓冲，
   解决 pythonw.exe 无控制台时 std 流为 None 导致的静默崩溃。
2. 安装全局 sys.excepthook，把未捕获异常写入 crash.log。
3. 包装 threading.Thread，让子线程内的未捕获异常也进入同一个记录路径。
4. 提供 safe_slot 装饰器，给 PySide6 槽函数加异常捕获并写入日志面板。

设计目标：新项目迭代期总会有各种“点了没反应”，本模块确保任何异常
都能在 crash.log 和界面日志面板里看到，而非无声无息地丢失。
"""
from __future__ import annotations

import functools
import io
import os
import re
import sys
import threading
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

# crash.log 文件路径，由 install() 设置
_LOG_PATH: Path | None = None
# 内存缓冲：保存最近的异常摘要，供界面读取
_RECENT_ERRORS: list[str] = []
_MAX_RECENT = 20
# 原始 excepthook，用于链式调用
_orig_excepthook = sys.excepthook
# 原始 Thread.run，用于还原
_orig_thread_run: Any = None


class _StreamRedirector:
    """把写入转发到日志文件，同时缓存最近内容供界面读取。

    替代 pythonw 下为 None 的 sys.stderr / sys.stdout，
    使 print() 和 traceback 等标准库调用不再抛 AttributeError。
    """

    def __init__(self, log_file: Any, stream_name: str) -> None:
        self._log_file = log_file
        self._stream_name = stream_name
        # 内存缓冲，供 GUI 日志面板通过 recent_output() 读取
        self._buffer = io.StringIO()

    def write(self, text: str) -> int:
        try:
            timestamped = _timestamp_log_text(text)
            self._buffer.write(timestamped)
            if self._log_file is not None:
                self._log_file.write(timestamped)
                self._log_file.flush()
        except Exception:
            pass
        return len(text) if text else 0

    def flush(self) -> None:
        try:
            if self._log_file is not None:
                self._log_file.flush()
        except Exception:
            pass

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        raise OSError("redirected stream has no fileno")

    def getvalue(self) -> str:
        return self._buffer.getvalue()


_stderr_redirector: _StreamRedirector | None = None
_stdout_redirector: _StreamRedirector | None = None

_LOG_TIMESTAMP_RE = re.compile(
    r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d{1,6})?\]\s"
)


def _timestamp_log_text(text: str) -> str:
    """Prefix log lines that do not already carry a full timestamp."""
    if not text:
        return text
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    formatted: list[str] = []
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        ending = line[len(content):]
        if not content or _LOG_TIMESTAMP_RE.match(content):
            formatted.append(line)
        else:
            formatted.append(f"[{stamp}] {content}{ending}")
    return "".join(formatted)


def _record_error(exc_type: type, exc_value: BaseException, exc_tb: Any) -> None:
    """把一条完整异常 traceback 写入 crash.log 和内存缓冲。"""
    global _RECENT_ERRORS
    try:
        tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        header = f"\n{'=' * 60}\n[{stamp}] Uncaught exception\n{'=' * 60}\n"
        block = header + tb_text
        # 写入文件
        if _LOG_PATH is not None:
            with open(_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(block)
        # 写入内存缓冲
        _RECENT_ERRORS.append(block)
        if len(_RECENT_ERRORS) > _MAX_RECENT:
            _RECENT_ERRORS = _RECENT_ERRORS[-_MAX_RECENT:]
        # 同时写入 stderr 重定向器（供界面读取）
        if _stderr_redirector is not None:
            _stderr_redirector.write(block)
    except Exception:
        # 记录失败时不要二次崩溃
        pass


def _global_excepthook(exc_type: type, exc_value: BaseException, exc_tb: Any) -> None:
    """全局未捕获异常钩子：记录后调用原始钩子。"""
    _record_error(exc_type, exc_value, exc_tb)
    if _orig_excepthook is not None and _orig_excepthook is not _global_excepthook:
        try:
            _orig_excepthook(exc_type, exc_value, exc_tb)
        except Exception:
            pass


def _patch_threading() -> None:
    """包装 threading.Thread.run，让子线程未捕获异常也进入全局记录。

    Python 线程内未捕获异常默认只打印到 stderr（pythonw 下丢失），
    不触发 sys.excepthook。这里通过包装 run 方法统一捕获。
    """
    global _orig_thread_run
    if _orig_thread_run is not None:
        return  # 已包装，避免重复
    _orig_thread_run = threading.Thread.run

    def _wrapped_run(self_thread: threading.Thread) -> None:
        try:
            _orig_thread_run(self_thread)
        except Exception:
            exc_type, exc_value, exc_tb = sys.exc_info()
            _record_error(exc_type, exc_value, exc_tb)

    threading.Thread.run = _wrapped_run  # type: ignore[method-assign]


def install(log_dir: Path | str | None = None) -> None:
    """在进程启动最早期调用，安装全部异常兜底机制。

    Args:
        log_dir: crash.log 存放目录，默认为项目根目录。
    """
    global _LOG_PATH, _stderr_redirector, _stdout_redirector

    base = Path(log_dir) if log_dir else Path(__file__).resolve().parent.parent
    _LOG_PATH = base / "crash.log"

    # 打开日志文件（追加模式），失败时仍用内存缓冲兜底
    log_file = None
    try:
        log_file = open(_LOG_PATH, "a", encoding="utf-8")
        log_file.write(f"\n{'#' * 60}\n[{datetime.now()}] 总控台启动\n{'#' * 60}\n")
        log_file.flush()
    except Exception:
        log_file = None

    # 重定向 stderr / stdout（解决 pythonw 下为 None 的问题）
    _stderr_redirector = _StreamRedirector(log_file, "stderr")
    _stdout_redirector = _StreamRedirector(log_file, "stdout")
    sys.stderr = _stderr_redirector  # type: ignore[assignment]
    sys.stdout = _stdout_redirector  # type: ignore[assignment]

    # 安装全局异常钩子
    global _orig_excepthook
    _orig_excepthook = sys.excepthook
    sys.excepthook = _global_excepthook

    # 包装线程
    _patch_threading()


def safe_slot(func: Callable[..., Any]) -> Callable[..., Any]:
    """装饰器：给 PySide6 槽函数加异常捕获。

    槽函数内异常会被写入 crash.log 并尝试显示到界面日志面板。
    自动兼容“无参方法被带参信号连接”的情况（如 currentTextChanged
    连接到不接受参数的 reload_calendar），多余信号参数会被丢弃。

    用法：
        @safe_slot
        def start_selected(self): ...
    """
    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except TypeError as exc:
            # 信号传入了方法不需要的参数（如 currentTextChanged 传 str，
            # dateChanged 传 QDate，但方法签名只有 self）。
            # 丢弃多余参数重试：只保留 self（args[0]）。
            if args and "positional argument" in str(exc):
                try:
                    return func(args[0])
                except Exception:
                    exc_type, exc_value, exc_tb = sys.exc_info()
                    _record_error(exc_type, exc_value, exc_tb)
                    _notify_ui(args[0], exc_value, exc_type, exc_tb)
                    return None
            # 非参数数量问题的 TypeError，正常记录
            exc_type, exc_value, exc_tb = sys.exc_info()
            _record_error(exc_type, exc_value, exc_tb)
            _notify_ui(args[0] if args else None, exc_value, exc_type, exc_tb)
            return None
        except Exception:
            exc_type, exc_value, exc_tb = sys.exc_info()
            _record_error(exc_type, exc_value, exc_tb)
            _notify_ui(args[0] if args else None, exc_value, exc_type, exc_tb)
            return None

    return wrapper


def _notify_ui(self_obj: Any, exc_value: BaseException, exc_type: type, exc_tb: Any) -> None:
    """把异常写入界面日志面板和 InfoBar（如果可用）。"""
    log_view = getattr(self_obj, "log_view", None)
    if log_view is not None:
        try:
            tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
            log_view.appendPlainText(f"[异常] {exc_value}\n{tb_text}")
        except Exception:
            pass
    _info = getattr(self_obj, "_info", None)
    if _info is not None:
        try:
            _info("发生异常", str(exc_value))
        except Exception:
            pass


def recent_errors() -> list[str]:
    """返回最近记录的异常摘要列表（供界面诊断面板读取）。"""
    return list(_RECENT_ERRORS)


def recent_output() -> str:
    """返回 stderr 重定向缓冲的最近内容（供界面日志面板读取）。"""
    if _stderr_redirector is not None:
        return _stderr_redirector.getvalue()
    return ""


def flush_to_file() -> None:
    """手动把内存缓冲刷入 crash.log（用于退出前确保落盘）。"""
    if _stderr_redirector is not None:
        _stderr_redirector.flush()
    if _stdout_redirector is not None:
        _stdout_redirector.flush()
