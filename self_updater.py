"""
主程序自更新模块。

检查 GitHub Release，下载新版本 zip，然后通过外部 bat 脚本实现自替换。

用法（在 UI 层调用）：
    from self_updater import check_self_update
    result = check_self_update()  # 返回 dict
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import uuid
import urllib.request
import urllib.error
import zipfile
from pathlib import Path
from typing import Any

from version import __version__, _parse_version_tuple as _parse_version

# ── 配置（仓库公开后朋友可访问） ──────────────────────────────
GITHUB_REPO = "nameno-doro/Gacha-Game-Helper"
# 分发 zip 在 Release 中的附件名（由 build_exe.py 产出）
RELEASE_ASSET_NAME = "Gacha-Game-Helper.zip"


# ── GitHub API ────────────────────────────────────────────────


def _latest_release_info() -> dict[str, Any]:
    """查询 GitHub 最新 Release，返回 {tag, version, asset_url, ...}。"""
    url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    headers = {
        "User-Agent": "Gacha-Game-Helper/1.0",
        "Accept": "application/vnd.github+json",
    }
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())

        tag: str = data.get("tag_name", "")
        version = _parse_version(tag)

        # 在 assets 里找分发 zip 的下载链接
        asset_url = ""
        for asset in data.get("assets", []):
            if asset.get("name") == RELEASE_ASSET_NAME:
                asset_url = asset.get("browser_download_url", "")
                break

        return {
            "tag": tag,
            "version": version,
            "version_str": tag.lstrip("vV"),
            "asset_url": asset_url,
            "published_at": data.get("published_at", ""),
            "body": data.get("body", ""),
        }
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {"error": "仓库还没有 Release，请先在 GitHub 创建"}
        if e.code == 403:
            return {"error": "GitHub API 限流（每小时 60 次），稍后再试"}
        return {"error": f"HTTP {e.code}"}
    except Exception as e:
        return {"error": str(e)}


# ── 公开 API ──────────────────────────────────────────────────


def get_current_version() -> str:
    """返回当前运行版本。"""
    return __version__


def check_self_update() -> dict[str, Any]:
    """检查更新，返回结果 dict。

    返回格式：
        {"status": "latest", "current": "1.0.0"}              # 已是最新
        {"status": "available", "current": "1.0.0",
         "latest": "1.0.1", "tag": "v1.0.1",
         "asset_url": "...", "body": "..."}                     # 有更新
        {"status": "error", "error": "说明"}                     # 出错
        {"status": "dev", "current": "dev"}                     # 开发环境
    """
    current = __version__
    if current == "dev":
        return {"status": "dev", "current": "dev"}

    info = _latest_release_info()
    if "error" in info:
        return {"status": "error", "error": info["error"], "current": current}

    latest_version = info["version"]
    current_version = _parse_version(current)

    if latest_version > current_version:
        return {
            "status": "available",
            "current": current,
            "latest": info["version_str"],
            "tag": info["tag"],
            "asset_url": info["asset_url"],
            "body": info.get("body", ""),
        }
    return {"status": "latest", "current": current}


def download_update(asset_url: str, dest_zip: Path) -> bool:
    """下载更新 zip 到 dest_zip，返回是否成功。"""
    try:
        headers = {"User-Agent": "Gacha-Game-Helper/1.0"}
        req = urllib.request.Request(asset_url, headers=headers)
        print(f"[self_updater] 正在下载更新包 {asset_url}")
        with urllib.request.urlopen(req, timeout=300) as resp:
            total = int(resp.headers.get("Content-Length", 0))
            downloaded = 0
            chunk_size = 8192
            dest_zip.parent.mkdir(parents=True, exist_ok=True)
            with open(dest_zip, "wb") as f:
                while True:
                    chunk = resp.read(chunk_size)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total:
                        pct = downloaded * 100 // total
                        print(f"\r[self_updater] 下载进度: {pct}%", end="")
            print()
        print("[self_updater] 下载完成")
        return True
    except Exception as e:
        print(f"[self_updater] 下载失败: {e}")
        return False


def apply_update(zip_path: Path) -> bool:
    """解压更新包并启动更新脚本，返回 True 表示已启动更新流程。

    流程：
    1. 把 zip 解压到 {app_dir}/.update_tmp/
    2. 生成更新 bat 脚本
    3. 启动 bat
    4. 退出当前应用
    """
    app_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path.cwd()
    update_tmp = app_dir / ".update_tmp"

    # 清理旧临时文件
    if update_tmp.exists():
        shutil.rmtree(update_tmp)

    # 解压
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(update_tmp)
        print(f"[self_updater] 解压到 {update_tmp}")
    except Exception as e:
        print(f"[self_updater] 解压失败: {e}")
        return False

    # 找到解压后的根目录（GitHub 的 zipball 会包含一层目录）
    extracted_dirs = [d for d in update_tmp.iterdir() if d.is_dir()]
    if not extracted_dirs:
        print("[self_updater] 解压目录为空")
        return False
    src_dir = extracted_dirs[0]

    # 检查解压后是否包含 VERSION 文件（验证是合法的更新包）
    if not (src_dir / "VERSION").exists() and not (src_dir / "_internal" / "VERSION").exists():
        # 也可能是直接打包的 dist 目录结构
        if not (src_dir / "Gacha-Game-Helper.exe").exists():
            print("[self_updater] 更新包格式不正确（缺少 VERSION 或 exe）")
            shutil.rmtree(update_tmp)
            return False

    # 生成更新 bat 脚本
    # bat 的工作：等主进程退出 -> 复制新文件 -> 重启
    batch_name = f"_update_{uuid.uuid4().hex[:8]}.bat"
    batch_path = app_dir / batch_name

    # 判断解压结构：如果是完整的 app 目录（含 exe），就替换整个目录
    if src_dir.name == "Gacha-Game-Helper" or (src_dir / "Gacha-Game-Helper.exe").exists():
        # 结构：src_dir / (exe + _internal)
        update_content = src_dir
    else:
        # 结构：src_dir / _internal/... （只有 _internal 需要更新）
        update_content = src_dir

    # 删除目标 _internal 目录（如果有），然后移动新文件
    batch_lines = [
        "@echo off",
        "chcp 65001 >nul",
        'title 正在更新 gacha-game-helper...',
        "",
        ":wait",
        f'tasklist /FI "IMAGENAME eq Gacha-Game-Helper.exe" 2>nul | find /I /N "Gacha-Game-Helper.exe" >nul',
        "if not errorlevel 1 (",
        "    timeout /t 1 /nobreak >nul",
        "    goto wait",
        ")",
        "",
        "echo 正在复制新文件...",
    ]

    if update_content.name == "Gacha-Game-Helper" or (update_content / "Gacha-Game-Helper.exe").exists():
        # 完整的 app 目录结构 -> 覆盖到 app_dir
        batch_lines += [
            f'if exist "{app_dir / "_internal"}" rmdir /s /q "{app_dir / "_internal"}"',
            f'xcopy /y /e /q "{update_content}" "{app_dir}" >nul',
        ]
    else:
        # 只更新 _internal
        batch_lines += [
            f'if exist "{app_dir / "_internal"}" rmdir /s /q "{app_dir / "_internal"}"',
            f'move /y "{update_content / "_internal"}" "{app_dir / "_internal"}" >nul',
        ]

    batch_lines += [
        "",
        "echo 清理临时文件...",
        f'rmdir /s /q "{update_tmp}" 2>nul',
        f'del /f /q "{batch_path}" 2>nul',
        "",
        "echo 更新完成，正在启动...",
        f'start "" "{app_dir / "Gacha-Game-Helper.exe"}"',
        "exit",
    ]

    batch_path.write_text("\n".join(batch_lines), encoding="utf-8")
    print(f"[self_updater] 更新脚本: {batch_path}")

    # 启动更新脚本（隐藏窗口）
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    subprocess.Popen(
        ["cmd", "/c", str(batch_path)],
        shell=True,
        startupinfo=startupinfo,
    )

    return True
