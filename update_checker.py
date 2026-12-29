import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from updater import VERSION_MARKER_NAME, github_mirror_urls


def _read_git_tag_version(game_path: Path) -> str:
    """Return the release tag (e.g. ``v0.5.39``) of a source checkout.

    PyAppify 发布用 tag 标识交付批次，而 pyproject.toml 里的 ``version``
    是源码版本（如 0.5.0），两者编号体系并不对应。只有 git tag 才能和
    ``releases/latest`` 的 ``tag_name`` 直接比较，所以源码克隆优先取它。
    """
    if not (game_path / ".git").exists():
        return ""
    try:
        completed = subprocess.run(
            ["git", "-C", str(game_path), "describe", "--tags", "--abbrev=0"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if completed.returncode != 0:
        return ""
    tag = completed.stdout.strip()
    return tag if _is_real_version(tag) else ""


def _read_pyproject_version(game_path: Path) -> str:
    """Read ``[project].version`` from pyproject.toml (ok-script's lock source).

    新版 ok-script 项目（如 YES-BD2）不再把版本写进 config.py，而是以
    pyproject.toml 为唯一来源；config.py 里只留一个 ``release-tag-unset``
    占位符，交给 PyAppify 发布时替换。占位符必须忽略，否则它会被当成
    未知版本，导致每次检查都误报「过时」。
    """
    pyproject_path = game_path / "pyproject.toml"
    if not pyproject_path.exists():
        return ""
    try:
        import tomllib

        with pyproject_path.open("rb") as handle:
            data = tomllib.load(handle)
    except Exception:
        return ""
    version = str(data.get("project", {}).get("version", "")).strip()
    return version if _is_real_version(version) else ""


def _is_real_version(value: str) -> bool:
    """A version string that carries at least one digit (not a placeholder)."""
    return bool(value) and any(char.isdigit() for char in value)


def _read_version_marker_version(game_path: Path) -> str:
    """读取本工具更新成功后写入的版本标记（``.codex-version.json``）。

    更新走 GitHub zipball，解压出来的内容不含 ``.git``；但若脚本目录原本是
    git clone，旧 ``.git`` 会留在原地，``get_local_version`` 读到的是旧 tag，
    于是「更新完再检查」永远显示可更新。标记文件是唯一可信的本地版本来源。
    """
    marker_path = game_path / VERSION_MARKER_NAME
    if not marker_path.exists():
        return ""
    try:
        data = json.loads(marker_path.read_text(encoding="utf-8"))
    except Exception:
        return ""
    version = str(data.get("version", "")).strip()
    return version if _is_real_version(version) else ""


# CHANGELOG 顶部版本标题：``## v3.8.21 (2026-12-07)`` / ``## [1.4.2]`` / ``## 2.0.0``。
# 只认同行首的 Markdown 标题，避免把正文里的日期、版本号误当成版本。
_CHANGELOG_VERSION_RE = re.compile(
    r"^##\s+\[?[vV]?(\d+(?:\.\d+)+[\w.\-+]*)\]?", re.MULTILINE
)


def _read_changelog_version(game_path: Path) -> str:
    """从 ``CHANGELOG.md``（或其本地化版本）顶部取当前版本号。

    为什么需要这条信号：ok-script 系脚本自带 pyappify 更新器，用户可以在本
    工具之外更新脚本（实测 wuthering-waves 就是这样从 v3.5.27 到了 v3.8.21）。
    此时 ``.codex-version.json`` 仍记着本工具上次写入的旧版本，必须让
    CHANGELOG 顶部这个「内容自带版本」参与比较，否则版本列会一直显示旧值。

    CHANGELOG 的版本标题与 release tag 同体系（PyAppify 发布时按 tag 写标题），
    所以可以直接和 ``releases/latest`` 的 tag_name 比较。
    """
    for name in ("CHANGELOG.md", "CHANGELOG.zh-CN.md", "CHANGELOG.en.md"):
        path = game_path / name
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = _CHANGELOG_VERSION_RE.search(text)
        if match:
            version = match.group(1).strip()
            if _is_real_version(version):
                return version
    return ""


def get_local_version(game) -> str:
    """Read the local version from MaaFramework or ok-script metadata."""
    game_path = Path(game.path)

    interface_path = game_path / "interface.json"
    if interface_path.exists():
        try:
            data = json.loads(interface_path.read_text(encoding="utf-8"))
            version = str(data.get("version", "")).strip()
            if _is_real_version(version):
                return version
        except Exception:
            pass

    # 顺序很关键：git tag 与 releases/latest 的 tag_name 同源，可直接比较；
    # pyproject.toml 只是源码版本，会和发布 tag 的编号体系错位。
    git_tag = _read_git_tag_version(game_path)

    # 三个候选都来自「release tag 体系」，取其中最新的一个：
    # · 版本标记（本工具更新成功后写入）—— 修复「更新完再检查仍显示可更新」；
    # · 残留的 git tag —— 用户 git pull 后会更新；
    # · 脚本目录里的 CHANGELOG 顶部版本 —— 脚本自带 pyappify 更新器绕过本工具
    #   更新时会前进（本工具无法感知，只能靠内容自带的版本）。
    # 等值时优先用标记（它不含 "v" 前缀，格式更干净）。
    candidates: list[tuple[str, int]] = []
    marker_version = _read_version_marker_version(game_path)
    if marker_version:
        candidates.append((marker_version, 2))
    if git_tag:
        candidates.append((git_tag, 1))
    changelog_version = _read_changelog_version(game_path)
    if changelog_version:
        candidates.append((changelog_version, 0))
    if candidates:
        # 先按版本号最大，等值时按来源优先级（标记 > git tag > CHANGELOG）取。
        return max(candidates, key=lambda item: (_parse_version(item[0]), item[1]))[0]

    pyproject_version = _read_pyproject_version(game_path)
    if pyproject_version:
        return pyproject_version

    for config_path in (game_path / "config.py", game_path / "src/config.py"):
        if config_path.exists():
            try:
                text = config_path.read_text(encoding="utf-8")
                match = re.search(r"version\s*=\s*[\"']([^\"']+)[\"']", text)
                if match and _is_real_version(match.group(1)):
                    return match.group(1)
            except OSError:
                pass
    return "unknown"


def _parse_version(version: str) -> tuple:
    parts = re.findall(r"\d+", version.lstrip("vV"))
    return tuple(int(item) for item in parts) if parts else (0,)


def _get_github_token() -> str:
    return os.environ.get("GITHUB_TOKEN", "") or os.environ.get("GH_TOKEN", "")


def check_latest_version(github_repo: str) -> dict:
    """Query the latest release through GitHub and configured mirrors."""
    api_url = f"https://api.github.com/repos/{github_repo}/releases/latest"
    headers = {
        "User-Agent": "mobile-scripts/1.0",
        "Accept": "application/vnd.github+json",
    }
    token = _get_github_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    errors: list[str] = []
    last_http_error: urllib.error.HTTPError | None = None
    for url in github_mirror_urls(api_url):
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=15) as response:
                data = json.loads(response.read())
            tag = data.get("tag_name", "")
            return {
                "latest_tag": tag,
                "latest_version": tag.lstrip("vV"),
                "zip_url": data.get("zipball_url", ""),
                "published_at": data.get("published_at", ""),
            }
        except urllib.error.HTTPError as exc:
            last_http_error = exc
            errors.append(f"HTTP {exc.code}")
        except Exception as exc:
            errors.append(str(exc))

    if last_http_error is not None and last_http_error.code == 403:
        try:
            body = last_http_error.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        if "rate limit" in body.lower():
            return {"error": "API rate limited（请设置 GITHUB_TOKEN 环境变量提升额度）"}
        return {"error": "API 403 forbidden: " + "; ".join(errors)}
    if last_http_error is not None and last_http_error.code == 404:
        return {"error": "No releases found"}
    return {"error": "; ".join(errors) or "GitHub API unavailable"}


def needs_update(local: str, latest: str) -> bool:
    if local in ("unknown", "dev", "debug") or not latest:
        return False
    return _parse_version(latest) > _parse_version(local)


def check_all(games: list, log_func=print) -> list:
    """检查所有游戏的脚本版本。

    已禁用 / 仅追踪（``enabled=False`` 或 ``tracking_only=True``）的游戏不参与
    版本检查：它们不参与调度，也不该在游戏库里挂一条「可更新」提示，
    否则用户会看到一堆从未使用过的脚本在提示更新。
    """
    results = []
    for game in games:
        repository = getattr(game, "github_repo", None) or ""
        if not repository:
            results.append((game, {"status": "skipped"}))
            continue
        if not getattr(game, "enabled", True) or getattr(game, "tracking_only", False):
            # 禁用/仅追踪的游戏不做网络请求，直接标记 skipped。
            log_func(f"[update_checker] 跳过已禁用/仅追踪游戏：{getattr(game, 'name', '')}")
            results.append((game, {"status": "skipped"}))
            continue
        local = get_local_version(game)
        remote = check_latest_version(repository)
        if "error" in remote:
            results.append((game, {"status": "error", "local_version": local, "error": remote["error"]}))
            continue

        unknown_local = local == "unknown" or local.lower() in ("dev", "debug")
        outdated = unknown_local or needs_update(local, remote["latest_version"])
        results.append((game, {
            "status": "outdated" if outdated else "latest",
            "local_version": local,
            "latest_version": remote["latest_version"],
            "latest_tag": remote["latest_tag"],
            "zip_url": remote["zip_url"],
        }))
    return results
