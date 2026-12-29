"""Process lifecycle management: launch, monitor, and kill game processes.

Uses Windows kernel32/psapi via ctypes to avoid any third-party deps.
"""
import ctypes
from ctypes import wintypes
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Optional

import script_adapters

kernel32 = ctypes.windll.kernel32

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_INFORMATION = 0x0400


class PROCESSENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(wintypes.ULONG)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_char * 260),
    ]


MUMU_PROCESS_PREFIXES = ["mumu", "MuMu"]
# MuMu may recreate this host process briefly after an instance shutdown.
# Keep it explicit so the final cleanup can rescan after the CLI returns.
MUMU_RESIDUAL_PROCESS_NAMES = ["MuMuNxMain.exe"]
MUMU_WINDOW_PROCESS_PREFIXES = ("mumu", "nemu")

DEFAULT_LAUNCH_MACRO_RETRIES = 2
DEFAULT_LAUNCH_MACRO_RETRY_DELAY_SEC = 3.0


def _snapshot_processes() -> list[tuple[int, int, str]]:
    """Return (pid, parent_pid, exe_name) for the current process snapshot."""
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == -1:
        return []
    result: list[tuple[int, int, str]] = []
    try:
        entry = PROCESSENTRY32()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
        if not kernel32.Process32First(snapshot, ctypes.byref(entry)):
            return result
        while True:
            result.append((
                int(entry.th32ProcessID),
                int(entry.th32ParentProcessID),
                entry.szExeFile.decode("utf-8", errors="replace"),
            ))
            if not kernel32.Process32Next(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snapshot)
    return result


def _terminate_pid(pid: int) -> bool:
    """Terminate one process, returning whether a handle was obtained."""
    try:
        handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
        if not handle:
            return False
        try:
            return bool(kernel32.TerminateProcess(handle, 0))
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def terminate_process_tree(process_or_pid) -> list[str]:
    """Terminate a launched process and all descendants on Windows.

    ``Popen.terminate()`` only affects the top-level process. Automation
    projects commonly spawn a worker Python process, so the scheduler must
    explicitly walk the parent-PID tree as well. ``taskkill /T`` handles
    descendants that appear during shutdown; the snapshot pass also handles a
    parent that has already exited before the scheduler polls it.
    """
    pid = getattr(process_or_pid, "pid", process_or_pid)
    if not isinstance(pid, (int, str)) or isinstance(pid, bool):
        return []
    try:
        root_pid = int(pid)
    except (TypeError, ValueError):
        return []
    if root_pid <= 0:
        return []
    process_alive = None
    if hasattr(process_or_pid, "poll"):
        try:
            process_alive = process_or_pid.poll() is None
        except Exception:
            process_alive = None

    records = _snapshot_processes()
    by_parent: dict[int, list[tuple[int, str]]] = {}
    for child_pid, parent_pid, exe_name in records:
        by_parent.setdefault(parent_pid, []).append((child_pid, exe_name))

    descendants: list[tuple[int, str]] = []
    stack = [root_pid]
    seen = {root_pid}
    while stack:
        parent_pid = stack.pop()
        for child_pid, exe_name in by_parent.get(parent_pid, []):
            if child_pid in seen:
                continue
            seen.add(child_pid)
            descendants.append((child_pid, exe_name))
            stack.append(child_pid)

    # First ask Windows to terminate the live tree in one operation. This is
    # useful when a child starts another child between the snapshot and kill.
    if process_alive is not False:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(root_pid)],
                capture_output=True,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass

    killed: list[str] = []
    # Kill deepest known descendants first, then the root. A root that already
    # exited is harmless here and will simply fail to open.
    for child_pid, exe_name in reversed(descendants):
        if _terminate_pid(child_pid):
            killed.append(exe_name.lower())
    if _terminate_pid(root_pid):
        root_name = next((name for pid_value, _, name in records if pid_value == root_pid), "")
        killed.append(root_name.lower() or f"PID:{root_pid}")
    return killed


class ProxyLifecycle:
    """Run user-supplied proxy commands around one script task."""

    def __init__(self, game) -> None:
        self.game = game
        self.enabled = bool(getattr(game, "proxy_enabled", False))
        # Proxy commands are global settings. Keep a legacy per-game fallback
        # so older games.json files do not silently lose their commands.
        scheduler = {}
        try:
            import load_monitor
            scheduler = load_monitor.get_scheduler_config()
        except Exception:
            pass
        legacy_start = str(getattr(game, "proxy_start_command", "") or "").strip()
        legacy_stop = str(getattr(game, "proxy_stop_command", "") or "").strip()
        self.start_command = str(scheduler.get("proxy_start_command", "") or legacy_start).strip()
        self.stop_command = str(scheduler.get("proxy_stop_command", "") or legacy_stop).strip()
        self.process: subprocess.Popen | None = None
        self.started = False
        self.stopped = False

    def start(self) -> tuple[bool, str]:
        if not self.enabled:
            return True, ""
        # A GUI proxy can be started by the generic pre_launch/launch_macro
        # path. In that case there is intentionally no command to invoke.
        if not self.start_command:
            self.started = True
            return True, "等待前置启动/启动宏完成代理开启"
        try:
            if self.start_command:
                self.process = subprocess.Popen(
                    self.start_command, shell=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            self.started = True
            return True, "代理已开启"
        except Exception as exc:
            return False, f"代理开启失败: {exc}"

    def stop(self) -> None:
        if not self.enabled or not self.started or self.stopped:
            return
        self.stopped = True
        try:
            if self.stop_command:
                subprocess.run(
                    self.stop_command, shell=True, check=False, timeout=20,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            elif self.process is not None and self.process.poll() is None:
                self.process.terminate()
        except Exception:
            pass


def kill_game_processes(process_names: list[str]) -> list[str]:
    """Terminate all processes whose exe name matches any in process_names.

    Returns list of process names that were successfully terminated.
    """
    if not process_names:
        return []
    killed = []
    lookup = {name.lower() for name in process_names}
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == -1:
        return killed
    entry = PROCESSENTRY32()
    entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
    if not kernel32.Process32First(snapshot, ctypes.byref(entry)):
        kernel32.CloseHandle(snapshot)
        return killed
    while True:
        exe_name = entry.szExeFile.decode("utf-8", errors="replace").lower()
        if exe_name in lookup:
            pid = entry.th32ProcessID
            try:
                h = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
                if h:
                    kernel32.TerminateProcess(h, 0)
                    kernel32.CloseHandle(h)
                    killed.append(exe_name)
            except Exception:
                pass
        if not kernel32.Process32Next(snapshot, ctypes.byref(entry)):
            break
    kernel32.CloseHandle(snapshot)
    return killed


def _enable_debug_privilege() -> None:
    """Enable SeDebugPrivilege for the current process.

    This allows TerminateProcess to kill SYSTEM-level processes
    such as MuMuRemoteBackend.exe and MuMuRemoteService.exe.
    """
    import ctypes
    from ctypes import wintypes
    advapi32 = ctypes.windll.advapi32
    TOKEN_ADJUST_PRIVILEGES = 0x0020
    TOKEN_QUERY = 0x0008
    SE_PRIVILEGE_ENABLED = 0x00000002
    # Get current process token
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(),
                                      TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY,
                                      ctypes.byref(token)):
        return
    # Look up SeDebugPrivilege LUID
    luid = ctypes.c_ulonglong()
    if not advapi32.LookupPrivilegeValueW(None, "SeDebugPrivilege", ctypes.byref(luid)):
        kernel32.CloseHandle(token)
        return
    # Enable the privilege
    class LUID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Luid", ctypes.c_ulonglong), ("Attributes", wintypes.DWORD)]
    class TOKEN_PRIVILEGES(ctypes.Structure):
        _fields_ = [("PrivilegeCount", wintypes.DWORD),
                     ("Privileges", LUID_AND_ATTRIBUTES * 1)]
    tp = TOKEN_PRIVILEGES()
    tp.PrivilegeCount = 1
    tp.Privileges[0].Luid = luid.value
    tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
    advapi32.AdjustTokenPrivileges(token, False, ctypes.byref(tp), 0, None, None)
    kernel32.CloseHandle(token)


def kill_processes_by_prefixes(prefixes: list[str]) -> list[str]:
    """Terminate all processes whose exe name starts with any prefix (case-insensitive).

    Enables SeDebugPrivilege to kill SYSTEM-level processes (e.g. MuMu services).
    Returns list of process names that were successfully terminated.
    """
    if not prefixes:
        return []

    # Enable SeDebugPrivilege so we can terminate SYSTEM-level processes
    _enable_debug_privilege()

    # Collect all PIDs first (we'll try taskkill fallback for stubborn ones)
    stubborn_pids: list[int] = []

    killed = []
    lower_prefixes = [p.lower() for p in prefixes]
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == -1:
        return killed
    entry = PROCESSENTRY32()
    entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
    if not kernel32.Process32First(snapshot, ctypes.byref(entry)):
        kernel32.CloseHandle(snapshot)
        return killed
    while True:
        exe_name = entry.szExeFile.decode("utf-8", errors="replace").lower()
        if any(exe_name.startswith(p) for p in lower_prefixes):
            pid = entry.th32ProcessID
            try:
                h = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
                if h:
                    kernel32.TerminateProcess(h, 0)
                    kernel32.CloseHandle(h)
                    killed.append(exe_name)
                else:
                    stubborn_pids.append(pid)
            except Exception:
                stubborn_pids.append(pid)
        if not kernel32.Process32Next(snapshot, ctypes.byref(entry)):
            break
    kernel32.CloseHandle(snapshot)

    # Fallback: use taskkill for stubborn SYSTEM-level processes
    for pid in stubborn_pids:
        try:
            subprocess.run(
                ['taskkill', '/F', '/PID', str(pid)],
                capture_output=True, creationflags=0x08000000  # CREATE_NO_WINDOW
            )
            killed.append(f'PID:{pid}')
        except Exception:
            pass

    return killed


def kill_mumu() -> list[str]:
    """Kill all MuMu Player emulator processes (any MuMu*.exe / mumu*.exe).

    Returns list of process names that were terminated.
    """
    killed = kill_processes_by_prefixes(MUMU_PROCESS_PREFIXES)
    # MuMuNxMain.exe can be respawned during/just after ``mumu-cli shutdown``.
    # A short delayed exact-name pass closes that race without touching other
    # applications or changing the per-game process cleanup configuration.
    time.sleep(0.35)
    killed.extend(kill_game_processes(MUMU_RESIDUAL_PROCESS_NAMES))
    return killed


def parse_mumu_instance(pre_launch: str) -> tuple[int | None, str | None]:
    """从 pre_launch 命令中解析 MuMu 实例索引和 mumu-cli 路径。

    输入示例: ``D:\\mumu\\MuMuPlayer\\nx_main\\mumu-cli control -v 0 launch``
    返回 (实例索引, mumu-cli 路径)，解析失败返回 (None, None)。

    实例索引用于精准关闭指定 MuMu 实例而非全部杀死。
    返回的 cli 路径保证以 ``.exe`` 结尾，供 CreateProcess 直接使用。
    """
    import re
    if not pre_launch:
        return None, None
    # 提取实例编号 -v <N>
    m = re.search(r'-v\s+(\d+)', pre_launch)
    if not m:
        return None, None
    instance = int(m.group(1))
    # 提取 mumu-cli 路径，确保以 .exe 结尾
    m2 = re.search(r'(["\']?)([^\'"]*mumu-cli(?:\.exe)?)\1', pre_launch, re.IGNORECASE)
    cli_path = m2.group(2) if m2 else None
    if cli_path and not cli_path.lower().endswith('.exe'):
        cli_path += '.exe'
    return instance, cli_path


def _bring_process_window_to_foreground(
    process_names: list[str] | tuple[str, ...] = (),
    *,
    process_prefixes: tuple[str, ...] = (),
) -> tuple[bool, str]:
    """Restore and activate the first matching top-level process window."""
    try:
        from macro_engine.window_guard import WindowGuard
    except Exception as exc:
        return False, f"window guard unavailable: {exc}"

    exact = {str(name).strip().lower() for name in process_names if str(name).strip()}
    prefixes = tuple(str(value).strip().lower() for value in process_prefixes if str(value).strip())
    if not exact and not prefixes:
        return False, "no foreground process configured"

    guard = WindowGuard()
    candidates: list[tuple[int, str]] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def enum_proc(handle: int, _lparam: int) -> bool:
        try:
            if not guard.user32.IsWindowVisible(handle):
                return True
            info = guard.describe(handle)
            if info is None or info.width <= 0 or info.height <= 0:
                return True
            process_name = info.process_name.lower()
            if process_name in exact or any(process_name.startswith(prefix) for prefix in prefixes):
                candidates.append((handle, info.process_name))
        except Exception:
            pass
        return True

    try:
        # EnumWindows follows top-to-bottom Z order, so the first successful
        # candidate is normally the window the user most recently interacted with.
        guard.user32.EnumWindows(enum_proc, 0)
    except Exception as exc:
        return False, f"window enumeration failed: {exc}"

    for handle, process_name in candidates:
        if guard.bring_to_forefront(handle, retries=5):
            time.sleep(0.25)
            return True, f"foreground window: {process_name}"
    return False, "matching process has no activatable window"


def _show_mumu_instance(instance_index: int, mumu_cli_path: str | None) -> tuple[bool, str]:
    """Ask MuMu to show the exact configured instance before HWND fallback."""
    cli_base = mumu_cli_path or shutil.which("mumu-cli.exe") or shutil.which("mumu-cli")
    if not cli_base:
        return False, "MuMu CLI not found"
    candidates = [cli_base]
    if not cli_base.lower().endswith(".exe"):
        candidates.append(cli_base + ".exe")
    last_message = "MuMu show_window failed"
    for executable in dict.fromkeys(candidates):
        try:
            result = subprocess.run(
                [executable, "control", "-v", str(instance_index), "show_window"],
                capture_output=True,
                timeout=8,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode == 0:
                time.sleep(0.35)
                return True, f"MuMu instance {instance_index} shown"
            raw = result.stderr or result.stdout or b""
            last_message = raw.decode("utf-8", errors="replace").strip() or last_message
        except Exception as exc:
            last_message = str(exc)
    return False, last_message


def bring_game_or_emulator_to_foreground(game: object) -> tuple[bool, str]:
    """Best-effort activation used immediately before failure screenshots.

    MuMu tasks first target the configured VM index through ``show_window``.
    Desktop games use the configured cleanup process names, which are the
    only reliable per-game process identities already present in the library.
    """
    group = str(getattr(game, "concurrent_group", "") or "").lower()
    if "mumu" in group:
        pre_launch = str(
            getattr(game, "mumu_pre_launch", "")
            or getattr(game, "pre_launch", "")
            or ""
        )
        instance_index, cli_path = parse_mumu_instance(pre_launch)
        show_ok = False
        show_message = "MuMu instance is not configured"
        if instance_index is not None:
            show_ok, show_message = _show_mumu_instance(instance_index, cli_path)
            if show_ok:
                try:
                    from macro_engine.window_guard import WindowGuard
                    info = WindowGuard().foreground()
                    if info and info.process_name.lower().startswith(MUMU_WINDOW_PROCESS_PREFIXES):
                        return True, show_message + f"; foreground window: {info.process_name}"
                except Exception:
                    pass
        window_ok, window_message = _bring_process_window_to_foreground(
            process_prefixes=MUMU_WINDOW_PROCESS_PREFIXES,
        )
        if window_ok:
            return True, show_message + "; " + window_message
        return show_ok, show_message + "; " + window_message

    process_names = list(getattr(game, "game_process_names", []) or [])
    return _bring_process_window_to_foreground(process_names)


def kill_mumu_instance(instance_index: int, mumu_cli_path: str | None = None) -> list[str]:
    """通过 mumu-cli 优雅关闭指定 MuMu 实例。

    优先使用 ``mumu-cli control -v <N> quit`` 只关闭目标实例，
    不影响其他运行的 MuMu 实例。失败时静默返回空列表（由兜底逻辑处理）。
    返回被杀进程的标记列表（成功时含 ``mumu-v<N>``）。

    注：Windows CreateProcess 对含目录分隔符的路径不会自动追加 ``.exe``，
    因此内部会先尝试给定路径，失败后自动补 ``.exe`` 再试，最后回退到
    ``shell=True`` 利用 cmd.exe 的 PATHEXT 解析。
    """
    # 尝试路径列表：原始路径、加 .exe、shell 模式
    candidates: list[tuple[str | list[str], bool]] = []

    cli_base = mumu_cli_path or shutil.which("mumu-cli.exe") or shutil.which("mumu-cli") or "mumu-cli"
    args_list = [cli_base, "control", "-v", str(instance_index), "shutdown"]
    candidates.append((args_list, False))

    # 1) 原始路径（常规 subprocess）
    candidates.append((args_list, False))

    # 2) 如果原始路径不含 .exe，加 .exe 再试
    if not cli_base.lower().endswith('.exe'):
        args_list_exe = [cli_base + '.exe', "control", "-v", str(instance_index), "shutdown"]
        candidates.append((args_list_exe, False))

    # 3) shell=True 兜底（cmd.exe 处理 PATHEXT）
    shell_cmd = f'"{cli_base}" control -v {instance_index} quit'
    if not cli_base.lower().endswith('.exe'):
        shell_cmd = f'"{cli_base}.exe" control -v {instance_index} shutdown'
        candidates.append((shell_cmd, True))

    for cargs, shell in candidates:
        try:
            result = subprocess.run(
                cargs, shell=shell, capture_output=True, timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if result.returncode == 0:
                return [f"mumu-v{instance_index}"]
        except Exception:
            continue

    return []


def _capture_startup_output(proc: subprocess.Popen, limit: int = 80) -> None:
    """Drain short-lived CLI output without connecting it to the UI console."""
    output = deque(maxlen=limit)
    proc._codex_startup_output = output
    proc._codex_started_at = time.monotonic()

    def reader() -> None:
        stream = getattr(proc, "stdout", None)
        if stream is None:
            return
        try:
            for line in stream:
                line = str(line).strip()
                if line:
                    output.append(line)
        except (OSError, ValueError):
            pass

    threading.Thread(target=reader, name="codex-process-output", daemon=True).start()


def is_mumu_running() -> bool:
    """Check if any MuMu Player emulator process is currently running."""
    for prefix in MUMU_PROCESS_PREFIXES:
        lookup = prefix.lower()
        snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snapshot == -1:
            continue
        entry = PROCESSENTRY32()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
        if not kernel32.Process32First(snapshot, ctypes.byref(entry)):
            kernel32.CloseHandle(snapshot)
            continue
        found = False
        while True:
            exe = entry.szExeFile.decode("utf-8", errors="replace").lower()
            if exe.startswith(lookup):
                found = True
                break
            if not kernel32.Process32Next(snapshot, ctypes.byref(entry)):
                break
        kernel32.CloseHandle(snapshot)
        if found:
            return True
    return False


def is_process_running(process_name: str) -> bool:
    """Check if a process with the given exe name is currently running."""
    lookup = process_name.lower()
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == -1:
        return False
    entry = PROCESSENTRY32()
    entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
    if not kernel32.Process32First(snapshot, ctypes.byref(entry)):
        kernel32.CloseHandle(snapshot)
        return False
    found = False
    while True:
        if entry.szExeFile.decode("utf-8", errors="replace").lower() == lookup:
            found = True
            break
        if not kernel32.Process32Next(snapshot, ctypes.byref(entry)):
            break
    kernel32.CloseHandle(snapshot)
    return found


def find_launch_target(game) -> tuple[Optional[Path], str]:
    folder = game.folder_path()
    if not folder.exists():
        return None, "游戏文件夹不存在: %s" % folder
    launch_file = game.launch_file.strip()
    if launch_file:
        # First try relative to game folder
        target = folder / launch_file
        if target.exists():
            return target, "configured"
        # Then try project root (for shared runners like maa_runner.py)
        from pathlib import Path as _P
        root_script = Path(__file__).resolve().parent / launch_file
        if root_script.exists():
            return root_script, "root"
        return None, f"启动文件不存在: {launch_file}"
    candidates: list[Path] = []
    for pattern in ("*.exe", "*.bat", "*.cmd", "*.py", "*.lnk"):
        candidates.extend(folder.rglob(pattern))
    if not candidates:
        return folder, "folder"
    preferred_name_tokens = (
        game.id.lower(), game.name.lower(),
        "main", "ok-ww", "ok-gf2", "launcher", "run",
    )
    def score(path: Path) -> tuple:
        name = path.name.lower(); ext = path.suffix.lower()
        matches = sum(1 for token in preferred_name_tokens if token in name)
        ext_score = {".exe": 5, ".bat": 4, ".cmd": 4, ".py": 3, ".lnk": 2}.get(ext, 0)
        return (matches + ext_score, path.stat().st_mtime, -len(str(path)))
    candidates.sort(key=score, reverse=True)
    return candidates[0], "auto"


def _target_within(target: Path, root: Path) -> bool:
    """Return True when target lives inside root (Windows-safe, case-insensitive).

    The legacy launch path can receive an absolute launch_file whose casing
    differs from the recorded project folder; compare normalized absolute
    paths so the project-bundled runtime is still selected in that case.
    """
    try:
        common = os.path.commonpath(
            [os.path.abspath(str(target)), os.path.abspath(str(root))]
        )
    except (ValueError, OSError):
        return False
    return os.path.normcase(common) == os.path.normcase(os.path.abspath(str(root)))


def parse_launch_args(raw_args: str) -> list[str]:
    import shlex
    text = (raw_args or "").strip()
    if not text:
        return []
    try:
        return shlex.split(text, posix=False)
    except Exception:
        return text.split()


def _play_launch_macro(macro_path: Path) -> tuple[bool, str]:
    """同步播放启动宏，等待完成。返回 (是否成功, 消息)。

    启动宏是用户录制的"点击游戏图标"操作序列，用于平台依赖型游戏
    （胜利女神/尘白等）拉起游戏本体。MacroPlayer 同步播放，完成或
    失败后返回。宏播放期间占用前台输入，最多等待 60 秒。

    播放前会轮询等待宏 target 签名匹配的窗口出现并成为前台：
    pre_launch 启动平台后平台窗口可能需要数秒到数十秒才就绪，
    固定 sleep 无法覆盖所有平台启动速度，故改为自适应轮询等待。
    """
    import time as _t
    try:
        from macro_engine.storage import load_macro
        from macro_engine.player import MacroPlayer
        from macro_engine.window_guard import WindowGuard
    except Exception as exc:
        return False, f"宏引擎加载失败: {exc}"
    try:
        macro = load_macro(macro_path)
    except Exception as exc:
        return False, f"宏文件加载失败: {exc}"
    # 自适应等待平台窗口就绪：轮询查找 target 签名匹配的窗口并激活到前台。
    # 平台（如 WeGameLauncher）启动速度不一，固定 sleep 无法可靠覆盖。
    guard = WindowGuard()
    wait_deadline = _t.monotonic() + 60  # 最多等 60 秒
    ready = False
    while _t.monotonic() < wait_deadline:
        info = guard.foreground()
        matched, _ = guard.matches(info, macro.meta.target)
        if matched:
            ready = True
            break
        # 前台不匹配，尝试按签名查找窗口并激活（平台窗口可能已出现但未获焦点）
        handle = guard.find_window(macro.meta.target)
        if handle:
            guard.bring_to_forefront(handle)
            _t.sleep(1)  # 给焦点迁移一点时间，再复查前台
            info = guard.foreground()
            matched, _ = guard.matches(info, macro.meta.target)
            if matched:
                ready = True
                break
        _t.sleep(1)
    if not ready:
        return False, "等待平台窗口超时，请确认前置启动命令正确且平台能正常打开"
    player = MacroPlayer()
    ok, msg = player.start(macro, loop_count=1, speed=1.0)
    if not ok:
        return False, msg
    # 同步等待播放完成（启动宏通常几秒到十几秒）
    deadline = _t.monotonic() + 60
    while player.running and _t.monotonic() < deadline:
        _t.sleep(0.2)
    if player.running:
        player.stop("启动宏超时")
        return False, "启动宏播放超时"
    if player.error:
        # 宏播放报错时检查：如果前台窗口已不再是宏的目标窗口（即 WeGame），
        # 说明宏成功触发了游戏启动（游戏窗口抢占了前台），视作成功。
        # 常见场景：launch 宏点击 WeGame 的"启动游戏"按钮后 NIKKE 窗口
        # 出现并成为前台，宏后续动作因目标窗口变更而失败，但启动已生效。
        current = guard.foreground()
        target_matched, _ = guard.matches(current, macro.meta.target)
        if current is not None and not target_matched:
            return True, "启动宏播放完成（前台已切换至游戏窗口）"
        return False, player.error
    return True, "启动宏播放完成"


def _launch_macro_failure_is_retryable(message: str) -> bool:
    """Return whether a launch-macro failure is likely caused by transient UI state.

    Configuration mismatches are deterministic and should be reported immediately;
    stale/recreated windows, focus loss and platform startup delays are transient and
    benefit from another foreground/window discovery pass.
    """
    text = str(message or "")
    permanent_markers = (
        "宏文件加载失败",
        "当前屏幕分辨率与录制环境不一致",
        # 窗口尺寸不再要求完全一致：偏差超容差时提示“偏差超过 N%”，
        # 保留旧文案是为了兼容历史宏/日志里的失败原因。
        "当前窗口客户区尺寸与录制环境不一致",
        "偏差超过",
        "当前窗口 DPI 与录制环境不一致",
        "窗口位置已移动",
    )
    return not any(marker in text for marker in permanent_markers)


def _launch_macro_retry_count(game: object | None) -> int:
    try:
        value = int(getattr(game, "launch_macro_retries", DEFAULT_LAUNCH_MACRO_RETRIES))
    except (TypeError, ValueError):
        value = DEFAULT_LAUNCH_MACRO_RETRIES
    return max(0, min(value, 5))


def _launch_macro_retry_delay(game: object | None) -> float:
    try:
        value = float(getattr(game, "launch_macro_retry_delay_sec", DEFAULT_LAUNCH_MACRO_RETRY_DELAY_SEC))
    except (TypeError, ValueError):
        value = DEFAULT_LAUNCH_MACRO_RETRY_DELAY_SEC
    return max(0.0, min(value, 60.0))


def _retry_pre_launch(command: str) -> str:
    """Re-open a platform before retrying a missing-platform-window failure."""
    command = str(command or "").strip()
    if not command:
        return ""
    try:
        subprocess.Popen(command, shell=True, creationflags=subprocess.CREATE_NO_WINDOW)
        # A retry is already preceded by a full platform wait; this shorter pause
        # lets an existing launcher process settle without adding another 15s.
        time.sleep(5)
        return ""
    except Exception as exc:
        return f"前置启动重试失败: {exc}"


def _play_launch_macro_with_retry(
    macro_path: Path,
    game: object | None = None,
    pre_launch: str = "",
) -> tuple[bool, str]:
    """Play a launch macro with bounded retries and transient-window recovery."""
    retries = _launch_macro_retry_count(game)
    delay = _launch_macro_retry_delay(game)
    total = retries + 1
    messages: list[str] = []

    for attempt in range(1, total + 1):
        if attempt > 1:
            if delay:
                time.sleep(delay)
            # A missing platform window is the one failure where replaying the
            # macro alone is insufficient: the launcher may never have opened.
            if messages and "等待平台窗口超时" in messages[-1] and pre_launch:
                restart_message = _retry_pre_launch(pre_launch)
                if restart_message:
                    messages.append(restart_message)
        ok, message = _play_launch_macro(macro_path)
        if ok:
            if attempt == 1:
                return True, message
            return True, f"{message}（第 {attempt}/{total} 次尝试成功）"
        messages.append(str(message))
        if attempt >= total or not _launch_macro_failure_is_retryable(message):
            detail = messages[-1]
            return False, f"{detail}（已尝试 {attempt}/{total} 次）"

    return False, f"启动宏播放失败（已尝试 {total} 次）"


def play_lifecycle_macro(macro_path: Path) -> tuple[bool, str]:
    """Play a configured lifecycle macro using the normal window guard."""
    # End/stop macros are not startup macros: replaying a close action can
    # duplicate destructive clicks, so keep their original single-play behavior.
    return _play_launch_macro(macro_path)


def run_lifecycle_pre_launch(command: str) -> tuple[bool, str]:
    """Start a lifecycle helper program and give its GUI time to become ready."""
    command = str(command or "").strip()
    if not command:
        return True, "no lifecycle pre-launch command"
    try:
        subprocess.Popen(command, shell=True, creationflags=subprocess.CREATE_NO_WINDOW)
        time.sleep(15)
        return True, command
    except Exception as exc:
        return False, str(exc)


def launch_game(game) -> tuple[bool, str]:
    """执行游戏的前置启动命令和启动宏（如有配置）。

    专为纯宏游戏（无脚本）设计：调度器在播放计划宏前调用此函数，
    先拉起游戏/平台，再播放启动宏完成登录/选服等操作进入主界面。
    对已有脚本的游戏无影响（脚本任务走 launch_script 自带启动逻辑）。
    返回 (是否成功, 消息)。
    """
    # Step 1: pre_launch —— 启动游戏启动器/模拟器
    pre = getattr(game, "pre_launch", None)
    if pre:
        import subprocess as _sp
        _sp.Popen(pre, shell=True, creationflags=_sp.CREATE_NO_WINDOW)
        import time as _t
        _t.sleep(15)

    # Step 2: launch_macro —— 从启动器界面进入游戏主界面的操作序列
    lmacro = getattr(game, "launch_macro", "").strip()
    if not lmacro:
        return True, "无需启动宏" if not pre else f"前置启动命令已执行: {pre}"
    base_dir = Path(__file__).resolve().parent
    macro_path = base_dir / lmacro
    if not macro_path.exists():
        return False, f"启动宏文件不存在: {lmacro}"
    return _play_launch_macro_with_retry(macro_path, game, str(pre or ""))


def resolve_launch_args(game, task_name: Optional[str] = None) -> list[str]:
    profile_name = (task_name or game.default_task or "").strip()
    profile_args = ""
    if profile_name:
        profile_args = game.task_profiles.get(profile_name, "")
    if not profile_args:
        profile_args = game.launch_args
    return parse_launch_args(profile_args)


def launch_script(
    game,
    task_name: Optional[str] = None,
    pre_launch_override: Optional[str] = None,
) -> tuple[Optional[subprocess.Popen], str]:
    """Launch a game's script. Returns (process, message)."""
    # Use the adapter contract for imported projects.  Keep the legacy path
    # when tests/old entries do not carry adapter metadata, so existing macro
    # and hand-written configurations retain their behavior.
    probe = None
    adapter_spec = None
    configured_adapter = str(getattr(game, "adapter_id", "")).strip()
    game_root = game.folder_path() if hasattr(game, "folder_path") else Path(str(getattr(game, "path", "")))
    try:
        probe = script_adapters.probe_project(
            game_root,
            {"launch_file": getattr(game, "launch_file", ""), "host_entrypoint": getattr(game, "host_entrypoint", "")},
        )
    except Exception:
        probe = None

    configured_launch = str(getattr(game, "launch_file", "") or "").strip()
    configured_target = Path(configured_launch)
    if not configured_target.is_absolute():
        configured_target = game_root / configured_target
    explicit_target_exists = bool(configured_launch) and configured_target.is_file()
    explicit_agent_entry = (
        explicit_target_exists
        and configured_target.suffix.casefold() == ".py"
        and "agent" in {part.casefold() for part in configured_target.relative_to(game_root).parts}
        if configured_target.is_relative_to(game_root)
        else False
    )
    def _entry_key(value: str) -> str:
        return str(value or "").replace("\\", "/").strip().casefold()

    # adapter_id 是在线扫描写入的元数据，但用户可以随后手动改 launch_file。
    # 只有入口仍然是扫描器识别出的自动入口时才执行适配器预检；手动入口
    # 交给旧启动链路处理，避免目录里的 interface.json 反过来拦截用户配置。
    auto_entrypoints = {
        _entry_key(getattr(probe, "entrypoint", "")) if probe else "",
        _entry_key(getattr(probe, "host_entrypoint", "")) if probe else "",
    }
    auto_entrypoints.discard("")
    auto_configured_entry = not configured_launch or _entry_key(configured_launch) in auto_entrypoints
    use_adapter = bool(
        explicit_agent_entry
        or (
            configured_adapter
            and auto_configured_entry
        )
        or (
            not configured_adapter
            and probe
            and probe.adapter_id in {"maa", "ok-script", "embedded-runtime", "standalone-exe"}
            and not explicit_target_exists
        )
    )
    if use_adapter:
        if probe is not None:
            report = script_adapters.preflight_project(game_root, probe)
            if not report.ok:
                return None, "启动前检查失败：" + "；".join(report.errors or report.messages)
        adapter_spec = script_adapters.build_launch_spec(game, task_name)
        if not adapter_spec.ready:
            return None, adapter_spec.error or f"未找到可启动目标: {game.path}"
        target = Path(adapter_spec.arguments[0]) if adapter_spec.arguments and Path(adapter_spec.arguments[0]).suffix.casefold() == ".py" else Path(adapter_spec.program)
        mode = "adapter"
        extra_args = adapter_spec.arguments[1:] if target.suffix.casefold() == ".py" else adapter_spec.arguments
    else:
        target, mode = find_launch_target(game)
        if target is None:
            return None, f"未找到可启动目标: {game.path}"

    try:
        if adapter_spec is None:
            extra_args = resolve_launch_args(game, task_name)
        if target.is_dir():
            os.startfile(str(target))
            return None, f"未找到启动文件，已打开文件夹: {target}"


        # Pre-launch (e.g. start emulator / 游戏平台).  The standalone
        # launch action may provide the MuMu-specific command here; the
        # Scheduler leaves this override unset because it already owns MuMu
        # instance startup and reference counting.
        pre_launch = (
            getattr(game, "pre_launch", None)
            if pre_launch_override is None
            else pre_launch_override
        )
        if pre_launch:
            import subprocess as _sp
            _sp.Popen(pre_launch, shell=True, creationflags=_sp.CREATE_NO_WINDOW)
            import time as _t
            # pythonw.exe 下 sys.stdout 可能为 None，print 会抛异常，做 None 安全处理
            try:
                print(f"[launcher] 执行前置启动命令: {pre_launch}")
            except Exception:
                pass
            _t.sleep(15)

        # 【宏启动阶段】平台依赖型游戏：pre_launch 拉起平台后，播放用户录制的
        # 启动宏（点击游戏图标等操作）把游戏本体拉到前台，再继续执行自动化脚本。
        launch_macro = getattr(game, "launch_macro", "").strip()
        macro_summary = ""
        if launch_macro:
            base_dir = Path(__file__).resolve().parent
            macro_path = base_dir / launch_macro
            if not macro_path.exists():
                return None, f"启动宏文件不存在: {launch_macro}"
            macro_ok, macro_msg = _play_launch_macro_with_retry(
                macro_path,
                game,
                str(pre_launch or ""),
            )
            if not macro_ok:
                return None, f"启动宏播放失败: {macro_msg}"
            macro_summary = macro_msg
            # 宏播放完，游戏应已在前台；给游戏加载留一点时间再启动自动化脚本
            import time as _t
            _t.sleep(3)

        suffix = target.suffix.lower()
        if adapter_spec is not None:
            cmd = [adapter_spec.program, *adapter_spec.arguments]
            cwd = adapter_spec.working_directory or str(target.parent)
        else:
            if suffix == ".py":
                # 第三方 Python 项目通常把依赖装在自带运行时里（.venv / venv /
                # bundled python）。旧链路若直接用总控台的 sys.executable，项目会
                # 导入到错误的同名包（例如系统 Python 里缺 ok.ui 的 ok），导致脚本
                # 启动即崩。这里优先使用探测到的项目运行时，找不到才回退。
                interpreter = sys.executable
                runtime = getattr(probe, "runtime", None) if probe is not None else None
                candidate = str(getattr(runtime, "executable", "") or "")
                if (
                    candidate
                    and getattr(runtime, "kind", "") != "system-python"
                    and Path(candidate).is_file()
                    and _target_within(target, game_root)
                ):
                    interpreter = candidate
                cmd = [interpreter, str(target), *extra_args]
            else:
                cmd = [str(target), *extra_args]
            cwd = str(target.parent)
        if suffix == ".py":
            # Drain output on a background reader so a short-lived script can
            # report its real exception without risking a pipe deadlock.
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            _capture_startup_output(proc)
        else:
            # Match the original launcher: all native/batch launchers use a
            # separate console while always starting from the target folder.
            # NOTE: .bat files with taskkill /im can kill the parent process.
            # DoroHelper 启动.bat used taskkill /f /im python.exe (fixed via wmic).
            # If adding new .bat entries, audit their cleanup logic carefully.
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                # Debug temporarily: keep stdout/stderr visible so native
                # launcher initialization errors are not silently discarded.
                # stdout=subprocess.DEVNULL,
                # stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            )

        tag = f"已{'按配置' if mode == 'configured' else '自动识别并' if mode == 'auto' else '按适配器'}启动: {target.name}"
        if extra_args:
            tag += f" 参数 {' '.join(extra_args)}"
        if macro_summary:
            tag += f"；{macro_summary}"

        return proc, tag
    except Exception as exc:
        return None, f"启动失败: {exc}"
