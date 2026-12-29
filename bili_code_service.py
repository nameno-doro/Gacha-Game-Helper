"""Bilibili redemption-code discovery with isolated, durable state."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from bili_content_gateway import BiliComment, BiliPost, BiliContentGateway
from config_service import ConfigService, DEFAULT_BILI_CODES
from credential_store import CredentialStore


CODE_KEYWORDS = ("兑换码", "礼包码", "cdk", "前瞻兑换")
CODE_CONTEXT_KEYWORDS = ("兑换码", "礼包码", "cdk", "序列号", "激活码", "福利码", "前瞻兑换")
LEGACY_CODE_KEYWORDS = ("兑换码", "礼包码", "cdk", "序列号", "激活码", "福利码", "前瞻兑换")
REWARD_KEYWORDS = ("奖励", "礼包", "星声", "原石", "抽卡", "体力", "资源", "道具")
COMMON_NON_CODES = {
    "CODE", "CDK", "URL", "HTTPS", "HTTP", "BILIBILI", "VIDEO", "LIVE", "GIFT",
    "REDEEM", "REWARD", "COPY", "NONE", "NULL", "TEST", "UPDATE", "VERSION",
    "CLASS", "KEYWORD", "STRONG",
}
TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z0-9](?:[A-Za-z0-9-]{2,30}[A-Za-z0-9])?)(?![A-Za-z0-9])")
# URL 片段定位：从协议头/域名起点一直吃到空白为止。
# 用 span 而不是「命中点前 N 个字符」窗口，是因为分享文案常用「删汉字」这类
# 混淆手法插入中文（https://pan.删汉字baidu.com/s/删汉字1f91hPL1q2Fnr），
# 窗口看不到协议头导致 URL 内部片段被当成兑换码抓进库。
URL_SPAN_RE = re.compile(r"(?:https?://|www\.)\S+", re.I)
# 「提取码: xxxx」「密码：xxxx」这类网盘口令，紧跟在标记后的 token 不是兑换码。
EXTRACTION_KEY_RE = re.compile(r"(?:提取码|提取密码|密码|访问码|pwd|password)\s*[:：=]?\s*$", re.I)
SEARCH_CANDIDATE_MIN_CONFIDENCE = 0.30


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


@dataclass
class Evidence:
    source_type: str = ""
    source_id: str = ""
    source_url: str = ""
    author_uid: int = 0
    author_name: str = ""
    excerpt: str = ""
    is_official: bool = False
    is_pinned: bool = False
    is_uploader: bool = False
    rpid: str = ""
    seen_at: datetime = field(default_factory=_now)
    published_at: datetime | None = None


@dataclass
class RedemptionCode:
    record_id: str
    game_id: str
    code: str
    normalized_code: str
    status: str = "candidate"
    confidence: float = 0.0
    valid_from: datetime | None = None
    expires_at: datetime | None = None
    reward_text: str | None = None
    evidence: list[Evidence] = field(default_factory=list)
    first_seen_at: datetime = field(default_factory=_now)
    last_seen_at: datetime = field(default_factory=_now)
    copied_at: datetime | None = None
    excluded_at: datetime | None = None
    manually_edited: bool = False


@dataclass
class CodeFinding:
    code: str
    confidence: float
    evidence: Evidence
    valid_from: datetime | None = None
    expires_at: datetime | None = None
    reward_text: str | None = None
    ordinary_comment: bool = False


def normalize_code(value: str) -> str:
    return re.sub(r"\s+", "", str(value or "").strip(" \t\r\n，。,.、;；:：()（）[]【】{}<>《》\"'`" )).upper()


def _inside_url_span(text: str, start: int, end: int) -> bool:
    """判断 [start, end) 这段 token 是否落在某个 URL 内部。

    与旧实现「看命中点前 24 个字符里有没有 http」不同，这里先定位整段 URL
    的边界再判断包含关系。原因：分享文案常用「删汉字」等混淆手段插中文
    （``https://pan.删汉字baidu.com/s/删汉字1f91hPL1q2Fnr``），token 距离协议头
    可能超过 24 字符，窗口判定会漏；而 span 判定与距离无关。
    """
    for match in URL_SPAN_RE.finditer(text):
        if match.start() <= start and end <= match.end():
            return True
        # token 出现在 URL 之后就不用再往后找了。
        if match.start() > end:
            break
    return False


def _is_excluded_token(token: str, text: str, start: int, end: int, *, explicit_context: bool) -> bool:
    normalized = token.upper()
    if normalized in COMMON_NON_CODES:
        return True
    before = text[max(0, start - 24):start]
    after = text[end:end + 24]
    around = before + after
    if "#" in before and "#" in after:
        return True
    # URL 内部片段：域名、路径、查询参数一律不是兑换码。
    if _inside_url_span(text, start, end):
        return True
    # 网盘分享的「提取码: xxxx」：标记紧跟在该 token 之前。
    if EXTRACTION_KEY_RE.search(before):
        return True
    if re.match(r"BV[0-9A-Z]{8,}$", normalized):
        return True
    if re.fullmatch(r"\d+", normalized):
        if not explicit_context:
            return True
        if re.search(r"(?:19|20)\d{2}[年/.-]\d{1,2}[月/.-]\d{1,2}", around):
            return True
    if re.fullmatch(r"\d+(?:[.]\d+){1,3}", normalized):
        return True
    if re.fullmatch(r"\d{4,8}", normalized) and re.search(r"(?:版本|日期|时间|UID|ID|账号|编号)", around, re.I):
        return True
    if len(normalized) < 4 or len(normalized) > 32:
        return True
    if not re.search(r"[A-Z]", normalized):
        return True
    # Plain prose is not a code unless there is code context or a digit.  This
    # keeps English words in video descriptions from becoming candidates.
    if not explicit_context and not re.search(r"\d", normalized):
        return True
    return False


def parse_expiry(text: str, now: datetime | None = None) -> datetime | None:
    """Parse conservative absolute expiry language; unknown dates stay None."""
    if re.search(r"永久有效|长期有效|无期限", text or ""):
        return None


def parse_valid_from(text: str, now: datetime | None = None) -> datetime | None:
    current = now or _now()
    match = re.search(
        r"(?:生效时间?|开始兑换|兑换开始|有效期自)\s*"
        r"(?:(?P<year>20\d{2})\s*[年./-])?(?P<month>\d{1,2})\s*[月./-]\s*(?P<day>\d{1,2})\s*(?:日|号)?"
        r"(?:\s*(?P<hour>\d{1,2})(?:[:：时点](?P<minute>\d{1,2}))?)?",
        text or "",
        re.I,
    )
    if not match:
        return None
    try:
        return datetime(int(match.group("year") or current.year), int(match.group("month")), int(match.group("day")), int(match.group("hour") or 0), int(match.group("minute") or 0))
    except (TypeError, ValueError):
        return None
    current = now or _now()
    match = re.search(
        r"(?:有效期至|有效至|截止(?:时间)?|兑换截止|截止日期|截至)\s*"
        r"(?:(?P<year>20\d{2})\s*[年./-])?(?P<month>\d{1,2})\s*[月./-]\s*(?P<day>\d{1,2})\s*(?:日|号)?"
        r"(?:\s*(?P<hour>\d{1,2})(?:[:：时点](?P<minute>\d{1,2}))?)?",
        text or "",
        re.I,
    )
    if not match:
        match = re.search(r"(?P<year>20\d{2})-(?P<month>\d{1,2})-(?P<day>\d{1,2})", text or "")
    if not match:
        return None
    try:
        year = int(match.group("year") or current.year)
        month = int(match.group("month"))
        day = int(match.group("day"))
        hour = int(match.groupdict().get("hour") or 23)
        minute = int(match.groupdict().get("minute") or (59 if hour == 23 else 0))
        return datetime(year, month, day, hour, minute, 59)
    except (TypeError, ValueError):
        return None


def extract_codes(text: str, *, explicit_context: bool | None = None) -> list[str]:
    """Extract normalized code strings from text using context-aware rules."""
    text = str(text or "")
    if not text:
        return []
    if explicit_context is None:
        explicit_context = bool(re.search("|".join(map(re.escape, CODE_CONTEXT_KEYWORDS)), text, re.I))
    output: list[str] = []
    for match in TOKEN_RE.finditer(text):
        token = normalize_code(match.group(1))
        if _is_excluded_token(token, text, match.start(1), match.end(1), explicit_context=bool(explicit_context)):
            continue
        if token not in output:
            output.append(token)
    return output


class CodeExtractor:
    """Public extraction facade used by tests and the service."""

    @staticmethod
    def extract(text: str, **kwargs: Any) -> list[str]:
        return extract_codes(text, **kwargs)

    @staticmethod
    def parse_expiry(text: str, now: datetime | None = None) -> datetime | None:
        return parse_expiry(text, now)

    @staticmethod
    def parse_valid_from(text: str, now: datetime | None = None) -> datetime | None:
        return parse_valid_from(text, now)

    @classmethod
    def findings_for_text(
        cls,
        text: str,
        *,
        evidence: Evidence,
        official: bool = False,
        is_pinned: bool = False,
        is_uploader: bool = False,
        ordinary_comment: bool = False,
        ai_reviewer: "CodeAiReviewer | None" = None,
    ) -> list[CodeFinding]:
        """从一段文本里提取候选码并算置信度。

        Args:
            text: 待分析的帖子/评论原文。
            evidence: 来源证据（会被附加到每条 finding 上）。
            official: 是否来自官方账号。
            is_pinned: 是否置顶。
            is_uploader: 是否 UP 主本人。
            ordinary_comment: 是否普通（非置顶/非 UP）评论。
            ai_reviewer: 可选的 AI 复核器；传入后先由正则提取，再交 AI 剔除
                单词、URL 片段等误报。为 None 或 AI 不可用时退化为纯正则。
        """
        text = str(text or "")
        explicit = bool(re.search("|".join(map(re.escape, CODE_CONTEXT_KEYWORDS)), text, re.I))
        values = extract_codes(text, explicit_context=explicit)
        if ai_reviewer is not None and values:
            # 正则先收紧，再让 AI 复核；AI 只做删减，不会凭空新增候选。
            values = ai_reviewer.review(text, values)
        expiry = parse_expiry(text)
        valid_from = parse_valid_from(text)
        reward = next((line.strip()[:160] for line in text.splitlines() if any(key in line for key in REWARD_KEYWORDS)), None)
        findings: list[CodeFinding] = []
        for code in values:
            confidence = 0.30 if explicit else 0.05
            if official:
                confidence += 0.20
            if is_pinned:
                confidence += 0.25
            if is_uploader:
                confidence += 0.15
            if expiry or reward:
                confidence += 0.10
            if ordinary_comment:
                confidence = min(confidence, 0.55)
            finding_evidence = Evidence(**asdict(evidence))
            finding_evidence.is_official = official
            finding_evidence.is_pinned = is_pinned
            finding_evidence.is_uploader = is_uploader
            findings.append(CodeFinding(code, min(1.0, confidence), finding_evidence, valid_from, expiry, reward, ordinary_comment))
        return findings


class CodeAiReviewer:
    """用 AI 复核正则提取出的候选码，剔除单词/URL 片段等误报。

    正则判定「长得像不像」，无法区分纯字母英文单词（``GTA6``、``AK12``、
    ``DOGE``）与真正的兑换码。这里把原文 + 候选交给 ``ai_analyzer`` 复核。

    设计要点：
    - **缓存**：按「候选码 + 原文指纹」缓存判定结果，同一批文本不会重复计费；
    - **降级**：AI 关闭、未配置 key 或调用失败时，原样返回正则结果，
      不让 AI 成为扫描链路的单点故障；
    - **保守**：AI 只会「删」不会「加」——回复里的码必须出现在候选列表中，
      防止模型幻觉凭空造出兑换码。
    """

    def __init__(self, base_dir: Path | str | None = None, review_fn: Any | None = None, *, max_calls_per_run: int = 12) -> None:
        self.base_dir = Path(base_dir or Path(__file__).resolve().parent)
        self.cache_path = self.base_dir / "data" / "bili_codes" / "ai_review.json"
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.review_fn = review_fn
        # 单次扫描的 AI 调用预算：一次扫描可能解析出上百段文本，
        # 无上限会烧掉大量 token 且拖慢扫描。
        self.max_calls_per_run = max(0, int(max_calls_per_run))
        self._calls_this_run = 0

    def reset_budget(self) -> None:
        """开始新一次扫描时重置 AI 调用预算。"""
        self._calls_this_run = 0

    def _call_review(self, text: str, candidates: list[str]) -> str:
        """调用 AI 复核；未注入 review_fn 时按需导入 ai_analyzer。"""
        if self.review_fn is not None:
            return str(self.review_fn(text, candidates) or "")
        try:
            import ai_analyzer
            return str(ai_analyzer.review_redemption_codes(text, candidates) or "")
        except Exception:
            return ""

    @staticmethod
    def _text_key(text: str, codes: list[str]) -> str:
        """缓存键：原文 + 候选列表一起指纹。

        只按原文指纹会出问题——正则规则收紧后同一段文字提取出的候选会变，
        命中旧缓存就会拿到与实际候选不匹配的结论（漏码或错删）。
        """
        joined = "|".join(sorted(str(code).upper() for code in codes))
        return hashlib.sha256(f"{text}\n{joined}".encode("utf-8")).hexdigest()[:32]

    def _read_cache(self) -> dict[str, Any]:
        if not self.cache_path.exists():
            return {}
        try:
            value = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _write_cache(self, value: dict[str, Any]) -> None:
        with self._lock:
            # 缓存只保留最近的条目，避免无限增长。
            if len(value) > 4000:
                for key in list(value)[: len(value) - 4000]:
                    value.pop(key, None)
            ConfigService._atomic_json_write(self.cache_path, value)

    def review(self, text: str, codes: list[str]) -> list[str]:
        """复核一批候选码，返回保留下来的码。

        Args:
            text: 候选码来源原文（用于给 AI 提供上下文）。
            codes: 正则（已收紧）提取出的候选码。

        Returns:
            保留下来的码列表。AI 不可用时原样返回 ``codes``。
        """
        if not codes:
            return []
        key = self._text_key(text, codes)
        cache = self._read_cache()
        cached = cache.get(key)
        if isinstance(cached, dict) and isinstance(cached.get("kept"), list):
            allowed = {str(item) for item in cached["kept"]}
            return [code for code in codes if code in allowed]
        # 预算用尽时不再调用 AI，直接沿用正则结果（未复核不等于否定）。
        if self._calls_this_run >= self.max_calls_per_run:
            return list(codes)
        self._calls_this_run += 1
        reply = self._call_review(text, codes).strip()
        kept = self._parse_reply(reply, codes)
        if kept is None:
            # AI 不可用/回复无法解析：降级为纯正则结果，不缓存失败结论。
            return list(codes)
        cache[key] = {"kept": kept, "reviewed_at": _now().isoformat()}
        self._write_cache(cache)
        # AI 只做删除：候选中未被 AI 认领的都剔除。
        allowed = {code for code in kept}
        return [code for code in codes if code in allowed]

    @staticmethod
    def _parse_reply(reply: str, codes: list[str]) -> list[str] | None:
        """解析 AI 回复为码列表；无法解析时返回 None（表示降级）。

        模型偶尔会裹上 Markdown 代码块或多余说明，因此先从回复里提取第一个
        JSON 数组；提取失败就退回「逐词匹配候选」的宽松解析。

        重要：``[]``（明确的「没有兑换码」）与「回复无法解析」必须区分开。
        前者是有效判定，应删掉全部候选；后者说明 AI 输出无效（例如复述了
        无关文本、被截断），此时必须返回 None 让调用方降级为纯正则结果，
        否则一次无效回复会把整批真码全部丢掉。
        """
        text = str(reply or "").strip()
        if not text:
            return None
        candidates = {code.upper() for code in codes}
        # 优先解析 JSON 数组（提示词要求的标准输出）。
        start = text.find("[")
        end = text.rfind("]")
        if 0 <= start < end:
            try:
                values = json.loads(text[start:end + 1])
            except (ValueError, TypeError):
                values = None
            if isinstance(values, list):
                kept = [
                    str(item).strip().upper() for item in values
                    if str(item).strip().upper() in candidates
                ]
                return list(dict.fromkeys(kept))
        # 退路：逐词比对，只要模型复述了候选就算保留。
        found = re.findall(r"[A-Za-z0-9][A-Za-z0-9-]{2,30}", text)
        kept = [item.upper() for item in found if item.upper() in candidates]
        if not kept:
            # 既没有 JSON 数组、也没提到任何候选 → 输出无法解读，交给调用方降级。
            return None
        return list(dict.fromkeys(kept))


class BiliCodeService:
    """Independent code configuration, index, scan and local usage state."""

    def __init__(self, base_dir: Path | str | None = None, gateway: BiliContentGateway | None = None, ai_reviewer: "CodeAiReviewer | None" = None) -> None:
        self.base_dir = Path(base_dir or Path(__file__).resolve().parent)
        self.config = ConfigService(self.base_dir)
        self.gateway = gateway
        self.index_path = self.base_dir / "data" / "bili_codes" / "index.json"
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.last_status: dict[str, Any] = {}
        # AI 复核器：默认按需创建，可注入替身便于测试。AI 未启用时它会
        # 自动降级为纯正则结果，扫描链路不依赖 AI 可用性。
        self.ai_reviewer = ai_reviewer if ai_reviewer is not None else CodeAiReviewer(self.base_dir)

    # ---- configuration and index -------------------------------------
    def _module_config(self) -> dict[str, Any]:
        value = self.config.load_all().get("bili_codes", {})
        result = json.loads(json.dumps(DEFAULT_BILI_CODES))
        if isinstance(value, dict):
            for key, item in value.items():
                if key not in {"global", "games"}:
                    result[key] = item
            if isinstance(value.get("global"), dict):
                result["global"].update(value["global"])
            if isinstance(value.get("games"), dict):
                result["games"].update(value["games"])
        # Existing installations may still carry the pre-risk-control values.
        # Keep the setting visible and self-heal it when the module next saves
        # its reconciled configuration.
        global_config = result.setdefault("global", {})
        global_config["request_concurrency"] = 1
        try:
            global_config["request_interval_ms"] = max(2000, int(global_config.get("request_interval_ms", 2000)))
        except (TypeError, ValueError):
            global_config["request_interval_ms"] = 2000
        try:
            global_config["comment_post_limit"] = min(50, max(0, int(global_config.get("comment_post_limit", 5))))
        except (TypeError, ValueError):
            global_config["comment_post_limit"] = 5
        try:
            global_config["search_page_limit"] = min(3, max(1, int(global_config.get("search_page_limit", 1))))
        except (TypeError, ValueError):
            global_config["search_page_limit"] = 1
        global_config["lookback_days"] = 14
        global_config["retention_days"] = 14
        return result

    @staticmethod
    def _load_bili_credential() -> Any | None:
        """Build an optional SDK credential from separately stored cookie fields.

        The legacy ``bili_cookie`` secret remains supported so existing users
        do not lose their login state when the settings UI is upgraded.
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

        # Backward compatibility for the previous single-field UI.
        try:
            raw_cookie = str(store.get_secret("bili_cookie") or "").strip()
        except Exception:
            raw_cookie = ""
        if raw_cookie:
            for part in raw_cookie.split(";"):
                part = part.strip()
                if "=" not in part:
                    continue
                key, value = part.split("=", 1)
                key, value = key.strip(), value.strip()
                if key and value:
                    cookies.setdefault(key, value)
            if "=" not in raw_cookie:
                cookies.setdefault("SESSDATA", raw_cookie)

        if not any(key in cookies for key in ("SESSDATA", "bili_jct")):
            return None
        try:
            from bilibili_api import Credential
            return Credential.from_cookies(cookies)
        except Exception:
            return None

    def _save_module_config(self, value: dict[str, Any]) -> None:
        report = self.config.save_section("bili_codes", value)
        if not report.is_healthy:
            raise ValueError("；".join(item.message for item in report.issues if item.severity == "error"))

    def _read_index(self) -> dict[str, Any]:
        if not self.index_path.exists():
            return {"schema_version": 1, "publication_date_schema": 1, "records": {}, "games": {}, "queue": [], "seen_sources": {}}
        try:
            value = json.loads(self.index_path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                return {"schema_version": 1, "publication_date_schema": 1, "records": {}, "games": {}, "queue": [], "seen_sources": {}}
            for status in value.get("games", {}).values():
                if not isinstance(status, dict):
                    continue
                message = str(status.get("error_message", ""))
                if "412" in message or "<html" in message.lower() or "风控" in message:
                    status["error_message"] = "B 站安全风控或访问频率限制"
                elif "connect" in message.lower() or "连接" in message:
                    status["error_message"] = "无法连接 B 站接口"
                elif "timeout" in message.lower() or "超时" in message:
                    status["error_message"] = "请求超时"
            return value
        except (OSError, json.JSONDecodeError):
            return {"schema_version": 1, "publication_date_schema": 1, "records": {}, "games": {}, "queue": [], "seen_sources": {}}

    def _write_index(self, value: dict[str, Any]) -> None:
        with self._lock:
            ConfigService._atomic_json_write(self.index_path, value)

    @staticmethod
    def _source_key(game_id: str, post: BiliPost) -> str:
        return f"{game_id}:{post.source_type}:{post.source_id}"

    @staticmethod
    def _seed_seen_sources(index: dict[str, Any]) -> dict[str, str]:
        """Migrate existing evidence into the 14-day source deduplication map."""
        if isinstance(index.get("seen_sources"), dict):
            return index["seen_sources"]
        seen_sources: dict[str, str] = {}
        for value in index.get("records", {}).values():
            if not isinstance(value, dict):
                continue
            game_id = str(value.get("game_id", ""))
            fallback_seen_at = str(value.get("last_seen_at", "") or _now().isoformat())
            for evidence in value.get("evidence", []) or []:
                if not isinstance(evidence, dict) or not evidence.get("source_id"):
                    continue
                source_type = str(evidence.get("source_type", ""))
                if source_type == "search":
                    source_type = "video"
                if source_type not in {"dynamic", "video"}:
                    continue
                key = f"{game_id}:{source_type}:{evidence['source_id']}"
                seen_sources[key] = str(evidence.get("seen_at", "") or fallback_seen_at)
        index["seen_sources"] = seen_sources
        return seen_sources

    @staticmethod
    def _migrate_publication_dates(index: dict[str, Any]) -> bool:
        """Rebuild legacy ordinary cache entries that lack source dates.

        Legacy evidence only recorded fetch time, so it cannot prove that a
        source falls inside the new fourteen-day publication window. User
        exclusions and manual status changes remain durable.
        """
        if int(index.get("publication_date_schema", 0) or 0) >= 1:
            return False
        records = index.get("records", {})
        if isinstance(records, dict):
            index["records"] = {
                record_id: value
                for record_id, value in records.items()
                if isinstance(value, dict) and (value.get("excluded_at") or value.get("manually_edited"))
            }
        index["seen_sources"] = {}
        index["publication_date_schema"] = 1
        return True

    @staticmethod
    def _prune_index(index: dict[str, Any], retention_days: int = 14) -> bool:
        """Keep ordinary codes only when a recent source date is known.

        ``last_seen_at`` is the local fetch time and must not substitute for
        the Bilibili publication date. Missing dates and the Unix-epoch
        placeholder therefore cannot pass the publication window. Durable
        user decisions remain in the index, but are filtered from the normal
        visible result when their source date is stale or unknown.
        """
        cutoff = _now() - timedelta(days=max(1, int(retention_days)))
        cutoff_date = cutoff.date()
        epoch = datetime.fromtimestamp(0)
        changed = False
        seen_sources = index.get("seen_sources")
        if isinstance(seen_sources, dict):
            kept_seen = {key: value for key, value in seen_sources.items() if (_dt(value) or datetime.fromtimestamp(0)) >= cutoff}
            if len(kept_seen) != len(seen_sources):
                index["seen_sources"] = kept_seen
                changed = True
        records = index.get("records")
        if isinstance(records, dict):
            kept_records: dict[str, Any] = {}
            for record_id, value in records.items():
                if not isinstance(value, dict):
                    changed = True
                    continue
                preserve = bool(value.get("excluded_at") or value.get("manually_edited"))
                publication_dates = [
                    published
                    for evidence in value.get("evidence", []) or []
                    if isinstance(evidence, dict)
                    for published in [_dt(evidence.get("published_at"))]
                    if published and published > epoch
                ]
                publication_is_recent = bool(publication_dates) and max(publication_dates).date() >= cutoff_date
                retained_recently = (_dt(value.get("last_seen_at")) or datetime.fromtimestamp(0)) >= cutoff
                if preserve or (retained_recently and publication_is_recent):
                    kept_records[record_id] = value
                else:
                    changed = True
            if len(kept_records) != len(records):
                index["records"] = kept_records
        return changed

    def reconcile_games(self) -> dict[str, dict[str, Any]]:
        config = self._module_config()
        all_config = self.config.load_all()
        bili_games = all_config.get("bili", {}).get("games", {})
        library = {str(item.get("id")): item for item in all_config.get("games", []) if isinstance(item, dict) and item.get("id")}
        for game_id, game in library.items():
            entry = config["games"].setdefault(game_id, {"enabled": True, "official_uid": None, "game_aliases": [], "code_keywords": list(CODE_KEYWORDS)})
            entry.setdefault("enabled", True)
            entry.setdefault("game_aliases", [])
            entry.setdefault("code_keywords", list(CODE_KEYWORDS))
            if tuple(entry.get("code_keywords") or ()) == LEGACY_CODE_KEYWORDS:
                entry["code_keywords"] = list(CODE_KEYWORDS)
            if entry.get("official_uid") in (None, ""):
                tracker_entry = bili_games.get(game_id, {}) if isinstance(bili_games, dict) else {}
                uid = tracker_entry.get("uid") if isinstance(tracker_entry, dict) else None
                if uid not in (None, ""):
                    entry["official_uid"] = int(uid)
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
        entry = config["games"].setdefault(game_id, {"enabled": True, "game_aliases": [], "code_keywords": list(CODE_KEYWORDS)})
        allowed = {"enabled", "official_uid", "game_aliases", "code_keywords"}
        for key, value in changes.items():
            if key not in allowed:
                continue
            if key == "official_uid" and value not in (None, ""):
                value = int(value)
            if key in {"game_aliases", "code_keywords"}:
                value = [str(item).strip() for item in value if str(item).strip()]
            entry[key] = value
        self._save_module_config(config)
        return entry

    def get_game_status(self, game_id: str) -> dict[str, Any]:
        return dict(self._read_index().get("games", {}).get(game_id, {}))

    # ---- extraction and merge ----------------------------------------
    @staticmethod
    def _post_matches_game(post: BiliPost, aliases: Iterable[str]) -> bool:
        """Require a full configured game name/alias in search metadata."""
        searchable = "\n".join((post.title, post.description, *post.tags))
        normalized_text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", searchable)).casefold()
        for alias in aliases:
            normalized_alias = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(alias or ""))).casefold()
            if normalized_alias and normalized_alias in normalized_text:
                return True
        return False

    def _post_findings(self, game_id: str, post: BiliPost, official_uid: int | None) -> list[CodeFinding]:
        relevant = bool(re.search("|".join(map(re.escape, CODE_CONTEXT_KEYWORDS)), post.text, re.I)) or bool(extract_codes(post.text))
        if not relevant:
            return []
        official = bool(official_uid and int(post.uid or 0) == int(official_uid))
        source_type = "search" if post.source_type == "video" else post.source_type or "post"
        evidence = Evidence(
            source_type,
            post.source_id,
            post.url,
            post.uid,
            post.author_name,
            post.text[:500],
            official,
            False,
            False,
            published_at=post.published_at,
        )
        return CodeExtractor.findings_for_text(post.text, evidence=evidence, official=official, ai_reviewer=self.ai_reviewer)

    async def scan_game(
        self,
        game_id: str,
        *,
        gateway: BiliContentGateway | None = None,
        force: bool = False,
    ) -> list[RedemptionCode]:
        games = self.reconcile_games()
        entry = games.get(game_id)
        if not entry or entry.get("orphaned"):
            raise KeyError(game_id)
        module_config = self._module_config()
        global_config = module_config["global"]
        if not global_config.get("enabled", True) or not entry.get("enabled", True):
            self.last_status[game_id] = {"status": "disabled", "last_attempt_at": _now().isoformat()}
            return self.records(game_id)
        index = self._read_index()
        self._migrate_publication_dates(index)
        self._seed_seen_sources(index)
        self._prune_index(index, int(global_config.get("retention_days", 14)))
        previous = index.setdefault("games", {}).setdefault(game_id, {})
        attempt = _now()
        previous.update({"last_attempt_at": attempt.isoformat(), "error_code": "", "error_message": ""})
        last_success = _dt(previous.get("last_success_at"))
        if not force and last_success and attempt - last_success < timedelta(hours=6):
            self.last_status[game_id] = {**previous, "status": "cooldown"}
            return self.records(game_id)
        active_gateway = gateway or self.gateway or BiliContentGateway(
            request_concurrency=global_config.get("request_concurrency", 1),
            request_interval_ms=global_config.get("request_interval_ms", 2000),
            credential=self._load_bili_credential(),
        )
        # 每次扫描重置 AI 复核预算，避免跨扫描累计导致后续扫描再也用不上 AI。
        self.ai_reviewer.reset_budget()
        official_uid = int(entry["official_uid"]) if entry.get("official_uid") not in (None, "") else None
        posts: list[BiliPost] = []
        source_errors: list[tuple[str, str, str]] = []
        try:
            if official_uid:
                try:
                    posts.extend(await active_gateway.fetch_user_dynamics(official_uid, 30))
                except Exception as exc:
                    source_errors.append(("官方动态", getattr(exc, "code", "request_failed"), self._safe_error_message(exc)))
            aliases = entry.get("game_aliases") or [game_id]
            query_keywords = entry.get("code_keywords") or list(CODE_KEYWORDS)
            stop_search = False
            for alias in aliases:
                for keyword in query_keywords[:4]:
                    try:
                        posts.extend(await active_gateway.search(f"{alias}{keyword}", global_config.get("search_page_limit", 1)))
                    except Exception as exc:
                        source_errors.append((f"全站搜索:{keyword}", getattr(exc, "code", "request_failed"), self._safe_error_message(exc)))
                        # Search pages share the same endpoint.  Once one
                        # query exhausts retries, continuing every keyword
                        # only multiplies rate-limit/timeout delays.
                        stop_search = True
                        break
                if stop_search:
                    break
            normalized_posts: list[BiliPost] = []
            for post in posts:
                normalized_posts.append(post.to_post() if hasattr(post, "to_post") else post)
            unique_posts: dict[str, BiliPost] = {post.source_id: post for post in normalized_posts if post.source_id}
            seen_sources = self._seed_seen_sources(index)
            fresh_posts: dict[str, BiliPost] = {}
            skipped_sources = 0
            filtered_irrelevant = 0
            for post in unique_posts.values():
                if post.source_type == "video" and not self._post_matches_game(post, aliases):
                    seen_sources[self._source_key(game_id, post)] = attempt.isoformat()
                    filtered_irrelevant += 1
                    continue
                if self._source_key(game_id, post) in seen_sources:
                    skipped_sources += 1
                    continue
                fresh_posts[post.source_id] = post
            findings: list[CodeFinding] = []
            comment_candidates: list[tuple[bool, bool, datetime, BiliPost]] = []
            cutoff_date = (_now() - timedelta(days=14)).date()
            epoch = datetime.fromtimestamp(0)
            for post in fresh_posts.values():
                if post.published_at <= epoch or post.published_at.date() < cutoff_date:
                    seen_sources[self._source_key(game_id, post)] = attempt.isoformat()
                    continue
                post_findings = self._post_findings(game_id, post, official_uid)
                findings.extend(post_findings)
                relevant = bool(post_findings) or bool(re.search("|".join(map(re.escape, CODE_CONTEXT_KEYWORDS)), post.text, re.I) or extract_codes(post.text))
                if not relevant:
                    continue
                is_official = bool(official_uid and int(post.uid or 0) == int(official_uid))
                comment_candidates.append((is_official, bool(post_findings), post.published_at, post))

            comment_post_limit = max(0, int(global_config.get("comment_post_limit", 5)))
            comment_candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
            for _is_official, _has_findings, _published_at, post in comment_candidates[:comment_post_limit]:
                try:
                    comments = await active_gateway.fetch_comments(post.comment_resource_id or post.source_id, post.comment_resource_type, global_config.get("comment_page_limit", 2))
                except Exception:
                    comments = []
                comments.sort(key=lambda item: (not item.is_pinned, not item.is_uploader, -item.like_count))
                for comment in comments:
                    comment_text = comment.message
                    if not (re.search("|".join(map(re.escape, CODE_CONTEXT_KEYWORDS)), comment_text, re.I) or extract_codes(comment_text)):
                        continue
                    comment_evidence = Evidence(
                        "comment",
                        comment.rpid,
                        post.url,
                        comment.uid,
                        comment.author_name,
                        comment_text[:500],
                        bool(official_uid and comment.uid == official_uid),
                        comment.is_pinned,
                        comment.is_uploader,
                        comment.rpid,
                        published_at=post.published_at,
                    )
                    findings.extend(CodeExtractor.findings_for_text(comment_text, evidence=comment_evidence, official=comment_evidence.is_official, is_pinned=comment.is_pinned, is_uploader=comment.is_uploader, ordinary_comment=not comment.is_pinned and not comment.is_uploader, ai_reviewer=self.ai_reviewer))
            for post in fresh_posts.values():
                seen_sources[self._source_key(game_id, post)] = attempt.isoformat()
            self._merge_findings(game_id, findings, index)
            if not unique_posts and source_errors:
                code = source_errors[0][1]
                message = "；".join(f"{name}：{msg}" for name, _error_code, msg in source_errors[:3])
                raise RuntimeError(f"{code}|{message}")
            status = "partial" if source_errors else "success"
            previous.update({
                "last_success_at": _now().isoformat(),
                "status": status,
                "cursor": sorted(unique_posts)[-1] if unique_posts else "",
                "processed_sources": len(fresh_posts),
                "skipped_sources": skipped_sources,
                "filtered_irrelevant_sources": filtered_irrelevant,
            })
            if source_errors:
                previous.update({"error_code": source_errors[0][1], "error_message": "；".join(f"{name}：{msg}" for name, _error_code, msg in source_errors[:3])[:240]})
            self._write_index(index)
            self.last_status[game_id] = dict(previous)
            return self.records(game_id)
        except Exception as exc:
            code = getattr(exc, "code", "request_failed")
            message = self._safe_error_message(exc)
            if "|" in message and not getattr(exc, "code", None):
                code, message = message.split("|", 1)
            previous.update({"status": "failed", "error_code": code, "error_message": message[:240]})
            self._write_index(index)
            self.last_status[game_id] = dict(previous)
            return self.records(game_id)

    @staticmethod
    def _safe_error_message(exc: Exception) -> str:
        if isinstance(exc, RuntimeError) and "|" in str(exc):
            return str(exc)[:240]
        code = getattr(exc, "code", "")
        if code in {"rate_limited", "rate_limited_paused"} or "412" in str(exc) or "-352" in str(exc):
            return "B 站安全风控或访问频率限制"
        if "timeout" in str(exc).lower() or "超时" in str(exc):
            return "请求超时"
        if "connect" in str(exc).lower() or "连接" in str(exc):
            return "无法连接 B 站接口"
        return "B 站接口请求失败"

    def _merge_findings(self, game_id: str, findings: Iterable[CodeFinding], index: dict[str, Any]) -> None:
        records = index.setdefault("records", {})
        grouped: dict[str, list[CodeFinding]] = {}
        for finding in findings:
            normalized = normalize_code(finding.code)
            if not normalized:
                continue
            grouped.setdefault(normalized, []).append(finding)
        for normalized, values in grouped.items():
            record_id = hashlib.sha256(f"{game_id}:{normalized}".encode()).hexdigest()
            old = self._record_from_dict(records.get(record_id)) if records.get(record_id) else None
            evidence = old.evidence if old else []
            evidence_keys = {(item.source_type, item.source_id, item.rpid) for item in evidence}
            for value in values:
                key = (value.evidence.source_type, value.evidence.source_id, value.evidence.rpid)
                if key not in evidence_keys:
                    evidence.append(value.evidence)
                    evidence_keys.add(key)
            confidence = max(value.confidence for value in values)
            if len({(item.source_type, item.source_id) for item in evidence}) > 1:
                confidence = min(1.0, confidence + 0.15)
            now = _now()
            record = old or RedemptionCode(record_id, game_id, values[0].code, normalized, first_seen_at=now, last_seen_at=now)
            record.code = values[0].code
            record.last_seen_at = now
            record.confidence = max(record.confidence, confidence)
            record.evidence = evidence
            record.valid_from = record.valid_from or next((value.valid_from for value in values if value.valid_from), None)
            record.expires_at = next((value.expires_at for value in values if value.expires_at), record.expires_at)
            record.reward_text = record.reward_text or next((value.reward_text for value in values if value.reward_text), None)
            if not record.manually_edited:
                ordinary_only = all(value.ordinary_comment for value in values) and not any(item.is_official or item.is_pinned or item.is_uploader for item in evidence)
                record.status = "confirmed" if record.confidence >= 0.80 and not ordinary_only else "candidate"
            if record.expires_at and record.expires_at < now and not record.manually_edited:
                record.status = "expired"
            records[record_id] = self._record_to_dict(record)

    # ---- local state --------------------------------------------------
    def records(
        self,
        game_id: str | None = None,
        *,
        include_expired: bool = False,
        include_low_confidence: bool = False,
        include_excluded: bool = False,
    ) -> list[RedemptionCode]:
        index = self._read_index()
        changed = self._migrate_publication_dates(index)
        changed = self._prune_index(index, int(self._module_config()["global"].get("retention_days", 14))) or changed
        output: list[RedemptionCode] = []
        retention_days = int(self._module_config()["global"].get("retention_days", 14))
        cutoff_date = (_now() - timedelta(days=retention_days)).date()
        epoch = datetime.fromtimestamp(0)
        for record_id, value in index.get("records", {}).items():
            record = self._record_from_dict(value)
            if record.expires_at and record.expires_at < _now() and not record.manually_edited and record.status != "expired":
                record.status = "expired"
                index["records"][record_id] = self._record_to_dict(record)
                changed = True
            if game_id and record.game_id != game_id:
                continue
            if record.excluded_at and not include_excluded:
                continue
            publication_dates = [
                item.published_at
                for item in record.evidence
                if item.published_at and item.published_at > epoch
            ]
            if not publication_dates or max(publication_dates).date() < cutoff_date:
                continue
            if not include_expired and record.status == "expired":
                continue
            if not include_low_confidence and record.confidence < 0.45:
                is_search_candidate = (
                    record.status == "candidate"
                    and record.confidence >= SEARCH_CANDIDATE_MIN_CONFIDENCE
                    and any(item.source_type == "search" for item in record.evidence)
                )
                if not is_search_candidate:
                    continue
            if record.normalized_code in COMMON_NON_CODES:
                continue
            output.append(record)
        if changed:
            self._write_index(index)
        output.sort(key=lambda item: (-item.confidence, item.last_seen_at), reverse=False)
        return output

    def set_status(self, record_id: str, status: str) -> bool:
        if status not in {"candidate", "confirmed", "invalid", "expired"}:
            raise ValueError(status)
        index = self._read_index()
        value = index.get("records", {}).get(record_id)
        if not value:
            return False
        record = self._record_from_dict(value)
        record.status = status
        record.manually_edited = True
        index["records"][record_id] = self._record_to_dict(record)
        self._write_index(index)
        return True

    def set_copied(self, record_id: str, copied: bool = True) -> bool:
        index = self._read_index()
        value = index.get("records", {}).get(record_id)
        if not value:
            return False
        record = self._record_from_dict(value)
        record.copied_at = _now() if copied else None
        index["records"][record_id] = self._record_to_dict(record)
        self._write_index(index)
        return True

    def exclude_copied(self, game_id: str | None = None) -> int:
        """Persistently hide copied codes without deleting their index records."""
        index = self._read_index()
        excluded_at = _now().isoformat()
        changed = 0
        for value in index.get("records", {}).values():
            if not isinstance(value, dict):
                continue
            if game_id and str(value.get("game_id", "")) != game_id:
                continue
            if value.get("copied_at") and not value.get("excluded_at"):
                value["excluded_at"] = excluded_at
                changed += 1
        if changed:
            self._write_index(index)
        return changed

    async def scan_all(self, *, gateway: BiliContentGateway | None = None, force: bool = False) -> dict[str, list[RedemptionCode]]:
        games = self.reconcile_games()
        output: dict[str, list[RedemptionCode]] = {}
        for game_id, entry in games.items():
            if entry.get("orphaned"):
                continue
            try:
                output[game_id] = await self.scan_game(game_id, gateway=gateway, force=force)
            except Exception as exc:
                self.last_status[game_id] = {"status": "failed", "error_code": "game_failed", "error_message": str(exc)[:240]}
        return output

    # ---- durable queue ------------------------------------------------
    def enqueue(self, game_id: str, *, force: bool = False) -> bool:
        index = self._read_index()
        queue = index.setdefault("queue", [])
        item = {"game_id": game_id, "force": bool(force)}
        if any(entry.get("game_id") == game_id for entry in queue if isinstance(entry, dict)):
            return False
        queue.append(item)
        self._write_index(index)
        return True

    def cancel(self, game_id: str) -> bool:
        index = self._read_index()
        queue = index.setdefault("queue", [])
        kept = [entry for entry in queue if entry.get("game_id") != game_id]
        changed = len(kept) != len(queue)
        if changed:
            index["queue"] = kept
            self._write_index(index)
        return changed

    async def run_queue(self, *, gateway: BiliContentGateway | None = None) -> dict[str, list[RedemptionCode]]:
        index = self._read_index()
        pending = list(index.get("queue", []))
        index["queue"] = []
        self._write_index(index)
        output: dict[str, list[RedemptionCode]] = {}
        for item in pending:
            if not isinstance(item, dict) or not item.get("game_id"):
                continue
            output[item["game_id"]] = await self.scan_game(item["game_id"], gateway=gateway, force=bool(item.get("force")))
        return output

    @staticmethod
    def _record_to_dict(record: RedemptionCode) -> dict[str, Any]:
        value = asdict(record)
        for key in ("valid_from", "expires_at", "first_seen_at", "last_seen_at", "copied_at", "excluded_at"):
            if value[key] is not None:
                value[key] = value[key].isoformat()
        for item in value["evidence"]:
            item["seen_at"] = item["seen_at"].isoformat()
            if item["published_at"] is not None:
                item["published_at"] = item["published_at"].isoformat()
        return value

    @staticmethod
    def _record_from_dict(value: dict[str, Any] | None) -> RedemptionCode:
        value = value or {}
        evidence = []
        evidence_defaults = {
            "source_type": "", "source_id": "", "source_url": "", "author_uid": 0,
            "author_name": "", "excerpt": "", "is_official": False, "is_pinned": False,
            "is_uploader": False, "rpid": "", "seen_at": _now(), "published_at": None,
        }
        for item in value.get("evidence", []) or []:
            if isinstance(item, dict):
                item = dict(item)
                item["seen_at"] = _dt(item.get("seen_at")) or _now()
                item["published_at"] = _dt(item.get("published_at"))
                evidence.append(Evidence(**{key: item.get(key, evidence_defaults[key]) for key in evidence_defaults}))
        return RedemptionCode(
            record_id=str(value.get("record_id", "")), game_id=str(value.get("game_id", "")), code=str(value.get("code", "")), normalized_code=str(value.get("normalized_code", "")), status=str(value.get("status", "candidate")), confidence=float(value.get("confidence", 0.0) or 0.0), valid_from=_dt(value.get("valid_from")), expires_at=_dt(value.get("expires_at")), reward_text=value.get("reward_text"), evidence=evidence, first_seen_at=_dt(value.get("first_seen_at")) or _now(), last_seen_at=_dt(value.get("last_seen_at")) or _now(), copied_at=_dt(value.get("copied_at")), excluded_at=_dt(value.get("excluded_at")), manually_edited=bool(value.get("manually_edited", False)),
        )


CodeDiscoveryQueue = BiliCodeService
RedemptionCodeStore = BiliCodeService


class CodeProfileReconciler:
    """Compatibility facade for callers that only need game/config sync."""

    def __init__(self, service: BiliCodeService) -> None:
        self.service = service

    def reconcile(self) -> dict[str, dict[str, Any]]:
        return self.service.reconcile_games()
