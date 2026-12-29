"""One-image guide discovery, manual queries and creator preferences."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import threading
import unicodedata
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from bili_content_gateway import BiliComment, BiliImage, BiliPost, BiliContentGateway
from config_service import ConfigService, DEFAULT_BILI_GUIDES
from credential_store import CredentialStore
from guide_media_extractor import GuideMediaExtractor, ImageAsset, MediaValidationError


NEGATIVE_KEYWORDS = ("搬运", "广告", "抽奖", "直播回放", "剧情", "二创", "赞助", "推广")
DEFAULT_GUIDE_KEYWORDS = ("一图流", "培养攻略", "配队", "抽取建议", "攻略", "养成", "抽取")
# Search results often use a descriptive title instead of the literal word
# “攻略”. Keep this list broad enough to find a guide image in a pinned
# comment, while still filtering obvious non-guide content such as cosplay.
EXTENDED_GUIDE_KEYWORDS = DEFAULT_GUIDE_KEYWORDS + (
    "指南", "机制", "解析", "技巧", "教学", "玩法", "手法", "面板", "声骸", "武器",
    "技能", "毕业", "词条", "输出", "循环", "推荐", "建议", "配置", "队伍", "实战",
)


def normalize_subject_query(value: Any) -> str:
    """Trim user-entered boundary whitespace and invisible characters.

    Bilibili searches are sensitive to stray line breaks and zero-width
    characters copied from calendars, browsers, or chat messages.  Only the
    boundaries are trimmed so meaningful characters inside a subject remain
    untouched.
    """
    text = unicodedata.normalize("NFKC", str(value or ""))

    def is_boundary_invisible(char: str) -> bool:
        return char.isspace() or unicodedata.category(char) in {"Cc", "Cf", "Cs"}

    start = 0
    end = len(text)
    while start < end and is_boundary_invisible(text[start]):
        start += 1
    while end > start and is_boundary_invisible(text[end - 1]):
        end -= 1
    return text[start:end]

# These are structural words, not game-specific names. They are only used by
# the legacy-text fallback; AI-extracted subjects remain the primary source.
SUBJECT_STRUCTURE_WORDS = frozenset({
    "版本", "第", "期", "活动", "开启", "开放", "限时", "时间", "服务器", "说明",
    "公告", "更新", "维护", "卡池", "唤取", "招募", "召唤", "抽取", "祈愿", "寻访",
    "角色", "武器", "干员", "卡牌", "装备", "技能", "道具", "概率", "提升", "获取",
    "更多", "游戏内", "攻略", "活动时间",
    # 补充常见结构词，防止被误当作搜索主体
    "复刻", "返场", "实装", "全新", "特选", "精选", "召集", "解禁", "追加",
    "登场", "获得",
})


def _event_field(event: Any, key: str, default: Any = "") -> Any:
    if isinstance(event, dict):
        return event.get(key, default)
    return getattr(event, key, default)


def _clean_subject(value: object) -> str:
    value = re.sub(r"\s+", " ", str(value or "")).strip(" \t\r\n-—:：,，。.!！?？/\\|·・")
    if len(value) < 1 or len(value) > 32:
        return ""
    compact = re.sub(r"\s+", "", value)
    if re.search(r"https?://|www\.|^\d+(?:\.\d+)?$", compact, re.IGNORECASE):
        return ""
    if not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", compact):
        return ""
    if compact in SUBJECT_STRUCTURE_WORDS:
        return ""
    return value


SUBJECT_MARKER_RE = re.compile(
    r"(?:\d\s*[星★]|SSR|SS|SR|UR|SP|[SABC]\s*级|UP|限定|新增|登场|获得|提升|概率|复刻|返场|实装|追加|"
    r"特选|精选|召集|全新|解禁|コラボ|ピックアップ)",
    re.IGNORECASE,
)
SUBJECT_RANK_RE = re.compile(r"(?:\d\s*[星★]|SSR|SS|SR|UR|SP|[SABC]\s*级)", re.IGNORECASE)
SUBJECT_TYPE_RE = re.compile(
    r"(?:角色|干员|妮姬|驾驶员|旅人|秘纹|弧盘|武器|卡牌|装备|随从|单位|召唤物|队员|伙伴|英灵|"
    r"舰船|载具|车辆|时装|皮肤|盲盒|机体|构建|调度)",
    re.IGNORECASE,
)


def _explicit_subject_records(text: object) -> list[dict[str, object]]:
    """Extract named objects and whether their local context marks them as UP."""
    raw = str(text or "")
    if not raw:
        return []
    found: list[dict[str, object]] = []
    quote_pattern = r"[「『]([^「」『』\n]{1,32})[」』]"
    for match in re.finditer(quote_pattern, raw):
        value = _clean_subject(match.group(1))
        if not value:
            continue
        boundary = max(
            raw.rfind("\n", 0, match.start()),
            raw.rfind("。", 0, match.start()),
            raw.rfind("！", 0, match.start()),
            raw.rfind("!", 0, match.start()),
            raw.rfind("？", 0, match.start()),
            raw.rfind("?", 0, match.start()),
        )
        prefix = raw[boundary + 1:match.start()][-32:]
        context = raw[max(0, match.start() - 24): min(len(raw), match.end() + 24)]
        marker_matches = list(SUBJECT_MARKER_RE.finditer(prefix))
        marker = marker_matches[-1] if marker_matches else None
        if not marker or len(prefix) - marker.end() > 12:
            continue
        rank_matches = list(SUBJECT_RANK_RE.finditer(prefix))
        rank_match = rank_matches[-1] if rank_matches else None
        rank = rank_match.group(0) if rank_match else ""
        rank_compact = re.sub(r"\s+", "", rank).upper()
        is_low_rank = rank_compact.startswith("4星") or rank_compact in {"SR", "A级", "B级", "C级"}
        tail = prefix[-20:]
        has_direct_type = any(len(prefix) - item.end() <= 4 for item in SUBJECT_TYPE_RE.finditer(prefix))
        has_direct_rank = bool(rank_match and len(prefix) - rank_match.end() <= 4)
        has_direct_up = bool(re.search(r"(?:UP|限定|精选|特选)\s*$", tail, re.IGNORECASE))
        if not (has_direct_type or has_direct_rank or has_direct_up):
            continue
        found.append({
            "name": value,
            "kind": "featured" if not is_low_rank else "supporting",
            "rank": rank,
            "is_up": not is_low_rank,
            "evidence": re.sub(r"\s+", " ", context).strip()[:100],
        })
    unique: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in found:
        key = str(item["name"]).lower()
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _dt(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


# 卡池/抽取类公告的识别关键词。UI 日历联动与服务侧检索共用这一套口径，
# 避免出现「UI 认为是卡池、服务侧却跳过」这类静默漏触发。
POOL_KEYWORDS_RE = re.compile(r"卡池|招募|祈愿|唤取|寻访|抽取|召唤|构建|调度")

# 同一事件最多尝试检索几次（含首次）。用尽后放弃，避免失败事件无限重试。
MAX_TRIGGER_ATTEMPTS = 3

# 检索终态：这些状态不再重试。success/partial 表示已拿到结果；
# hidden_event/not_triggered/no_start_time/no_search_subjects 表示事件本身不适合检索。
TRIGGER_TERMINAL_STATUSES = frozenset({
    "success", "partial", "cache", "hidden_event", "not_triggered",
    "no_start_time", "no_search_subjects", "disabled", "excluded",
})


def is_pool_event(event: Any) -> bool:
    """判断事件是否为卡池/抽取类开放公告（UI 与服务侧共用同一口径）。

    - AI 已分类为「卡池开放」的事件直接命中；
    - 否则要求事件类型为 activity，且标题/正文/摘要命中抽取类关键词，
      避免把普通活动、皮肤售卖或创作者激励误判成卡池。
    """
    if str(_event_field(event, "ai_subtype", "") or "") == "卡池开放":
        return True
    if str(_event_field(event, "event_type", "") or "") != "activity":
        return False
    text = " ".join(
        str(_event_field(event, key, "") or "") for key in ("title", "raw_text", "ai_summary")
    )
    return bool(POOL_KEYWORDS_RE.search(text))


def _candidate_in_trigger(value: dict[str, Any], trigger_id: str) -> bool:
    """判断一条已存候选是否属于指定 trigger。

    跨 trigger 去重合并后，一条候选的主 ``trigger_id`` 只保留了最先抓到它的
    那个来源，其余来源记在 ``trigger_ids`` 里。因此这里两个字段都要比对，
    否则手动搜索与日历触发会互相看不到同一张图。
    """
    if not isinstance(value, dict) or not trigger_id:
        return False
    if str(value.get("trigger_id", "")) == str(trigger_id):
        return True
    known = value.get("trigger_ids")
    return isinstance(known, list) and any(str(item) == str(trigger_id) for item in known)


def should_retry_trigger(status: dict[str, Any] | None, *, max_attempts: int = MAX_TRIGGER_ATTEMPTS) -> tuple[bool, str]:
    """根据持久化的触发状态判断是否需要（重新）触发检索，并给出可读原因。

    返回 (是否需要触发, 原因)。原因会被写进日历联动日志，替代过去"静默跳过"。
    """
    if not isinstance(status, dict) or not status:
        return True, "首次触发"
    state = str(status.get("status", "") or "")
    if not state:
        return True, "无状态记录"
    if state in TRIGGER_TERMINAL_STATUSES:
        return False, f"已完成（{state}）"
    try:
        attempts = int(status.get("attempt_count", 0) or 0)
    except (TypeError, ValueError):
        attempts = 0
    if attempts >= max_attempts:
        return False, f"已尝试 {attempts} 次仍未成功（{state}）"
    return True, f"上次 {state}，第 {attempts + 1} 次尝试"


def due_calendar_guide_events(events: Any, today: Any, status_lookup: Any, *, max_attempts: int = MAX_TRIGGER_ATTEMPTS) -> list[tuple[Any, str]]:
    """挑出「今天开始且尚未完成」的卡池事件，返回 [(事件, 触发原因)]。

    纯函数，便于测试；UI 只负责遍历结果起后台线程。用持久化状态而不是内存标记
    去重，因此当天较晚才同步入库的事件也能补触发，上次请求失败的事件也能重试。
    """
    pending: list[tuple[Any, str]] = []
    for event in events or []:
        if bool(_event_field(event, "calendar_hidden", False)):
            continue
        if not is_pool_event(event):
            continue
        start = _dt(_event_field(event, "ai_start", None) or _event_field(event, "start_time", None))
        if start is None or start.date() != today:
            continue
        trigger_id = str(_event_field(event, "dynamic_id", "") or "")
        if not trigger_id:
            continue
        status = status_lookup(trigger_id) if callable(status_lookup) else {}
        retry, reason = should_retry_trigger(status, max_attempts=max_attempts)
        if retry:
            pending.append((event, reason))
    return pending


@dataclass
class GuideCandidate:
    candidate_id: str
    trigger_type: str
    trigger_id: str
    event_id: str | None
    game_id: str
    subject_names: list[str]
    query_text: str
    source_type: str
    source_id: str
    source_url: str
    author_uid: int
    author_name: str
    published_at: datetime
    local_preview_path: str | None = None
    original_image_url: str | None = None
    perceptual_hash: str = ""
    score: float = 0.0
    match_reasons: list[str] = field(default_factory=list)
    status: str = "candidate"
    failure_reason: str | None = None
    fetched_at: datetime = field(default_factory=_now)
    asset_sha256: str = ""
    image_width: int = 0
    image_height: int = 0
    thumbnail_path: str | None = None
    guide_intent: str = "综合攻略"
    primary_subject: str = ""
    video_title: str = ""
    reviewed_at: datetime | None = None
    reviewed_by: str | None = None
    hidden_reason: str | None = None
    confirmed_counted: bool = False
    updated_at: datetime = field(default_factory=_now)
    # 曾抓到此图的全部 trigger_id（含主 trigger_id）。同一张图可能被手动搜索和
    # 日历卡池触发分别命中，跨 trigger 去重后由该列表承载所有来源，避免图库里
    # 出现多条内容完全相同的候选。
    trigger_ids: list[str] = field(default_factory=list)


@dataclass
class GuideCreatorPreference:
    game_id: str
    uid: int
    author_name: str
    status: str = "discovered"
    confirmed_at: datetime | None = None
    successful_candidates: int = 0
    last_scanned_at: datetime | None = None


@dataclass
class GuideReviewEvent:
    event_id: str
    candidate_id: str
    game_id: str
    author_uid: int
    action: str
    reason: str | None
    created_at: datetime


class GuideScorer:
    GUIDE_TERMS = DEFAULT_GUIDE_KEYWORDS

    @classmethod
    def score(
        cls,
        post: BiliPost,
        subject_names: Iterable[str],
        *,
        source_type: str,
        preferred: bool = False,
        within_seven_days: bool = False,
        width: int = 0,
        height: int = 0,
        trusted_comment: bool = False,
    ) -> tuple[float, list[str]]:
        subjects = [str(item).strip().lower() for item in subject_names if str(item).strip()]
        title = (post.title or "").lower()
        body = (post.description or "").lower()
        score = 0.0
        reasons: list[str] = []
        if any(subject in title for subject in subjects):
            score += 0.25
            reasons.append("标题命中主体词")
        if any(term.lower() in title for term in cls.GUIDE_TERMS):
            score += 0.20
            reasons.append("标题命中攻略关键词")
        if any(subject in body for subject in subjects) and any(term.lower() in body for term in cls.GUIDE_TERMS):
            score += 0.15
            reasons.append("简介同时命中主体和攻略词")
        if source_type == "dynamic_image" or (source_type == "comment_image" and trusted_comment):
            score += 0.15
            reasons.append("来源包含直接图片")
        if preferred:
            score += 0.15
            reasons.append("来自优先 UP 主")
        if within_seven_days:
            score += 0.10
            reasons.append("发布时间接近卡池开始")
        if width >= 1280 and height >= 720:
            score += 0.05
            reasons.append("图片尺寸清晰")
        if any(word in title or word in body for word in NEGATIVE_KEYWORDS):
            score -= 0.30
            reasons.append("命中负向关键词")
        if source_type == "video_frame" and not (any(subject in title for subject in subjects) and any(term.lower() in title for term in cls.GUIDE_TERMS)):
            score = min(score, 0.69)
            reasons.append("视频抽帧，缺少文本证据")
        return max(0.0, min(1.0, score)), reasons


class GuideDiscoveryService:
    def __init__(self, base_dir: Path | str | None = None, gateway: BiliContentGateway | None = None, media_extractor: GuideMediaExtractor | None = None) -> None:
        self.base_dir = Path(base_dir or Path(__file__).resolve().parent)
        self.config = ConfigService(self.base_dir)
        self.gateway = gateway
        self.media = media_extractor or GuideMediaExtractor(self.base_dir)
        self.index_path = self.base_dir / "data" / "bili_guides" / "index.json"
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.last_status: dict[str, Any] = {}

    # ---- config/index -------------------------------------------------
    def _module_config(self) -> dict[str, Any]:
        value = self.config.load_all().get("bili_guides", {})
        result = json.loads(json.dumps(DEFAULT_BILI_GUIDES))
        if isinstance(value, dict):
            for key, item in value.items():
                if key not in {"global", "games"}:
                    result[key] = item
            if isinstance(value.get("global"), dict):
                result["global"].update(value["global"])
            if isinstance(value.get("games"), dict):
                result["games"].update(value["games"])
        try:
            result["global"]["comment_post_limit"] = min(50, max(0, int(result["global"].get("comment_post_limit", 12))))
        except (TypeError, ValueError):
            result["global"]["comment_post_limit"] = 12
        try:
            result["global"]["max_image_results"] = min(50, max(1, int(result["global"].get("max_image_results", 4))))
        except (TypeError, ValueError):
            result["global"]["max_image_results"] = 4
        return result

    @staticmethod
    def _load_bili_credential() -> Any | None:
        """Build the same optional SDK credential used by code discovery.

        Guide scans used to create a bare gateway, so saved Bilibili cookies
        were silently ignored for search-result comments.
        """
        store = CredentialStore()
        cookie_names = {
            "SESSDATA": "bili_sessdata",
            "bili_jct": "bili_jct",
            "buvid3": "bili_buvid3",
            "buvid4": "bili_buvid4",
            "DedeUserID": "bili_dedeuserid",
            "ac_time_value": "bili_ac_time_value",
        }
        cookies: dict[str, str] = {}
        for cookie_name, secret_name in cookie_names.items():
            try:
                value = str(store.get_secret(secret_name) or "").strip()
            except Exception:
                value = ""
            if value:
                cookies[cookie_name] = value
        try:
            legacy_cookie = str(store.get_secret("bili_cookie") or "").strip()
        except Exception:
            legacy_cookie = ""
        if legacy_cookie:
            for part in legacy_cookie.split(";"):
                part = part.strip()
                if "=" not in part:
                    continue
                key, value = (piece.strip() for piece in part.split("=", 1))
                if key and value:
                    cookies.setdefault(key, value)
            if "=" not in legacy_cookie:
                cookies.setdefault("SESSDATA", legacy_cookie)
        if not any(key in cookies for key in ("SESSDATA", "bili_jct")):
            return None
        try:
            from bilibili_api import Credential
            return Credential(
                sessdata=cookies.get("SESSDATA", ""),
                bili_jct=cookies.get("bili_jct", ""),
                buvid3=cookies.get("buvid3", ""),
                buvid4=cookies.get("buvid4", ""),
                dedeuserid=cookies.get("DedeUserID", ""),
                ac_time_value=cookies.get("ac_time_value", ""),
            )
        except Exception:
            return None

    def _save_module_config(self, value: dict[str, Any]) -> None:
        report = self.config.save_section("bili_guides", value)
        if not report.is_healthy:
            raise ValueError("；".join(item.message for item in report.issues if item.severity == "error"))

    @staticmethod
    def _empty_index() -> dict[str, Any]:
        return {
            "schema_version": 2,
            "candidates": {},
            "creators": {},
            "queries": {},
            "triggers": {},
            "queue": [],
            "exclusions": {},
            "review_events": [],
        }

    def _migrate_index(self, value: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Upgrade the lightweight v1 index without dropping any records."""
        index = value if isinstance(value, dict) else self._empty_index()
        changed = int(index.get("schema_version", 1) or 1) < 2
        index.setdefault("candidates", {})
        index.setdefault("creators", {})
        index.setdefault("queries", {})
        index.setdefault("triggers", {})
        index.setdefault("queue", [])
        index.setdefault("exclusions", {})
        index.setdefault("review_events", [])
        for raw in index.get("candidates", {}).values():
            if not isinstance(raw, dict):
                continue
            path = str(raw.get("local_preview_path") or "")
            asset_sha = str(raw.get("asset_sha256") or "")
            if not asset_sha and path:
                stem = Path(path).stem
                if re.fullmatch(r"[0-9a-f]{64}", stem):
                    asset_sha = stem
            subjects = [str(item).strip() for item in raw.get("subject_names", []) if str(item).strip()]
            query_text = str(raw.get("query_text") or "")
            raw.setdefault("asset_sha256", asset_sha)
            raw.setdefault("image_width", 0)
            raw.setdefault("image_height", 0)
            raw.setdefault("thumbnail_path", None)
            raw.setdefault("guide_intent", query_text.rsplit(" ", 1)[-1] if query_text else "综合攻略")
            raw.setdefault("primary_subject", subjects[0] if subjects else "")
            raw.setdefault("video_title", "")
            raw.setdefault("reviewed_at", None)
            raw.setdefault("reviewed_by", None)
            raw.setdefault("hidden_reason", None)
            raw.setdefault("confirmed_counted", False)
            raw.setdefault("updated_at", raw.get("fetched_at") or _now().isoformat())
            # 跨 trigger 去重字段：旧索引只有单个 trigger_id，补齐成列表，
            # 否则 list_candidates 按 trigger 过滤时会漏掉合并后的候选。
            known_triggers = raw.get("trigger_ids")
            if not isinstance(known_triggers, list):
                primary_trigger = str(raw.get("trigger_id", "") or "")
                raw["trigger_ids"] = [primary_trigger] if primary_trigger else []
                known_triggers = raw["trigger_ids"]
                # 只需迁移一次：补完就落盘，避免每次读取都重写索引。
                changed = True
            primary_trigger = str(raw.get("trigger_id", "") or "")
            if primary_trigger and primary_trigger not in known_triggers:
                known_triggers.append(primary_trigger)
        if int(index.get("schema_version", 1) or 1) != 2:
            index["schema_version"] = 2
            changed = True
        changed = self._dedupe_candidates(index) or changed
        return index, changed

    def _dedupe_candidates(self, index: dict[str, Any]) -> bool:
        """把索引里「同游戏 + 同图片」的重复候选合并成一条。

        跨 trigger 去重只在新增候选时生效，历史索引里已经存在的重复条目需要
        这一步收敛：保留最可信的那条（confirmed > candidate > failed > hidden），
        其余条目的 trigger_id 收进 ``trigger_ids``、来源与分数取并集，然后删掉
        重复条目并把指向它的排除记录改指向保留条目。

        Returns:
            True 表示确实合并了重复条目（调用方据此落盘）。
        """
        candidates = index.get("candidates", {})
        if not isinstance(candidates, dict) or len(candidates) < 2:
            return False
        status_rank = {"confirmed": 0, "candidate": 1, "failed": 2, "hidden": 3}
        merged_ids: dict[str, str] = {}
        grouped: dict[str, list[dict[str, Any]]] = {}
        for value in candidates.values():
            if not isinstance(value, dict):
                continue
            game_id = str(value.get("game_id", ""))
            asset_sha = str(value.get("asset_sha256") or "")
            if not asset_sha:
                # 没有字节哈希时无法可靠判重，跳过以免误合并不同图片。
                continue
            grouped.setdefault(f"{game_id}:{asset_sha}", []).append(value)
        for group in grouped.values():
            if len(group) < 2:
                continue
            group.sort(key=lambda item: (status_rank.get(str(item.get("status", "")), 9), str(item.get("fetched_at", ""))))
            keeper = group[0]
            keep_id = str(keeper.get("candidate_id", ""))
            keep_triggers = list(keeper.get("trigger_ids", []) or [])
            if keeper.get("trigger_id") and str(keeper["trigger_id"]) not in keep_triggers:
                keep_triggers.append(str(keeper["trigger_id"]))
            for duplicate in group[1:]:
                duplicate_id = str(duplicate.get("candidate_id", ""))
                for trigger in [duplicate.get("trigger_id"), *(duplicate.get("trigger_ids") or [])]:
                    if trigger and str(trigger) not in keep_triggers:
                        keep_triggers.append(str(trigger))
                sources = list(keeper.get("source_evidence", []) or [])
                for source in duplicate.get("source_evidence", []) or [duplicate.get("source_url")]:
                    if source and source not in sources:
                        sources.append(source)
                keeper["source_evidence"] = sources
                keeper["score"] = max(float(keeper.get("score", 0) or 0), float(duplicate.get("score", 0) or 0))
                if duplicate_id:
                    merged_ids[duplicate_id] = keep_id
            keeper["trigger_ids"] = keep_triggers
        if not merged_ids:
            return False
        for duplicate_id in merged_ids:
            candidates.pop(duplicate_id, None)
        for record in index.get("exclusions", {}).values():
            if isinstance(record, dict) and str(record.get("candidate_id", "")) in merged_ids:
                record["candidate_id"] = merged_ids[str(record["candidate_id"])]
        return True

    def _read_index(self) -> dict[str, Any]:
        if not self.index_path.exists():
            return self._empty_index()
        try:
            value = json.loads(self.index_path.read_text(encoding="utf-8"))
            index, changed = self._migrate_index(value)
            if changed:
                backup = self.index_path.with_suffix(".v1.bak.json")
                if not backup.exists():
                    try:
                        shutil.copy2(self.index_path, backup)
                    except OSError:
                        pass
                self._write_index(index)
            return index
        except (OSError, json.JSONDecodeError):
            return self._empty_index()

    def _write_index(self, value: dict[str, Any]) -> None:
        with self._lock:
            ConfigService._atomic_json_write(self.index_path, value)

    def _record_trigger_status(self, trigger_id: str, status: dict[str, Any]) -> None:
        """把一次触发的结论持久化到索引索引 triggers，并同步内存状态。

        过去只有走到检索阶段的成功/失败才会落盘，hidden_event/not_triggered/
        no_start_time/no_search_subjects 只写内存，导致"跳过"完全无痕、UI 无法
        重试也无法解释。现在所有分支都留痕。
        """
        if not trigger_id:
            return
        entry = {"last_attempt_at": _now().isoformat()}
        entry.update(status)
        index = self._read_index()
        stored = index.setdefault("triggers", {}).setdefault(str(trigger_id), {})
        stored.update(entry)
        self._write_index(index)
        self.last_status[str(trigger_id)] = dict(stored)

    def get_trigger_status(self, trigger_id: str) -> dict[str, Any]:
        """读取某个触发（如某个日历事件）最近一次检索状态，供 UI 判断是否重试。"""
        if not trigger_id:
            return {}
        entry = self._read_index().get("triggers", {}).get(str(trigger_id))
        return dict(entry) if isinstance(entry, dict) else {}

    def is_queued(self, trigger_id: str) -> bool:
        """该触发是否已在待处理队列中。

        日历联动（周期扫描）与日历同步（入库即入队）是两条触发路径，
        用这个查询避免同一事件被重复检索、重复消耗 B 站请求。
        """
        if not trigger_id:
            return False
        for item in self._read_index().get("queue", []):
            if isinstance(item, dict) and str(item.get("trigger_id", "")) == str(trigger_id):
                return True
        return False

    def mark_trigger_attempt(self, trigger_id: str) -> int:
        """记录一次新的检索尝试并自增 attempt_count，返回自增后的次数。

        计数持久化在索引里，因此重启程序也不会把失败的尝试次数清零。
        """
        if not trigger_id:
            return 0
        index = self._read_index()
        stored = index.setdefault("triggers", {}).setdefault(str(trigger_id), {})
        try:
            attempts = int(stored.get("attempt_count", 0) or 0) + 1
        except (TypeError, ValueError):
            attempts = 1
        stored["attempt_count"] = attempts
        stored["last_attempt_at"] = _now().isoformat()
        self._write_index(index)
        self.last_status[str(trigger_id)] = dict(stored)
        return attempts

    def reconcile_games(self) -> dict[str, dict[str, Any]]:
        config = self._module_config()
        library = {str(item.get("id")): item for item in self.config.load_all().get("games", []) if isinstance(item, dict) and item.get("id")}
        for game_id, game in library.items():
            entry = config["games"].setdefault(game_id, {"enabled": True, "game_aliases": [], "preferred_creators": [], "blocked_creators": [], "subject_aliases": {}, "character_aliases": {}, "guide_keywords": list(DEFAULT_GUIDE_KEYWORDS)})
            entry.setdefault("enabled", True)
            entry.setdefault("preferred_creators", [])
            entry.setdefault("blocked_creators", [])
            entry.setdefault("character_aliases", {})
            entry.setdefault("subject_aliases", {})
            entry.setdefault("guide_keywords", list(DEFAULT_GUIDE_KEYWORDS))
            aliases = [str(item).strip() for item in entry.get("game_aliases", []) if str(item).strip()]
            if str(game.get("name", "")).strip() and str(game["name"]).strip() not in aliases:
                aliases.insert(0, str(game["name"]).strip())
            entry["game_aliases"] = list(dict.fromkeys(aliases))
            entry.pop("orphaned", None)
        for game_id, entry in config["games"].items():
            if game_id not in library and isinstance(entry, dict):
                entry["orphaned"] = True
        self._save_module_config(config)
        return config["games"]

    def configure_game(self, game_id: str, **changes: Any) -> dict[str, Any]:
        config = self._module_config()
        entry = config["games"].setdefault(game_id, {"enabled": True, "game_aliases": [], "preferred_creators": [], "blocked_creators": [], "subject_aliases": {}, "character_aliases": {}, "guide_keywords": list(DEFAULT_GUIDE_KEYWORDS)})
        allowed = {"enabled", "game_aliases", "preferred_creators", "blocked_creators", "subject_aliases", "character_aliases", "guide_keywords"}
        for key, value in changes.items():
            if key in allowed:
                entry[key] = value
        self._save_module_config(config)
        return entry

    # ---- query/event entry points ------------------------------------
    def validate_manual_query(self, game_id: str, subject_query: str) -> tuple[bool, str]:
        """校验手动攻略查询：游戏须在当前游戏库中，且查询名不能为空。

        这里不设最少字数下限，单字角色名（例如「诀」）同样允许查询；
        首尾空白与零宽字符会先由 normalize_subject_query 清理，只剩空白才算空输入。
        """
        library_ids = {str(item.get("id")) for item in self.config.load_all().get("games", []) if isinstance(item, dict)}
        if game_id not in library_ids:
            return False, "请选择当前游戏库中的游戏"
        if not normalize_subject_query(subject_query):
            return False, "请输入角色或配队名"
        return True, ""

    def create_manual_query(self, game_id: str, subject_query: str, guide_intent: str = "综合攻略", subject_kind: str = "character") -> str:
        subject_query = normalize_subject_query(subject_query)
        valid, message = self.validate_manual_query(game_id, subject_query)
        if not valid:
            raise ValueError(message)
        normalized = re.sub(r"\s+", "", subject_query).lower()
        subject_kind = "theme" if str(subject_kind).lower() == "theme" else "character"
        query_id = hashlib.sha256(f"manual:{game_id}:{subject_kind}:{normalized}:{guide_intent}".encode()).hexdigest()[:24]
        index = self._read_index()
        index.setdefault("queries", {}).setdefault(query_id, {"query_id": query_id, "game_id": game_id, "subject_query": subject_query, "subject_kind": subject_kind, "guide_intent": guide_intent, "created_at": _now().isoformat(), "last_scanned_at": None})
        self._write_index(index)
        return query_id

    @staticmethod
    def event_subject_records(event: Any, game_config: dict[str, Any] | None = None) -> list[dict[str, object]]:
        records: list[dict[str, object]] = []
        ai_subjects = _event_field(event, "ai_subjects", [])
        if isinstance(ai_subjects, list):
            for item in ai_subjects:
                name = item if isinstance(item, str) else item.get("name", "") if isinstance(item, dict) else ""
                cleaned = _clean_subject(name)
                if cleaned:
                    if isinstance(item, dict):
                        records.append({
                            "name": cleaned,
                            "kind": str(item.get("kind", "") or "named"),
                            "rank": str(item.get("rank", "") or ""),
                            "is_up": bool(item.get("is_up", False)),
                            "evidence": str(item.get("evidence", "") or "")[:100],
                        })
                    else:
                        records.append({"name": cleaned, "kind": "named", "rank": "", "is_up": False, "evidence": ""})

        # Legacy caches have no ai_subjects. Never use the human-facing AI
        # summary as a search subject because it commonly contains pool/phase
        # labels instead of concrete game objects.
        if not records:
            for key in ("title", "raw_text"):
                records.extend(_explicit_subject_records(_event_field(event, key, "")))

        # Keep existing per-game aliases, but treat them as generic subject
        # aliases so games do not need to fit a character/weapon schema.
        aliases = {}
        if game_config:
            aliases = game_config.get("subject_aliases") or game_config.get("character_aliases") or {}
        for key, alias_values in aliases.items():
            key_text = _clean_subject(key)
            if key_text and any(key_text == str(item.get("name", "")) or key_text in str(item.get("name", "")) for item in records):
                if isinstance(alias_values, (list, tuple)):
                    records.extend({"name": cleaned, "kind": "alias", "rank": "", "is_up": False, "evidence": "配置别名"} for item in alias_values if (cleaned := _clean_subject(item)))

        unique: list[dict[str, object]] = []
        seen: set[str] = set()
        for record in records:
            name = str(record.get("name", "")).strip()
            if name and name.lower() not in seen:
                seen.add(name.lower())
                unique.append(record)
        up_records = [item for item in unique if bool(item.get("is_up"))]
        return (up_records or unique)[:12]

    @staticmethod
    def event_subjects(event: Any, game_config: dict[str, Any] | None = None) -> list[str]:
        """Return search names, preferring explicitly marked UP objects."""
        return [str(item["name"]) for item in GuideDiscoveryService.event_subject_records(event, game_config)]

    def _queries_for(self, game_id: str, subjects: list[str], intent: str = "综合攻略", subject_kind: str = "character") -> list[str]:
        config = self._module_config()["games"].get(game_id, {})
        aliases = self._game_alias_variants(config.get("game_aliases") or [game_id])[:6]
        keywords = config.get("guide_keywords") or list(DEFAULT_GUIDE_KEYWORDS)
        output: list[str] = []
        clean_subjects = list(dict.fromkeys(
            re.sub(r"\s+", " ", str(item or "")).strip()
            for item in subjects
            if re.sub(r"\s+", "", str(item or "")).strip()
        ))[:6]
        if not clean_subjects:
            return []
        subject_kind = "theme" if str(subject_kind).lower() == "theme" else "character"
        for alias in aliases[:4]:
            for subject in clean_subjects:
                # Search each concrete object independently so marketing
                # pool titles cannot consume the query budget.
                if subject_kind == "theme":
                    output.append(f"{alias} {subject}")
                else:
                    output.append(f"{alias}{subject}攻略")
                    for keyword in keywords[:3]:
                        output.append(f"{alias} {subject} {keyword}")
        return list(dict.fromkeys(item.strip() for item in output if item.strip()))

    @staticmethod
    def _compact_match_text(value: Any) -> str:
        text = unicodedata.normalize("NFKC", str(value or ""))
        text = re.sub(r"<[^>]*>", "", text).casefold()
        return re.sub(r"[\W_]+", "", text, flags=re.UNICODE)

    @classmethod
    def _game_alias_variants(cls, aliases: Iterable[str]) -> list[str]:
        """Build conservative game-name variants for search and validation.

        A configured full name such as ``明日方舟：终末地`` also needs to
        recognize common video-title forms such as ``终末地`` and
        ``明日方舟·终末地``.  Only the final segment is shortened so a prefix
        such as ``明日方舟`` cannot accidentally match the unrelated original
        game by itself.
        """
        variants: list[str] = []
        for alias in aliases:
            raw = unicodedata.normalize("NFKC", str(alias or "")).strip()
            if not raw:
                continue
            compact = cls._compact_match_text(raw)
            candidates = [raw, compact]
            parts = [
                cls._compact_match_text(part)
                for part in re.split(r"[\s:：·•/\\|丨_\-—–]+", raw)
                if cls._compact_match_text(part)
            ]
            if len(parts) >= 2:
                candidates.append("".join(parts))
                if len(parts[-1]) >= 2:
                    candidates.append(parts[-1])
            for candidate in candidates:
                if candidate and len(cls._compact_match_text(candidate)) >= 2 and candidate not in variants:
                    variants.append(candidate)
        return variants

    @classmethod
    def _video_matches_game(cls, post: BiliPost, game_aliases: Iterable[str]) -> bool:
        """Require a search video to mention the selected game in title or intro."""
        title = re.sub(r"<[^>]*>", "", str(post.title or ""))
        description = re.sub(r"<[^>]*>", "", str(post.description or ""))
        searchable = cls._compact_match_text(f"{title}\n{description}")
        return any(
            cls._compact_match_text(alias) in searchable
            for alias in cls._game_alias_variants(game_aliases)
        )

    def _event_range(self, event: Any) -> tuple[datetime | None, datetime | None]:
        start = _dt(getattr(event, "ai_start", None) or getattr(event, "start_time", None)) if not isinstance(event, dict) else _dt(event.get("ai_start") or event.get("start_time"))
        end = _dt(getattr(event, "ai_end", None) or getattr(event, "end_time", None)) if not isinstance(event, dict) else _dt(event.get("ai_end") or event.get("end_time"))
        if start and not end:
            end = start + timedelta(days=21)
        return (start - timedelta(days=14) if start else None, end + timedelta(days=7) if end else None)

    async def discover_for_event(self, event: Any, *, gateway: BiliContentGateway | None = None, force_refresh: bool = False) -> list[GuideCandidate]:
        event_id = str(getattr(event, "dynamic_id", "") or (event.get("dynamic_id", "") if isinstance(event, dict) else ""))
        game_id = str(getattr(event, "game_id", "") or (event.get("game_id", "") if isinstance(event, dict) else ""))
        if not event_id or not game_id:
            raise ValueError("事件缺少 game_id 或 dynamic_id")
        hidden = bool(getattr(event, "calendar_hidden", False) if not isinstance(event, dict) else event.get("calendar_hidden", False))
        # 所有提前返回的分支都会留痕（写进索引 triggers + UI 日志），
        # 这样 UI 能区分"已经做完"和"该重试"，也不再出现静默跳过。
        if hidden:
            self._record_trigger_status(event_id, {"status": "hidden_event", "error_code": "", "error_message": "事件已在日历中隐藏"})
            return self.list_candidates(event_id)
        if not is_pool_event(event):
            self._record_trigger_status(event_id, {"status": "not_triggered", "error_code": "", "error_message": "不是卡池/抽取类事件"})
            return self.list_candidates(event_id)
        config = self.reconcile_games()
        game_config = config.get(game_id, {})
        start_value = getattr(event, "ai_start", None) or getattr(event, "start_time", None) if not isinstance(event, dict) else event.get("ai_start") or event.get("start_time")
        if _dt(start_value) is None:
            self._record_trigger_status(event_id, {"status": "no_start_time", "error_code": "", "error_message": "事件缺少开始时间"})
            return self.list_candidates(event_id)
        subjects = self.event_subjects(event, game_config)
        if not subjects:
            self._record_trigger_status(event_id, {
                "status": "no_search_subjects",
                "error_code": "",
                "error_message": "未找到可用于攻略检索的明确对象，跳过泛关键词搜索",
            })
            return self.list_candidates(event_id)
        return await self._discover("calendar_event", event_id, game_id, subjects, event=event, gateway=gateway, force_refresh=force_refresh)

    async def discover_manual(self, game_id: str, subject_query: str, guide_intent: str = "综合攻略", *, subject_kind: str = "character", gateway: BiliContentGateway | None = None, force_refresh: bool = False) -> list[GuideCandidate]:
        subject_query = normalize_subject_query(subject_query)
        subject_kind = "theme" if str(subject_kind).lower() == "theme" else "character"
        query_id = self.create_manual_query(game_id, subject_query, guide_intent, subject_kind)
        return await self._discover("manual_query", query_id, game_id, [subject_query], intent=guide_intent, subject_kind=subject_kind, gateway=gateway, force_refresh=force_refresh)

    async def _discover(self, trigger_type: str, trigger_id: str, game_id: str, subjects: list[str], *, event: Any | None = None, intent: str = "综合攻略", subject_kind: str = "character", gateway: BiliContentGateway | None = None, force_refresh: bool = False) -> list[GuideCandidate]:
        config = self._module_config()
        game_config = config["games"].get(game_id, {})
        if not config["global"].get("enabled", True) or not game_config.get("enabled", True):
            self.last_status[trigger_id] = {"status": "disabled"}
            return self.list_candidates(trigger_id)
        index = self._read_index()
        state_map = index.setdefault("triggers", {})
        previous = state_map.setdefault(trigger_id, {})
        now = _now()
        cached_candidates = self.list_candidates(trigger_id)
        if (
            not force_refresh
            and trigger_type == "manual_query"
            and previous.get("status") == "success"
            and cached_candidates
            and _dt(previous.get("last_success_at"))
            and now - (_dt(previous.get("last_success_at")) or now) < timedelta(hours=24)
        ):
            self.last_status[trigger_id] = {**previous, "status": "cache"}
            return cached_candidates
        active_gateway = gateway or self.gateway or BiliContentGateway(
            request_concurrency=1,
            request_interval_ms=2000,
            credential=self._load_bili_credential(),
        )
        subject_kind = "theme" if str(subject_kind).lower() == "theme" else "character"
        query_texts = self._queries_for(game_id, subjects, intent, subject_kind)
        posts: dict[str, BiliPost] = {}
        preferred = {int(uid) for uid in game_config.get("preferred_creators", []) if str(uid).isdigit()}
        blocked = {int(uid) for uid in game_config.get("blocked_creators", []) if str(uid).isdigit()}
        game_aliases = [str(alias).strip() for alias in game_config.get("game_aliases", []) if str(alias).strip()]
        if not game_aliases:
            if str(game_id).strip():
                game_aliases = [str(game_id).strip()]
            for item in self.config.load_all().get("games", []):
                if isinstance(item, dict) and str(item.get("id", "")) == str(game_id):
                    game_name = str(item.get("name", "")).strip()
                    if game_name and game_name not in game_aliases:
                        game_aliases.append(game_name)
                    break
        try:
            max_image_results = int(config["global"].get("max_image_results", 4))
            comment_post_limit = max(0, int(config["global"].get("comment_post_limit", 12)))
            search_post_limit = max(1, max(max_image_results * 3, comment_post_limit))
            # Preferred authors contribute dynamics only. Their video lists
            # are intentionally excluded because that endpoint is especially
            # prone to Bilibili 412 risk-control responses.
            for uid in preferred:
                for post in await active_gateway.fetch_user_dynamics(uid, 30):
                    posts[post.source_id] = post
            # A search result can contain a cover plus several related posts.
            # Keep a small queue rather than reading every page for popular
            # games.  The final candidate cap below is still the source of
            # truth for what is persisted.
            search_truncated = False
            search_post_count = 0
            for query in query_texts:
                for result in await active_gateway.search(query, config["global"].get("search_page_limit", 3)):
                    post = result.to_post() if hasattr(result, "to_post") else result
                    is_new_search_post = post.source_id not in posts
                    posts[post.source_id] = post
                    if is_new_search_post:
                        search_post_count += 1
                    if search_post_count >= search_post_limit:
                        search_truncated = True
                        break
                if search_truncated:
                    break
            window_start, window_end = self._event_range(event) if event else (None, None)
            comment_errors: list[str] = []
            comment_candidates: list[tuple[BiliPost, bool]] = []
            direct_candidates: list[GuideCandidate] = []
            uploader_comment_candidate_ids: set[str] = set()
            for post in posts.values():
                if post.source_type == "video" and not self._video_matches_game(post, game_aliases):
                    continue
                if int(post.uid or 0) in blocked:
                    continue
                text = post.text.lower()
                if not any(subject.lower() in text for subject in subjects):
                    continue
                keywords = game_config.get("guide_keywords") or list(DEFAULT_GUIDE_KEYWORDS)
                guide_terms = tuple(dict.fromkeys(
                    [str(keyword).lower() for keyword in keywords if str(keyword).strip()]
                    + [str(keyword).lower() for keyword in EXTENDED_GUIDE_KEYWORDS]
                ))
                has_guide_text = any(keyword in text for keyword in guide_terms)
                if subject_kind == "character" and not has_guide_text and int(post.uid or 0) not in preferred:
                    continue
                if window_start and post.published_at != datetime.fromtimestamp(0) and not (window_start <= post.published_at <= (window_end or now)):
                    continue
                self._remember_creator(game_id, post, preferred, index)
                comment_candidates.append((post, has_guide_text))
                direct_images = GuideMediaExtractor.image_urls_from_post(post)
                if not direct_images and post.source_type == "video" and getattr(post, "bvid", ""):
                    try:
                        cover = await active_gateway.fetch_video_cover(post.bvid)
                    except Exception:
                        cover = None
                    if cover:
                        direct_images = [cover]
                if direct_images:
                    for image in direct_images:
                        source_type = "dynamic_image" if post.source_type == "dynamic" else ("video_cover" if image.source == "video_cover" else "intro_url")
                        candidate = await self._make_candidate(trigger_type, trigger_id, game_id, subjects, query_texts[0] if query_texts else "", post, image, source_type, preferred=post.uid in preferred, event=event, guide_intent=intent)
                        if candidate:
                            direct_candidates.append(candidate)
                elif post.source_type == "video" and config["global"].get("video_frame_fallback", True) and getattr(post, "bvid", ""):
                    try:
                        stream_url = await active_gateway.fetch_download_url(post.bvid, 1)
                        frame_assets = await asyncio.to_thread(self.media.extract_video_frames, stream_url) if stream_url else []
                    except Exception:
                        frame_assets = []
                    for frame in frame_assets[:3]:
                        frame_image = BiliImage("", frame.width, frame.height, source="video_frame")
                        candidate = await self._make_candidate(trigger_type, trigger_id, game_id, subjects, query_texts[0] if query_texts else "", post, frame_image, "video_frame", preferred=post.uid in preferred, event=event, preloaded_asset=frame, guide_intent=intent)
                        if candidate:
                            direct_candidates.append(candidate)
            # Search results are often clustered by one creator. Scan one
            # source per creator first so a small comment budget can still
            # discover pinned guide images from several UPs.
            by_creator: dict[int, list[tuple[BiliPost, bool]]] = defaultdict(list)
            creator_order: list[int] = []
            for item in comment_candidates:
                creator_uid = int(item[0].uid or 0)
                if creator_uid not in by_creator:
                    creator_order.append(creator_uid)
                by_creator[creator_uid].append(item)
            comment_queue: list[tuple[BiliPost, bool]] = []
            while any(by_creator.values()):
                for creator_uid in creator_order:
                    bucket = by_creator.get(creator_uid, [])
                    if bucket:
                        comment_queue.append(bucket.pop(0))
            comment_image_candidates: list[GuideCandidate] = []
            comment_scan_truncated = False
            comment_sources_scanned = 0
            comment_image_counts: dict[str, int] = defaultdict(int)
            for post, _has_guide_text in comment_queue[:comment_post_limit]:
                comment_sources_scanned += 1
                try:
                    comments = await active_gateway.fetch_comments(
                        post.comment_resource_id or post.source_id,
                        post.comment_resource_type,
                        config["global"].get("comment_page_limit", 2),
                    )
                except Exception as exc:
                    comment_errors.append(f"{post.source_id}: {str(exc)[:120]}")
                    comments = []
                comments.sort(key=lambda item: (item.is_pinned, item.is_uploader, item.like_count), reverse=True)
                for comment in comments:
                    if not comment.pictures:
                        continue
                    trusted_comment = bool(comment.is_pinned or comment.is_uploader)
                    if not trusted_comment:
                        continue
                    for image in comment.pictures:
                        source_key = str(post.source_id)
                        source_count = comment_image_counts[source_key]
                        if source_count >= 1 and not comment.is_uploader:
                            continue
                        if source_count >= 2:
                            continue
                        comment_post = BiliPost("comment", comment.rpid, comment.uid, comment.author_name, "", comment.message, post.published_at, post.url, attachments=comment.pictures)
                        candidate = await self._make_candidate(trigger_type, trigger_id, game_id, subjects, query_texts[0] if query_texts else "", comment_post, image, "comment_image", preferred=post.uid in preferred, event=event, parent_post=post, comment=comment, guide_intent=intent)
                        if candidate:
                            comment_image_candidates.append(candidate)
                            comment_image_counts[source_key] += 1
                            if comment.is_uploader:
                                uploader_comment_candidate_ids.add(candidate.candidate_id)
                            if len(comment_image_candidates) >= max_image_results:
                                comment_scan_truncated = True
                                break
                    if len(comment_image_candidates) >= max_image_results:
                        break
                if len(comment_image_candidates) >= max_image_results:
                    break
            def candidate_priority(candidate: GuideCandidate) -> tuple[int, float, datetime]:
                source_rank = {"comment_image": 0, "dynamic_image": 1, "intro_url": 2, "video_cover": 3, "video_frame": 4}.get(candidate.source_type, 5)
                return source_rank, -candidate.score, -candidate.published_at.timestamp()

            # Prefer images attached to pinned/uploader comments, then direct
            # dynamic images, over ordinary video covers.  This keeps the
            # result cap useful without hiding the guide images discovered in
            # the comment scan.
            selected_candidates: list[GuideCandidate] = []
            selected_source_counts: dict[str, int] = defaultdict(int)
            for candidate in sorted(comment_image_candidates + direct_candidates, key=candidate_priority):
                source_key = str(candidate.source_id)
                source_count = selected_source_counts[source_key]
                if source_count >= 1 and candidate.candidate_id not in uploader_comment_candidate_ids:
                    continue
                if source_count >= 2:
                    continue
                selected_candidates.append(candidate)
                selected_source_counts[source_key] += 1
                if len(selected_candidates) >= max_image_results:
                    break
            candidates = selected_candidates
            self._merge_candidates(candidates, index)
            status = "partial" if comment_errors else "success"
            previous.update({
                "last_success_at": now.isoformat(),
                "last_attempt_at": now.isoformat(),
                "status": status,
                "query_texts": query_texts,
                "comment_sources_scanned": comment_sources_scanned,
                "comment_source_candidates": len(comment_queue),
                "max_image_results": max_image_results,
                "images_returned": len(candidates),
                "search_truncated": search_truncated,
                "comment_scan_truncated": comment_scan_truncated,
            })
            if comment_errors:
                previous.update({
                    "error_code": "comments_partial",
                    "error_message": "；".join(comment_errors[:3])[:240],
                    "comment_error_count": len(comment_errors),
                })
            else:
                previous.update({"error_code": "", "error_message": "", "comment_error_count": 0})
            if trigger_type == "manual_query":
                index.setdefault("queries", {}).setdefault(trigger_id, {})["last_scanned_at"] = now.isoformat()
            self._write_index(index)
            self.last_status[trigger_id] = dict(previous)
            return self.list_candidates(trigger_id)
        except Exception as exc:
            previous.update({"last_attempt_at": now.isoformat(), "status": "failed", "error_code": getattr(exc, "code", "request_failed"), "error_message": str(exc)[:240]})
            self._write_index(index)
            self.last_status[trigger_id] = dict(previous)
            return self.list_candidates(trigger_id)

    async def _make_candidate(self, trigger_type: str, trigger_id: str, game_id: str, subjects: list[str], query_text: str, post: BiliPost, image: BiliImage, source_type: str, *, preferred: bool, event: Any | None, parent_post: BiliPost | None = None, comment: BiliComment | None = None, preloaded_asset: ImageAsset | None = None, guide_intent: str = "综合攻略") -> GuideCandidate | None:
        origin_post = parent_post or post
        width, height = int(image.width or 0), int(image.height or 0)
        preview: ImageAsset | None = preloaded_asset
        failure: str | None = None
        if image.url and preview is None:
            try:
                preview = await asyncio.to_thread(self.media.download_image, image.url)
                width, height = preview.width, preview.height
            except Exception as exc:
                failure = str(exc)[:160]
        score, reasons = GuideScorer.score(origin_post, subjects, source_type=source_type, preferred=preferred, within_seven_days=self._within_seven_days(origin_post, event), width=width, height=height, trusted_comment=bool(comment and (comment.is_pinned or comment.is_uploader)))
        asset_hash = preview.sha256 if preview else hashlib.sha256((image.url or f"{origin_post.source_id}:{source_type}").encode()).hexdigest()
        phash = preview.perceptual_hash if preview else ""
        if self.is_excluded(game_id=game_id, asset_sha256=asset_hash, perceptual_hash=phash, source_type=source_type, source_id=origin_post.source_id, original_image_url=image.url or ""):
            return None
        candidate_id = hashlib.sha256(f"{trigger_id}:{asset_hash}:{origin_post.source_id}".encode()).hexdigest()
        thumbnail_path = str(self._ensure_thumbnail_path(preview.path, asset_hash)) if preview and preview.path else None
        return GuideCandidate(
            candidate_id,
            trigger_type,
            trigger_id,
            str(getattr(event, "dynamic_id", "") or trigger_id) if event and trigger_type == "calendar_event" else None,
            game_id,
            list(subjects),
            query_text,
            source_type,
            origin_post.source_id,
            origin_post.url,
            origin_post.uid,
            origin_post.author_name,
            origin_post.published_at,
            str(preview.path) if preview and preview.path else None,
            image.url or None,
            phash,
            score,
            reasons,
            "failed" if failure else "candidate",
            failure,
            _now(),
            asset_hash,
            width,
            height,
            thumbnail_path,
            guide_intent,
            str(subjects[0]).strip() if subjects else "",
            video_title=str(origin_post.title or "").strip(),
            updated_at=_now(),
        )

    @staticmethod
    def _within_seven_days(post: BiliPost, event: Any | None) -> bool:
        if not event:
            return False
        start = _dt((getattr(event, "ai_start", None) or getattr(event, "start_time", None)) if not isinstance(event, dict) else (event.get("ai_start") or event.get("start_time")))
        return bool(start and abs((post.published_at - start).days) <= 7)

    def _remember_creator(self, game_id: str, post: BiliPost, preferred: set[int], index: dict[str, Any]) -> None:
        if not post.uid:
            return
        key = f"{game_id}:{post.uid}"
        old = index.setdefault("creators", {}).get(key, {})
        creator = GuideCreatorPreference(game_id, int(post.uid), post.author_name, "preferred" if post.uid in preferred else old.get("status", "discovered"), _dt(old.get("confirmed_at")), int(old.get("successful_candidates", 0)), _now())
        index["creators"][key] = self._creator_to_dict(creator)

    def _ensure_thumbnail_path(self, source_path: Path | str, asset_sha256: str) -> Path | None:
        """Create a bounded WebP thumbnail, cropping the top of long guides."""
        if not asset_sha256 or not re.fullmatch(r"[0-9a-f]{64}", asset_sha256):
            return None
        source = Path(source_path)
        if not source.is_file():
            return None
        try:
            from PIL import Image
            thumbnail_dir = self.media.cache_root / "thumbnails"
            thumbnail_dir.mkdir(parents=True, exist_ok=True)
            target = thumbnail_dir / f"{asset_sha256}.webp"
            if target.exists():
                return target
            with Image.open(source) as opened:
                image = opened.convert("RGB")
                width, height = image.size
                if width and height / max(1, width) >= 3:
                    image = image.crop((0, 0, width, min(height, int(width * 1.5))))
                image.thumbnail((480, 360), Image.Resampling.LANCZOS)
                image.save(target, "WEBP", quality=80, method=6)
            return target
        except Exception:
            return None

    def ensure_thumbnail(self, candidate_id: str) -> str | None:
        index = self._read_index()
        value = index.get("candidates", {}).get(candidate_id)
        if not isinstance(value, dict):
            return None
        current = str(value.get("thumbnail_path") or "")
        if current and Path(current).is_file():
            return current
        source = value.get("local_preview_path")
        asset_sha = str(value.get("asset_sha256") or "")
        if not asset_sha and source:
            asset_sha = Path(str(source)).stem
        if not source or not asset_sha:
            return None
        thumbnail = self._ensure_thumbnail_path(source, asset_sha)
        if thumbnail:
            value["thumbnail_path"] = str(thumbnail)
            value["asset_sha256"] = asset_sha
            self._write_index(index)
            return str(thumbnail)
        return None

    async def backfill_video_titles(self, candidate_ids: Iterable[str], *, gateway: BiliContentGateway | None = None) -> int:
        """Fill titles for legacy candidates whose metadata predates video_title."""
        index = self._read_index()
        active_gateway = gateway or self.gateway or BiliContentGateway(
            request_concurrency=1,
            request_interval_ms=2000,
            credential=self._load_bili_credential(),
        )
        updated = 0
        for candidate_id in dict.fromkeys(str(item) for item in candidate_ids if str(item).strip()):
            value = index.get("candidates", {}).get(candidate_id)
            if not isinstance(value, dict) or str(value.get("video_title") or "").strip():
                continue
            source_id = str(value.get("source_id") or "").strip()
            bvid_match = re.search(r"BV[0-9A-Za-z]+", source_id) or re.search(r"BV[0-9A-Za-z]+", str(value.get("source_url") or ""))
            if not bvid_match:
                continue
            try:
                info = await active_gateway.fetch_video_info(bvid_match.group(0))
            except Exception:
                continue
            title = str(info.get("title") or "").strip()
            if title:
                value["video_title"] = re.sub(r"<[^>]*>", "", title)
                value["updated_at"] = _now().isoformat()
                updated += 1
        if updated:
            self._write_index(index)
        return updated

    def is_excluded(self, *, game_id: str, asset_sha256: str = "", perceptual_hash: str = "", source_type: str = "", source_id: str = "", original_image_url: str = "") -> bool:
        index = self._read_index()
        for record in index.get("exclusions", {}).values():
            if not isinstance(record, dict) or not record.get("active", True) or str(record.get("game_id")) != str(game_id):
                continue
            if asset_sha256 and record.get("asset_sha256") == asset_sha256:
                return True
            if perceptual_hash and record.get("perceptual_hash") and GuideMediaExtractor.perceptual_distance(perceptual_hash, str(record.get("perceptual_hash"))) <= 6:
                return True
            if not asset_sha256 and source_type and source_id and original_image_url and record.get("source_type") == source_type and record.get("source_id") == source_id and record.get("original_image_url") == original_image_url:
                return True
        return False

    def _merge_candidates(self, candidates: list[GuideCandidate], index: dict[str, Any]) -> None:
        """把本轮抓到的候选合并进索引，跨 trigger 按图片内容去重。

        过去去重只在同一 ``trigger_id`` 内生效，因此同一张图被手动搜索（
        manual_query）和日历卡池触发（calendar_event）分别抓到时，会在图库里
        变成两条内容完全相同的候选。现在按「同游戏 + 同图片内容」判重：
        ``asset_sha256`` 相同或感知哈希距离 ≤ 6 即视为同一张图，命中后把新
        trigger 记进 ``trigger_ids``，让两个入口都能看到这条候选。
        """
        stored = index.setdefault("candidates", {})
        for candidate in candidates:
            duplicate = self._find_duplicate_candidate(candidate, stored)
            if duplicate is not None:
                sources = duplicate.setdefault("source_evidence", [])
                if candidate.source_url and candidate.source_url not in sources:
                    sources.append(candidate.source_url)
                duplicate["score"] = max(float(duplicate.get("score", 0)), candidate.score)
                known_triggers = list(duplicate.get("trigger_ids", []) or [])
                if duplicate.get("trigger_id") and duplicate["trigger_id"] not in known_triggers:
                    known_triggers.append(str(duplicate["trigger_id"]))
                if candidate.trigger_id and candidate.trigger_id not in known_triggers:
                    known_triggers.append(candidate.trigger_id)
                duplicate["trigger_ids"] = known_triggers
                # 合并进来的对象可能是最初被标记 failed 的那条（例如另一入口
                # 下载失败），拿到新证据后恢复成 candidate，避免图库长期显示
                # 一个其实已经能用的图。
                if str(duplicate.get("status", "")) == "failed" and candidate.status == "candidate":
                    duplicate["status"] = "candidate"
                    duplicate["failure_reason"] = None
                continue
            record = self._candidate_to_dict(candidate)
            record["trigger_ids"] = list(dict.fromkeys(
                [value for value in [candidate.trigger_id, *candidate.trigger_ids] if value]
            ))
            stored[candidate.candidate_id] = record

    @staticmethod
    def _find_duplicate_candidate(candidate: GuideCandidate, stored: dict[str, Any]) -> dict[str, Any] | None:
        """在已存候选里找出与 ``candidate`` 指向同一张图的记录。

        判重维度（同一游戏内）：
        1. ``candidate_id`` 完全相同；
        2. ``asset_sha256`` 相同 —— 图片字节级一致，最强证据；
        3. 感知哈希距离 ≤ 6 —— 同一张图被重新压缩/裁剪后仍能识别；
        4. 都没有哈希时退化为「同 source_id + 同原始图片 URL」。
        """
        for existing in stored.values():
            if not isinstance(existing, dict):
                continue
            if str(existing.get("game_id", "")) != candidate.game_id:
                continue
            if existing.get("candidate_id") == candidate.candidate_id:
                return existing
            if candidate.asset_sha256 and existing.get("asset_sha256") == candidate.asset_sha256:
                return existing
            if (
                candidate.perceptual_hash
                and existing.get("perceptual_hash")
                and GuideMediaExtractor.perceptual_distance(candidate.perceptual_hash, str(existing["perceptual_hash"])) <= 6
            ):
                return existing
            if (
                not candidate.asset_sha256
                and not candidate.perceptual_hash
                and existing.get("source_id") == candidate.source_id
                and existing.get("original_image_url") == candidate.original_image_url
            ):
                return existing
        return None

    # ---- local operations --------------------------------------------
    def list_candidates(self, trigger_id: str | None = None, *, include_hidden: bool = False) -> list[GuideCandidate]:
        output: list[GuideCandidate] = []
        for value in self._read_index().get("candidates", {}).values():
            candidate = self._candidate_from_dict(value)
            # 跨 trigger 合并后，一条候选可能同时属于多个 trigger；
            # 任一 trigger 命中即应返回，否则另一个入口会看不到已抓到的图。
            if trigger_id and not _candidate_in_trigger(value, trigger_id):
                continue
            if not include_hidden and candidate.status == "hidden":
                continue
            output.append(candidate)
        status_rank = {"confirmed": 0, "candidate": 1, "failed": 2, "hidden": 3}
        output.sort(key=lambda item: (status_rank.get(item.status, 9), -item.score, -item.published_at.timestamp()))
        return output

    def list_library(self, *, game_id: str | None = None, statuses: set[str] | None = None, subject: str | None = None, include_hidden: bool = False) -> list[GuideCandidate]:
        normalized_subject = re.sub(r"\s+", "", str(subject or "")).lower()
        candidates = self.list_candidates(include_hidden=include_hidden)
        return [
            candidate for candidate in candidates
            if (not game_id or candidate.game_id == game_id)
            and (not statuses or candidate.status in statuses)
            and (not normalized_subject or normalized_subject in re.sub(r"\s+", "", candidate.primary_subject or "").lower() or any(normalized_subject in re.sub(r"\s+", "", item).lower() for item in candidate.subject_names))
        ]

    def list_subjects(self, game_id: str) -> list[str]:
        values: list[str] = []
        for candidate in self.list_candidates():
            if candidate.game_id != game_id:
                continue
            value = candidate.primary_subject or (candidate.subject_names[0] if candidate.subject_names else "")
            if value and value not in values:
                values.append(value)
        return values

    # ---- second-phase compatibility boundary ------------------------
    # These methods intentionally keep the future asset/topic model out of
    # the first-phase index.  Callers can start depending on the semantic API
    # now; the v3 migration can replace the implementations without another
    # GUI contract change.
    def list_assets(self, *, referenced_only: bool = True) -> list[dict[str, Any]]:
        return []

    def list_guide_items(self, *, game_id: str | None = None, topic_id: str | None = None, statuses: set[str] | None = None, author_uid: int | None = None, offset: int = 0, limit: int = 50) -> list[dict[str, Any]]:
        return []

    def assign_topics(self, guide_id: str, topic_ids: list[str]) -> bool:
        return False

    def move_to_game(self, guide_id: str, game_id: str) -> bool:
        return False

    def merge_topics(self, source_topic_id: str, target_topic_id: str) -> bool:
        return False

    def list_creators(self, game_id: str, status: str | None = None) -> list[dict[str, Any]]:
        values = []
        for raw in self._read_index().get("creators", {}).values():
            if not isinstance(raw, dict) or str(raw.get("game_id")) != str(game_id):
                continue
            if status and raw.get("status") != status:
                continue
            values.append(dict(raw))
        values.sort(key=lambda item: (-int(item.get("successful_candidates", 0) or 0), str(item.get("author_name", ""))))
        return values

    def suggest_preferred_creators(self, game_id: str) -> list[dict[str, Any]]:
        return [
            creator for creator in self.list_creators(game_id)
            if int(creator.get("successful_candidates", 0) or 0) >= 2 and creator.get("status") not in {"preferred", "blocked"}
        ]

    def list_query_history(self, *, game_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        values = [dict(value) for value in self._read_index().get("queries", {}).values() if isinstance(value, dict) and (not game_id or str(value.get("game_id")) == str(game_id))]
        values.sort(key=lambda item: str(item.get("last_scanned_at") or item.get("created_at") or ""), reverse=True)
        return values[: max(0, int(limit))]

    def list_excluded(self, game_id: str | None = None) -> list[GuideCandidate]:
        return [candidate for candidate in self.list_candidates(include_hidden=True) if candidate.status == "hidden" and (not game_id or candidate.game_id == game_id)]

    def get_candidate(self, candidate_id: str) -> GuideCandidate | None:
        value = self._read_index().get("candidates", {}).get(candidate_id)
        return self._candidate_from_dict(value) if isinstance(value, dict) else None

    def _append_review_event(self, index: dict[str, Any], candidate: GuideCandidate, action: str, reason: str | None = None) -> None:
        event_id = hashlib.sha256(f"{candidate.candidate_id}:{action}:{_now().isoformat()}".encode()).hexdigest()[:32]
        index.setdefault("review_events", []).append({
            "event_id": event_id,
            "candidate_id": candidate.candidate_id,
            "game_id": candidate.game_id,
            "author_uid": candidate.author_uid,
            "action": action,
            "reason": reason,
            "created_at": _now().isoformat(),
        })
        index["review_events"] = index["review_events"][-5000:]

    def _adjust_creator_success(self, index: dict[str, Any], candidate: GuideCandidate, delta: int) -> None:
        key = f"{candidate.game_id}:{candidate.author_uid}"
        value = index.setdefault("creators", {}).setdefault(key, {
            "game_id": candidate.game_id,
            "uid": candidate.author_uid,
            "author_name": candidate.author_name,
            "status": "discovered",
            "confirmed_at": None,
            "successful_candidates": 0,
            "last_scanned_at": None,
        })
        value["successful_candidates"] = max(0, int(value.get("successful_candidates", 0) or 0) + delta)

    def _review_candidate(self, candidate_id: str, status: str, *, reason: str | None = None, action: str = "confirm") -> bool:
        index = self._read_index()
        value = index.get("candidates", {}).get(candidate_id)
        if not isinstance(value, dict):
            return False
        candidate = self._candidate_from_dict(value)
        if status == "confirmed" and candidate.status != "confirmed":
            if not candidate.confirmed_counted:
                self._adjust_creator_success(index, candidate, 1)
                value["confirmed_counted"] = True
        elif status != "confirmed" and candidate.status == "confirmed" and candidate.confirmed_counted:
            self._adjust_creator_success(index, candidate, -1)
            value["confirmed_counted"] = False
        value["status"] = status
        value["reviewed_at"] = _now().isoformat()
        value["reviewed_by"] = "local_user"
        value["updated_at"] = _now().isoformat()
        if status == "hidden":
            value["hidden_reason"] = reason or "其他"
            asset_sha = str(value.get("asset_sha256") or Path(str(value.get("local_preview_path") or "")).stem)
            exclusion_key = hashlib.sha256(f"game:{candidate.game_id}:{asset_sha or candidate.candidate_id}".encode()).hexdigest()
            index.setdefault("exclusions", {})[exclusion_key] = {
                "exclusion_id": exclusion_key,
                "scope": "game",
                "game_id": candidate.game_id,
                "candidate_id": candidate.candidate_id,
                "asset_sha256": asset_sha,
                "perceptual_hash": candidate.perceptual_hash,
                "source_type": candidate.source_type,
                "source_id": candidate.source_id,
                "original_image_url": candidate.original_image_url or "",
                "reason": reason or "其他",
                "created_at": _now().isoformat(),
                "active": True,
            }
        elif status != "hidden":
            value["hidden_reason"] = None
            for record in index.get("exclusions", {}).values():
                if isinstance(record, dict) and record.get("candidate_id") == candidate.candidate_id:
                    record["active"] = False
        self._append_review_event(index, candidate, action, reason)
        self._write_index(index)
        return True

    def confirm_candidate(self, candidate_id: str) -> bool:
        return self._review_candidate(candidate_id, "confirmed", action="confirm")

    def unconfirm_candidate(self, candidate_id: str) -> bool:
        return self._review_candidate(candidate_id, "candidate", action="unconfirm")

    def hide_candidate(self, candidate_id: str, reason: str = "其他") -> bool:
        return self._review_candidate(candidate_id, "hidden", reason=reason, action="hide")

    def restore_candidate(self, candidate_id: str) -> bool:
        return self._review_candidate(candidate_id, "candidate", action="restore")

    def set_candidate_status(self, candidate_id: str, status: str) -> bool:
        if status not in {"candidate", "confirmed", "hidden", "failed"}:
            raise ValueError(status)
        if status == "confirmed":
            return self.confirm_candidate(candidate_id)
        if status == "hidden":
            return self.hide_candidate(candidate_id)
        if status == "candidate":
            return self.restore_candidate(candidate_id)
        index = self._read_index()
        value = index.get("candidates", {}).get(candidate_id)
        if not value:
            return False
        value["status"] = status
        value["updated_at"] = _now().isoformat()
        self._write_index(index)
        return True

    def set_creator_status(self, game_id: str, uid: int, status: str, author_name: str = "") -> bool:
        if status not in {"discovered", "preferred", "blocked"}:
            raise ValueError(status)
        config = self._module_config()
        entry = config["games"].setdefault(game_id, {"enabled": True, "game_aliases": [], "guide_keywords": list(DEFAULT_GUIDE_KEYWORDS)})
        preferred = {int(item) for item in entry.get("preferred_creators", []) if str(item).isdigit()}
        blocked = {int(item) for item in entry.get("blocked_creators", []) if str(item).isdigit()}
        preferred.discard(int(uid))
        blocked.discard(int(uid))
        if status == "preferred":
            preferred.add(int(uid))
        elif status == "blocked":
            blocked.add(int(uid))
        entry["preferred_creators"] = sorted(preferred)
        entry["blocked_creators"] = sorted(blocked)
        self._save_module_config(config)
        index = self._read_index()
        creator = GuideCreatorPreference(game_id, int(uid), author_name, status, _now() if status == "preferred" else None, int(index.get("creators", {}).get(f"{game_id}:{uid}", {}).get("successful_candidates", 0)), _now())
        index.setdefault("creators", {})[f"{game_id}:{uid}"] = self._creator_to_dict(creator)
        self._write_index(index)
        return True

    def clear_cache(self, *, all_results: bool = False) -> list[Path]:
        index = self._read_index()
        paths = [
            str(path)
            for item in index.get("candidates", {}).values()
            for path in (item.get("local_preview_path"), item.get("thumbnail_path"))
            if path
        ]
        keep = {Path(item.get("local_preview_path")).name.split(".", 1)[0] for item in index.get("candidates", {}).values() if item.get("status") == "confirmed" and item.get("local_preview_path")}
        removed = self.media.cleanup(indexed_paths=paths, max_mb=0 if all_results else self._module_config()["global"].get("cache_max_mb", 512), keep_hashes=set() if all_results else keep)
        if all_results:
            for item in index.get("candidates", {}).values():
                item["local_preview_path"] = None
                item["thumbnail_path"] = None
                if item.get("status") != "confirmed":
                    item["status"] = "failed"
                    item["failure_reason"] = "本地缓存已清理"
            self._write_index(index)
        return removed

    def clear_subject_cache(self, game_id: str, subject: str) -> list[Path]:
        """Remove one game's local guide cache so the next search is fresh.

        This removes matching candidate metadata as well as unshared preview
        files.  Confirmed items are intentionally removed too because this is
        an explicit subject-level reset, not routine cache trimming.
        """
        normalized_subject = re.sub(r"\s+", "", str(subject or "")).lower()
        if not normalized_subject:
            return []
        index = self._read_index()
        candidates = index.setdefault("candidates", {})
        removed_ids: set[str] = set()
        removed_paths: set[str] = set()
        removed_trigger_ids: set[str] = set()
        retained_paths: set[str] = set()

        def matches(value: dict[str, Any]) -> bool:
            if str(value.get("game_id", "")) != str(game_id):
                return False
            values = [value.get("primary_subject", ""), value.get("query_text", "")]
            values.extend(value.get("subject_names", []) if isinstance(value.get("subject_names"), list) else [])
            haystack = "".join(re.sub(r"\s+", "", str(item or "")).lower() for item in values)
            return normalized_subject in haystack

        for candidate_id, value in list(candidates.items()):
            if not isinstance(value, dict):
                continue
            paths = [value.get("local_preview_path"), value.get("thumbnail_path")]
            if matches(value):
                removed_ids.add(str(candidate_id))
                if value.get("trigger_id"):
                    removed_trigger_ids.add(str(value.get("trigger_id")))
                removed_paths.update(str(path) for path in paths if path)
            else:
                retained_paths.update(str(path) for path in paths if path)

        candidates = {key: value for key, value in candidates.items() if str(key) not in removed_ids}
        index["candidates"] = candidates
        index["review_events"] = [
            event for event in index.get("review_events", [])
            if not isinstance(event, dict) or str(event.get("candidate_id", "")) not in removed_ids
        ]
        index["exclusions"] = {
            key: value for key, value in index.get("exclusions", {}).items()
            if not isinstance(value, dict) or str(value.get("candidate_id", "")) not in removed_ids
        }
        # Drop stale manual-query history and queued jobs for this subject;
        # other games and subjects remain untouched.
        for query_id, value in list(index.get("queries", {}).items()):
            if not isinstance(value, dict) or str(value.get("game_id", "")) != str(game_id):
                continue
            query_value = re.sub(r"\s+", "", str(value.get("subject_query", ""))).lower()
            if normalized_subject in query_value:
                removed_trigger_ids.add(str(query_id))
                index["queries"].pop(query_id, None)
        for trigger_id in removed_trigger_ids:
            index.get("triggers", {}).pop(trigger_id, None)
        index["queue"] = [
            item for item in index.get("queue", [])
            if not isinstance(item, dict) or str(item.get("trigger_id", "")) not in removed_trigger_ids
        ]
        self._write_index(index)

        cache_root = self.media.cache_root.resolve()
        removed: list[Path] = []
        for raw_path in sorted(removed_paths):
            if raw_path in retained_paths:
                continue
            path = Path(raw_path)
            try:
                resolved = path.resolve()
                resolved.relative_to(cache_root)
            except (OSError, ValueError):
                continue
            if resolved.is_file():
                try:
                    resolved.unlink()
                    removed.append(resolved)
                except OSError:
                    continue
        return removed

    def enqueue(self, trigger_type: str, trigger_id: str, **payload: Any) -> bool:
        index = self._read_index()
        queue = index.setdefault("queue", [])
        if any(item.get("trigger_id") == trigger_id for item in queue if isinstance(item, dict)):
            return False
        queue.append({"trigger_type": trigger_type, "trigger_id": trigger_id, **payload})
        self._write_index(index)
        return True

    async def run_queue(self, *, gateway: BiliContentGateway | None = None) -> dict[str, list[GuideCandidate]]:
        """Process persisted guide jobs without touching code-module state."""
        index = self._read_index()
        pending = list(index.get("queue", []))
        index["queue"] = []
        self._write_index(index)
        output: dict[str, list[GuideCandidate]] = {}
        remaining: list[dict[str, Any]] = []
        for item in pending:
            if not isinstance(item, dict):
                continue
            trigger_type = item.get("trigger_type")
            try:
                if trigger_type == "calendar_event" and isinstance(item.get("event_snapshot"), dict):
                    output[str(item.get("trigger_id"))] = await self.discover_for_event(item["event_snapshot"], gateway=gateway, force_refresh=True)
                elif trigger_type == "manual_query":
                    query = index.get("queries", {}).get(str(item.get("trigger_id")), {})
                    output[str(item.get("trigger_id"))] = await self.discover_manual(str(query.get("game_id", "")), str(query.get("subject_query", "")), str(query.get("guide_intent", "综合攻略")), subject_kind=str(query.get("subject_kind", "character")), gateway=gateway, force_refresh=True)
                else:
                    remaining.append(item)
            except Exception as exc:
                self.last_status[str(item.get("trigger_id", ""))] = {"status": "failed", "error_code": "queue_failed", "error_message": str(exc)[:240]}
                remaining.append(item)
        if remaining:
            index["queue"].extend(remaining)
        self._write_index(index)
        return output

    # ---- serialization -----------------------------------------------
    @staticmethod
    def _candidate_to_dict(candidate: GuideCandidate) -> dict[str, Any]:
        value = asdict(candidate)
        value["published_at"] = candidate.published_at.isoformat()
        value["fetched_at"] = candidate.fetched_at.isoformat()
        value["reviewed_at"] = candidate.reviewed_at.isoformat() if candidate.reviewed_at else None
        value["updated_at"] = candidate.updated_at.isoformat()
        return value

    @staticmethod
    def _candidate_from_dict(value: dict[str, Any]) -> GuideCandidate:
        # trigger_ids 是跨 trigger 去重后新增的字段；旧索引没有它，退化成
        # 只含主 trigger_id 的单元素列表，保持向后兼容。
        known_triggers = [str(item) for item in (value.get("trigger_ids") or []) if str(item).strip()]
        primary_trigger = str(value.get("trigger_id", "") or "")
        if not known_triggers and primary_trigger:
            known_triggers = [primary_trigger]
        return GuideCandidate(
            candidate_id=str(value.get("candidate_id", "")),
            trigger_type=str(value.get("trigger_type", "")),
            trigger_id=str(value.get("trigger_id", "")),
            event_id=value.get("event_id"),
            game_id=str(value.get("game_id", "")),
            subject_names=list(value.get("subject_names", [])),
            query_text=str(value.get("query_text", "")),
            source_type=str(value.get("source_type", "")),
            source_id=str(value.get("source_id", "")),
            source_url=str(value.get("source_url", "")),
            author_uid=int(value.get("author_uid", 0) or 0),
            author_name=str(value.get("author_name", "")),
            published_at=_dt(value.get("published_at")) or datetime.fromtimestamp(0),
            local_preview_path=value.get("local_preview_path"),
            original_image_url=value.get("original_image_url"),
            perceptual_hash=str(value.get("perceptual_hash", "")),
            score=float(value.get("score", 0) or 0),
            match_reasons=list(value.get("match_reasons", [])),
            status=str(value.get("status", "candidate")),
            failure_reason=value.get("failure_reason"),
            fetched_at=_dt(value.get("fetched_at")) or _now(),
            asset_sha256=str(value.get("asset_sha256", "")),
            image_width=int(value.get("image_width", 0) or 0),
            image_height=int(value.get("image_height", 0) or 0),
            thumbnail_path=value.get("thumbnail_path"),
            guide_intent=str(value.get("guide_intent", "综合攻略")),
            primary_subject=str(value.get("primary_subject", "")),
            video_title=str(value.get("video_title", "")),
            reviewed_at=_dt(value.get("reviewed_at")),
            reviewed_by=value.get("reviewed_by"),
            hidden_reason=value.get("hidden_reason"),
            confirmed_counted=bool(value.get("confirmed_counted", False)),
            updated_at=_dt(value.get("updated_at")) or _now(),
            trigger_ids=known_triggers,
        )

    @staticmethod
    def _creator_to_dict(value: GuideCreatorPreference) -> dict[str, Any]:
        data = asdict(value)
        for key in ("confirmed_at", "last_scanned_at"):
            if data[key] is not None:
                data[key] = data[key].isoformat()
        return data


class GuideDiscoveryQueue:
    """Thin queue facade kept separate from the code discovery queue."""

    def __init__(self, service: GuideDiscoveryService) -> None:
        self.service = service

    def enqueue_event(self, event_id: str) -> bool:
        return self.service.enqueue("calendar_event", event_id)

    def enqueue_manual(self, query_id: str) -> bool:
        return self.service.enqueue("manual_query", query_id)


GuideCandidateStore = GuideDiscoveryService
GuideProfileReconciler = GuideDiscoveryService
