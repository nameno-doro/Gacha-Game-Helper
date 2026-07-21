import json, os, shutil, tempfile, urllib.request, zipfile
from pathlib import Path

def download_release(zip_url: str, dest_dir: Path) -> bool:
    """下载 release zip 并解压到 dest_dir。"""
    try:
        print(f"[updater] Downloading {zip_url}")
        req = urllib.request.Request(zip_url, headers={"User-Agent": "mobile-scripts/1.0"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = resp.read()
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = Path(tmp) / "release.zip"
            zip_path.write_bytes(data)
            extract_dir = Path(tmp) / "extracted"
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(extract_dir)
            roots = [d for d in extract_dir.iterdir() if d.is_dir()]
            if not roots:
                print("[updater] No root dir in zip")
                return False
            src = roots[0]
            # Copy everything to dest
            for item in src.rglob("*"):
                if item.is_file():
                    rel = item.relative_to(src)
                    target = dest_dir / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, target)
        return True
    except Exception as e:
        print(f"[updater] Download failed: {e}")
        return False


def update_game(game, github_repo: str, exclude: list[str] = None) -> tuple[bool, str]:
    """更新一个游戏脚本，保留 exclude 中的相对路径文件/目录。"""
    if exclude is None:
        exclude = []
    game_path = Path(game.path)
    if not game_path.exists():
        return False, "Game path not found"

    # 1. 获取最新 release zip 地址
    api_url = f"https://api.github.com/repos/{github_repo}/releases/latest"
    try:
        req = urllib.request.Request(api_url, headers={"User-Agent": "mobile-scripts/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            release = json.loads(resp.read())
    except Exception as e:
        return False, f"API error: {e}"

    zip_url = release.get("zipball_url", "")
    tag = release.get("tag_name", "")
    if not zip_url:
        return False, "No zipball URL in release"

    # 2. 备份排除路径
    backup_dir = game_path.parent / f".backup_{game_path.name}"
    if backup_dir.exists():
        shutil.rmtree(backup_dir)
    for rel in exclude:
        src = game_path / rel
        if src.exists():
            dst = backup_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)
            print(f"[updater] Backed up {rel}")

    # 3. 下载并解压
    ok = download_release(zip_url, game_path)
    if not ok:
        return False, "Download/extract failed"

    # 4. 恢复排除文件
    for rel in exclude:
        src = backup_dir / rel
        if src.exists():
            dst = game_path / rel
            if dst.exists():
                if dst.is_dir():
                    shutil.rmtree(dst)
                else:
                    dst.unlink()
            shutil.move(str(src), str(dst))
            print(f"[updater] Restored {rel}")

    # 5. 清理备份
    if backup_dir.exists():
        shutil.rmtree(backup_dir)

    return True, f"Updated to {tag}"
