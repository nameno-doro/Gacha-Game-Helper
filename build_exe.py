"""
构建独立 .exe 分发包
用法：python build_exe.py
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).parent.resolve()
DIST_DIR = Path(r"E:\gacha_game_helper")
# 使用唯一临时目录避免与旧构建文件冲突
import time
_BUILD_TAG = time.strftime("%Y%m%d-%H%M%S")
_TEMP_DIR = PROJECT_DIR / "dist" / f".build_{_BUILD_TAG}"


# 清理旧的构建产物（使用 PowerShell 避免权限问题）
_clean_old = [
    "powershell", "-Command",
    f"Remove-Item -LiteralPath '{PROJECT_DIR / 'build'}' -Recurse -Force -ErrorAction SilentlyContinue;" +
    f"Remove-Item -LiteralPath '{DIST_DIR}' -Recurse -Force -ErrorAction SilentlyContinue"
]
subprocess.run(_clean_old, capture_output=True)
print("[build] 已清理旧构建产物")

# 收集所有需要打包的 .py 文件作为隐藏导入
hidden_imports = [
    # 项目主模块
    "ai_analyzer", "bili_qr_login", "bili_tracker", "calendar_notification_service",
    "config_service", "credential_store", "discovery_service",
    "game_library_service", "game_wizard", "load_monitor",
    "log_scanner", "macro_service", "online_import_service",
    "process_manager", "scheduler", "task_runtime",
    "script_adapters",
    "tray_service", "ui_entry", "update_checker", "updater",
    "self_updater",
    "version", "wecom_bot", "notification_service",
    # app_ui 子模块
    "app_ui.crash_guard", "app_ui.gantt_timeline",
    "app_ui.setting_cards",
    # macro_engine 子模块
    "macro_engine.models", "macro_engine.recorder",
    "macro_engine.runtime", "macro_engine.storage",
    "macro_engine.window_guard",
    # 其他可能动态导入的
    "PIL._tkinter_finder",
]

# 导入的第三方包，需要 -collect-all
collect_all = [
    "qfluentwidgets",
    "bilibili_api",
    "pystray",
    "py7zr",
]

# 需要包含的额外数据文件
datas = [
    (str(PROJECT_DIR / "README.md"), "."),
    (str(PROJECT_DIR / "使用说明.md"), "."),
    (str(PROJECT_DIR / "requirements.txt"), "."),
    (str(PROJECT_DIR / "default_game_registry.json"), "."),
]

# 构建命令
cmd = [
    sys.executable, "-m", "PyInstaller",
    "--noconfirm", "--clean",
    "--distpath", str(_TEMP_DIR),  # 先用临时目录避免权限冲突
    "--workpath", str(PROJECT_DIR / "build"),
    "--specpath", str(PROJECT_DIR / "build"),
    "--windowed",  # 无控制台窗口
    "--name", "Gacha-Game-Helper",
    "--icon", str(PROJECT_DIR / "assets" / "gacha-game-helper.ico"),
    # maa 原生 DLL 作为二进制依赖
    # 添加数据文件
]
for src, dst in datas:
    cmd.extend(["--add-data", f"{src};{dst}"])
cmd.extend(["--add-data", f"{PROJECT_DIR / 'assets'};assets"])
# 收集完整包
for pkg in collect_all:
    cmd.extend(["--collect-all", pkg])
# 隐藏导入
for mod in hidden_imports:
    cmd.extend(["--hidden-import", mod])
# 排除不必要的包，减少体积
excludes = [
    "matplotlib", "scipy", "pandas", "notebook", "jupyter",
    "setuptools", "pip", "hypothesis", "sphinx", "docutils",
    "tkinter.test", "unittest",
]
for mod in excludes:
    cmd.extend(["--exclude-module", mod])
# 主入口
cmd.append(str(PROJECT_DIR / "launcher.py"))

sys.stdout.reconfigure(encoding="utf-8") if hasattr(sys.stdout, "reconfigure") else None
print("[build] 开始构建 .exe ...")
print("=" * 44)
result = subprocess.run(cmd, cwd=PROJECT_DIR)
if result.returncode != 0:
    print("[build] ERROR 构建失败！")
    sys.exit(1)

print("[build] OK .exe 构建成功！")

# 从临时目录移动到最终目录
_TEMP_DIST = _TEMP_DIR / "Gacha-Game-Helper"
# 如果旧的 DIST_DIR 存在，用 PowerShell 强制删除
if DIST_DIR.exists():
    powershell_del = [
        "powershell", "-Command",
        f"Remove-Item -LiteralPath '{DIST_DIR}' -Recurse -Force -ErrorAction SilentlyContinue"
    ]
    subprocess.run(powershell_del, capture_output=True)
if _TEMP_DIST.exists():
    # 临时目录在项目盘，最终目录可能在其他盘，不能使用 Path.rename。
    shutil.move(str(_TEMP_DIST), str(DIST_DIR))
print(f"[build] 输出目录: {DIST_DIR}")

# ── 嵌入版本号到 _internal/VERSION ────────────────────
_version_tag = subprocess.run(
    [sys.executable, "-c", "from version import __version__; print(__version__)"],
    capture_output=True, text=True, cwd=PROJECT_DIR
).stdout.strip()
if not _version_tag or _version_tag == "dev":
    # fallback: 从 git tag 读
    _version_tag = subprocess.run(
        ["git", "describe", "--tags", "--always"],
        capture_output=True, text=True, cwd=PROJECT_DIR,
        timeout=5).stdout.strip()
if _version_tag:
    _clean_ver = _version_tag.lstrip("vV")
    ver_path = DIST_DIR / "_internal" / "VERSION"
    ver_path.parent.mkdir(parents=True, exist_ok=True)
    ver_path.write_text(_clean_ver, encoding="utf-8")
    print(f"[build] 版本号已嵌入: {_clean_ver}")
else:
    print("[build] WARN 版本号未嵌入，将使用 dev")

# 将文档和数据拷贝到 .exe 同级（方便用户直接看到）
import shutil
for item in ["README.md", "使用说明.md", "requirements.txt"]:
    src = PROJECT_DIR / item
    dst = DIST_DIR / item
    if src.exists():
        shutil.copy2(src, dst)
        print(f"[build] 已复制 {item} 到根目录")

# ── 配置目录安全提醒 ─────────────────────────────
# 分发副本时不应包含开发机器的 config/（含本地路径、跟踪状态等用户数据）
# 也不应包含 auto_mobilegame/（团队维护的脚本可单独分发）
_config_in_dist = DIST_DIR / "config"
_scripts_in_dist = DIST_DIR / "auto_mobilegame"
if _config_in_dist.exists():
    bili_path = _config_in_dist / "bili_tracker.json"
    bili_size = bili_path.stat().st_size if bili_path.exists() else 0
    bili_uids = 0
    if bili_path.exists():
        try:
            import json
            bili_data = json.loads(bili_path.read_text(encoding="utf-8"))
            bili_uids = len(bili_data.get("games", {}))
        except Exception:
            pass
    print(f"[build] ⚠️ 检测到 config/ 目录！分发前请确认已清理敏感数据：")
    print(f"   - API key / webhook 存储在 Windows 凭据管理器，不在 config 文件中")
    print(f"   - games.json 含本地文件路径，新人使用时会自动生成")
    print(f"   - bili_tracker.json ({bili_size/1024:.0f}KB) 含 {bili_uids} 个 B 站 UID、")
    print(f"     事件缓存和 AI 分析状态；新人从头开始时会自动重新抓取")
    print(f"   - state.json 含 B 站推送历史，建议删除让新人从头开始")
    print(f"   - 如需清空，请手动删除 config/ 目录后运行 build_exe.py")
if _scripts_in_dist.exists():
    print(f"[build] ⚠️ 检测到 auto_mobilegame/ 目录！")
    print(f"   - 分发副本不含此目录时，用户可通过\"在线获取脚本\"下载")

# 写一个给朋友看的说明
readme_note = """\
=================================
  gacha-game-helper - 解压即用版
=================================

使用方法：
  1. 双击 Gacha-Game-Helper.exe 启动程序
  2. 首次启动会自动生成 config/ 配置文件
  3. 如果杀毒软件弹出提示，请选择"允许运行"

系统要求：
  - Windows 10 或 Windows 11
  - 无需安装 Python（已全部打包）

更多说明见 README.md
"""
(DIST_DIR / "使用说明.txt").write_text(readme_note, encoding="utf-8")
print("[build] 已生成 使用说明.txt")

# 验证产物
exe_path = DIST_DIR / "Gacha-Game-Helper.exe"
if exe_path.exists():
    size_mb = exe_path.stat().st_size / (1024 * 1024)
    print(f"[build] 文件大小: {size_mb:.1f} MB")
else:
    print("[build] WARN 未找到 exe 文件，请检查 dist 目录")

# ── 代码签名（可选）─────────────────────────────────
# 说明：项目使用自签名证书，签名只对已导入该根证书的机器有效。
# 若未安装证书，这里只提示不中断构建，避免影响正常打包。
if exe_path.exists():
    _signer = PROJECT_DIR / "tools" / "code_signing.py"
    if _signer.exists():
        print("[build] 正在代码签名 ...")
        _sign = subprocess.run(
            [sys.executable, str(_signer), "sign", "--exe", str(exe_path)],
            capture_output=False, cwd=PROJECT_DIR,
        )
        if _sign.returncode != 0:
            print("[build] WARN 代码签名未完成（证书可能未安装），"
                  "产物仍可使用但会显示未知发布者")
        else:
            print("[build] OK 代码签名完成")
    else:
        print("[build] WARN 未找到 tools/code_signing.py，跳过签名")

# 清理临时构建目录（强制删除）
_cleanup_cmd = [
    "powershell", "-Command",
    f"Remove-Item -LiteralPath '{_TEMP_DIR}' -Recurse -Force -ErrorAction SilentlyContinue;" +
    f"Remove-Item -LiteralPath '{PROJECT_DIR / 'build'}' -Recurse -Force -ErrorAction SilentlyContinue"
]
subprocess.run(_cleanup_cmd, capture_output=True)
print("[build] 清理临时文件完成")
