import json
import shutil
import tempfile
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Callable

from config_service import ConfigService

# 进度回调签名：progress(percent, message)
# percent 为 0~100 的整数，阶段不可量化时传 -1 表示「不确定进度」（UI 显示忙碌条）。
ProgressCallback = Callable[[int, str], None]

# 更新成功后写入脚本目录的版本标记文件名。
# 用 dotfile 前缀避免干扰脚本自身的文件扫描；内容含 repository/version/tag。
VERSION_MARKER_NAME = ".codex-version.json"


def _emit(progress: ProgressCallback | None, percent: int, message: str) -> None:
    """安全触发进度回调：回调异常绝不能中断真正的更新流程。"""
    if progress is None:
        return
    try:
        progress(percent, message)
    except Exception:
        # 进度上报只是 UI 反馈，失败不应影响下载/解压。
        pass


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


def _download_bytes(url: str, timeout: int = 120, on_chunk: Callable[[int, int], None] | None = None) -> bytes:
    """下载 URL 的全部字节；on_chunk 可选接收 (已下载字节, 总字节-未知时为 0)。"""
    request = urllib.request.Request(url, headers={"User-Agent": "mobile-scripts/1.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        total = _content_length(response)
        if on_chunk is None:
            return response.read()
        chunks: list[bytes] = []
        received = 0
        while True:
            chunk = response.read(64 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
            received += len(chunk)
            on_chunk(received, total)
        return b"".join(chunks)


def _content_length(response) -> int:
    """从响应头取总大小；chunked 传输没有 Content-Length 时返回 0。

    GitHub 的 zipball 会 302 到 codeload.github.com 并改用
    ``Transfer-Encoding: chunked``，此时拿不到总字节数，只能显示已下载量。
    """
    raw = response.headers.get("Content-Length")
    try:
        return int(raw) if raw else 0
    except (TypeError, ValueError):
        return 0


def download_release(
    zip_url: str,
    dest_dir: Path,
    download_urls: list[str] | None = None,
    progress: ProgressCallback | None = None,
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
                _emit(progress, -1, f"正在通过{source}下载更新包：{url}")
                last_reported = {"percent": -2, "bucket": -1}

                def report_chunk(received: int, total: int, _source: str = source) -> None:
                    """把已下载字节换算成 40%~70% 区间的百分比上报给 UI。

                    节流：只有百分比变化（总量未知时每 1MB）才上报，避免大文件
                    每 64KB 一次回调把 UI 信号和日志刷屏。
                    """
                    if total > 0:
                        percent = 40 + int(min(1.0, received / total) * 30)
                        if percent == last_reported["percent"]:
                            return
                        last_reported["percent"] = percent
                        _emit(
                            progress,
                            percent,
                            f"正在通过{_source}下载更新包：{received / 1048576:.1f}/{total / 1048576:.1f} MB",
                        )
                    else:
                        bucket = received // 1048576
                        if bucket == last_reported["bucket"]:
                            return
                        last_reported["bucket"] = bucket
                        _emit(
                            progress,
                            -1,
                            f"正在通过{_source}下载更新包：已下载 {received / 1048576:.1f} MB",
                        )

                zip_path.write_bytes(_download_bytes(url, on_chunk=report_chunk))
                # GitHub zipball 是 chunked 传输（无 Content-Length），下载期只能累计已下载量；
                # 落盘后的 zip 体积就是「总大小」，同时作为解压阶段百分比的基准。
                zip_size = zip_path.stat().st_size if zip_path.exists() else 0
                _emit(
                    progress,
                    70,
                    f"下载完成，共 {zip_size / 1048576:.1f} MB，正在解压更新包（来源：{source}）…",
                )
                extract_dir = Path(tmp) / f"extracted-{index}"
                extract_dir.mkdir(parents=True, exist_ok=True)
                with zipfile.ZipFile(zip_path, "r") as archive:
                    entries = [info for info in archive.infolist() if not info.is_dir()]
                    total_entries = max(1, len(entries))
                    for done, info in enumerate(entries, start=1):
                        archive.extract(info, extract_dir)
                        # 每 25 个条目或最后一条上报一次，避免刷屏。
                        if done % 25 == 0 or done == total_entries:
                            _emit(
                                progress,
                                70 + int(done / total_entries * 12),
                                f"正在解压更新包 {done}/{total_entries}：{info.filename}",
                            )
                roots = [item for item in extract_dir.iterdir() if item.is_dir()]
                if not roots:
                    raise ValueError("No root dir in zip")
                src = roots[0]
                files = [item for item in src.rglob("*") if item.is_file()]
                total_files = max(1, len(files))
                for done, item in enumerate(files, start=1):
                    rel = item.relative_to(src)
                    target = dest_dir / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, target)
                    # 每 25 个文件或最后一个文件上报一次，避免刷屏。
                    if done % 25 == 0 or done == total_files:
                        _emit(
                            progress,
                            83 + int(done / total_files * 12),
                            f"正在写入脚本文件 {done}/{total_files}：{rel}",
                        )
                _emit(progress, 95, f"已通过{source}完成更新包写入，共 {total_files} 个文件")
                print(f"[updater] Downloaded release through {source}")
                return True
            except Exception as exc:
                errors.append(f"{source}: {exc}")
                print(f"[updater] Release download failed through {source}: {exc}")
                _emit(progress, -1, f"通过{source}下载失败：{exc}")
    print("[updater] All release download sources failed: " + "; ".join(errors))
    return False


def latest_release(github_repo: str, progress: ProgressCallback | None = None) -> tuple[dict | None, str]:
    """Fetch the latest release through GitHub first, then configured mirrors."""
    api_url = f"https://api.github.com/repos/{github_repo}/releases/latest"
    errors: list[str] = []
    for index, url in enumerate(github_mirror_urls(api_url)):
        source = "GitHub API" if index == 0 else "国内镜像 API"
        try:
            print(f"[updater] Querying latest release through {source}: {url}")
            _emit(progress, 10, f"正在通过{source}查询最新版本：{github_repo}")
            data = json.loads(_download_bytes(url, timeout=15))
            tag = data.get("tag_name", "")
            _emit(progress, 30, f"{source} 查询成功，最新版本：{tag or '未知'}")
            return data, ""
        except Exception as exc:
            errors.append(f"{source}: {exc}")
            _emit(progress, 10, f"{source} 查询失败：{exc}")
    return None, "; ".join(errors)


def update_game(
    game,
    github_repo: str,
    exclude: list[str] = None,
    progress: ProgressCallback | None = None,
) -> tuple[bool, str]:
    """Update a game script while preserving excluded relative paths.

    progress 回调会收到 (percent, message)：percent 为 0~100，-1 表示不确定进度。
    """
    if exclude is None:
        exclude = []
    game_path = Path(game.path)
    if not game_path.exists():
        _emit(progress, -1, f"脚本目录不存在：{game_path}")
        return False, "Game path not found"

    _emit(progress, 5, f"开始更新脚本：{github_repo}")
    release, api_error = latest_release(github_repo, progress=progress)
    if release is None:
        _emit(progress, -1, f"查询最新版本失败：{api_error}")
        return False, f"API error: {api_error}"

    zip_url = release.get("zipball_url", "")
    tag = release.get("tag_name", "")
    if not zip_url:
        _emit(progress, -1, "该 Release 缺少下载地址（zipball_url）")
        return False, "No zipball URL in release"

    backup_dir = game_path.parent / f".backup_{game_path.name}"
    if backup_dir.exists():
        shutil.rmtree(backup_dir)
    if exclude:
        _emit(progress, 35, f"正在备份需保留的路径（{len(exclude)} 项）…")
    for index, rel in enumerate(exclude, start=1):
        src = game_path / rel
        if src.exists():
            dst = backup_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)
            print(f"[updater] Backed up {rel}")
            _emit(progress, 35, f"已备份 {index}/{len(exclude)}：{rel}")

    _emit(progress, 40, f"准备下载版本 {tag or '最新'} 的更新包…")
    if not download_release(zip_url, game_path, progress=progress):
        _emit(progress, -1, "GitHub 与已配置镜像全部下载失败")
        return False, "Download/extract failed through GitHub and configured mirrors"

    if exclude:
        _emit(progress, 96, "正在恢复更新排除项…")
    for index, rel in enumerate(exclude, start=1):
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
            _emit(progress, 96, f"已恢复 {index}/{len(exclude)}：{rel}")

    if backup_dir.exists():
        shutil.rmtree(backup_dir)

    normalized_version = str(tag).lstrip("vV")
    # 写入本地版本标记：zipball 解压出的目录不含 .git，但旧目录若原本是
    # git clone，里面的 .git 仍会保留（zipball 覆盖不了它），
    # get_local_version() 会优先读 .git tag → 永远显示更新前的旧版本。
    # 因此在脚本目录写入 .codex-version.json，并让版本探测优先读它。
    if normalized_version:
        try:
            (game_path / VERSION_MARKER_NAME).write_text(
                json.dumps(
                    {
                        "repository": github_repo,
                        "version": normalized_version,
                        "tag": str(tag),
                        "updated_at": datetime.now().isoformat(timespec="seconds"),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError as exc:
            print(f"[updater] Failed to write version marker: {exc}")
            _emit(progress, 100, f"更新完成，但版本标记写入失败：{exc}")

    setattr(game, "script_version", normalized_version)
    setattr(game, "script_latest_version", normalized_version)
    setattr(game, "script_version_status", "latest")
    _emit(progress, 100, f"更新完成，当前版本：{normalized_version or '未知'}")
    return True, f"Updated to {tag}"
