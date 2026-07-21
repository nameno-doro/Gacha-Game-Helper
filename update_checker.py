import json, re, urllib.request, urllib.error
from pathlib import Path

def get_local_version(game) -> str:
    """读取本地版本号，支持 ok-script 和 MaaFramework 两种格式。"""
    game_path = Path(game.path)
    
    # 1. interface.json (MaaFramework)
    iface = game_path / "interface.json"
    if iface.exists():
        try:
            data = json.loads(iface.read_text(encoding="utf-8"))
            v = data.get("version", "")
            if v:
                return v
        except:
            pass
    
    # 2. config.py / src/config.py (ok-script)
    for cf in [game_path / "config.py", game_path / "src/config.py"]:
        if cf.exists():
            txt = cf.read_text(encoding="utf-8")
            m = re.search(r"""version\s*=\s*["']([^"']+)["']""", txt)
            if m:
                v = m.group(1)
                if v:
                    return v
    
    return "unknown"


def _parse_version(v: str) -> tuple:
    """从版本字符串中提取数字元组用于比较。"""
    parts = re.findall(r"\d+", v.lstrip("vV"))
    return tuple(int(x) for x in parts) if parts else (0,)


def _get_github_token() -> str:
    """从环境变量获取 GitHub Token，用于提升 API 限流额度（未认证 60次/h，认证后 5000次/h）。"""
    import os
    return os.environ.get("GITHUB_TOKEN", "") or os.environ.get("GH_TOKEN", "")


def check_latest_version(github_repo: str) -> dict:
    """通过 GitHub API 查最新 release 版本。支持 GITHUB_TOKEN 环境变量以提升限流额度。"""
    url = f"https://api.github.com/repos/{github_repo}/releases/latest"
    try:
        headers = {"User-Agent": "mobile-scripts/1.0", "Accept": "application/vnd.github+json"}
        token = _get_github_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
        tag = data.get("tag_name", "").lstrip("vV")
        return {
            "latest_tag": data.get("tag_name", ""),
            "latest_version": tag,
            "zip_url": data.get("zipball_url", ""),
            "published_at": data.get("published_at", ""),
        }
    except urllib.error.HTTPError as e:
        if e.code == 403:
            body = e.read().decode("utf-8", errors="replace")
            if "rate limit" in body.lower():
                return {"error": "API rate limited（需设置 GITHUB_TOKEN 环境变量提升额度）"}
            return {"error": "API 403 forbidden"}
        if e.code == 404:
            return {"error": "No releases found"}
        return {"error": f"HTTP {e.code}"}
    except Exception as e:
        return {"error": str(e)}


def needs_update(local: str, latest: str) -> bool:
    """比较版本，latest > local 时返回 True。"""
    if local in ("unknown", "dev", "debug") or not latest:
        return False
    return _parse_version(latest) > _parse_version(local)


def check_all(games: list, log_func=print) -> list:
    """检查所有有 github_repo 的游戏更新状态，返回 (game, status_dict) 列表。"""
    results = []
    for g in games:
        repo = getattr(g, "github_repo", None) or ""
        if not repo:
            results.append((g, {"status": "skipped"}))
            continue
        local = get_local_version(g)
        remote = check_latest_version(repo)
        if "error" in remote:
            results.append((g, {"status": "error", "local_version": local, "error": remote["error"]}))
            continue

        # 本地版本为 dev/unknown/debug 时仍然查远程，标记为可更新
        is_unknown_local = local == "unknown" or local.lower() in ("dev", "debug")
        is_outdated = is_unknown_local or needs_update(local, remote["latest_version"])
        out = {
            "status": "outdated" if is_outdated else "latest",
            "local_version": local,
            "latest_version": remote["latest_version"],
            "latest_tag": remote["latest_tag"],
            "zip_url": remote["zip_url"],
        }
        results.append((g, out))
    return results
