import json
import shutil
import tempfile
import urllib.request
import zipfile
from pathlib import Path

from config_service import ConfigService


def github_mirror_urls(url: str, base_dir: Path | str | None = None) -> list[str]:
    """Return the direct GitHub URL followed by configured download mirrors."""
    urls = [url]
    config = ConfigService(base_dir).load_all()
    network = config.get("network", {})
    templates = network.get("github_download_mirrors", []) if isinstance(network, dict) else []
    for template in templates:
        if not isinstance(template, str):
            continue
        try:
            mirror_url = template.format(url=url)
        except (KeyError, ValueError):
            continue
        if mirror_url.startswith("https://") and mirror_url not in urls:
            urls.append(mirror_url)
    return urls


def _download_bytes(url: str, timeout: int = 120) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "mobile-scripts/1.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def download_release(
    zip_url: str,
    dest_dir: Path,
    download_urls: list[str] | None = None,
) -> bool:
    """Download and extract a release zip, retrying configured mirrors."""
    urls = download_urls or github_mirror_urls(zip_url)
    errors: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        for index, url in enumerate(urls):
            source = "GitHub" if index == 0 else "国内镜像"
            zip_path = Path(tmp) / f"release-{index}.zip"
            try:
                print(f"[updater] Downloading release through {source}: {url}")
                zip_path.write_bytes(_download_bytes(url))
                extract_dir = Path(tmp) / f"extracted-{index}"
                extract_dir.mkdir(parents=True, exist_ok=True)
                with zipfile.ZipFile(zip_path, "r") as archive:
                    archive.extractall(extract_dir)
                roots = [item for item in extract_dir.iterdir() if item.is_dir()]
                if not roots:
                    raise ValueError("No root dir in zip")
                src = roots[0]
                for item in src.rglob("*"):
                    if item.is_file():
                        rel = item.relative_to(src)
                        target = dest_dir / rel
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(item, target)
                print(f"[updater] Downloaded release through {source}")
                return True
            except Exception as exc:
                errors.append(f"{source}: {exc}")
                print(f"[updater] Release download failed through {source}: {exc}")
    print("[updater] All release download sources failed: " + "; ".join(errors))
    return False


def latest_release(github_repo: str) -> tuple[dict | None, str]:
    """Fetch the latest release through GitHub first, then configured mirrors."""
    api_url = f"https://api.github.com/repos/{github_repo}/releases/latest"
    errors: list[str] = []
    for index, url in enumerate(github_mirror_urls(api_url)):
        source = "GitHub API" if index == 0 else "国内镜像 API"
        try:
            print(f"[updater] Querying latest release through {source}: {url}")
            data = json.loads(_download_bytes(url, timeout=15))
            return data, ""
        except Exception as exc:
            errors.append(f"{source}: {exc}")
    return None, "; ".join(errors)


def update_game(game, github_repo: str, exclude: list[str] = None) -> tuple[bool, str]:
    """Update a game script while preserving excluded relative paths."""
    if exclude is None:
        exclude = []
    game_path = Path(game.path)
    if not game_path.exists():
        return False, "Game path not found"

    release, api_error = latest_release(github_repo)
    if release is None:
        return False, f"API error: {api_error}"

    zip_url = release.get("zipball_url", "")
    tag = release.get("tag_name", "")
    if not zip_url:
        return False, "No zipball URL in release"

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

    if not download_release(zip_url, game_path):
        return False, "Download/extract failed through GitHub and configured mirrors"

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

    if backup_dir.exists():
        shutil.rmtree(backup_dir)

    normalized_version = str(tag).lstrip("vV")
    setattr(game, "script_version", normalized_version)
    setattr(game, "script_latest_version", normalized_version)
    setattr(game, "script_version_status", "latest")
    return True, f"Updated to {tag}"
