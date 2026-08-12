"""
游戏添加向导 — 根据游戏名自动查找资源并配置。
核心流程：查注册表 → GitHub搜索/clone → 安装依赖 → 扫描推断 → 确认对话框 → 写入配置。

依赖: git (系统命令), pip (Python 包管理器)
"""
import json
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import urllib.request
import zipfile
from dataclasses import dataclass, asdict, field
from pathlib import Path
from queue import Empty, Queue
from tkinter import ttk, messagebox
from typing import Optional

import script_adapters

# ---------------------------------------------------------------------------
# 路径常量
# ---------------------------------------------------------------------------
# 项目根目录：EXE（PyInstaller 打包）下指向 EXE 所在目录，开发环境下指向项目根目录
if getattr(sys, 'frozen', False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
CONFIG_DIR = BASE_DIR / "config"
GAMES_CONFIG_PATH = CONFIG_DIR / "games.json"
BILI_CONFIG_PATH = CONFIG_DIR / "bili_tracker.json"
REGISTRY_PATH = CONFIG_DIR / "game_registry.json"
DEFAULT_REGISTRY_PATH = BASE_DIR / "default_game_registry.json"
AUTO_MOBILEGAME_DIR = BASE_DIR / "auto_mobilegame"

# 并发分组选项（与 launcher.py 保持同步）
CONCURRENT_GROUPS = [
    "mumu模拟器（并行）",
    "mumu模拟器（独立）",
    "客户端（并行）",
    "客户端（独立）",
]

# 游戏类型 → start_type 映射
GAME_TYPE_START_MAP = {
    "ok-script": "auto",
    "MaaFramework": "gui",
    "python-script": "auto",
    "gui-app": "gui",
    "shell-script": "auto",
    "lua-script": "auto",
    "batch": "gui",
    "tracking": "auto",
}


# ---------------------------------------------------------------------------
# 1) 注册表搜索
# ---------------------------------------------------------------------------
def load_registry() -> dict:
    """加载游戏注册表，文件不存在则返回空字典。"""
    registry_path = REGISTRY_PATH if REGISTRY_PATH.exists() else DEFAULT_REGISTRY_PATH
    if not registry_path.exists():
        return {"games": {}}
    try:
        loaded = json.loads(registry_path.read_text(encoding="utf-8"))
        if registry_path != DEFAULT_REGISTRY_PATH and DEFAULT_REGISTRY_PATH.exists():
            try:
                shipped = json.loads(DEFAULT_REGISTRY_PATH.read_text(encoding="utf-8"))
                merged = {**shipped, **loaded}
                merged["games"] = {
                    **(shipped.get("games", {}) if isinstance(shipped, dict) else {}),
                    **(loaded.get("games", {}) if isinstance(loaded, dict) else {}),
                }
                return merged
            except (json.JSONDecodeError, IOError) as default_exc:
                print(f"[GameWizard] 默认注册表加载失败: {default_exc}")
        return loaded
    except (json.JSONDecodeError, IOError) as exc:
        print(f"[GameWizard] 注册表加载失败: {exc}")
        # A partially edited user registry must not hide the shipped rules.
        # Fall back to the validated default registry so online import still
        # gets Release/adapter metadata instead of silently using heuristics.
        if registry_path != DEFAULT_REGISTRY_PATH and DEFAULT_REGISTRY_PATH.exists():
            try:
                return json.loads(DEFAULT_REGISTRY_PATH.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, IOError) as default_exc:
                print(f"[GameWizard] 默认注册表加载失败: {default_exc}")
        return {"games": {}}


def search_registry(name: str) -> list[tuple[str, dict]]:
    """在注册表中搜索匹配的游戏。

    返回 [(游戏中文名, 配置字典), ...]，按匹配度排序：
    - 精确匹配排最前
    - 子串匹配次之
    - 模糊匹配（编辑距离）兜底
    """
    registry = load_registry()
    games_dict = registry.get("games", {})
    name_lower = name.strip().lower()

    exact: list[tuple[str, dict]] = []
    substring: list[tuple[str, dict]] = []
    fuzzy: list[tuple[str, dict]] = []

    for game_name, config in games_dict.items():
        gn_lower = game_name.lower()
        if gn_lower == name_lower:
            exact.append((game_name, config))
        elif name_lower in gn_lower or gn_lower in name_lower:
            substring.append((game_name, config))
        else:
            # 简单字符重叠率作为模糊匹配
            common = len(set(name_lower) & set(gn_lower))
            if common >= 2:
                fuzzy.append((game_name, config))

    return exact + substring + fuzzy


# ---------------------------------------------------------------------------
# 2) 游戏名中→英搜索提示
# ---------------------------------------------------------------------------

# 当中文名搜索无结果时，自动用这些英文别名重试。
# 键为游戏中文名（全匹配），值为英文名/缩写列表。
_GAME_SEARCH_HINTS: dict[str, list[str]] = {
    "鸣潮": ["WutheringWaves", "ww"],
    "原神": ["GenshinImpact", "genshin"],
    "绝区零": ["ZenlessZoneZero", "zzz"],
    "崩坏星穹铁道": ["HonkaiStarRail", "hsr", "StarRail"],
    "崩坏3": ["HonkaiImpact3rd", "hi3"],
    "王者荣耀": ["HonorOfKings", "hok"],
    "和平精英": ["GameForPeace", "gp"],
    "明日方舟": ["Arknights", "arknights"],
    "碧蓝航线": ["AzurLane", "azurlane"],
    "蔚蓝档案": ["BlueArchive", "bluearchive"],
    "碧蓝档案": ["BlueArchive", "bluearchive"],
    "少女前线": ["GirlsFrontline", "gfl"],
    "少女前线2": ["GirlsFrontline2", "gfl2"],
    "尘白禁区": ["Snowbreak", "snowbreak"],
    "胜利女神": ["Nikke", "nikke", "GoddessOfVictory"],
    "NIKKE": ["Nikke", "nikke", "GoddessOfVictory"],
    "灵魂潮汐": ["SoulTide", "soultide"],
    "深空之眼": ["AetherGazer", "aethergazer"],
    "战双帕弥什": ["PunishingGrayRaven", "PGR", "zhanshuang"],
    "火影忍者": ["NarutoMobile", "naruto"],
    "FGO": ["FateGrandOrder", "fgo"],
    "碧蓝幻想": ["GranblueFantasy", "gbf"],
    "赛马娘": ["UmaMusume", "umamusume"],
    "公主连结": ["PrincessConnect", "pcr"],
    "世界计划": ["ProjectSekai", "seka"],
    "恋与深空": ["LoveAndDeepspace"],
    "重返未来1999": ["Reverse1999"],
    "偶像大师": ["TheIdolmaster", "imas"],
    "无限暖暖": ["InfinityNikki", "infinitynikki"],
    "永劫无间": ["Naraka", "naraka"],
    "命运方舟": ["LostArk", "lostark"],
    "剑与远征": ["AFKArena", "afkarena"],
    "剑与远征2": ["AFKArena2", "afk2"],
    "万国觉醒": ["RiseOfKingdoms", "rok"],
    "荒野行动": ["KnivesOut", "荒野行動"],
    "第五人格": ["IdentityV", "idv"],
}

# 也从注册表加载用户自定义的搜索提示
_REGISTRY_HINTS_CACHE: dict[str, list[str]] | None = None


def _load_registry_hints() -> dict[str, list[str]]:
    """从注册表加载用户自定义的搜索提示。

    注册表条目可加 search_hints 字段，如：
    "鸣潮": { "search_hints": ["WutheringWaves"], ... }
    """
    global _REGISTRY_HINTS_CACHE
    if _REGISTRY_HINTS_CACHE is not None:
        return _REGISTRY_HINTS_CACHE
    _REGISTRY_HINTS_CACHE = {}
    registry = load_registry()
    for game_name, config in registry.get("games", {}).items():
        hints = config.get("search_hints")
        if hints and isinstance(hints, list):
            _REGISTRY_HINTS_CACHE[game_name] = hints
    return _REGISTRY_HINTS_CACHE


def _get_search_terms(name: str) -> list[str]:
    """获取搜索关键词列表：中文名 + 英文提示。

    返回去重后的搜索词列表，中文名始终排最前。
    """
    terms = [name]
    name_lower = name.lower()

    # 从代码内置映射表查找
    hints = _GAME_SEARCH_HINTS.get(name, [])
    if not hints:
        # 模糊匹配：检查是否有键包含在输入名中，或输入名包含某个键
        for cn_name, en_list in _GAME_SEARCH_HINTS.items():
            if cn_name in name or name in cn_name:
                hints = en_list
                break

    # 从注册表查找
    registry_hints = _load_registry_hints()
    if name in registry_hints:
        hints = list(dict.fromkeys(hints + registry_hints[name]))

    for h in hints:
        if h.lower() not in (t.lower() for t in terms):
            terms.append(h)
    return terms


# ---------------------------------------------------------------------------
# 2b) 搜索过滤器配置
# ---------------------------------------------------------------------------

_SEARCH_FILTER_CACHE: dict | None = None
_SEARCH_FILTER_PATH = CONFIG_DIR / "search_filter.json"

_BLACKLIST_ENCODED = [
    "5Y+N5Lit5YWx",    
    "5rOV6L6j5Yq3",     
    "5YWt5Zub",         
    "5aSp5a6J6Zet",     
    "5paw54aK",        
    "6KW/6JeP54uX56uZ", 
    "5Y+w5rib54uX56uZ", 
    "c2hpdGl6ZW4=",     
]


def _decode_blacklist() -> list[str]:
    """解码黑名单。"""
    import base64
    return [base64.b64decode(s).decode("utf-8") for s in _BLACKLIST_ENCODED]


def _load_search_filter() -> dict:
    """加载搜索过滤器配置。

    白名单从 config/search_filter.json 加载，用户可自定义。
    黑名单内置于代码中（Base64 编码），不可编辑。
    """
    global _SEARCH_FILTER_CACHE
    if _SEARCH_FILTER_CACHE is not None:
        return _SEARCH_FILTER_CACHE

    defaults: dict = {
        "whitelist": [
            "script", "maa", "auto", "bot", "helper", "assistant",
            "tools", "automation", "plugin",
            "脚本", "助手", "自动", "自动化", "辅助", "工具", "机器人", "插件",
            "genshin", "impact", "honkai", "starrail", "wuthering",
            "arknights", "azur", "bluearchive",
            "game", "hoyolab", "daily", "签到",
        ],
    }

    if _SEARCH_FILTER_PATH.exists():
        try:
            user_cfg = json.loads(_SEARCH_FILTER_PATH.read_text(encoding="utf-8"))
            if "whitelist" in user_cfg:
                defaults["whitelist"] = user_cfg["whitelist"]
        except (json.JSONDecodeError, OSError):
            print(f"[GameWizard] search_filter.json 加载失败，使用默认值")
    else:
        # 首次使用：写入默认白名单供用户参考编辑（不含黑名单）
        try:
            _SEARCH_FILTER_PATH.parent.mkdir(parents=True, exist_ok=True)
            _SEARCH_FILTER_PATH.write_text(
                json.dumps(defaults, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

    # 合并：代码内黑名单 + 配置白名单
    defaults["blacklist"] = _decode_blacklist()
    _SEARCH_FILTER_CACHE = defaults
    return defaults


# ---------------------------------------------------------------------------
# 3) GitHub 搜索
# ---------------------------------------------------------------------------
def search_github(game_name: str) -> list[dict]:
    """通过 GitHub Search API 搜索游戏脚本仓库。

    搜索策略：
    1. 用中文名 + 后缀逐词搜索（空格 = AND），如：
       "原神 script" —— 要求 README/描述里同时有"原神"和"script"
    2. 每个搜索词取前 5 个结果，合并去重
    3. 后过滤：通过 config/search_filter.json 中的黑白名单排除无关项目
    4. 如果中文搜索结果不足，用英文别名重试（映射表 + 注册表）
    尽可能减少 API 调用次数（GitHub 未认证限额 60 次/小时）。
    返回按 stars 排序的仓库列表，最多 10 条。
    """
    import urllib.request
    import urllib.parse

    # 搜索关键词后缀 —— 按效果排序，覆盖不同命名习惯
    # 优先中文关键词（README 爬取中文名），辅以英文
    SUFFIXES = [
        "脚本", "助手", "自动", "插件",   # 中文 —— 匹配 README 中的中文描述
        "script", "maa", "bot", "auto",    # 英文 —— 匹配仓库名/描述
    ]

    # 从配置加载过滤关键词，不存在时使用内置默认值
    filter_cfg = _load_search_filter()

    search_terms = _get_search_terms(game_name)
    all_results: list[dict] = []
    seen: set[str] = set()

    def _search(query: str) -> None:
        """执行一次 GitHub 搜索，结果加入 all_results。"""
        nonlocal all_results, seen
        try:
            encoded = urllib.parse.quote(query)
            url = (f"https://api.github.com/search/repositories?"
                   f"q={encoded}&sort=stars&order=desc&per_page=5")
            req = urllib.request.Request(
                url, headers={"Accept": "application/vnd.github.v3+json"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                for item in data.get("items", []):
                    full_name = item.get("full_name", "")
                    if full_name not in seen:
                        seen.add(full_name)
                        all_results.append({
                            "full_name": full_name,
                            "description": item.get("description", ""),
                            "html_url": item.get("html_url", ""),
                            "clone_url": item.get("clone_url", ""),
                            "stars": item.get("stargazers_count", 0),
                        })
        except Exception:
            pass

    def _is_relevant(repo: dict) -> bool:
        """后过滤：排除无关项目。"""
        desc = (repo.get("description") or "").lower()
        name = (repo.get("full_name") or "").lower()
        combined = f"{desc} {name}"
        # 黑名单：含敏感词的直接排除
        for spam in filter_cfg.get("blacklist", []):
            if spam.lower() in combined:
                return False
        # 白名单：描述或仓库名中至少含一个才算相关
        whitelist = filter_cfg.get("whitelist", [])
        return any(kw in combined for kw in whitelist)

    for term in search_terms:
        # 逐词搜索：中文名 + 各后缀
        for suffix in SUFFIXES:
            _search(f"{term} {suffix}")
            # 每个 term 搜到 10 个以上就够，避免过度消耗 API
            if len(all_results) >= 15:
                break
        if len(all_results) >= 15:
            break

    # 后过滤
    all_results = [r for r in all_results if _is_relevant(r)]

    # 按 stars 排序，去重
    all_results.sort(key=lambda r: r.get("stars", 0), reverse=True)
    seen_clean = set()
    deduped = []
    for r in all_results:
        if r["full_name"] not in seen_clean:
            seen_clean.add(r["full_name"])
            deduped.append(r)
    return deduped[:10]


# ---------------------------------------------------------------------------
# 4) 仓库克隆
# ---------------------------------------------------------------------------

def clone_repo(github_repo: str, log_callback=None) -> tuple[Optional[Path], str]:
    """克隆 GitHub 仓库到 auto_mobilegame/ 目录。

    Args:
        github_repo: "owner/repo" 格式的仓库标识
        log_callback: 可选的日志回调函数，签名为 (message: str) -> None

    Returns:
        (本地路径, 消息)。失败时路径为 None。
    """
    repo_name = github_repo.split("/")[-1]
    target_dir = AUTO_MOBILEGAME_DIR / repo_name

    if target_dir.exists():
        return target_dir, f"目录已存在: {target_dir}"

    # 确保 auto_mobilegame/ 目录存在，否则 subprocess.run(cwd=...) 会抛 WinError 267
    AUTO_MOBILEGAME_DIR.mkdir(parents=True, exist_ok=True)

    clone_url = f"https://github.com/{github_repo}.git"
    cmd = ["git", "clone", "--depth", "1", "--progress", clone_url, str(target_dir)]

    def _log(msg: str) -> None:
        if log_callback:
            log_callback(msg)
        print(f"[GameWizard] {msg}")

    _log(f"正在克隆 {github_repo} ...")
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace",
            cwd=str(AUTO_MOBILEGAME_DIR),
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        import time as _t
        deadline = _t.monotonic() + 300
        while _t.monotonic() < deadline:
            line = proc.stdout.readline()
            if not line and proc.poll() is not None:
                break
            if line:
                _log(f"  {line.strip()[:120]}")
            else:
                _t.sleep(0.1)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
            return None, "克隆超时（超过 5 分钟）"
        if proc.returncode != 0:
            return None, f"Git 克隆失败（返回码 {proc.returncode}）"
        _log(f"克隆完成 → {target_dir}")
        return target_dir, "克隆成功"
    except FileNotFoundError:
        return None, "系统未安装 Git，请先安装 Git 或手动放置脚本目录"
    except Exception as exc:
        return None, f"克隆异常: {exc}"


# ---------------------------------------------------------------------------
# 4) 游戏类型检测
# ---------------------------------------------------------------------------
def clone_repo_with_fallback(
    github_repo: str,
    clone_urls: list[str],
    log_callback=None,
) -> tuple[Optional[Path], str]:
    """Clone through GitHub first and configured mirrors after a failure."""
    repo_name = github_repo.split("/")[-1]
    target_dir = AUTO_MOBILEGAME_DIR / repo_name
    if target_dir.exists():
        return target_dir, f"Directory already exists: {target_dir}"

    # 确保 auto_mobilegame/ 目录存在，否则 subprocess.run(cwd=...) 会抛 WinError 267
    AUTO_MOBILEGAME_DIR.mkdir(parents=True, exist_ok=True)

    def log(message: str) -> None:
        if log_callback:
            log_callback(message)
        print(f"[GameWizard] {message}")

    errors: list[str] = []
    for index, clone_url in enumerate(clone_urls):
        source = "GitHub" if index == 0 else "domestic mirror"
        log(f"Cloning {github_repo} through {source}...")
        proc = None
        exit_code: int | None = None
        stdout_lines: list[str] = []
        try:
            # 使用 Popen 流式读取 git 输出（进度、百分比等），实时转发到日志回调，
            # 避免 capture_output=True 导致 120 秒无任何反馈用户以为卡死。
            proc = subprocess.Popen(
                ["git", "clone", "--depth", "1", "--progress", clone_url, str(target_dir)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8", errors="replace",
                cwd=str(AUTO_MOBILEGAME_DIR),
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            output_queue: Queue[str] = Queue()

            def _read_git_output() -> None:
                """Split Git's newline/carriage-return progress stream into log messages."""
                buffer: list[str] = []
                stream = proc.stdout
                if stream is None:
                    return
                try:
                    while True:
                        char = stream.read(1)
                        if not char:
                            if buffer:
                                output_queue.put("".join(buffer))
                            return
                        if char in "\r\n":
                            if buffer:
                                output_queue.put("".join(buffer))
                                buffer = []
                        else:
                            buffer.append(char)
                except Exception:
                    return

            reader = threading.Thread(target=_read_git_output, daemon=True)
            reader.start()
            deadline = time.monotonic() + 300  # 5 分钟超时（大仓库可能需要更长时间）
            while time.monotonic() < deadline:
                try:
                    line = output_queue.get(timeout=0.2).strip()
                except Empty:
                    if proc.poll() is not None and not reader.is_alive():
                        break
                    continue
                if line:
                    stdout_lines.append(line)
                    log(f"  {line[:120]}")
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
                errors.append(f"{source}: timeout (超过 5 分钟)")
            else:
                exit_code = proc.returncode
        except FileNotFoundError:
            return None, "Git is not installed. Install Git or add the script manually."
        except Exception as exc:
            errors.append(f"{source}: {exc}")
        finally:
            # Popen 或流式读取异常时，避免留下仍在运行的 git 进程阻塞下一次镜像重试。
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass

        if exit_code == 0:
            log(f"Clone completed through {source}: {target_dir}")
            return target_dir, "Clone completed"
        if exit_code is not None and exit_code != 0:
            stderr_msg = "\n".join(stdout_lines[-5:]) or "unknown error"
            errors.append(f"{source}: {stderr_msg}")

        # A failed clone can leave a partial directory that blocks the retry.
        if target_dir.exists():
            shutil.rmtree(target_dir, ignore_errors=True)
        if index < len(clone_urls) - 1:
            log("GitHub clone failed; trying the configured domestic mirror.")
    return None, "Git clone failed: " + "; ".join(errors)


def _select_release_asset(release: dict, asset_keywords: list[str], release_extensions: list[str] | None = None) -> dict | None:
    """Choose a Windows release asset instead of the first matching filename."""
    keywords = [str(item).casefold() for item in asset_keywords if str(item).strip()]
    extensions = {
        str(item).casefold() if str(item).startswith(".") else f".{str(item).casefold()}"
        for item in (release_extensions or [".zip", ".7z"])
        if str(item).strip()
    }
    assets = [item for item in release.get("assets", []) if isinstance(item, dict)]
    ranked: list[tuple[int, int, dict]] = []
    platform_named = any(
        any(token in str(item.get("name", "")).casefold() for token in ("win", "windows", "linux", "macos", "darwin", "android"))
        for item in assets
    )
    for item in assets:
        name = str(item.get("name", ""))
        lower = name.casefold()
        if not any(lower.endswith(extension) for extension in extensions):
            continue
        if any(token in lower for token in ("source code", "-source", "_source", "debug")):
            continue
        if platform_named and not ("win" in lower or "windows" in lower):
            continue
        if any(token in lower for token in ("linux", "macos", "darwin", "android")):
            continue
        if keywords and not all(keyword in lower for keyword in keywords):
            continue
        score = 0
        if "win" in lower or "windows" in lower:
            score += 50
        if "x86_64" in lower or "amd64" in lower or "win-x64" in lower:
            score += 30
        if "arm64" in lower or "aarch64" in lower:
            score -= 40
        if "full" in lower or "runtime" in lower:
            score += 10
        if lower.endswith(".7z"):
            score += 2
        ranked.append((score, -len(name), item))
    if not ranked:
        return None
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return ranked[0][2]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_latest_release_asset(
    github_repo: str,
    asset_keywords: list[str],
    log_callback=None,
    download_mirror_templates: list[str] | None = None,
    release_extensions: list[str] | None = None,
    replace_source_checkout: bool = True,
) -> tuple[Optional[Path], str]:
    """Download and extract a release asset into ``auto_mobilegame``.

    Release packages are preferred for projects whose source tree needs a
    different Python runtime.  ``replace_source_checkout`` also makes retrying
    an import useful: an old failed ``git clone`` is replaced by the runnable
    release package, while an already extracted release is reused.
    """
    repo_name = github_repo.split("/")[-1]
    target_dir = AUTO_MOBILEGAME_DIR / repo_name
    if target_dir.exists():
        is_known_release = (target_dir / ".codex-release.json").exists()
        if is_known_release or not replace_source_checkout:
            return target_dir, f"Directory already exists: {target_dir}"

    def log(message: str) -> None:
        if log_callback:
            log_callback(message)
        print(f"[GameWizard] {message}")

    api_url = f"https://api.github.com/repos/{github_repo}/releases/latest"
    log(f"Querying latest release for {github_repo}...")
    try:
        req = urllib.request.Request(api_url, headers={"User-Agent": "mobile-scripts/1.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            release = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return None, f"GitHub release query failed: {exc}"

    selected = _select_release_asset(release, asset_keywords, release_extensions)
    if selected is None:
        return None, "No matching release asset found."

    download_url = selected.get("browser_download_url", "")
    if not download_url:
        return None, "Release asset has no download URL."

    AUTO_MOBILEGAME_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        archive_path = Path(tmp) / str(selected.get("name", "release.zip"))
        part_path = archive_path.with_name(archive_path.name + ".part")
        errors: list[str] = []
        urls = [download_url]
        for template in download_mirror_templates or []:
            if not isinstance(template, str):
                continue
            try:
                url = template.format(url=download_url, repo=github_repo)
            except (KeyError, ValueError):
                continue
            if url.startswith("https://") and url not in urls:
                urls.append(url)
        for index, url in enumerate(urls):
            source = "GitHub release" if index == 0 else "domestic release mirror"
            try:
                log(f"Downloading {selected.get('name')} through {source}...")
                req = urllib.request.Request(url, headers={"User-Agent": "mobile-scripts/1.0"})
                with urllib.request.urlopen(req, timeout=120) as resp:
                    total = int(resp.headers.get("Content-Length") or 0)
                    downloaded = 0
                    last_percent = -1
                    with part_path.open("wb") as handle:
                        while True:
                            chunk = resp.read(1024 * 256)
                            if not chunk:
                                break
                            handle.write(chunk)
                            downloaded += len(chunk)
                            if total:
                                percent = int(downloaded * 100 / total)
                                if percent == 100 or percent >= last_percent + 5:
                                    last_percent = percent
                                    log(f"Download progress: {percent}% ({downloaded // 1024} KB / {total // 1024} KB)")
                            elif downloaded // (1024 * 1024) > last_percent:
                                last_percent = downloaded // (1024 * 1024)
                                log(f"Downloaded {downloaded // 1024} KB...")
                digest_value = str(selected.get("digest", ""))
                if digest_value.startswith("sha256:"):
                    expected = digest_value.split(":", 1)[1].casefold()
                    actual = _sha256_file(part_path)
                    if actual.casefold() != expected:
                        raise ValueError(f"SHA-256 校验失败，期望 {expected[:16]}…，实际 {actual[:16]}…")
                    log("Release SHA-256 校验通过。")
                part_path.replace(archive_path)
                log(f"Downloaded {selected.get('name')} through {source}.")
                break
            except Exception as exc:
                errors.append(f"{source}: {exc}")
        else:
            return None, "Release download failed: " + "; ".join(errors)

        staging_dir = AUTO_MOBILEGAME_DIR / f".{repo_name}.extracting"
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True, exist_ok=True)
        try:
            log(f"Extracting {selected.get('name')}...")
            suffix = archive_path.suffix.lower()
            if suffix == ".zip":
                with zipfile.ZipFile(archive_path) as archive:
                    bad_member = archive.testzip()
                    if bad_member:
                        raise ValueError(f"ZIP 校验失败: {bad_member}")
                    _extract_zip_safely(archive, staging_dir)
            elif suffix == ".7z":
                _extract_7z_safely(archive_path, staging_dir)
            else:
                raise ValueError(f"Unsupported release archive: {suffix}")
            _flatten_single_directory(staging_dir)

            if target_dir.exists():
                backup_dir = _next_backup_path(target_dir)
                target_dir.rename(backup_dir)
                log(f"Existing source checkout moved to {backup_dir}.")
            staging_dir.rename(target_dir)
            (target_dir / ".codex-release.json").write_text(
                json.dumps(
                    {
                        "repository": github_repo,
                        "asset": str(selected.get("name", "")),
                        "downloaded_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            log(f"Release extracted to {target_dir}.")
            return target_dir, "Release downloaded"
        except Exception as exc:
            shutil.rmtree(staging_dir, ignore_errors=True)
            return None, f"Release extract failed: {exc}"


def _flatten_single_directory(target_dir: Path) -> None:
    children = list(target_dir.iterdir())
    if len(children) != 1 or not children[0].is_dir():
        return
    inner = children[0]
    temp_dir = target_dir.with_name(target_dir.name + ".extracting")
    if temp_dir.exists():
        shutil.rmtree(temp_dir, ignore_errors=True)
    inner.rename(temp_dir)
    target_dir.rmdir()
    temp_dir.rename(target_dir)


def _extract_zip_safely(archive: zipfile.ZipFile, target_dir: Path) -> None:
    root = target_dir.resolve()
    for member in archive.infolist():
        _validate_archive_member(member.filename, root)
    archive.extractall(target_dir)


def _extract_7z_safely(archive_path: Path, target_dir: Path) -> None:
    """Extract 7z archives with py7zr and fall back to 7z for BCJ2 archives."""
    try:
        from py7zr import SevenZipFile
    except ImportError:
        SevenZipFile = None

    py7zr_error: Exception | None = None
    if SevenZipFile is not None:
        try:
            with SevenZipFile(archive_path, mode="r") as archive:
                root = target_dir.resolve()
                for name in archive.getnames():
                    _validate_archive_member(name, root)
                archive.extractall(path=target_dir)
            return
        except ValueError:
            # Keep archive path traversal failures fatal; do not let another
            # extractor bypass the safety check.
            raise
        except Exception as exc:
            # py7zr currently cannot decode some BCJ2/LZMA filter chains.
            # Continue to the native 7z implementation instead of treating a
            # supported archive as corrupt.
            py7zr_error = exc
            for child in target_dir.iterdir():
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)

    executable = shutil.which("7z") or shutil.which("7za")
    if not executable:
        if py7zr_error is not None:
            raise RuntimeError(
                f"py7zr 解压失败且未找到 7z/7za 回退工具: {py7zr_error}"
            ) from py7zr_error
        raise RuntimeError(
            "7z archive requires py7zr or 7z/7za on PATH; install the app dependencies and retry"
        )

    # Validate the member names before native extraction.  `-slt` emits an
    # archive header first, then a separator and one `Path = ...` record per
    # member.  Ignore the header because it can be an absolute archive path.
    listing = subprocess.run(
        [executable, "l", "-slt", str(archive_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    if listing.returncode != 0:
        detail = (listing.stderr or listing.stdout or "unknown 7z listing error").strip()
        raise RuntimeError(detail[-800:]) from py7zr_error
    root = target_dir.resolve()
    in_members = False
    for line in listing.stdout.splitlines():
        if line.strip() == "----------":
            in_members = True
        elif in_members and line.startswith("Path = "):
            _validate_archive_member(line[7:], root)

    tested = subprocess.run(
        [executable, "t", str(archive_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
    )
    if tested.returncode != 0:
        detail = (tested.stderr or tested.stdout or "unknown 7z test error").strip()
        raise RuntimeError(detail[-800:]) from py7zr_error
    completed = subprocess.run(
        [executable, "x", str(archive_path), f"-o{target_dir}", "-y"],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "unknown 7z error").strip()
        raise RuntimeError(detail[-800:])


def _validate_archive_member(member_name: str, root: Path) -> None:
    destination = (root / member_name).resolve()
    if destination != root and root not in destination.parents:
        raise ValueError(f"Unsafe archive path: {member_name}")


def _next_backup_path(target_dir: Path) -> Path:
    candidate = target_dir.with_name(target_dir.name + ".source-backup")
    index = 2
    while candidate.exists():
        candidate = target_dir.with_name(target_dir.name + f".source-backup-{index}")
        index += 1
    return candidate


def detect_game_type(repo_path: Path) -> str:
    """扫描仓库目录，判断游戏脚本类型。

    通用化设计，匹配顺序按信号强度递减：
      1. interface.json / MFAAvalonia.exe  → MaaFramework
      2. main.py + config.py               → ok-script（ok-oldking 系）
      3. main.py / BAAS.py / run.py 等     → python-script（通用 Python）
      4. 独立的 .exe（非 MFAAvalonia）     → gui-app
      5. .bat 批处理                        → batch
      6. .sh 脚本                           → shell-script
      7. main.lua                           → lua-script
      8. 以上都不匹配                       → unknown

    Returns:
        "ok-script" | "MaaFramework" | "python-script" | "gui-app" |
        "batch" | "shell-script" | "lua-script" | "unknown"
    """
    return script_adapters.probe_project(repo_path).legacy_game_type

    files = {f.name.lower() for f in repo_path.iterdir() if f.is_file()}

    # ── 1. MaaFramework ──
    if "interface.json" in files or "mfaavalonia.exe" in files:
        return "MaaFramework"

    # ── 2. ok-script（ok-oldking 系：main.py + config.py）──
    if "main.py" in files and "config.py" in files:
        return "ok-script"

    # ── 3. 通用 Python 脚本 ──
    # 常见入口名：main.py / baas.py / launcher.py / run.py / start.py / app.py
    _ENTRY_PY = {"main.py", "baas.py", "launcher.py", "run.py", "start.py", "app.py"}
    if files & _ENTRY_PY:
        return "python-script"
    # 退一步：根目录有 .py 文件且无其它类型的强信号
    if any(f.endswith(".py") for f in files):
        return "python-script"

    # ── 4. 独立 GUI 应用（有 .exe 但不属于 MaaFramework）──
    _EXCLUDE_EXE = {"mfaavalonia.exe", "uninstall.exe", "vc_redist", "dotnet"}
    exe_candidates = [f for f in files if f.endswith(".exe")
                      and not any(x in f for x in _EXCLUDE_EXE)]
    if exe_candidates:
        return "gui-app"

    # ── 5. 批处理 ──
    if any(f.endswith(".bat") for f in files):
        return "batch"

    # ── 6. Shell 脚本（WSL 场景）──
    if any(f.endswith(".sh") for f in files):
        return "shell-script"

    # ── 7. Lua 脚本（FGO 等 Android 端）──
    if "main.lua" in files:
        return "lua-script"

    return "unknown"


def find_requirements(repo_path: Path) -> Optional[Path]:
    """查找仓库中的依赖声明文件。

    优先级: requirements.txt > requirements.in > setup.py/setup.cfg
    注意: pyproject.toml 不可直接用于 `pip install -r`，另由
    install_requirements 单独处理。
    Returns 文件路径或 None。
    """
    for fname in ("requirements.txt", "requirements.in"):
        candidate = repo_path / fname
        if candidate.exists():
            return candidate
    # 退一步：setup.py / setup.cfg 表明是 Python 包
    for fname in ("setup.py", "setup.cfg"):
        if (repo_path / fname).exists():
            return repo_path / fname
    return None


def _resolve_project_python(repo_path: Path, log) -> Path | None:
    """Select a project-owned interpreter without polluting the app Python."""
    probe = script_adapters.probe_project(repo_path)
    if probe.runtime.kind in {"bundled-python", "project-venv"}:
        candidate = Path(probe.runtime.executable)
        if candidate.is_file():
            log(f"使用项目运行时: {candidate}")
            return candidate

    # A frozen control-center executable cannot safely create a venv from its
    # embedded interpreter.  Keep the old in-process fallback in that case.
    if getattr(sys, "frozen", False):
        return None

    venv_dir = repo_path / ".codex-venv"
    python_path = venv_dir / "Scripts" / "python.exe"
    if python_path.is_file():
        log(f"使用项目虚拟环境: {python_path}")
        return python_path
    try:
        log(f"创建项目独立虚拟环境: {venv_dir}")
        result = subprocess.run(
            [sys.executable, "-m", "venv", str(venv_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            cwd=str(repo_path),
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        if result.returncode == 0 and python_path.is_file():
            return python_path
        detail = (result.stderr or result.stdout or "未知错误").strip()
        log(f"创建项目虚拟环境失败: {detail[-500:]}")
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"创建项目虚拟环境异常: {exc}")
    return None


def install_requirements(repo_path: Path, log_callback=None, python_executable: Path | str | None = None) -> tuple[bool, str]:
    """自动安装 Python 依赖。

    策略：
      1. 有 requirements.txt / requirements.in → `pip install -r <file>`
      2. 有 setup.py / setup.cfg              → `pip install -e .`
      3. 有 pyproject.toml                     → `pip install -e .`
      4. 均无                                   → 跳过
    """
    def _log(msg: str) -> None:
        if log_callback:
            log_callback(msg)
        print(f"[GameWizard] {msg}")

    req_file = find_requirements(repo_path)

    if req_file is None:
        # 没有 requirements.txt / setup.py，尝试 pyproject.toml
        if (repo_path / "pyproject.toml").exists():
            selected_python = Path(python_executable) if python_executable else _resolve_project_python(repo_path, _log)
            _log("检测到 pyproject.toml，执行 pip install -e . ...")
            return _run_pip_install([], repo_path, _log, selected_python)
        return True, "未检测到依赖文件，跳过安装"

    selected_python = Path(python_executable) if python_executable else _resolve_project_python(repo_path, _log)

    _log(f"正在安装依赖: {req_file.name} ...")

    # requirements.txt / requirements.in → pip install -r
    if req_file.suffix in (".txt", ".in"):
        return _run_pip_requirements(req_file, repo_path, _log, selected_python)

    # setup.py / setup.cfg → pip install -e .
    _log(f"检测到 {req_file.name}，执行 pip install -e . ...")
    return _run_pip_install([], repo_path, _log, selected_python)


def _run_pip_requirements(req_file: Path, repo_path: Path, log, python_executable: Path | None = None) -> tuple[bool, str]:
    """通过 pip install -r 安装依赖。"""
    # 规范化临时文件（处理编码 / 注释等）
    normalized_req = None
    try:
        requirements_text = req_file.read_bytes().decode("utf-8", errors="replace")
        fd, temp_path = tempfile.mkstemp(prefix="codex-req-", suffix=".txt")
        os.close(fd)
        normalized_req = Path(temp_path)
        normalized_req.write_text(requirements_text, encoding="utf-8")
    except OSError:
        normalized_req = req_file

    pip_args = ["install", "-r", str(normalized_req),
                 "--quiet", "--disable-pip-version-check"]
    return _run_pip(pip_args, repo_path, log, python_executable)


def _run_pip_install(extra_args: list[str], repo_path: Path, log, python_executable: Path | None = None) -> tuple[bool, str]:
    """通过 pip install . 安装项目及其依赖。"""
    pip_args = ["install", "-e", ".", "--quiet", "--disable-pip-version-check"]
    pip_args.extend(extra_args)
    return _run_pip(pip_args, repo_path, log, python_executable)


def _run_pip(pip_args: list[str], repo_path: Path, log, python_executable: Path | None = None) -> tuple[bool, str]:
    """执行 pip 命令，支持 frozen（PyInstaller）和 subprocess 两种模式。"""
    # EXE（PyInstaller 打包）环境下优先使用进程内 pip
    if getattr(sys, "frozen", False) and python_executable is None:
        try:
            from pip._internal.cli.main import main as _pip_main
            exit_code = _pip_main(pip_args)
            if exit_code == 0:
                log("依赖安装完成 ✓")
                return True, "依赖安装成功"
            return False, f"pip install 返回 {exit_code}"
        except Exception:
            pass  # 回退到 subprocess

    # subprocess 回退
    interpreter = str(python_executable or sys.executable)
    pip_cmd = [interpreter, "-m", "pip", *pip_args]
    pip_env = os.environ.copy()
    pip_env.update({
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PIP_NO_COLOR": "1",
    })
    try:
        result = subprocess.run(
            pip_cmd,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env=pip_env,
            timeout=300,
            cwd=str(repo_path),
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        if result.returncode == 0:
            log("依赖安装完成 ✓")
            return True, "依赖安装成功"
        error_lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
        signal_words = ("error", "failed", "requires-python", "no matching", "could not", "cannot", "conflict")
        relevant = [line for line in error_lines if any(word in line.lower() for word in signal_words)]
        error_summary = (relevant or error_lines)[-6:]
        error_msg = "; ".join(error_summary) or "未知错误"
        log(f"依赖安装失败: {error_msg}")
        return False, f"pip install 失败: {error_msg}"
    except subprocess.TimeoutExpired:
        return False, "依赖安装超时（超过 5 分钟）"
    except Exception as exc:
        return False, f"依赖安装异常: {exc}"


# ---------------------------------------------------------------------------
# 5) 仓库配置扫描
# ---------------------------------------------------------------------------
def scan_repo_config(repo_path: Path, game_type: str) -> dict:
    """根据游戏类型扫描仓库，推断配置字段。

    Returns 包含推断字段的字典，可直接合并到 GameEntry 构造参数中。
    """
    config: dict = {
        "path": str(repo_path),
        "start_type": GAME_TYPE_START_MAP.get(game_type, "auto"),
        "launch_file": "",
        "launch_args": "",
        "task_profiles": {},
        "default_task": "",
        "game_process_names": [],
        "close_game_after": False,
    }

    # New adapter layer handles nested release layouts and project-specific
    # runtimes.  Keep the legacy scanners below as a compatibility fallback
    # for uncommon formats and older callers.
    try:
        adapted = script_adapters.adapter_config(repo_path)
        if adapted.get("adapter_id") != "unknown":
            config.update(adapted)
            return config
    except Exception:
        pass

    if game_type == "ok-script":
        config.update(_scan_ok_script(repo_path))
    elif game_type == "MaaFramework":
        config.update(_scan_maa(repo_path))
    elif game_type == "python-script":
        config.update(_scan_python_script(repo_path))
    elif game_type == "gui-app":
        config.update(_scan_gui_app(repo_path))
    elif game_type == "shell-script":
        config.update(_scan_shell_script(repo_path))
    elif game_type == "lua-script":
        config.update(_scan_lua_script(repo_path))
    elif game_type == "batch":
        config.update(_scan_batch(repo_path))
    elif game_type == "tracking":
        config["start_type"] = "auto"
        config["launch_file"] = ""

    return config


def _scan_ok_script(repo_path: Path) -> dict:
    """扫描 ok-script 系项目，推断启动配置。"""
    result: dict = {
        "launch_file": "main.py",
        "launch_args": "-t 1 -e",
        "task_profiles": {},
        "default_task": "daily",
    }

    # 尝试从 config.py 解析任务列表
    config_py = repo_path / "config.py"
    if config_py.exists():
        try:
            content = config_py.read_text(encoding="utf-8")
            # 解析 TASK_NAMES 或类似字典
            tasks = _parse_task_dict(content)
            if tasks:
                result["task_profiles"] = tasks
                result["default_task"] = list(tasks.keys())[0]
        except Exception:
            pass

    # 常见进程名模式: NTEGame.exe, GF2_Exilium.exe, Client-Win64-Shipping.exe
    result["game_process_names"] = _guess_process_names(repo_path)

    return result


def _scan_maa(repo_path: Path) -> dict:
    """扫描 MaaFramework 系项目，推断启动配置。"""
    result: dict = {
        "launch_file": "MFAAvalonia.exe",
        "launch_args": "",
        "task_profiles": {},
        "default_task": "",
    }

    # 从 interface.json 解析 pipeline 任务列表
    interface_json = repo_path / "interface.json"
    if interface_json.exists():
        try:
            data = json.loads(interface_json.read_text(encoding="utf-8"))
            tasks = _parse_interface_tasks(data)
            if tasks:
                result["task_profiles"] = tasks
        except Exception:
            pass

    # 检查是否有关联的 Python 启动脚本
    if (repo_path / "main.py").exists():
        result["launch_file"] = "main.py"

    # 检查 click_launcher_start.py
    if (repo_path / "click_launcher_start.py").exists():
        result["launch_file"] = "click_launcher_start.py"
        result["start_type"] = "auto"

    result["game_process_names"] = _guess_process_names(repo_path)

    return result


def _scan_batch(repo_path: Path) -> dict:
    """扫描批处理类项目，推断启动配置。"""
    result: dict = {
        "launch_file": "",
        "launch_args": "",
        "task_profiles": {},
        "default_task": "",
        "start_type": "gui",
    }

    # 找启动批处理文件
    for fname in ("启动.bat", "run.bat", "start.bat"):
        if (repo_path / fname).exists():
            result["launch_file"] = fname
            break

    result["game_process_names"] = _guess_process_names(repo_path)
    return result


def _scan_python_script(repo_path: Path) -> dict:
    """扫描通用 Python 脚本项目（有 main.py 等入口，但无 config.py 配对）。

    适用于 March7thAssistant、BAAS、ALAS 等非 ok-script 系 Python 项目。
    探测定界：
      - 识别常见入口文件名（main.py / BAAS.py / launcher.py / run.py …）
      - 尝试从 config.py / config.json / settings.py 解析任务列表
    """
    result: dict = {
        "launch_file": "",
        "launch_args": "",
        "task_profiles": {},
        "default_task": "",
    }

    # 按优先级找入口文件
    for entry in ("main.py", "baas.py", "launcher.py", "run.py", "start.py", "app.py"):
        if (repo_path / entry).exists():
            result["launch_file"] = entry
            break
    if not result["launch_file"]:
        # 退一步：取第一个 .py 文件
        py_files = sorted(repo_path.glob("*.py"))
        if py_files:
            result["launch_file"] = py_files[0].name

    # 尝试从各种配置文件中解析任务
    for cfg_name in ("config.py", "config.json", "settings.py", "setting.py"):
        cfg_file = repo_path / cfg_name
        if cfg_file.exists():
            try:
                content = cfg_file.read_text(encoding="utf-8")
                tasks = _parse_task_dict(content)
                if tasks:
                    result["task_profiles"] = tasks
                    result["default_task"] = list(tasks.keys())[0]
                    break
            except Exception:
                continue

    result["game_process_names"] = _guess_process_names(repo_path)
    return result


def _scan_gui_app(repo_path: Path) -> dict:
    """扫描独立 GUI 应用（有专属 .exe 但不属于 MaaFramework）。

    适用于 BetterGI（原神）、YYS-ASSIST（阴阳师）等。
    策略：
      - 排除 MFAAvalonia.exe / uninstall.exe / vc_redist* / dotnet* 等非游戏 exe
      - 按文件大小排序，取最大的作为启动文件
    """
    result: dict = {
        "launch_file": "",
        "launch_args": "",
        "task_profiles": {},
        "default_task": "",
        "start_type": "gui",
    }

    _EXCLUDE_EXE = {"mfaavalonia", "uninstall", "vc_redist", "dotnet",
                    "vcruntime", "msvcp", "concrt"}
    exe_candidates = [
        f for f in repo_path.iterdir()
        if f.is_file() and f.suffix.lower() == ".exe"
        and not any(x in f.stem.lower() for x in _EXCLUDE_EXE)
    ]
    # 按文件大小降序，取最大的（通常是主程序）
    exe_candidates.sort(key=lambda f: f.stat().st_size, reverse=True)
    if exe_candidates:
        result["launch_file"] = exe_candidates[0].name

    result["game_process_names"] = _guess_process_names(repo_path)
    return result


def _scan_shell_script(repo_path: Path) -> dict:
    """扫描 Shell 脚本项目（WSL / Linux 场景）。

    适用于 M9Auto（重返未来1999）等。
    """
    result: dict = {
        "launch_file": "",
        "launch_args": "",
        "task_profiles": {},
        "default_task": "",
        "start_type": "auto",
    }

    for entry in ("run.sh", "start.sh", "main.sh", "launch.sh"):
        if (repo_path / entry).exists():
            result["launch_file"] = entry
            break
    if not result["launch_file"]:
        sh_files = sorted(repo_path.glob("*.sh"))
        if sh_files:
            result["launch_file"] = sh_files[0].name

    result["game_process_names"] = _guess_process_names(repo_path)
    return result


def _scan_lua_script(repo_path: Path) -> dict:
    """扫描 Lua 脚本项目（FGO 等 Android 端）。

    适用于 Fate-Grand-Order_Lua 等。
    """
    result: dict = {
        "launch_file": "main.lua",
        "launch_args": "",
        "task_profiles": {},
        "default_task": "",
        "start_type": "auto",
    }

    if not (repo_path / "main.lua").exists():
        lua_files = sorted(repo_path.glob("*.lua"))
        if lua_files:
            result["launch_file"] = lua_files[0].name

    result["game_process_names"] = _guess_process_names(repo_path)
    return result


def _parse_task_dict(content: str) -> dict[str, str]:
    """从 Python 源码中解析任务名→参数映射。

    支持的格式:
        TASK_NAMES = {"daily": "-t 1 -e", "weekly": "-t 2 -e"}
        TASK_ARGS = {...}
        task_profiles = {...}
    """
    patterns = [
        r'(?:TASK_NAMES|TASK_ARGS|task_profiles|TASK_MAP)\s*=\s*(\{[^}]+\})',
    ]
    for pattern in patterns:
        match = re.search(pattern, content, re.DOTALL)
        if not match:
            continue
        dict_str = match.group(1)
        # 安全解析：用 ast.literal_eval
        try:
            import ast
            parsed = ast.literal_eval(dict_str)
            if isinstance(parsed, dict):
                return {str(k): str(v) for k, v in parsed.items()}
        except Exception:
            pass
    return {}


def _parse_interface_tasks(data: dict) -> dict[str, str]:
    """从 MaaFramework interface.json 解析任务列表。

    标准结构: {"task": [{"name": "Daily", "entry": "Daily"}, ...], ...}
    返回 {"Daily": "", ...} 格式（MaaFramework 任务无额外参数）。
    """
    tasks: dict[str, str] = {}
    task_list = data.get("task", [])
    if isinstance(task_list, list):
        for item in task_list:
            if isinstance(item, dict):
                name = item.get("name") or item.get("entry", "")
                if name:
                    tasks[name] = ""
    return tasks


def _guess_process_names(repo_path: Path) -> list[str]:
    """根据仓库名和常见命名模式猜测游戏进程名。

    这只是一个启发式猜测，最终由用户在确认窗口修正。
    """
    candidates: list[str] = []
    repo_name = repo_path.name.lower()

    # 常见 exe 模式映射（按仓库名关键词匹配）
    common_names = {
        "gf2": ["GF2_Exilium.exe"],
        "wuthering": ["Client-Win64-Shipping.exe"],
        "endfield": ["Endfield.exe"],
        "nte": ["NTEGame.exe"],
        "snowbreak": ["SeasunGame.exe"],
        "doro": [],
        # 20 款游戏扩展覆盖
        "genshin": ["GenshinImpact.exe", "YuanShen.exe"],
        "better-genshin": ["BetterGenshinImpact.exe"],
        "bettergi": ["BetterGenshinImpact.exe"],
        "honkai": ["StarRail.exe"],
        "starrail": ["StarRail.exe"],
        "march7th": ["StarRail.exe"],
        "zzz": ["ZenlessZoneZero.exe"],
        "zenless": ["ZenlessZoneZero.exe"],
        "sucrose": [],
        "arknights": ["Arknights.exe"],
        "maacopilot": ["Arknights.exe"],
        "maa": ["Arknights.exe"],
        "onmyoji": ["Onmyoji.exe"],
        "yys": ["Onmyoji.exe"],
        "reverse1999": ["Reverse1999.exe"],
        "1999": ["Reverse1999.exe"],
        "m9auto": [],
        "punish": ["PunishingGrayRaven.exe"],
        "pgr": ["PunishingGrayRaven.exe"],
        "zhanshuang": ["PunishingGrayRaven.exe"],
        "azur": ["AzurLane.exe"],
        "azurlane": ["AzurLane.exe"],
        "alas": [],
        "bluearchive": ["BlueArchive.exe"],
        "baas": [],
        "path_to_nowhere": ["PathToNowhere.exe", "ptn.exe"],
        "5732": ["PathToNowhere.exe"],
        "honkai3": ["BH3.exe"],
        "hi3": ["BH3.exe"],
        "fgo": [],
        "fate": [],
        "grand_order": [],
        "aether": ["AetherGazer.exe"],
        "aethergazer": ["AetherGazer.exe"],
        "mag": [],
        "nikke": ["Nikke.exe"],
        "goddessofvictory": ["Nikke.exe"],
        "tower_of_fantasy": ["ToF.exe", "幻塔.exe"],
        "幻塔": ["ToF.exe"],
        "girlsfrontline": ["GirlsFrontline.exe"],
        "gfl": ["GirlsFrontline.exe"],
        "maagf": [],
    }

    for key, names in common_names.items():
        if key in repo_name:
            candidates.extend(names)
            break

    return candidates


# ---------------------------------------------------------------------------
# 6) 确认对话框（Tkinter）
# ---------------------------------------------------------------------------
@dataclass
class GameWizardConfig:
    """向导收集的完整游戏配置，供对话框编辑。"""
    game_id: str = ""
    name: str = ""
    path: str = ""
    start_type: str = "auto"
    launch_file: str = ""
    launch_args: str = ""
    task_profiles: dict = field(default_factory=dict)
    default_task: str = ""
    concurrent_group: str = "客户端（并行）"
    close_game_after: bool = False
    game_process_names: str = ""  # 逗号分隔字符串（对话框用）
    github_repo: str = ""
    bili_uid: str = ""
    update_exclude: str = ""      # 逗号分隔字符串（对话框用）
    tracking_only: bool = False   # 仅追踪B站，不参与调度


class AddGameDialog(tk.Toplevel):
    """添加游戏的确认/编辑对话框。

    展示所有推断字段的可编辑表单，用户确认后返回配置。
    支持两种模式：
    - 完整模式：所有字段可编辑（克隆脚本 + 调度配置）
    - 仅追踪模式（tracking_only=True）：仅游戏ID/名/B站UID，简化表单
    """

    def __init__(self, parent: tk.Tk, config: GameWizardConfig):
        super().__init__(parent)
        self.config = config
        self.result: Optional[GameWizardConfig] = None  # None=取消
        self._tracking_only = config.tracking_only

        mode_label = "仅追踪B站" if self._tracking_only else "添加游戏"
        self.title(f"{mode_label}：{config.name}")
        self.geometry("550x250" if self._tracking_only else "550x580")
        self.resizable(True, True)
        self.transient(parent)
        self.grab_set()

        self._build_ui()
        self._populate()

        # 居中
        self.update_idletasks()
        w, h = self.winfo_width(), self.winfo_height()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry(f"+{(sw-w)//2}+{(sh-h)//2}")

        self.protocol("WM_DELETE_WINDOW", self._on_cancel)

    # ---- UI 构建 ----
    def _build_ui(self) -> None:
        """构建表单界面。tracking_only 模式仅显示基本字段 + B站UID。"""
        # 可滚动画布
        canvas = tk.Canvas(self, borderwidth=0, highlightthickness=0)
        scrollbar = ttk.Scrollbar(self, orient="vertical", command=canvas.yview)
        self._scroll_frame = ttk.Frame(canvas)

        self._scroll_frame.bind(
            "<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        canvas.create_window((0, 0), window=self._scroll_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)

        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        # 鼠标滚轮绑定
        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
        canvas.bind_all("<MouseWheel>", _on_mousewheel)

        frame = self._scroll_frame
        frame.columnconfigure(1, weight=1)
        row = 0

        if self._tracking_only:
            self._build_tracking_ui(frame, row)
        else:
            self._build_full_ui(frame, row)

    def _build_tracking_ui(self, frame: ttk.Frame, row: int) -> None:
        """仅追踪B站模式：简化表单。"""
        # 说明文字
        ttk.Label(
            frame, text="仅追踪B站官号动态，不参与脚本调度",
            font=("Microsoft YaHei UI", 9), foreground="gray",
        ).grid(row=row, column=0, columnspan=2, sticky="w", padx=10, pady=(4, 8))
        row += 1

        self._add_labeled_entry(frame, row, "游戏ID:", "game_id"); row += 1
        self._add_labeled_entry(frame, row, "游戏名:", "name"); row += 1

        # B站 UID 行：输入框 + 自动搜索按钮
        uid_frame = ttk.Frame(frame)
        uid_frame.grid(row=row, column=0, columnspan=2, sticky="ew", padx=10, pady=3)
        uid_frame.columnconfigure(1, weight=1)
        ttk.Label(uid_frame, text="B站UID:", width=10).grid(row=0, column=0, sticky="w")
        self._entries["bili_uid"] = ttk.Entry(uid_frame)
        self._entries["bili_uid"].grid(row=0, column=1, sticky="ew", padx=(0, 4))
        self._entries["bili_uid"].insert(0, self.config.bili_uid)
        self._search_btn = ttk.Button(
            uid_frame, text="🔍 自动搜索",
            command=self._auto_search_uid,
        )
        self._search_btn.grid(row=0, column=2, sticky="e")
        row += 1

        # 分隔线
        ttk.Separator(frame, orient="horizontal").grid(
            row=row, column=0, columnspan=2, sticky="ew", padx=10, pady=10)
        row += 1

        # 隐藏字段（自动填充，不展示）
        self._hidden_fields = {}

        # ---- 按钮 ----
        btn_frame = ttk.Frame(frame)
        btn_frame.grid(row=row, column=0, columnspan=2, pady=12)
        ttk.Button(btn_frame, text="取消", command=self._on_cancel).pack(side="left", padx=6)
        ttk.Button(btn_frame, text="✓ 确认添加", command=self._on_confirm).pack(side="left", padx=6)

    def _build_full_ui(self, frame: ttk.Frame, row: int) -> None:
        """完整模式：所有字段可编辑。"""

        # ---- 基本字段 ----
        self._add_labeled_entry(frame, row, "游戏ID:", "game_id"); row += 1
        self._add_labeled_entry(frame, row, "游戏名:", "name"); row += 1
        self._add_labeled_entry(frame, row, "脚本路径:", "path", state="readonly"); row += 1

        # 启动方式（下拉）
        self._add_labeled_combo(frame, row, "启动方式:", "start_type",
                                ["auto", "gui"]); row += 1
        # 启动文件 + 浏览按钮（兜底：用户可手动选择）
        ttk.Label(frame, text="启动文件:").grid(row=row, column=0, sticky="e", padx=(10, 6), pady=2)
        lf_frame = ttk.Frame(frame)
        self._launch_file_var = tk.StringVar()
        lf_entry = ttk.Entry(lf_frame, textvariable=self._launch_file_var)
        lf_entry.pack(side="left", fill="x", expand=True)
        ttk.Button(lf_frame, text="选择...", width=6,
                   command=self._browse_launch_file).pack(side="right", padx=(4, 0))
        lf_frame.grid(row=row, column=1, sticky="ew", padx=(0, 10), pady=2)
        row += 1

        self._add_labeled_entry(frame, row, "启动参数:", "launch_args"); row += 1

        # 并发分组（下拉）
        self._add_labeled_combo(frame, row, "并发分组:", "concurrent_group",
                                CONCURRENT_GROUPS); row += 1

        # 关游戏开关 + 进程名
        close_frame = ttk.Frame(frame)
        close_frame.grid(row=row, column=0, columnspan=2, sticky="ew", pady=2)
        self._close_var = tk.BooleanVar()
        self._close_cb = ttk.Checkbutton(close_frame, text="完成后关闭游戏进程",
                                          variable=self._close_var)
        self._close_cb.pack(side="left")
        row += 1

        self._add_labeled_entry(frame, row, "游戏进程名:", "game_process_names",
                                placeholder="逗号分隔, 如 GF2_Exilium.exe"); row += 1

        # 默认任务
        self._add_labeled_entry(frame, row, "默认任务:", "default_task"); row += 1

        # 任务配置（多行）
        ttk.Label(frame, text="任务配置:").grid(row=row, column=0, sticky="ne", padx=(10, 6), pady=4)
        self._task_text = tk.Text(frame, height=4, width=40, wrap=tk.WORD)
        self._task_text.grid(row=row, column=1, sticky="ew", padx=(0, 10), pady=4)
        row += 1

        # GitHub 仓库
        self._add_labeled_entry(frame, row, "GitHub仓库:", "github_repo",
                                placeholder="owner/repo"); row += 1

        # B站 UID
        self._add_labeled_entry(frame, row, "B站UID:", "bili_uid"); row += 1

        # 更新排除
        self._add_labeled_entry(frame, row, "更新排除:", "update_exclude",
                                placeholder="逗号分隔, 如 configs/, 启动.bat"); row += 1

        # ---- 按钮 ----
        btn_frame = ttk.Frame(frame)
        btn_frame.grid(row=row, column=0, columnspan=2, pady=12)
        ttk.Button(btn_frame, text="取消", command=self._on_cancel).pack(side="left", padx=6)
        ttk.Button(btn_frame, text="✓ 确认添加", command=self._on_confirm).pack(side="left", padx=6)

    def _add_labeled_entry(self, parent: ttk.Frame, row: int, label: str,
                           attr: str, state: str = "normal", placeholder: str = ""):
        """添加带标签的输入框。"""
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="e", padx=(10, 6), pady=2)
        var = tk.StringVar()
        entry = ttk.Entry(parent, textvariable=var, state=state)
        entry.grid(row=row, column=1, sticky="ew", padx=(0, 10), pady=2)
        setattr(self, f"_{attr}_var", var)

    def _add_labeled_combo(self, parent: ttk.Frame, row: int, label: str,
                           attr: str, values: list[str]):
        """添加带标签的下拉框。"""
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="e", padx=(10, 6), pady=2)
        var = tk.StringVar()
        combo = ttk.Combobox(parent, textvariable=var, values=values, state="readonly")
        combo.grid(row=row, column=1, sticky="ew", padx=(0, 10), pady=2)
        setattr(self, f"_{attr}_var", var)

    # ---- 数据加载 / 收集 ----
    def _populate(self) -> None:
        """将配置值填充到表单。tracking_only 模式仅填充基本字段。"""
        c = self.config
        if self._tracking_only:
            self._set("game_id", c.game_id)
            self._set("name", c.name)
            self._set("bili_uid", c.bili_uid)
            return

        self._set("game_id", c.game_id)
        self._set("name", c.name)
        self._set("path", c.path)
        self._set("start_type", c.start_type)
        self._set("launch_file", c.launch_file)
        self._set("launch_args", c.launch_args)
        self._set("concurrent_group", c.concurrent_group)
        self._close_var.set(c.close_game_after)
        self._set("game_process_names", c.game_process_names)
        self._set("default_task", c.default_task)
        self._set("github_repo", c.github_repo)
        self._set("bili_uid", c.bili_uid)
        self._set("update_exclude", c.update_exclude)

        # 任务配置文本
        task_lines = []
        for task_name, task_args in c.task_profiles.items():
            task_lines.append(f"{task_name}: {task_args}")
        self._task_text.insert("1.0", "\n".join(task_lines))

    def _set(self, attr: str, value):
        """安全设置 StringVar 值。"""
        var = getattr(self, f"_{attr}_var", None)
        if var:
            var.set(str(value) if value else "")

    def _get(self, attr: str) -> str:
        """安全获取 StringVar 值。"""
        var = getattr(self, f"_{attr}_var", None)
        return var.get().strip() if var else ""

    def _collect(self) -> GameWizardConfig:
        """从表单收集最终配置。"""
        c = GameWizardConfig()
        c.tracking_only = self._tracking_only

        if self._tracking_only:
            # 仅追踪：只收集基本字段
            c.game_id = self._get("game_id")
            c.name = self._get("name")
            c.bili_uid = self._get("bili_uid")
            # 自动填充隐藏字段
            c.start_type = "auto"
            c.concurrent_group = "客户端（并行）"
            c.enabled = False
            return c

        c.game_id = self._get("game_id")
        c.name = self._get("name")
        c.path = self._get("path")
        c.start_type = self._get("start_type")
        c.launch_file = self._get("launch_file")
        c.launch_args = self._get("launch_args")
        c.concurrent_group = self._get("concurrent_group")
        c.close_game_after = self._close_var.get()
        c.game_process_names = self._get("game_process_names")
        c.default_task = self._get("default_task")
        c.github_repo = self._get("github_repo")
        c.bili_uid = self._get("bili_uid")
        c.update_exclude = self._get("update_exclude")

        # 解析任务配置
        c.task_profiles = _parse_task_text(self._task_text.get("1.0", "end-1c"))

        return c

    # ---- 事件处理 ----
    def _auto_search_uid(self) -> None:
        """点击"自动搜索"按钮：调用 B站 API 搜索游戏官号并填入 UID 字段。"""
        name = self._get("name")
        if not name:
            messagebox.showwarning("缺少游戏名", "请先填写游戏名再搜索", parent=self)
            return

        import asyncio as _asyncio
        from bili_tracker import discover_official_account

        self._search_btn.configure(text="⏳ 搜索中…", state="disabled")
        self.update_idletasks()

        try:
            result = _asyncio.run(discover_official_account(name))
            if result:
                uid, uname = result
                entry = self._entries.get("bili_uid")
                if entry:
                    entry.delete(0, "end")
                    entry.insert(0, str(uid))
                messagebox.showinfo("搜索成功",
                    f"已找到「{name}」的 B站 官号：{uname}\nUID: {uid}",
                    parent=self)
            else:
                messagebox.showwarning("未找到官号",
                    f"未能自动找到「{name}」的 B站 官号。\n"
                    "可能原因：\n"
                    "  • 游戏名与 B站 官号名称不完全一致\n"
                    "  • 该游戏未在 B站 开通官方账号\n\n"
                    "请手动在 B站 搜索后，将 UID 填入上方输入框。\n"
                    "小技巧：space.bilibili.com/ 后面的数字就是 UID。",
                    parent=self)
        except Exception as exc:
            messagebox.showerror("搜索失败", f"自动搜索异常: {exc}", parent=self)
        finally:
            self._search_btn.configure(text="🔍 自动搜索", state="normal")

    def _on_confirm(self) -> None:
        """确认添加：校验必填字段，存储结果并关闭。"""
        config = self._collect()

        # 通用校验
        if not config.game_id:
            messagebox.showwarning("缺少字段", "请输入游戏ID", parent=self)
            return
        if not config.name:
            messagebox.showwarning("缺少字段", "请输入游戏名", parent=self)
            return

        if self._tracking_only:
            # 仅追踪：UID 为空时提示使用搜索按钮
            if not config.bili_uid:
                messagebox.showwarning("缺少 B站 UID",
                    "请先点击「🔍 自动搜索」按钮搜索官号，\n"
                    "或手动在 B站 找到官号后将 UID 填入输入框。",
                    parent=self)
                return
        else:
            # 完整模式：需要 GitHub 仓库
            if not config.github_repo or "/" not in config.github_repo:
                messagebox.showwarning("缺少字段",
                                        "请输入有效的 GitHub 仓库 (owner/repo)", parent=self)
                return

        self.result = config
        self.destroy()

    def _on_cancel(self) -> None:
        """取消：result 保持 None。"""
        self.result = None
        self.destroy()

    def _browse_launch_file(self) -> None:
        """打开文件选择器，让用户手动选择启动文件（兜底路径）。"""
        from tkinter import filedialog
        start_dir = (self.config.path or "").strip() or "."
        if not os.path.isdir(start_dir):
            start_dir = "."
        filename = filedialog.askopenfilename(
            title="选择启动文件",
            initialdir=start_dir,
            filetypes=[
                ("可执行文件", "*.exe *.bat *.sh *.py *.lua"),
                ("所有文件", "*.*"),
            ],
        )
        if filename:
            # 尽量存相对路径，方便配置迁移
            if self.config.path and filename.startswith(self.config.path):
                filename = os.path.relpath(filename, self.config.path)
            self._launch_file_var.set(filename)


def _parse_task_text(text: str) -> dict[str, str]:
    """解析任务配置文本。

    格式: 每行 "任务名: 参数" 或 "任务名"
    """
    tasks: dict[str, str] = {}
    for line in text.strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        if ":" in line:
            name, _, args = line.partition(":")
            tasks[name.strip()] = args.strip()
        else:
            tasks[line] = ""
    return tasks


# ---------------------------------------------------------------------------
# 7) 配置写入
# ---------------------------------------------------------------------------
def generate_game_id(name: str) -> str:
    """根据中文名生成英文 game_id。

    优先查注册表 → github_repo 推断；降级为拼音首字母简写。
    """
    # 查注册表看是否有已知映射
    registry = load_registry()
    for game_name, cfg in registry.get("games", {}).items():
        if game_name == name:
            # 从 github_repo 推断 id（取 repo 名）
            repo = cfg.get("github_repo", "")
            if repo:
                return repo.split("/")[-1].replace("ok-", "").replace("MAA_", "").lower()
            # tracking_only 游戏可能在 bili_tracker.json 中有 id
            # 尝试从注册表 key 生成简单 slug
            break

    # 降级：取中文名首字母拼音简写（简单实现）
    # 常见游戏名缩写映射
    known_slugs = {
        "棕色尘埃2": "bd2",
        "星塔旅人": "xingta",
        "胜利女神": "doro",
    }
    if name in known_slugs:
        return known_slugs[name]

    # 通用 fallback: 保留英文/数字，中文部分生成安全 slug
    cleaned = name.strip().lower()
    # 如果有英文字母/数字，保留它们
    import re as _re
    alpha_num = _re.sub(r'[^a-z0-9]', '', cleaned)
    if alpha_num:
        return alpha_num[:30]
    # 纯中文：用拼音首字母（pypinyin 可选依赖）
    try:
        from pypinyin import pinyin, Style
        initials = ''.join([item[0][0] for item in pinyin(name, style=Style.FIRST_LETTER)])
        if initials:
            return initials.lower()[:30]
    except ImportError:
        pass
    # 最后降级
    return "new-game"


def write_game_config(result: GameWizardConfig) -> tuple[bool, str]:
    """将确认后的配置写入 games.json 和 bili_tracker.json。

    Returns:
        (success, message)
    """
    # --- 写入 games.json ---
    try:
        existing_games: list[dict] = []
        if GAMES_CONFIG_PATH.exists():
            existing_games = json.loads(GAMES_CONFIG_PATH.read_text(encoding="utf-8"))

        # 冲突检测
        for g in existing_games:
            if g.get("id") == result.game_id:
                return False, f"游戏 ID '{result.game_id}' 已存在"
            if g.get("name") == result.name:
                return False, f"游戏名 '{result.name}' 已存在"

        # 计算 daily_order
        max_order = max((g.get("daily_order", 0) for g in existing_games), default=0)

        # 解析逗号分隔的列表字段
        process_names = [n.strip() for n in result.game_process_names.split(",") if n.strip()]
        exclude_list = [n.strip() for n in result.update_exclude.split(",") if n.strip()]

        # 构建新条目
        new_entry = {
            "id": result.game_id,
            "name": result.name,
            "path": result.path if not result.tracking_only else "C:/dummy/" + result.game_id,
            "start_type": result.start_type if not result.tracking_only else "auto",
            "launch_file": result.launch_file,
            "launch_args": result.launch_args,
            "task_profiles": result.task_profiles,
            "default_task": result.default_task,
            "daily_order": max_order + 1,
            "enabled": not result.tracking_only,   # tracking_only 默认不启用
            "tracking_only": result.tracking_only,
            "close_game_after": result.close_game_after,
            "game_process_names": process_names,
            "concurrent_group": result.concurrent_group,
            "pre_launch": "",
            "exclusive": False,
            "github_repo": result.github_repo,
            "update_exclude": exclude_list,
            "batch_group": "",
        }

        existing_games.append(new_entry)
        GAMES_CONFIG_PATH.write_text(
            json.dumps(existing_games, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as exc:
        return False, f"写入 games.json 失败: {exc}"

    # --- 写入 bili_tracker.json ---
    if result.bili_uid:
        try:
            # 清理 UID 字符串（去掉空格、换行等）
            uid_str = result.bili_uid.strip()
            uid_int = int(uid_str)
        except (ValueError, TypeError):
            print(f"[GameWizard] 警告: B站UID '{result.bili_uid}' 无法转为整数，跳过 bili_tracker 写入")
            return True, f"games.json 已写入，但 B站UID 格式无效，请手动添加: {result.bili_uid}"

        try:
            bili_data: dict = {"games": {}, "events": {}, "cache": {}}
            if BILI_CONFIG_PATH.exists():
                raw = BILI_CONFIG_PATH.read_text(encoding="utf-8")
                if raw.strip():
                    bili_data = json.loads(raw)

            bili_games = bili_data.setdefault("games", {})
            bili_games[result.game_id] = {
                "uid": uid_int,
                "name": result.name,
            }

            BILI_CONFIG_PATH.write_text(
                json.dumps(bili_data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"[GameWizard] bili_tracker.json 已更新: {result.game_id} (uid={uid_int})")
        except Exception as exc:
            print(f"[GameWizard] bili_tracker.json 写入异常: {exc}")
            return True, f"games.json 已写入，但 bili_tracker.json 更新失败: {exc}"
    else:
        # 用户未手动填写 B站 UID → 尝试自动发现
        try:
            import asyncio as _asyncio
            from bili_tracker import discover_official_account

            async def _discover():
                return await discover_official_account(result.name)

            _result = _asyncio.run(_discover())
            if _result:
                _uid, _uname = _result
                bili_data: dict = {"games": {}, "events": {}, "cache": {}}
                if BILI_CONFIG_PATH.exists():
                    raw = BILI_CONFIG_PATH.read_text(encoding="utf-8")
                    if raw.strip():
                        bili_data = json.loads(raw)
                bili_games = bili_data.setdefault("games", {})
                bili_games[result.game_id] = {"uid": _uid, "name": result.name}
                BILI_CONFIG_PATH.write_text(
                    json.dumps(bili_data, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                msg = f"（已自动发现 B站 官号: {_uname} UID={_uid}）"
                print(f"[GameWizard] bili_tracker.json 自动发现: {result.game_id} -> {_uname}({_uid})")
                return True, f"游戏 '{result.name}' 添加成功！{msg}"
        except Exception as _exc:
            print(f"[GameWizard] B站 UID 自动发现失败: {_exc}")

    return True, f"游戏 '{result.name}' 添加成功！"


# ---------------------------------------------------------------------------
# 8) 仅追踪B站向导入口（快捷路径）
# ---------------------------------------------------------------------------
def run_tracking_wizard(parent: tk.Tk, game_name: str, log_callback=None) -> Optional[str]:
    """仅追踪B站官号的快捷添加向导。

    跳过克隆、安装依赖、仓库扫描等步骤，直接输入 B站UID → 确认 → 写入配置。

    Args:
        parent: 父 Tkinter 窗口
        game_name: 用户输入的游戏中文名
        log_callback: 日志回调 (message: str) -> None

    Returns:
        成功消息字符串，取消或失败时返回 None。
    """
    def _log(msg: str) -> None:
        if log_callback:
            log_callback(msg)
        print(f"[GameWizard] {msg}")

    _log(f"===== 仅追踪向导: {game_name} =====")

    # Step 1: 查注册表获取已知 B站UID（可选）
    bili_uid = ""
    game_id = generate_game_id(game_name)
    registry_hits = search_registry(game_name)
    if registry_hits:
        hit_name, hit_config = registry_hits[0]
        bili_uid = str(hit_config.get("bili_uid", ""))
        # 从注册表获取已知 game_id
        game_id = generate_game_id(hit_name)
        if hit_config.get("tracking_only") and hit_config.get("id"):
            # 用注册表中已有的 id
            pass
        _log(f"注册表命中: {hit_name}" + (f" (B站UID: {bili_uid})" if bili_uid else ""))

    # Step 2: 弹确认窗（仅追踪模式）
    wizard_config = GameWizardConfig(
        game_id=game_id,
        name=game_name,
        bili_uid=bili_uid,
        tracking_only=True,
        path="",
        concurrent_group="客户端（并行）",
    )

    dialog = AddGameDialog(parent, wizard_config)
    parent.wait_window(dialog)

    if dialog.result is None:
        _log("用户取消添加")
        return None

    # Step 3: 写入配置
    ok, write_msg = write_game_config(dialog.result)
    if ok:
        _log(f"✓ {write_msg}")
        return write_msg
    else:
        _log(f"✗ {write_msg}")
        messagebox.showerror("写入失败", write_msg)
        return None


# ---------------------------------------------------------------------------
# 9) 主向导入口（完整模式）
# ---------------------------------------------------------------------------
def run_wizard(parent: tk.Tk, game_name: str, log_callback=None) -> Optional[str]:
    """运行完整的添加游戏向导。

    流程：查注册表 → 选仓库 → 克隆 → 安装依赖 → 扫描 → 确认窗 → 写入配置。

    Args:
        parent: 父 Tkinter 窗口
        game_name: 用户输入的游戏中文名
        log_callback: 日志回调 (message: str) -> None

    Returns:
        成功消息字符串，取消或失败时返回 None。
    """
    def _log(msg: str) -> None:
        if log_callback:
            log_callback(msg)
        print(f"[GameWizard] {msg}")

    _log(f"===== 添加游戏向导: {game_name} =====")

    # Step 1: 查注册表
    registry_hits = search_registry(game_name)
    github_repo = ""
    registry_config: dict = {}

    if registry_hits:
        # 取第一个匹配
        hit_name, hit_config = registry_hits[0]
        github_repo = hit_config.get("github_repo", "")
        registry_config = hit_config
        _log(f"注册表命中: {hit_name}" + (f" → {github_repo}" if github_repo else " (无 GitHub 仓库)"))
    else:
        _log(f"注册表未命中 '{game_name}'，尝试 GitHub 搜索...")
        github_results = search_github(game_name)
        if not github_results:
            _log("GitHub 搜索无结果")
            messagebox.showinfo("未找到", f"未找到 '{game_name}' 的 GitHub 仓库，请手动配置。")
            return None

        # 弹选择框
        choice = _choose_repo(parent, github_results)
        if not choice:
            _log("用户取消仓库选择")
            return None
        github_repo = choice

    # Step 2: 克隆
    if not github_repo:
        # 无 GitHub 仓库（如仅追踪游戏），跳过克隆
        _log("无 GitHub 仓库，跳过克隆步骤")
        # 使用注册表配置直接进入确认
        repo_path = None
    else:
        repo_path, clone_msg = clone_repo(github_repo, log_callback=_log)
        if repo_path is None:
            messagebox.showerror("克隆失败", clone_msg)
            return None

        # Step 2.5: 安装依赖
        if repo_path:
            ok, install_msg = install_requirements(repo_path, log_callback=_log)
            if not ok:
                _log(f"⚠ 依赖安装警告: {install_msg}")
                # 不阻塞流程，继续

    # Step 3: 扫描推断
    if repo_path and repo_path.exists():
        game_type = detect_game_type(repo_path)
        _log(f"检测到游戏类型: {game_type}")
        scanned = scan_repo_config(repo_path, game_type)
    else:
        game_type = "unknown"
        scanned = {}

    # Step 4: 合并配置
    wizard_config = GameWizardConfig()

    # 从注册表合并（优先级：注册表 > 扫描推断）
    if registry_config:
        wizard_config.name = game_name
        wizard_config.game_id = registry_config.get("id", generate_game_id(game_name))
        wizard_config.github_repo = registry_config.get("github_repo", "")
        wizard_config.concurrent_group = registry_config.get("concurrent_group", "客户端（并行）")
        wizard_config.close_game_after = registry_config.get("close_game_after", False)
        wizard_config.game_process_names = ", ".join(registry_config.get("game_process_names", []))
        wizard_config.task_profiles = registry_config.get("task_profiles", {})
        wizard_config.default_task = registry_config.get("default_task", "")
        wizard_config.update_exclude = ", ".join(registry_config.get("update_exclude", []))
        wizard_config.bili_uid = str(registry_config.get("bili_uid", ""))
        wizard_config.start_type = registry_config.get("start_type", "auto")
        wizard_config.launch_file = registry_config.get("launch_file", "")
        wizard_config.launch_args = registry_config.get("launch_args", "")
    else:
        wizard_config.name = game_name
        wizard_config.game_id = generate_game_id(game_name)
        wizard_config.github_repo = github_repo

    # 扫描推断补充（不覆盖注册表已设置的字段）
    if scanned:
        if not wizard_config.path:
            wizard_config.path = scanned.get("path", "")
        if not wizard_config.start_type:
            wizard_config.start_type = scanned.get("start_type", "auto")
        if not wizard_config.launch_file:
            wizard_config.launch_file = scanned.get("launch_file", "")
        if not wizard_config.launch_args:
            wizard_config.launch_args = scanned.get("launch_args", "")
        if not wizard_config.task_profiles:
            wizard_config.task_profiles = scanned.get("task_profiles", {})
        if not wizard_config.default_task:
            wizard_config.default_task = scanned.get("default_task", "")
        if not wizard_config.game_process_names:
            wizard_config.game_process_names = ", ".join(scanned.get("game_process_names", []))

    # 确保 path 有值
    if not wizard_config.path and repo_path:
        wizard_config.path = str(repo_path)

    # Step 5: 确认对话框
    dialog = AddGameDialog(parent, wizard_config)
    parent.wait_window(dialog)

    if dialog.result is None:
        _log("用户取消添加")
        return None

    # Step 6: 写入配置
    ok, write_msg = write_game_config(dialog.result)
    if ok:
        _log(f"✓ {write_msg}")
        return write_msg
    else:
        _log(f"✗ {write_msg}")
        messagebox.showerror("写入失败", write_msg)
        return None


def _choose_repo(parent: tk.Tk, repos: list[dict]) -> Optional[str]:
    """弹出仓库选择对话框。

    Returns 选中的 full_name (owner/repo)，或 None。
    """
    dialog = tk.Toplevel(parent)
    dialog.title("选择 GitHub 仓库")
    dialog.geometry("560x400")
    dialog.transient(parent)
    dialog.grab_set()

    ttk.Label(dialog, text="请选择脚本仓库:", font=("Microsoft YaHei UI", 11)).pack(pady=8)

    # 列表
    list_frame = ttk.Frame(dialog)
    list_frame.pack(fill="both", expand=True, padx=12, pady=4)

    tree = ttk.Treeview(list_frame, columns=("stars", "desc"), show="headings", height=10)
    tree.heading("#0", text="仓库")
    tree.heading("stars", text="⭐")
    tree.heading("desc", text="描述")
    tree.column("#0", width=200)
    tree.column("stars", width=50, anchor="center")
    tree.column("desc", width=200)

    scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=scrollbar.set)

    for r in repos:
        desc = r.get("description", "") or ""
        # 描述截断，避免对话框过长
        short_desc = desc[:80] + "…" if len(desc) > 80 else desc
        tree.insert("", "end",
                     text=r.get("full_name", ""),
                     values=(r.get("stars", 0), short_desc))

    tree.pack(side="left", fill="both", expand=True)
    scrollbar.pack(side="right", fill="y")

    # 按钮
    result: list[Optional[str]] = [None]

    def _on_ok():
        sel = tree.selection()
        if sel:
            result[0] = tree.item(sel[0], "text")
        dialog.destroy()

    def _on_cancel():
        result[0] = None
        dialog.destroy()

    btn_frame = ttk.Frame(dialog)
    btn_frame.pack(pady=10)
    ttk.Button(btn_frame, text="取消", command=_on_cancel).pack(side="left", padx=6)
    ttk.Button(btn_frame, text="✓ 选择此仓库", command=_on_ok).pack(side="left", padx=6)

    # 双击选择
    tree.bind("<Double-1>", lambda e: _on_ok())

    # 居中
    dialog.update_idletasks()
    w, h = dialog.winfo_width(), dialog.winfo_height()
    sw, sh = dialog.winfo_screenwidth(), dialog.winfo_screenheight()
    dialog.geometry(f"+{(sw-w)//2}+{(sh-h)//2}")

    parent.wait_window(dialog)
    return result[0]


# ---------------------------------------------------------------------------
# 10) 删除游戏配置（仅删总控台引用，不删脚本资源）
# ---------------------------------------------------------------------------
def remove_game_config(game_id: str) -> tuple[bool, str]:
    """从所有配置文件中移除指定游戏的引用。

    删除范围：games.json / bili_tracker.json（games + events）/ state.json
    不删除：auto_mobilegame/ 下的实际脚本文件夹

    Args:
        game_id: 游戏唯一标识（如 "wuthering-waves"）

    Returns:
        (success, message)
    """
    removed_from: list[str] = []

    # --- 1) 从 games.json 删除 ---
    try:
        if GAMES_CONFIG_PATH.exists():
            games = json.loads(GAMES_CONFIG_PATH.read_text(encoding="utf-8"))
            before = len(games)
            games = [g for g in games if g.get("id") != game_id]
            after = len(games)
            if after < before:
                GAMES_CONFIG_PATH.write_text(
                    json.dumps(games, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                removed_from.append(f"games.json ({before}→{after})")
            else:
                return False, f"游戏 '{game_id}' 在 games.json 中不存在"
    except Exception as exc:
        return False, f"读取 games.json 失败: {exc}"

    # --- 2) 从 bili_tracker.json 删除 ---
    try:
        if BILI_CONFIG_PATH.exists():
            raw = BILI_CONFIG_PATH.read_text(encoding="utf-8")
            if raw.strip():
                bili_data = json.loads(raw)

                # 删除 games 中的条目
                bili_games = bili_data.get("games", {})
                if game_id in bili_games:
                    del bili_games[game_id]
                    removed_from.append("bili_tracker.json (games)")

                # 删除 events 中的条目
                bili_events = bili_data.get("events", {})
                if game_id in bili_events:
                    del bili_events[game_id]
                    removed_from.append("bili_tracker.json (events)")

                BILI_CONFIG_PATH.write_text(
                    json.dumps(bili_data, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
    except Exception as exc:
        print(f"[GameWizard] bili_tracker.json 清理异常: {exc}")
        # 非致命，继续

    # --- 3) 从 state.json 删除勾选状态 ---
    try:
        state_path = CONFIG_DIR / "state.json"
        if state_path.exists():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            checked = state.get("checked_game_ids", [])
            if game_id in checked:
                checked.remove(game_id)
                state["checked_game_ids"] = checked
                state_path.write_text(
                    json.dumps(state, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                removed_from.append("state.json (checked)")
    except Exception as exc:
        print(f"[GameWizard] state.json 清理异常: {exc}")

    detail = ", ".join(removed_from) if removed_from else "无变更"
    print(f"[GameWizard] 已删除游戏 '{game_id}': {detail}")
    return True, f"已删除 '{game_id}'（{detail}）"
