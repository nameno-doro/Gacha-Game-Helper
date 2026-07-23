"""Process lifecycle management: launch, monitor, and kill game processes.

Uses Windows kernel32/psapi via ctypes to avoid any third-party deps.
"""
import ctypes
from ctypes import wintypes
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Optional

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
    return kill_processes_by_prefixes(MUMU_PROCESS_PREFIXES)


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
    return _play_launch_macro(macro_path)


def resolve_launch_args(game, task_name: Optional[str] = None) -> list[str]:
    profile_name = (task_name or game.default_task or "").strip()
    profile_args = ""
    if profile_name:
        profile_args = game.task_profiles.get(profile_name, "")
    if not profile_args:
        profile_args = game.launch_args
    return parse_launch_args(profile_args)


def launch_script(game, task_name: Optional[str] = None) -> tuple[Optional[subprocess.Popen], str]:
    """Launch a game's script. Returns (process, message)."""
    target, mode = find_launch_target(game)
    if target is None:
        return None, f"未找到可启动目标: {game.path}"

    try:
        extra_args = resolve_launch_args(game, task_name)
        if target.is_dir():
            os.startfile(str(target))
            return None, f"未找到启动文件，已打开文件夹: {target}"


        # Pre-launch (e.g. start emulator / 游戏平台)
        if getattr(game, "pre_launch", None):
            import subprocess as _sp
            _sp.Popen(game.pre_launch, shell=True, creationflags=_sp.CREATE_NO_WINDOW)
            import time as _t
            # pythonw.exe 下 sys.stdout 可能为 None，print 会抛异常，做 None 安全处理
            try:
                print(f"[launcher] 执行前置启动命令: {game.pre_launch}")
            except Exception:
                pass
            _t.sleep(15)

        # 【宏启动阶段】平台依赖型游戏：pre_launch 拉起平台后，播放用户录制的
        # 启动宏（点击游戏图标等操作）把游戏本体拉到前台，再继续执行自动化脚本。
        launch_macro = getattr(game, "launch_macro", "").strip()
        if launch_macro:
            base_dir = Path(__file__).resolve().parent
            macro_path = base_dir / launch_macro
            if not macro_path.exists():
                return None, f"启动宏文件不存在: {launch_macro}"
            macro_ok, macro_msg = _play_launch_macro(macro_path)
            if not macro_ok:
                return None, f"启动宏播放失败: {macro_msg}"
            # 宏播放完，游戏应已在前台；给游戏加载留一点时间再启动自动化脚本
            import time as _t
            _t.sleep(3)

        suffix = target.suffix.lower()
        cmd = [sys.executable, str(target), *extra_args] if suffix == ".py" else [str(target), *extra_args]
        if suffix == ".py":
            # .py scripts: stdout/stderr to DEVNULL to prevent pipe deadlock
            proc = subprocess.Popen(
                cmd,
                cwd=str(target.parent),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            # Match the original launcher: all native/batch launchers use a
            # separate console while always starting from the target folder.
            # NOTE: .bat files with taskkill /im can kill the parent process.
            # DoroHelper 启动.bat used taskkill /f /im python.exe (fixed via wmic).
            # If adding new .bat entries, audit their cleanup logic carefully.
            proc = subprocess.Popen(
                cmd,
                cwd=str(target.parent),
                # Debug temporarily: keep stdout/stderr visible so native
                # launcher initialization errors are not silently discarded.
                # stdout=subprocess.DEVNULL,
                # stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            )

        tag = f"已{'按配置' if mode == 'configured' else '自动识别并'}启动: {target.name}"
        if extra_args:
            tag += f" 参数 {' '.join(extra_args)}"

        return proc, tag
    except Exception as exc:
        return None, f"启动失败: {exc}"
