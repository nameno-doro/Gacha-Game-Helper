"""自动化测试公共基础设施（docs/自动化测试方案.md 第 2.5 节）。

五件事：
1. 把项目根目录插入 ``sys.path``，修复 ``bili_tracker`` 等业务模块的导入失败；
2. 通过 ``QT_QPA_PLATFORM=offscreen`` 保证 GUI 测试可在 CI headless 运行；
3. **模块级**重定向各业务模块的 config 路径到临时目录，覆盖 fixture 结束后
   仍在运行的后台线程（曾导致用户真实 ``bili_tracker.json`` 被覆盖）；
4. 会话级网络闸门，拦截所有忘记 mock 的真实外网连接；
5. 会话哈希守卫 + ``tmp_config`` 等 fixture，保证测试零副作用。
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
import tempfile
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# 1. sys.path：必须在导入任何业务模块之前完成
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# ---------------------------------------------------------------------------
# 2. Qt：GUI 测试一律 offscreen，避免在无显示器环境（CI）创建真实窗口
# ---------------------------------------------------------------------------
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# 关闭 Qt 高 DPI 相关的日志噪音，避免污染 pytest 输出。
os.environ.setdefault("QT_LOGGING_RULES", "qt.qpa.*=false")

# 用户真实数据目录：测试绝不允许写入（方案第 2.1 节核心原则 3）。
_GUARDED_DIRS = ("config", "data", "macros")


# ---------------------------------------------------------------------------
# 3. 全局兜底隔离：把 CONFIG_PATH 类全局路径在**会话级**重定向到临时目录
# ---------------------------------------------------------------------------
def _isolate_module_paths(tmp_root: Path) -> list[tuple[object, str, object]]:
    """把各业务模块里硬编码的 config 路径改到 tmp_root，返回原始值以便还原。

    为什么需要它：有些读取全局配置的代码会跑在**后台线程**里（例如主窗口构造
    时注册的 ``QTimer.singleShot`` 延迟任务）。fixture 级 monkeypatch 在测试
    函数结束时就被还原，但这些线程可能仍在运行，于是读到**真实** config 路径
    并把测试数据写进用户目录。会话级重定向能让这类迟到写入也落在临时目录。
    """
    import game_wizard
    import bili_tracker
    import bili_code_service
    import bili_guide_service

    config_dir = tmp_root / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    originals: list[tuple[object, str, object]] = []

    # 预置一份「空游戏库 + 无 UID」的配置。虽然真实网络已被 block_network_access
    # 拦住，但让迟到线程一开始就没有任何游戏可同步，日志更干净、也不会反复
    # 打印被拦截的告警。
    (config_dir / "games.json").write_text("[]", encoding="utf-8")
    (config_dir / "bili_tracker.json").write_text(
        json.dumps({"games": {}, "events": {}, "cache": {"last_fetch": None},
                    "max_dynamics": 30}, ensure_ascii=False),
        encoding="utf-8",
    )

    def redirect(module: object, name: str, value: object) -> None:
        if hasattr(module, name):
            originals.append((module, name, getattr(module, name)))
            setattr(module, name, value)

    # bili_tracker：BASE_DIR / CONFIG_DIR / CONFIG_PATH 三处都要改。
    redirect(bili_tracker, "BASE_DIR", tmp_root)
    redirect(bili_tracker, "CONFIG_DIR", config_dir)
    redirect(bili_tracker, "CONFIG_PATH", config_dir / "bili_tracker.json")

    # game_wizard / 发现模块：各类配置路径。
    for module in (game_wizard, bili_code_service, bili_guide_service):
        for name, filename in (
            ("BASE_DIR", None),
            ("CONFIG_DIR", None),
            ("GAMES_CONFIG_PATH", "games.json"),
            ("BILI_CONFIG_PATH", "bili_tracker.json"),
            ("REGISTRY_PATH", "game_registry.json"),
            ("AUTO_MOBILEGAME_DIR", None),
            ("_SEARCH_FILTER_PATH", "search_filter.json"),
        ):
            if filename is None:
                value = config_dir if name == "CONFIG_DIR" else (
                    tmp_root / "auto_mobilegame" if name == "AUTO_MOBILEGAME_DIR" else tmp_root
                )
            else:
                value = config_dir / filename
            redirect(module, name, value)
    return originals


def _snapshot_dir(path: Path) -> dict[str, str]:
    """返回目录下所有文件的 {相对路径: 内容哈希} 快照。

    用于在测试会话前后比对，确认测试没有污染用户真实数据。
    """
    snapshot: dict[str, str] = {}
    if not path.exists():
        return snapshot
    for item in sorted(path.rglob("*")):
        if not item.is_file() or "__pycache__" in item.parts:
            continue
        try:
            digest = hashlib.sha1(item.read_bytes()).hexdigest()
        except OSError:  # 文件被占用/无权限时退化为占位符
            digest = "<unreadable>"
        snapshot[str(item.relative_to(path))] = digest
    return snapshot


@pytest.fixture(scope="session", autouse=True)
def guard_real_data_dirs():
    """会话级守卫：断言用户真实 config/data/macros 未被改动。

    路径隔离已经在本模块导入时完成（见下方模块级调用），因为主窗口的后台
    线程可能在任何 fixture 生命周期之后仍然存活，只有模块级重定向才能覆盖它们。
    """
    before = {name: _snapshot_dir(PROJECT_ROOT / name) for name in _GUARDED_DIRS}
    yield
    changed = [
        name
        for name in _GUARDED_DIRS
        if _snapshot_dir(PROJECT_ROOT / name) != before[name]
    ]
    assert not changed, (
        "测试写入了用户真实数据目录：%s。请使用 tmp_config/tmp_path 等 fixture 重定向。"
        % ", ".join(changed)
    )


# ---------------------------------------------------------------------------
# 4. 模块级隔离：在 pytest 收集期就完成，覆盖所有迟到/后台写入
# ---------------------------------------------------------------------------
# 放在模块级（而非 fixture）是刻意的：MainWindow 构造时会注册 QTimer.singleShot
# 延迟任务（1 分钟后同步日历、5 秒后检查提醒），这些任务在后台线程里读取全局
# 配置路径。fixture 级 monkeypatch 在测试函数结束时即被还原，迟到的线程就会
# 命中**真实** config，把测试数据写进用户目录（曾导致 bili_tracker.json 被覆盖）。
_ISOLATED_ROOT = Path(tempfile.mkdtemp(prefix="reasonix-test-home-"))
_ORIGINAL_PATHS = _isolate_module_paths(_ISOLATED_ROOT)


def pytest_sessionfinish(session, exitstatus):
    """会话结束时还原被重定向的模块路径，避免污染后续非测试代码。"""
    for module, name, value in reversed(_ORIGINAL_PATHS):
        setattr(module, name, value)


# ---------------------------------------------------------------------------
# 5. 会话级网络阻断：方案 2.1 核心原则 1「所有网络访问一律 mock」
# ---------------------------------------------------------------------------
# 只拦截**出网**的 connect（AF_INET/AF_INET6 且目标非本机回环），并显式放行
# AF_UNIX / socketpair 等进程内通信，避免打断 asyncio 自管道与 Qt 内部 socket。
_REAL_CREATE_CONNECTION = socket.create_connection
_REAL_SOCKET_CONNECT = socket.socket.connect

_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "0.0.0.0", "::"}


class _NetworkBlockedError(RuntimeError):
    """测试期间尝试真实网络访问时抛出，指向忘记 mock 的调用点。"""


def _is_external_address(address: object) -> bool:
    """判断 connect 目标是否为外部网络地址（本机回环与进程内通信放行）。"""
    if isinstance(address, (str, bytes)):
        # AF_UNIX 路径等进程内地址
        return False
    if isinstance(address, tuple):
        host = str(address[0]) if address else ""
        return host not in _LOCAL_HOSTS
    return False


def _blocked_create_connection(address, *args, **kwargs):
    if _is_external_address(address):
        raise _NetworkBlockedError(
            f"测试禁止真实网络访问：{address!r}。请 mock 对应模块的网络调用。"
        )
    return _REAL_CREATE_CONNECTION(address, *args, **kwargs)


def _blocked_socket_connect(self, address, *args, **kwargs):
    if _is_external_address(address):
        raise _NetworkBlockedError(
            f"测试禁止真实网络访问：{address!r}。请 mock 对应模块的网络调用。"
        )
    return _REAL_SOCKET_CONNECT(self, address, *args, **kwargs)


@pytest.fixture(scope="session", autouse=True)
def block_network_access():
    """会话级网络闸门：禁止真实外网连接（方案 2.1 核心原则 1）。"""
    socket.create_connection = _blocked_create_connection
    socket.socket.connect = _blocked_socket_connect
    try:
        yield
    finally:
        socket.create_connection = _REAL_CREATE_CONNECTION
        socket.socket.connect = _REAL_SOCKET_CONNECT


@pytest.fixture()
def tmp_config(tmp_path: Path):
    """返回一个以 ``tmp_path`` 为根目录的 ConfigService，测试零副作用。

    用法::

        def test_something(tmp_config):
            tmp_config.save_section("scheduler", {...})
    """
    from config_service import ConfigService

    return ConfigService(tmp_path)


@pytest.fixture()
def project_root() -> Path:
    """项目根目录（只读引用，不要写入）。"""
    return PROJECT_ROOT


@pytest.fixture()
def scheduler_config(monkeypatch):
    """把 load_monitor 的调度配置缓存替换为可编辑字典。

    ``load_monitor`` 会缓存真实 ``config/scheduler.json`` 的内容，调度器每次
    迭代都读该缓存。返回的字典可直接改写，测试结束时自动失效。
    """
    import load_monitor

    config = {
        "max_concurrent_scripts": 2,
        "cpu_threshold": 80,
        "ram_threshold_mb": 4096,
        "gpu_threshold": 90,
        "load_check_interval_sec": 1,
        "timeout_minutes": 10,
        "proxy_start_command": "",
        "proxy_stop_command": "",
        "schedule_time": "",
        "auto_start_all_checked": False,
        "shutdown_after_schedule": False,
        "debug_capture_on_failure": False,
        "ai_enabled": False,
    }
    monkeypatch.setattr(load_monitor, "_scheduler_config", config, raising=False)
    return config


@pytest.fixture()
def isolated_config(tmp_path: Path):
    """提供一个指向 ``tmp_path/config`` 的空配置目录，供需要独立配置树的服务使用。

    注意：模块级重定向（见本文件第 4 节）已经把全局路径指向会话临时目录；
    本 fixture 只用于测试内部需要**显式**传入 base_dir 的场景。
    """
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    return config_dir


def write_json(path: Path, value) -> Path:
    """辅助函数：写出 UTF-8 JSON 文件（父目录自动创建）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
