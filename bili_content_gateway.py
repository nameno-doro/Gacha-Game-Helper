"""Small, version-tolerant access layer for public Bilibili content.

The rest of the application deliberately talks to this module instead of
reading ``bilibili-api-python`` dictionaries.  The SDK has changed field
names several times; keeping the normalization here makes the discovery
services deterministic and easy to fixture-test without a real network.
"""
from __future__ import annotations

import asyncio
import html
import inspect
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Iterable


@dataclass
class BiliImage:
    url: str
    width: int = 0
    height: int = 0
    alt: str = ""
    source: str = ""


@dataclass
class BiliPost:
    source_type: str
    source_id: str
    uid: int
    author_name: str
    title: str
    description: str
    published_at: datetime
    url: str
    tags: list[str] = field(default_factory=list)
    attachments: list[BiliImage] = field(default_factory=list)
    comment_resource_id: str = ""
    comment_resource_type: str = "video"
    bvid: str = ""
    aid: int = 0

    @property
    def text(self) -> str:
        return "\n".join(part for part in (self.title, self.description) if part)


@dataclass
class BiliComment:
    rpid: str
    uid: int
    author_name: str
    message: str
    pictures: list[BiliImage] = field(default_factory=list)
    like_count: int = 0
    is_pinned: bool = False
    is_uploader: bool = False
    parent_rpid: str | None = None


@dataclass
class BiliSearchResult:
    source_type: str
    source_id: str
    uid: int
    author_name: str
    title: str
    description: str
    published_at: datetime
    url: str
    tags: list[str] = field(default_factory=list)
    attachments: list[BiliImage] = field(default_factory=list)
    bvid: str = ""
    aid: int = 0

    def to_post(self) -> BiliPost:
        return BiliPost(
            source_type=self.source_type,
            source_id=self.source_id,
            uid=self.uid,
            author_name=self.author_name,
            title=self.title,
            description=self.description,
            published_at=self.published_at,
            url=self.url,
            tags=list(self.tags),
            attachments=list(self.attachments),
            comment_resource_id=str(self.aid or self.bvid or self.source_id),
            comment_resource_type="video" if self.bvid else self.source_type,
            bvid=self.bvid,
            aid=self.aid,
        )


@dataclass
class VideoPart:
    page: int
    title: str
    duration: int = 0


@dataclass
class BiliAiConclusion:
    """Normalized response from Bilibili's video AI conclusion endpoint."""

    bvid: str
    page: int = 1
    code: int = 0
    result_type: int = 0
    summary: str = ""
    outline: list[dict[str, Any]] = field(default_factory=list)
    subtitle: list[dict[str, Any]] = field(default_factory=list)
    status: int | None = None
    stid: str = ""


class GatewayError(RuntimeError):
    """Public gateway error with a safe, short message."""

    def __init__(self, message: str, *, code: str = "gateway_error") -> None:
        self.code = code
        super().__init__(message[:240])


class BiliContentGateway:
    """Normalize SDK/fixture responses and enforce process-level pacing.

    ``adapter`` is intentionally supported as a first-class input.  Tests,
    offline mode and future SDK migrations can provide an object with async
    ``get_dynamics``, ``get_videos``, ``search`` and ``get_comments`` methods
    without importing the SDK at all.
    """

    _pace_lock = threading.Lock()
    _last_request = 0.0
    _semaphore: threading.BoundedSemaphore | None = None
    _semaphore_size = 0
    _rate_state_lock = threading.Lock()
    _rate_states: dict[str, dict[str, float | int]] = {}
    _rate_retry_delays = (0.0, 10.0, 30.0, 60.0)
    _rate_pause_base_seconds = 300.0
    _rate_pause_max_seconds = 3600.0

    def __init__(
        self,
        adapter: Any | None = None,
        *,
        request_concurrency: int = 1,
        request_interval_ms: int = 2000,
        credential: Any | None = None,
    ) -> None:
        self.adapter = adapter
        self.credential = credential
        self.request_concurrency = max(1, min(8, int(request_concurrency)))
        self.request_interval_ms = max(0, min(60000, int(request_interval_ms)))
        if self.__class__._semaphore is None or self.__class__._semaphore_size != self.request_concurrency:
            self.__class__._semaphore = threading.BoundedSemaphore(self.request_concurrency)
            self.__class__._semaphore_size = self.request_concurrency

    async def fetch_user_dynamics(self, uid: int, limit: int = 30) -> list[BiliPost]:
        result = await self._adapter_or_sdk("get_dynamics", uid, max(1, int(limit)))
        return self._normalize_posts(result, default_uid=uid, source_type="dynamic")[:limit]

    # Stable aliases used by integrations that prefer verb-first names.
    get_dynamics = fetch_user_dynamics

    async def fetch_user_videos(self, uid: int, limit: int = 20) -> list[BiliPost]:
        result = await self._adapter_or_sdk("get_videos", uid, max(1, int(limit)))
        return self._normalize_posts(result, default_uid=uid, source_type="video")[:limit]

    get_videos = fetch_user_videos

    async def search(self, query: str, page_limit: int = 3) -> list[BiliSearchResult]:
        query = str(query or "").strip()
        if not query:
            return []
        result = await self._adapter_or_sdk("search", query, max(1, int(page_limit)))
        posts = self._normalize_posts(result, default_uid=0, source_type="video")
        return [
            BiliSearchResult(
                source_type=post.source_type,
                source_id=post.source_id,
                uid=post.uid,
                author_name=post.author_name,
                title=self._clean_search_text(post.title),
                description=self._clean_search_text(post.description),
                published_at=post.published_at,
                url=post.url,
                tags=post.tags,
                attachments=post.attachments,
                bvid=post.bvid,
                aid=post.aid,
            )
            for post in posts
        ]

    search_contents = search

    @staticmethod
    def _clean_search_text(value: Any) -> str:
        """Remove Bilibili keyword-highlight markup before code extraction."""
        text = html.unescape(str(value or ""))
        text = re.sub(r"<[^>]+>", "", text)
        return re.sub(r"[ \t]+", " ", text).strip()

    async def fetch_comments(
        self,
        resource_id: str,
        resource_type: str = "video",
        page_limit: int = 2,
    ) -> list[BiliComment]:
        result = await self._adapter_or_sdk(
            "get_comments", str(resource_id), str(resource_type), max(1, int(page_limit))
        )
        raw_items = self._items(result)
        comments: list[BiliComment] = []
        for item in raw_items:
            comment = self._normalize_comment(item)
            if comment.rpid:
                comments.append(comment)
        return comments

    get_comments = fetch_comments

    async def fetch_video_parts(self, bvid: str) -> list[VideoPart]:
        result = await self._adapter_or_sdk("get_video_parts", str(bvid))
        items = self._items(result)
        output: list[VideoPart] = []
        for index, item in enumerate(items, start=1):
            if isinstance(item, VideoPart):
                output.append(item)
                continue
            if isinstance(item, dict):
                output.append(VideoPart(int(item.get("page", index) or index), str(item.get("part", item.get("title", ""))), int(item.get("duration", 0) or 0)))
        return output

    async def fetch_download_url(self, bvid: str, page: int = 1) -> str | None:
        result = await self._adapter_or_sdk("get_download_url", str(bvid), int(page))
        if isinstance(result, str):
            return result
        if isinstance(result, dict):
            for key in ("url", "durl", "base_url", "video_url"):
                value = result.get(key)
                if isinstance(value, str) and value.startswith(("http://", "https://")):
                    return value
                if isinstance(value, list) and value and isinstance(value[0], dict):
                    nested = value[0].get("url")
                    if nested:
                        return str(nested)
        return None

    async def fetch_video_cover(self, bvid: str) -> BiliImage | None:
        """Fetch the cover when a search result did not carry its thumbnail."""
        if not bvid:
            return None
        if self.adapter is not None and not hasattr(self.adapter, "get_video_info"):
            return None
        result = await self._adapter_or_sdk("get_video_info", str(bvid))
        images = self._images(
            result,
            keys=("pic", "cover", "thumbnail", "cover_url", "pic_url", "image"),
            source="video_cover",
        )
        return images[0] if images else None

    async def fetch_video_info(self, bvid: str) -> dict[str, Any]:
        """Fetch normalized-independent video metadata such as its title."""
        if not str(bvid or "").strip():
            return {}
        result = await self._adapter_or_sdk("get_video_info", str(bvid))
        return result if isinstance(result, dict) else {}

    async def fetch_ai_conclusion(self, bvid: str, page: int = 1) -> BiliAiConclusion:
        """Fetch Bilibili's summary, outline and timestamped subtitle data."""
        if not str(bvid or "").strip():
            raise GatewayError("视频缺少有效 BVID", code="video_id_missing")
        result = await self._adapter_or_sdk("get_ai_conclusion", str(bvid), max(1, int(page)))
        if isinstance(result, BiliAiConclusion):
            return result
        value = result if isinstance(result, dict) else {}
        model = value.get("model_result") if isinstance(value.get("model_result"), dict) else {}
        return BiliAiConclusion(
            bvid=str(bvid),
            page=max(1, int(page)),
            code=int(value.get("code", 0) or 0),
            result_type=int(model.get("result_type", 0) or 0),
            summary=str(model.get("summary", "") or "").strip(),
            outline=[item for item in (model.get("outline") or []) if isinstance(item, dict)],
            subtitle=[item for item in (model.get("subtitle") or []) if isinstance(item, dict)],
            status=int(value["status"]) if value.get("status") is not None else None,
            stid=str(value.get("stid", "") or ""),
        )

    async def _adapter_or_sdk(self, method: str, *args: Any) -> Any:
        await self._throttle()
        adapter_method = getattr(self.adapter, method, None) if self.adapter is not None else None
        if adapter_method is not None:
            return await self._call_with_retry(lambda: adapter_method(*args), method)
        # SDK calls must use the same retry/error-normalization path as test
        # adapters.  Otherwise a NetworkException can leak its full HTML
        # response into the persisted index and a single failed endpoint can
        # abort an otherwise usable scan.
        return await self._call_with_retry(lambda: self._call_sdk(method, *args), method)

    async def _call_with_retry(self, call: Callable[[], Awaitable[Any] | Any], method: str) -> Any:
        pause_remaining = self._rate_pause_remaining(method)
        if pause_remaining > 0:
            raise GatewayError(
                f"{method} rate limited; source paused for {int(pause_remaining)}s",
                code="rate_limited_paused",
            )

        normal_delays = (0.0, 2.0, 5.0, 15.0)
        last: Exception | None = None
        rate_seen = False
        for attempt in range(len(normal_delays)):
            delays = self._rate_retry_delays if rate_seen else normal_delays
            delay = delays[min(attempt, len(delays) - 1)]
            if delay:
                await asyncio.sleep(delay)
            try:
                async with self._async_slot(self):
                    result = call()
                    if inspect.isawaitable(result):
                        result = await result
                    self._clear_rate_limit(method)
                    return result
            except Exception as exc:  # SDK exceptions differ across versions.
                last = exc
                if self._is_auth_required(exc):
                    raise GatewayError(
                        f"{method} requires a valid Bilibili login cookie; the saved login state may be expired",
                        code="auth_required",
                    ) from exc
                if self._is_rate_limited(exc):
                    rate_seen = True
                    consecutive, pause_seconds = self._record_rate_limit(method)
                    if pause_seconds > 0:
                        raise GatewayError(
                            f"{method} rate limited; source paused for {int(pause_seconds)}s after {consecutive} consecutive failures",
                            code="rate_limited_paused",
                        ) from exc
                    continue
                if attempt >= len(normal_delays) - 1:
                    break
        raise GatewayError(f"{method} 请求失败", code="request_failed") from last

    @staticmethod
    def _is_rate_limited(exc: Exception) -> bool:
        code = str(getattr(exc, "code", "")).lower()
        message = str(exc).lower()
        return (
            code in {"rate_limited", "rate_limited_paused"}
            or "-352" in message
            or "412" in message
            or "风控" in message
            or "rate limit" in message
        )

    @staticmethod
    def _is_auth_required(exc: Exception) -> bool:
        """Detect Bilibili's explicit unauthenticated response (-101)."""
        code = str(getattr(exc, "code", "")).lower()
        message = str(exc).lower()
        return (
            code in {"-101", "101", "auth_required", "not_logged_in"}
            or "-101" in message
            or "账号未登录" in message
            or "not logged in" in message
            or "login required" in message
        )

    @classmethod
    def _rate_pause_remaining(cls, method: str) -> float:
        now = time.monotonic()
        with cls._rate_state_lock:
            state = cls._rate_states.get(method)
            if not state:
                return 0.0
            paused_until = float(state.get("paused_until", 0.0))
            if paused_until <= now:
                state["paused_until"] = 0.0
                return 0.0
            return paused_until - now

    @classmethod
    def _record_rate_limit(cls, method: str) -> tuple[int, float]:
        with cls._rate_state_lock:
            state = cls._rate_states.setdefault(method, {"consecutive": 0, "paused_until": 0.0})
            consecutive = int(state.get("consecutive", 0)) + 1
            state["consecutive"] = consecutive
            if consecutive < 2:
                return consecutive, 0.0
            pause_seconds = min(
                cls._rate_pause_base_seconds * (2 ** (consecutive - 2)),
                cls._rate_pause_max_seconds,
            )
            state["paused_until"] = time.monotonic() + pause_seconds
            return consecutive, pause_seconds

    @classmethod
    def _clear_rate_limit(cls, method: str) -> None:
        with cls._rate_state_lock:
            cls._rate_states.pop(method, None)

    class _async_slot:
        def __init__(self, outer: "BiliContentGateway" | None = None) -> None:
            self.outer = outer
            self._entered = False

        async def __aenter__(self):
            gateway = self.outer
            if gateway is None:
                return self
            semaphore = gateway.__class__._semaphore
            if semaphore is not None:
                await asyncio.to_thread(semaphore.acquire)
                self._entered = True
            return self

        async def __aexit__(self, *_args):
            gateway = self.outer
            if gateway is not None and self._entered and gateway.__class__._semaphore is not None:
                gateway.__class__._semaphore.release()

    async def _throttle(self) -> None:
        interval = self.request_interval_ms / 1000.0
        if interval <= 0:
            return
        with self.__class__._pace_lock:
            now = time.monotonic()
            wait_for = max(0.0, self.__class__._last_request + interval - now)
            self.__class__._last_request = now + wait_for
        if wait_for:
            await asyncio.sleep(wait_for)

    async def _call_sdk(self, method: str, *args: Any) -> Any:
        try:
            from bilibili_api import user
        except ImportError as exc:
            raise GatewayError("未安装 bilibili-api-python", code="sdk_unavailable") from exc

        if method == "get_dynamics":
            uid, limit = int(args[0]), int(args[1])
            instance = user.User(uid, credential=self.credential)
            items: list[Any] = []
            offset = ""
            while len(items) < limit:
                page = await instance.get_dynamics_new(offset=offset)
                items.extend(self._items(page))
                if not page.get("has_more") or not page.get("offset"):
                    break
                offset = str(page.get("offset"))
            return items[:limit]
        if method == "get_videos":
            uid, limit = int(args[0]), int(args[1])
            instance = user.User(uid, credential=self.credential)
            return await instance.get_videos(ps=min(limit, 30), pn=1)
        if method == "search":
            try:
                from bilibili_api import search
            except ImportError as exc:
                raise GatewayError("当前 SDK 不支持站内搜索", code="search_unavailable") from exc
            query, pages = str(args[0]), int(args[1])
            comprehensive_fn = getattr(search, "search", None)
            video_fn = getattr(search, "search_by_type", None)
            if comprehensive_fn is None and video_fn is None:
                raise GatewayError("当前 SDK 不支持站内搜索", code="search_unavailable")
            object_type = getattr(search, "SearchObjectType", None)
            video_type = getattr(object_type, "VIDEO", None) if object_type else None
            output: list[Any] = []
            for page in range(1, pages + 1):
                video_items: list[Any] | None = None
                if comprehensive_fn is not None:
                    try:
                        value = await comprehensive_fn(query, page=page)
                        video_items = self._comprehensive_video_items(value)
                    except TypeError:
                        # Older SDK releases may expose a differently shaped
                        # ``search`` function. Fall back to video search below.
                        video_items = None
                if video_items is None:
                    if video_fn is None:
                        raise GatewayError("当前 SDK 综合搜索结果不包含视频分组", code="search_unavailable")
                    try:
                        if video_type is not None:
                            value = await video_fn(query, search_type=video_type, page=page)
                        else:
                            value = await video_fn(query, page=page)
                    except TypeError:
                        # Compatibility with SDK versions that accept the
                        # object type positionally but still expose ``page``.
                        value = await video_fn(query, video_type, page=page) if video_type is not None else await video_fn(query, page=page)
                    video_items = self._items(value)
                output.extend(video_items)
            return output
        if method == "get_comments":
            try:
                from bilibili_api import comment, video
            except ImportError as exc:
                raise GatewayError("当前 SDK 不支持评论读取", code="comments_unavailable") from exc
            resource_id, resource_type, pages = str(args[0]), str(args[1]), int(args[2])
            lazy_fn = getattr(comment, "get_comments_lazy", None)
            page_fn = getattr(comment, "get_comments", None)
            if lazy_fn is None and page_fn is None:
                raise GatewayError("当前 SDK 不支持评论读取", code="comments_unavailable")
            type_name = {
                "video": "VIDEO",
                "article": "ARTICLE",
                "dynamic": "DYNAMIC",
                "dynamic_draw": "DYNAMIC_DRAW",
            }.get(resource_type.lower(), "VIDEO")
            resource_enum = getattr(getattr(comment, "CommentResourceType", None), type_name, None)
            if resource_enum is None:
                raise GatewayError("当前 SDK 不支持该评论资源类型", code="comments_unavailable")
            if resource_type.lower() == "video" and not resource_id.isdigit():
                info = await video.Video(resource_id, credential=self.credential).get_info()
                resource_id = str(info.get("aid") or "")
            if not resource_id.isdigit():
                raise GatewayError("评论资源缺少有效 aid", code="comments_unavailable")
            oid = int(resource_id)
            order_type = getattr(getattr(comment, "OrderType", None), "LIKE", None)
            output: list[Any] = []
            if lazy_fn is not None:
                offset = ""
                for _page in range(1, pages + 1):
                    kwargs = {"offset": offset, "credential": self.credential}
                    if order_type is not None:
                        kwargs["order"] = order_type
                    value = await lazy_fn(oid, resource_enum, **kwargs)
                    output.extend(self._comment_entries(value))
                    cursor = value.get("cursor", {}) if isinstance(value, dict) else {}
                    if not isinstance(cursor, dict) or cursor.get("is_end"):
                        break
                    pagination = cursor.get("pagination_reply", {})
                    next_offset = pagination.get("next_offset", "") if isinstance(pagination, dict) else ""
                    next_offset = str(next_offset or cursor.get("next") or "")
                    if not next_offset or next_offset == offset:
                        break
                    offset = next_offset
            else:
                for page in range(1, pages + 1):
                    kwargs = {"page_index": page, "credential": self.credential}
                    if order_type is not None:
                        kwargs["order"] = order_type
                    value = await page_fn(oid, resource_enum, **kwargs)
                    output.extend(self._comment_entries(value))
            return output
        if method == "get_video_parts":
            try:
                from bilibili_api import video
            except ImportError as exc:
                raise GatewayError("当前 SDK 不支持视频详情", code="video_unavailable") from exc
            return await video.Video(str(args[0]), credential=self.credential).get_pages()
        if method == "get_download_url":
            try:
                from bilibili_api import video
            except ImportError as exc:
                raise GatewayError("当前 SDK 不支持视频播放流", code="video_unavailable") from exc
            return await video.Video(str(args[0]), credential=self.credential).get_download_url(page_index=int(args[1]) - 1)
        if method == "get_video_info":
            try:
                from bilibili_api import video
            except ImportError as exc:
                raise GatewayError("bilibili-api-python unavailable", code="video_unavailable") from exc
            return await video.Video(str(args[0]), credential=self.credential).get_info()
        if method == "get_ai_conclusion":
            try:
                from bilibili_api import video
            except ImportError as exc:
                raise GatewayError("bilibili-api-python unavailable", code="ai_summary_unavailable") from exc
            bvid, page = str(args[0]), max(1, int(args[1]))
            return await video.Video(bvid, credential=self.credential).get_ai_conclusion(page_index=page - 1)
        raise GatewayError(f"不支持的网关操作: {method}", code="unsupported")

    @staticmethod
    def _comprehensive_video_items(value: Any) -> list[Any] | None:
        """Extract the video block returned by Bilibili's ``/all`` search.

        ``None`` means the SDK response shape is unsupported and callers
        should fall back to the video-only endpoint. An empty list is a valid
        comprehensive-search response with no matching videos.
        """
        if not isinstance(value, dict):
            return None
        root = value.get("data") if isinstance(value.get("data"), dict) else value
        blocks = root.get("result") if isinstance(root, dict) else None
        if not isinstance(blocks, list):
            return None
        for block in blocks:
            if not isinstance(block, dict) or str(block.get("result_type", "")).lower() != "video":
                continue
            items = block.get("data")
            return list(items) if isinstance(items, list) else []
        return None

    @staticmethod
    def _comment_entries(value: Any) -> list[Any]:
        """Merge pinned/uploader comments with ordinary replies once."""
        if not isinstance(value, dict):
            return []
        output: list[Any] = []
        seen: set[str] = set()

        def add(item: Any, *, pinned: bool = False, uploader: bool = False) -> None:
            if not isinstance(item, dict):
                return
            item = dict(item)
            rpid = str(item.get("rpid_str") or item.get("rpid") or "")
            if not rpid or rpid in seen:
                return
            seen.add(rpid)
            if pinned:
                item["_is_pinned"] = True
            if uploader:
                item["_is_uploader"] = True
            output.append(item)

        top = value.get("top")
        if isinstance(top, dict):
            add(top.get("upper"), pinned=True, uploader=True)
            add(top.get("admin"), pinned=True)
        upper = value.get("upper")
        if isinstance(upper, dict):
            add(upper.get("top"), pinned=True, uploader=True)
        for item in value.get("top_replies", []) or []:
            add(item, pinned=True)
        for item in value.get("replies", []) or []:
            add(item)
        return output

    @classmethod
    def _items(cls, value: Any) -> list[Any]:
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            for key in ("items", "list", "result", "data", "replies", "comments", "videos", "vlist", "archives"):
                nested = value.get(key)
                if isinstance(nested, list):
                    return nested
                if isinstance(nested, dict):
                    child = cls._items(nested)
                    if child:
                        return child
        return []

    @classmethod
    def _normalize_posts(cls, value: Any, *, default_uid: int, source_type: str) -> list[BiliPost]:
        posts: list[BiliPost] = []
        for item in cls._items(value):
            if isinstance(item, BiliPost):
                posts.append(item)
                continue
            if isinstance(item, BiliSearchResult):
                posts.append(item.to_post())
                continue
            if not isinstance(item, dict):
                continue
            source_id = str(item.get("bvid") or item.get("id_str") or item.get("id") or item.get("aid") or "")
            if not source_id:
                continue
            bvid = str(item.get("bvid") or (source_id if source_id.startswith("BV") else ""))
            aid = cls._int(item.get("aid", 0), 0)
            modules = item.get("modules") if isinstance(item.get("modules"), dict) else {}
            raw_author = item.get("owner") if item.get("owner") is not None else item.get("author")
            author = raw_author if isinstance(raw_author, dict) else (modules.get("module_author", {}) if isinstance(modules.get("module_author"), dict) else {})
            uid = cls._int(item.get("mid", item.get("uid", default_uid)), default_uid) if not isinstance(raw_author, dict) else cls._int(author.get("mid", author.get("uid", item.get("mid", item.get("uid", default_uid)))), default_uid)
            if not isinstance(raw_author, dict) and raw_author:
                author_name = str(raw_author)
            else:
                uid = cls._int(author.get("mid", author.get("uid", item.get("mid", item.get("uid", default_uid)))), default_uid)
                author_name = str(author.get("name", author.get("uname", item.get("author_name", ""))) or "")
            dynamic = modules.get("module_dynamic", {}) if isinstance(modules, dict) else {}
            title = str(item.get("title") or item.get("name") or cls._nested_text(dynamic, "title") or "")
            description = str(item.get("desc") or item.get("description") or item.get("summary") or cls._nested_text(dynamic, "text") or "")
            if source_type == "dynamic" and not description:
                description = cls._nested_text(item, "text")
            timestamp = item.get("pubdate", item.get("pub_ts", item.get("ctime", item.get("timestamp", 0))))
            published_at = cls._datetime(timestamp)
            url = str(item.get("url") or item.get("arcurl") or item.get("share_url") or (f"https://www.bilibili.com/video/{bvid}" if bvid else f"https://www.bilibili.com/opus/{source_id}"))
            raw_tags = item.get("tag", item.get("tags", [])) or []
            if isinstance(raw_tags, dict):
                raw_tags = [raw_tags]
            elif isinstance(raw_tags, str):
                raw_tags = [part for part in re.split(r"[,，;；|]+", raw_tags) if part.strip()]
            tags: list[str] = []
            for tag in raw_tags if isinstance(raw_tags, (list, tuple)) else []:
                if isinstance(tag, dict):
                    value = tag.get("tag_name", tag.get("name", ""))
                elif isinstance(tag, str):
                    value = tag
                else:
                    value = ""
                if str(value).strip():
                    tags.append(str(value).strip())
            attachments = cls._images(item)
            posts.append(BiliPost(source_type, source_id, uid, author_name, title, description, published_at, url, tags, attachments, str(aid or bvid or source_id), "video" if bvid else "dynamic", bvid, aid))
        return cls._deduplicate_posts(posts)

    @classmethod
    def normalize_posts(cls, value: Any, *, default_uid: int = 0, source_type: str = "video") -> list[BiliPost]:
        return cls._normalize_posts(value, default_uid=default_uid, source_type=source_type)

    @classmethod
    def normalize_comment(cls, value: Any) -> BiliComment:
        return cls._normalize_comment(value)

    @classmethod
    def _normalize_comment(cls, item: Any) -> BiliComment:
        if isinstance(item, BiliComment):
            return item
        if not isinstance(item, dict):
            return BiliComment("", 0, "", "")
        member = item.get("member") if isinstance(item.get("member"), dict) else {}
        content = item.get("content") if isinstance(item.get("content"), dict) else {}
        picture_payload: dict[str, Any] = {}
        for key in ("pictures", "pics", "image_urls", "images"):
            if key in content:
                picture_payload[key] = content[key]
            elif key in item:
                picture_payload[key] = item[key]
        pictures = cls._images(picture_payload, keys=("pictures", "pics", "image_urls", "images"), source="comment")
        return BiliComment(
            rpid=str(item.get("rpid_str") or item.get("rpid") or ""),
            uid=cls._int(member.get("mid", item.get("mid", item.get("uid", 0))), 0),
            author_name=str(member.get("uname", item.get("author_name", item.get("user_name", ""))) or ""),
            message=str(content.get("message", "") if content else item.get("message", "")),
            pictures=pictures,
            like_count=cls._int(item.get("like", item.get("like_count", 0)), 0),
            is_pinned=bool(item.get("_is_pinned") or item.get("is_pinned") or item.get("is_top") or item.get("top")),
            is_uploader=bool(item.get("_is_uploader") or item.get("is_uploader") or item.get("is_author")),
            parent_rpid=str(item.get("parent", item.get("parent_rpid"))) if item.get("parent", item.get("parent_rpid")) else None,
        )

    @classmethod
    def _images(cls, value: Any, *, keys: Iterable[str] | None = None, source: str = "") -> list[BiliImage]:
        wanted = set(keys or ("pictures", "pics", "image_urls", "images", "attachments", "pic"))
        found: list[BiliImage] = []
        visited: set[int] = set()

        def walk(node: Any, hint: str = "") -> None:
            if id(node) in visited:
                return
            if isinstance(node, (dict, list)):
                visited.add(id(node))
            if isinstance(node, dict):
                for key, child in node.items():
                    key_text = str(key).lower()
                    if key_text in {"img_src", "img_url"} and isinstance(child, str):
                        add(
                            child,
                            key_text,
                            cls._int(node.get("img_width", node.get("width", 0)), 0),
                            cls._int(node.get("img_height", node.get("height", 0)), 0),
                        )
                    elif key_text in wanted or any(token in key_text for token in ("image", "picture", "pic_url")):
                        walk(child, key_text)
                    elif key_text in {"url", "src", "origin_url"} and hint:
                        add(child, hint)
                    elif isinstance(child, (dict, list)):
                        walk(child, hint)
            elif isinstance(node, list):
                for child in node:
                    walk(child, hint)
            elif isinstance(node, str):
                add(node, hint)

        def add(candidate: Any, hint: str, width: int = 0, height: int = 0) -> None:
            if not isinstance(candidate, str):
                return
            candidate = candidate.strip()
            if candidate.startswith("//"):
                candidate = "https:" + candidate
            if not candidate.startswith(("http://", "https://")):
                return
            if not re.search(r"\.(?:jpe?g|png|webp|gif)(?:[?#]|$)", candidate, re.I) and not any(token in hint for token in ("image", "picture", "pic", "img")):
                return
            if any(image.url == candidate for image in found):
                return
            found.append(BiliImage(candidate, width, height, source=source or hint))

        walk(value)
        return found[:30]

    @staticmethod
    def _nested_text(value: Any, key: str) -> str:
        if isinstance(value, dict):
            if isinstance(value.get(key), str):
                return value[key]
            for child in value.values():
                text = BiliContentGateway._nested_text(child, key)
                if text:
                    return text
        elif isinstance(value, list):
            for child in value:
                text = BiliContentGateway._nested_text(child, key)
                if text:
                    return text
        return ""

    @staticmethod
    def _int(value: Any, fallback: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return fallback

    @staticmethod
    def _datetime(value: Any) -> datetime:
        if isinstance(value, datetime):
            return value
        try:
            numeric = float(value)
            if numeric > 10000000000:
                numeric /= 1000
            return datetime.fromtimestamp(numeric) if numeric > 0 else datetime.fromtimestamp(0)
        except (TypeError, ValueError, OSError, OverflowError):
            if isinstance(value, str):
                try:
                    return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
                except ValueError:
                    pass
            return datetime.fromtimestamp(0)

    @staticmethod
    def _deduplicate_posts(posts: list[BiliPost]) -> list[BiliPost]:
        seen: set[str] = set()
        output: list[BiliPost] = []
        for post in posts:
            if post.source_id in seen:
                continue
            seen.add(post.source_id)
            output.append(post)
        return output
