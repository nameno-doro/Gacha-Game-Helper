"""MuMu 模拟器安装检测与实例管理。

检测策略（按优先级）：
1. 扫描已知安装路径查找 MuMuManager.exe
2. Windows 注册表读取卸载信息
3. 从正在运行的 MuMu 进程反查安装路径
4. install_config.json（用户数据目录）

检测结果可用于自动填充游戏的 pre_launch 和 concurrent_group 字段。
"""
from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class MuMuInstallation:
    """检测到的 MuMu 模拟器安装信息。"""
    install_path: Path          # 安装根目录，如 D:\\mumu\\MuMuPlayer
    manager_path: Path          # MuMuManager.exe 路径
    adb_path: Path              # adb.exe 路径
    version_name: str = ""      # 版本名，如 "MuMuPlayer v5+"
    source: str = ""            # 检测来源：path/registry/process/config


@dataclass
class MuMuVMInstance:
    """单个 MuMu 虚拟机实例信息。"""
    index: int                  # VM 编号（0 起）
    name: str                   # 显示名称
    running: bool = False       # 是否正在运行
    adb_host: str = "127.0.0.1"
    adb_port: int = 0


# ---------------------------------------------------------------------------
# 检测：安装路径
# ---------------------------------------------------------------------------

def _scan_common_paths() -> list[Path]:
    """扫描常见安装目录下的 MuMuManager.exe。

    覆盖 MuMu Player 12 / MuMuPlayer 等多个版本的可能位置。
    """
    candidates: list[Path] = []
    # 环境变量中的常见根目录
    roots: set[Path] = set()
    for var_name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA",
                     "PROGRAMW6432"):
        val = os.environ.get(var_name, "")
        if val:
            roots.add(Path(val))
    # 常见自定义安装盘符
    for drive_letter in "CDEFGH":
        roots.add(Path(f"{drive_letter}:\\"))
    # 用户主目录也可能有
    userprofile = os.environ.get("USERPROFILE", "")
    if userprofile:
        roots.add(Path(userprofile))

    for root in roots:
        if not root.exists():
            continue
        # 模式: MuMu Player 12\ 或 MuMuPlayer\ 或 MuMu\MuMuPlayer\
        patterns = [
            "Netease/MuMu*/nx_main/MuMuManager.exe",
            "MuMu*/nx_main/MuMuManager.exe",
            "*/MuMu*/nx_main/MuMuManager.exe",
        ]
        for pattern in patterns:
            matches = sorted(root.glob(pattern))
            candidates.extend(matches)
    return candidates


def _query_registry() -> Optional[Path]:
    """通过 Windows 注册表查询 MuMu 安装路径。

    检查 Uninstall 键中 DisplayName 含 "MuMu" 的条目。
    """
    try:
        import winreg
    except ImportError:
        return None

    sub_keys = [
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    ]
    for sub_key in sub_keys:
        try:
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, sub_key)
        except OSError:
            continue
        try:
            i = 0
            while True:
                try:
                    app_key_name = winreg.EnumKey(key, i)
                    i += 1
                    app_key = winreg.OpenKey(key, app_key_name)
                    try:
                        display_name, _ = winreg.QueryValueEx(app_key, "DisplayName")
                        if "mumu" not in display_name.lower():
                            continue
                        install_path, _ = winreg.QueryValueEx(app_key, "InstallLocation")
                        if install_path and Path(install_path).exists():
                            return Path(install_path)
                    except OSError:
                        pass
                    finally:
                        winreg.CloseKey(app_key)
                except OSError:
                    break
        finally:
            winreg.CloseKey(key)
    return None


def _query_running_process() -> Optional[Path]:
    """从正在运行的 MuMu 进程反查安装路径。

    通过进程快照查找 exe 名含 mumu 的进程，再追踪其文件路径。
    """
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi

        TH32CS_SNAPPROCESS = 0x00000002
        PROCESS_QUERY_INFORMATION = 0x0400
        PROCESS_VM_READ = 0x0010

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

        snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snapshot == -1:
            return None
        entry = PROCESSENTRY32()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
        if not kernel32.Process32First(snapshot, ctypes.byref(entry)):
            kernel32.CloseHandle(snapshot)
            return None
        while True:
            exe_name = entry.szExeFile.decode("utf-8", errors="replace")
            if "mumu" in exe_name.lower():
                pid = entry.th32ProcessID
                h_process = kernel32.OpenProcess(
                    PROCESS_QUERY_INFORMATION | PROCESS_VM_READ,
                    False, pid)
                if h_process:
                    buf = ctypes.create_unicode_buffer(260)
                    buf_size = ctypes.sizeof(buf) // 2
                    if psapi.GetModuleFileNameExW(h_process, None, buf, buf_size):
                        kernel32.CloseHandle(h_process)
                        kernel32.CloseHandle(snapshot)
                        exe_path = Path(buf.value)
                        # 回溯到安装根目录（MuMuManager.exe 在 nx_main/ 下）
                        if "nx_main" in exe_path.parts:
                            idx = exe_path.parts.index("nx_main")
                            return Path(*exe_path.parts[:idx])
                        return exe_path.parent
                    kernel32.CloseHandle(h_process)
            if not kernel32.Process32Next(snapshot, ctypes.byref(entry)):
                break
        kernel32.CloseHandle(snapshot)
    except Exception:
        pass
    return None


def _query_install_config() -> Optional[Path]:
    """读取 MuMu 的 install_config.json 获取安装路径。

    路径格式：%APPDATA%\\Netease\\MuMuPlayer-<version>\\install_config.json
    """
    appdata = os.environ.get("APPDATA", "")
    if not appdata:
        return None
    netease_dir = Path(appdata) / "Netease"
    if not netease_dir.exists():
        return None
    for child in netease_dir.iterdir():
        if not child.is_dir():
            continue
        config_file = child / "install_config.json"
        if config_file.exists():
            try:
                data = json.loads(config_file.read_text(encoding="utf-8"))
                install_path = data.get("installPath", "")
                if install_path and Path(install_path).exists():
                    return Path(install_path)
            except (json.JSONDecodeError, OSError):
                continue
    return None


# ---------------------------------------------------------------------------
# 公共 API
# ---------------------------------------------------------------------------

def detect_installation() -> Optional[MuMuInstallation]:
    """检测本机 MuMu 模拟器安装。

    按可靠性依次尝试四种策略，返回第一个成功的安装信息。
    """
    # 策略 1：扫描已知路径
    for manager_exe in _scan_common_paths():
        install_dir = manager_exe.parent.parent
        adb_exe = install_dir / "nx_main" / "adb.exe"
        return MuMuInstallation(
            install_path=install_dir,
            manager_path=manager_exe,
            adb_path=adb_exe if adb_exe.exists() else manager_exe.parent / "adb.exe",
            version_name=_detect_version(install_dir),
            source="path",
        )

    # 策略 2：注册表
    reg_path = _query_registry()
    if reg_path:
        manager = reg_path / "nx_main" / "MuMuManager.exe"
        if manager.exists():
            return MuMuInstallation(
                install_path=reg_path,
                manager_path=manager,
                adb_path=reg_path / "nx_main" / "adb.exe",
                source="registry",
            )

    # 策略 3：正在运行的进程
    proc_path = _query_running_process()
    if proc_path:
        install_dir = Path(proc_path)
        manager = install_dir / "nx_main" / "MuMuManager.exe"
        if not manager.exists():
            # 进程路径可能不标准，尝试常见结构
            manager = install_dir / "MuMuManager.exe"
        if manager.exists():
            return MuMuInstallation(
                install_path=install_dir,
                manager_path=manager,
                adb_path=install_dir / "nx_main" / "adb.exe",
                source="process",
            )

    # 策略 4：install_config.json
    config_path = _query_install_config()
    if config_path:
        install_dir = Path(config_path)
        manager = install_dir / "nx_main" / "MuMuManager.exe"
        if manager.exists():
            return MuMuInstallation(
                install_path=install_dir,
                manager_path=manager,
                adb_path=install_dir / "nx_main" / "adb.exe",
                source="config",
            )

    return None


def list_vm_instances(install: MuMuInstallation) -> list[MuMuVMInstance]:
    """查询 MuMu 安装的所有虚拟机实例。

    通过调用 MuMuManager.exe info --vmindex all 获取 JSON 输出，
    解析为 MuMuVMInstance 列表。
    """
    instances: list[MuMuVMInstance] = []
    try:
        result = subprocess.run(
            [str(install.manager_path), "info", "--vmindex", "all"],
            capture_output=True, text=True, timeout=15,
            encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode != 0:
            return instances
        data = json.loads(result.stdout)
        # 输出格式：{"0": {vm_info}, "1": {vm_info}, ...}
        for key, info in data.items():
            if not isinstance(info, dict):
                continue
            index = int(info.get("index", key))
            instances.append(MuMuVMInstance(
                index=index,
                name=info.get("name", f"实例 {index}"),
                running=info.get("is_process_started", False),
                adb_host=info.get("adb_host_ip", "127.0.0.1"),
                adb_port=int(info.get("adb_port", 0)),
            ))
    except (subprocess.TimeoutExpired, json.JSONDecodeError,
            OSError, ValueError):
        pass
    return instances


def launch_command(install: MuMuInstallation, vm_index: int = 0) -> str:
    """生成可被调度器解析和精确清理的 VM 启动命令。"""
    cli_candidates = (
        install.install_path / "nx_main" / "mumu-cli.exe",
        install.manager_path.parent / "mumu-cli.exe",
    )
    for cli_path in cli_candidates:
        if cli_path.is_file():
            return f'"{cli_path}" control -v {vm_index} launch'
    # 老版本没有 mumu-cli 时保留 Manager 方案作为兼容回退。
    return f'"{install.manager_path}" launch --vmindex {vm_index}'


def _detect_version(install_path: Path) -> str:
    """尝试识别 MuMu 版本名称。

    通过检查 install_config.json 或目录结构推断。
    """
    # 尝试读取版本配置文件
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        config_dir = Path(appdata) / "Netease"
        for child in config_dir.iterdir():
            if not child.is_dir():
                continue
            config_file = child / "install_config.json"
            if config_file.exists():
                try:
                    data = json.loads(config_file.read_text(encoding="utf-8"))
                    if data.get("installPath", "") == str(install_path):
                        return child.name  # e.g. "MuMuPlayer-12.0"
                except (json.JSONDecodeError, OSError):
                    continue
    # 通过目录名猜测
    parent_name = install_path.parent.name.lower() if install_path.parent else ""
    if "netease" in parent_name:
        return install_path.name  # e.g. "MuMu Player 12"
    return install_path.name
