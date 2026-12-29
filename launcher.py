"""Unified launcher for mobile game automation scripts — v2 scheduler edition."""
import ctypes
import os
import shlex
import sys
from dataclasses import dataclass, field, fields
from pathlib import Path

from config_service import ConfigService
from version import VERSION_LABEL


# ---------------------------------------------------------------------------
# Paths & constants
# ---------------------------------------------------------------------------
# 项目根目录：EXE（PyInstaller 打包）下指向 EXE 所在目录，开发环境下指向项目根目录
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# Data model (must match games.json schema)
# ---------------------------------------------------------------------------
@dataclass
class GameEntry:
    id: str
    name: str
    path: str
    start_type: str = "auto"
    launch_file: str = ""
    launch_args: str = ""
    task_profiles: dict = field(default_factory=dict)
    default_task: str = "daily"
    # Optional per-game override. None/0 means use scheduler.timeout_minutes.
    timeout_minutes: int | None = None
    daily_order: int = 0
    enabled: bool = True
    tracking_only: bool = False  # 仅用于 B站日历追踪，不启动、不检测更新
    close_game_after: bool = False
    keep_pre_launch_after: bool = False
    game_process_names: list = field(default_factory=list)
    concurrent_group: str = "default"
    pre_launch: str = ""
    stop_pre_launch: str = ""
    mumu_pre_launch: str = ""
    exclusive: bool = False
    github_repo: str = ""
    update_exclude: list = field(default_factory=list)
    # Persisted script-version metadata shown in the game library.
    script_version: str = ""
    script_latest_version: str = ""
    script_version_status: str = ""
    script_version_checked_at: str = ""
    batch_group: str = ""
    # Resolved online-import adapter metadata.  All fields are optional so
    # older games.json entries keep the legacy launch behavior.
    adapter_id: str = ""
    package_kind: str = ""
    host_entrypoint: str = ""
    host_entrypoint_candidates: list = field(default_factory=list)
    interface_path: str = ""
    task_mode: str = ""
    runtime_spec: dict = field(default_factory=dict)
    dependency_policy: str = ""
    adapter_warnings: list = field(default_factory=list)
    # 启动宏文件相对路径（.macro）：非空时在 pre_launch 后、launch_file 前播放，
    # 用于平台依赖型游戏（胜利女神/尘白等）拉起游戏本体，替代硬编码启动脚本
    launch_macro: str = ""
    # 启动宏失败后的额外尝试次数；默认首次 + 2 次重试。
    launch_macro_retries: int = 2
    launch_macro_retry_delay_sec: float = 3.0
    stop_macro: str = ""
    proxy_enabled: bool = False
    proxy_start_command: str = ""
    proxy_stop_command: str = ""

    def folder_path(self) -> Path:
        return Path(self.path)

    def display_status(self) -> str:
        return "已启用" if self.enabled else "已禁用"


# ---------------------------------------------------------------------------
# Config → dataclass 转换（容错）
# ---------------------------------------------------------------------------
def game_entry_kwargs(factory: type, item: dict) -> dict:
    """把一条 games.json 配置过滤成 game_factory 可接受的构造参数。

    背景：``games.json`` 是用户可编辑、且会被在线导入/向导/registry 反复写入的
    数据文件，容易出现「配置里有、dataclass 里没有」的字段（例如 registry 的
    ``post_import_advice`` 提示列表被误写进游戏条目）。旧实现直接
    ``factory(**item)``，一个多余字段就抛 ``TypeError``，导致整个游戏库加载失败、
    界面只剩一条异常日志。

    这里按 dataclass 声明的字段做白名单过滤，多余字段丢弃但不删除磁盘数据，
    保证配置可读、界面可用。非 dataclass 工厂（测试替身等）原样返回。

    Args:
        factory: 目标类型（通常是 ``GameEntry``），需为 dataclass。
        item: 来自 ``games.json`` 的单条游戏配置字典。

    Returns:
        仅包含 ``factory`` 已知字段的 kwargs 字典。
    """
    if not isinstance(item, dict):
        return {}
    try:
        known = {f.name for f in fields(factory)}
    except TypeError:
        # 非 dataclass：无法静态获知字段，保持旧行为。
        return dict(item)
    return {key: value for key, value in item.items() if key in known}


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------
def ensure_default_config() -> None:
    service = ConfigService(BASE_DIR)
    service.config_dir.mkdir(parents=True, exist_ok=True)
    if not any(service.paths[name].exists() for name in service.paths):
        service.save_all(service.defaults())


# ---------------------------------------------------------------------------
# Admin elevation
# ---------------------------------------------------------------------------
def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _get_pythonw_exe() -> str:
    """Return path to pythonw.exe if available, else python.exe."""
    exe_dir = os.path.dirname(sys.executable)
    pythonw = os.path.join(exe_dir, "pythonw.exe")
    if os.path.exists(pythonw):
        return pythonw
    return sys.executable


def relaunch_as_admin() -> None:
    """Relaunch the script with admin privileges via UAC."""
    script = str(Path(__file__).resolve())
    params = " ".join(shlex.quote(arg) for arg in sys.argv[1:])
    minimized = "--minimized" in sys.argv or "--boot" in sys.argv
    # Use pythonw.exe (no console) when minimized
    exe = _get_pythonw_exe() if minimized else sys.executable
    show_cmd = 0 if minimized else 1
    try:
        ret = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", exe, f'"{script}" {params}', None, show_cmd
        )
        if ret > 32:
            sys.exit(0)
    except Exception as exc:
        try:
            ctypes.windll.user32.MessageBoxW(
                None, f"无法请求管理员权限: {exc}", "权限不足", 0x10
            )
        except Exception:
            print(f"权限不足: 无法请求管理员权限: {exc}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main() -> None:
    # 全局崩溃兜底：必须在所有其他逻辑之前安装，
    # 确保后续任何未捕获异常（槽函数/线程/调度器）都写入 crash.log 而非被
    # pythonw 无控制台环境静默吞掉。
    from app_ui.crash_guard import install as _install_crash_guard
    _install_crash_guard()

    if "--version" in sys.argv or "-V" in sys.argv:
        print(f"抽卡手游助手 {VERSION_LABEL}")
        sys.exit(0)

    # If minimized mode, detach from any console window
    minimized = "--minimized" in sys.argv or "--boot" in sys.argv
    if minimized:
        try:
            ctypes.windll.kernel32.FreeConsole()
        except Exception:
            pass

    # Try admin elevation; fall back to non-elevated if user declines UAC
    if not is_admin():
        if not minimized:
            print("提权中... 请在弹出的 UAC 窗口点击 是")
            print("如果 UAC 弹窗未出现，将自动以普通权限运行")
        relaunch_as_admin()

    if not minimized:
        print("正在加载配置...")
    ensure_default_config()
    from ui_entry import run
    try:
        raise SystemExit(run(BASE_DIR, GameEntry))
    except RuntimeError as exc:
        print(str(exc))
        print("请先安装界面依赖后再启动。")


if __name__ == "__main__":
    main()
