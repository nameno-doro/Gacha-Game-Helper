"""Bilibili QR-code login without exposing cookie values to the UI."""
from __future__ import annotations

import asyncio
import html
import io
import threading
from http.cookiejar import CookieJar
from http.cookies import SimpleCookie
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from curl_cffi import requests as curl_requests

from credential_store import CredentialStore


BILI_COOKIE_SECRET_NAMES = {
    "SESSDATA": "bili_sessdata",
    "bili_jct": "bili_jct",
    "buvid3": "bili_buvid3",
    "buvid4": "bili_buvid4",
    "DedeUserID": "bili_dedeuserid",
    "ac_time_value": "bili_ac_time_value",
}


class BiliQrLoginError(RuntimeError):
    """A user-facing QR login failure."""


class BiliQrLoginCancelled(BiliQrLoginError):
    """The user cancelled QR login before credentials were saved."""


@dataclass(frozen=True)
class BiliQrLoginResult:
    saved_fields: tuple[str, ...]


@dataclass(frozen=True)
class _QrPicture:
    content: bytes


def extract_login_cookies(
    callback_url: str = "",
    set_cookie_headers: list[str] | tuple[str, ...] = (),
    cookie_jar: CookieJar | None = None,
) -> dict[str, str]:
    """Extract supported login cookies from every place used by the web flow."""
    canonical_names = {name.lower(): name for name in BILI_COOKIE_SECRET_NAMES}
    cookies: dict[str, str] = {}

    def add(name: str, value: Any) -> None:
        canonical = canonical_names.get(str(name).lower())
        text = str(value or "").strip()
        if canonical and text:
            cookies[canonical] = text

    decoded_url = html.unescape(str(callback_url or ""))
    if decoded_url:
        parsed = urlsplit(decoded_url)
        for name, value in parse_qsl(parsed.query, keep_blank_values=True):
            add(name, value)
        # Some callback variants put the cross-domain parameters in a
        # fragment rather than the ordinary query string.
        fragment_query = parsed.fragment.split("?", 1)[-1]
        for name, value in parse_qsl(fragment_query, keep_blank_values=True):
            add(name, value)

    for header in set_cookie_headers:
        parsed_cookie = SimpleCookie()
        try:
            parsed_cookie.load(str(header))
        except Exception:
            continue
        for name, morsel in parsed_cookie.items():
            add(name, morsel.value)

    if cookie_jar is not None:
        for cookie in cookie_jar:
            add(cookie.name, cookie.value)
    return cookies


class BiliWebQrLogin:
    """Small web QR client that preserves Set-Cookie response headers."""

    GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
    POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    )

    def __init__(self, session: Any | None = None) -> None:
        self._session = session or curl_requests.Session()
        self._qr_key = ""
        self._picture = _QrPicture(b"")
        self._credential: Any | None = None

    def _request_json(self, url: str, params: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        response = self._session.get(
            url,
            params=params,
            headers={
                "User-Agent": self.USER_AGENT,
                "Accept": "application/json, text/plain, */*",
                "Referer": "https://www.bilibili.com/",
            },
            timeout=20,
        )
        payload = response.json()
        set_cookie_headers = (
            response.headers.get_list("set-cookie")
            if hasattr(response.headers, "get_list")
            else []
        )
        if int(payload.get("code", -1)) != 0:
            message = str(payload.get("message") or "B 站二维码接口返回错误")
            raise BiliQrLoginError(message)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise BiliQrLoginError("B 站二维码接口未返回有效数据")
        return data, list(set_cookie_headers)

    async def generate_qrcode(self) -> None:
        data, _headers = await asyncio.to_thread(
            self._request_json,
            self.GENERATE_URL,
            {"source": "main-fe-header"},
        )
        qr_url = str(data.get("url") or "").strip()
        self._qr_key = str(data.get("qrcode_key") or "").strip()
        if not qr_url or not self._qr_key:
            raise BiliQrLoginError("B 站未返回完整的二维码登录信息")

        import qrcode

        image = qrcode.make(qr_url)
        output = io.BytesIO()
        image.save(output, format="PNG")
        self._picture = _QrPicture(output.getvalue())

    def get_qrcode_picture(self) -> _QrPicture:
        return self._picture

    async def check_state(self) -> Any:
        from bilibili_api.login_v2 import QrCodeLoginEvents
        from bilibili_api import Credential

        data, set_cookie_headers = await asyncio.to_thread(
            self._request_json,
            self.POLL_URL,
            {"qrcode_key": self._qr_key, "source": "main-fe-header"},
        )
        code = int(data.get("code", -1))
        if code == 86101:
            return QrCodeLoginEvents.SCAN
        if code == 86090:
            return QrCodeLoginEvents.CONF
        if code == 86038:
            return QrCodeLoginEvents.TIMEOUT
        if code != 0:
            raise BiliQrLoginError(str(data.get("message") or f"扫码登录失败（{code}）"))

        cookies = extract_login_cookies(
            str(data.get("url") or ""),
            set_cookie_headers,
            getattr(self._session.cookies, "jar", None),
        )
        refresh_token = str(data.get("refresh_token") or "").strip()
        if refresh_token:
            cookies["ac_time_value"] = refresh_token
        self._credential = Credential(
            sessdata=cookies.get("SESSDATA"),
            bili_jct=cookies.get("bili_jct"),
            buvid3=cookies.get("buvid3"),
            buvid4=cookies.get("buvid4"),
            dedeuserid=cookies.get("DedeUserID"),
            ac_time_value=cookies.get("ac_time_value"),
        )
        return QrCodeLoginEvents.DONE

    def get_credential(self) -> Any:
        if self._credential is None:
            raise BiliQrLoginError("二维码登录尚未完成")
        return self._credential


def save_bili_cookies(store: CredentialStore, cookies: dict[str, Any]) -> tuple[str, ...]:
    """Persist supported cookies and remove the obsolete combined-cookie secret."""
    saved: list[str] = []
    for cookie_name, secret_name in BILI_COOKIE_SECRET_NAMES.items():
        value = str(cookies.get(cookie_name) or "").strip()
        store.set_secret(secret_name, value)
        if value:
            saved.append(cookie_name)
    store.set_secret("bili_cookie", "")
    return tuple(saved)


def clear_bili_cookies(store: CredentialStore) -> None:
    """Remove every current and legacy Bilibili login secret."""
    for secret_name in BILI_COOKIE_SECRET_NAMES.values():
        store.delete_secret(secret_name)
    store.delete_secret("bili_cookie")


def has_bili_cookies(store: CredentialStore) -> bool:
    """Return whether any current or legacy Bilibili credential is stored."""
    secret_names = (*BILI_COOKIE_SECRET_NAMES.values(), "bili_cookie")
    return any(bool((store.get_secret(name) or "").strip()) for name in secret_names)


class BiliQrLoginService:
    """Generate a Bilibili login QR code, poll it, validate, and save cookies."""

    def __init__(
        self,
        store: CredentialStore | None = None,
        *,
        login_factory: Callable[[], Any] | None = None,
        poll_interval: float = 1.5,
    ) -> None:
        self.store = store or CredentialStore()
        self.login_factory = login_factory
        self.poll_interval = max(0.0, float(poll_interval))

    async def login(
        self,
        *,
        on_qrcode: Callable[[bytes], None],
        on_status: Callable[[str], None],
        cancel_event: threading.Event | None = None,
    ) -> BiliQrLoginResult:
        from bilibili_api.login_v2 import QrCodeLoginEvents

        cancelled = cancel_event or threading.Event()
        if cancelled.is_set():
            raise BiliQrLoginCancelled("扫码登录已取消")

        login = self.login_factory() if self.login_factory is not None else BiliWebQrLogin()
        on_status("正在向 B 站申请登录二维码…")
        await login.generate_qrcode()
        if cancelled.is_set():
            raise BiliQrLoginCancelled("扫码登录已取消")

        picture = login.get_qrcode_picture()
        image_bytes = bytes(getattr(picture, "content", b"") or b"")
        if not image_bytes:
            raise BiliQrLoginError("B 站未返回可显示的登录二维码")
        on_qrcode(image_bytes)
        on_status("请使用手机 B 站扫码")

        last_state: Any = None
        while not cancelled.is_set():
            state = await login.check_state()
            if state != last_state:
                if state == QrCodeLoginEvents.SCAN:
                    on_status("请使用手机 B 站扫码")
                elif state == QrCodeLoginEvents.CONF:
                    on_status("已扫码，请在手机上确认登录")
                elif state == QrCodeLoginEvents.TIMEOUT:
                    raise BiliQrLoginError("二维码已过期，请重新生成")
                last_state = state

            if state == QrCodeLoginEvents.DONE:
                if cancelled.is_set():
                    raise BiliQrLoginCancelled("扫码登录已取消")
                on_status("正在验证 B 站登录状态…")
                credential = login.get_credential()
                cookies = {
                    key: value
                    for key, value in dict(credential.get_cookies()).items()
                    if str(value or "").strip()
                }
                if not str(cookies.get("SESSDATA") or "").strip():
                    raise BiliQrLoginError("B 站已确认扫码，但响应中未收到 SESSDATA，请重新生成二维码")
                if not await credential.check_valid():
                    raise BiliQrLoginError("B 站已确认扫码，但返回的登录凭据无效")
                if cancelled.is_set():
                    raise BiliQrLoginCancelled("扫码登录已取消")

                # Web QR login returns the account cookies. The SDK's SPI
                # endpoint fills device cookies required by a few endpoints.
                try:
                    for key, value in dict(await credential.get_buvid_cookies()).items():
                        # Never let an optional device-cookie lookup overwrite
                        # account cookies already captured from Set-Cookie.
                        if str(value or "").strip():
                            cookies[key] = value
                except Exception:
                    # buvid3/buvid4 are optional in the existing project. A
                    # temporary SPI failure must not discard a valid account
                    # session obtained from an explicitly confirmed QR login.
                    on_status("账号凭据有效，设备 Cookie 暂未补全")
                if cancelled.is_set():
                    raise BiliQrLoginCancelled("扫码登录已取消")

                saved_fields = save_bili_cookies(self.store, cookies)
                on_status("登录成功，凭据已安全保存")
                return BiliQrLoginResult(saved_fields=saved_fields)

            await asyncio.sleep(self.poll_interval)

        raise BiliQrLoginCancelled("扫码登录已取消")
