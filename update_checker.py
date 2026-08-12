import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

from updater import github_mirror_urls


def get_local_version(game) -> str:
    """Read the local version from MaaFramework or ok-script metadata."""
    game_path = Path(game.path)

    interface_path = game_path / "interface.json"
    if interface_path.exists():
        try:
            data = json.loads(interface_path.read_text(encoding="utf-8"))
            version = data.get("version", "")
            if version:
                return version
        except Exception:
            pass

    for config_path in (game_path / "config.py", game_path / "src/config.py"):
        if config_path.exists():
            try:
                text = config_path.read_text(encoding="utf-8")
                match = re.search(r"version\s*=\s*[\"']([^\"']+)[\"']", text)
                if match and match.group(1):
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
    results = []
    for game in games:
        repository = getattr(game, "github_repo", None) or ""
        if not repository:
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
