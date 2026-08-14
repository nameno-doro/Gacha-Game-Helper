"""Bilibili QR-code login without exposing cookie values to the UI."""
from __future__ import annotations

import asyncio
import os
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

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
        from bilibili_api.login_v2 import QrCodeLogin, QrCodeLoginEvents

        cancelled = cancel_event or threading.Event()
        if cancelled.is_set():
            raise BiliQrLoginCancelled("扫码登录已取消")

        login = self.login_factory() if self.login_factory is not None else QrCodeLogin()
        on_status("正在向 B 站申请登录二维码…")
        await login.generate_qrcode()
        if cancelled.is_set():
            raise BiliQrLoginCancelled("扫码登录已取消")

        picture = login.get_qrcode_picture()
        image_bytes = bytes(getattr(picture, "content", b"") or b"")
        # The SDK writes this fixed temporary file while constructing Picture.
        # Keep only the in-memory bytes used by the dialog.
        try:
            os.unlink(os.path.join(tempfile.gettempdir(), "qrcode.png"))
        except OSError:
            pass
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
                if not await credential.check_valid():
                    raise BiliQrLoginError("B 站已确认扫码，但返回的登录凭据无效")
                if cancelled.is_set():
                    raise BiliQrLoginCancelled("扫码登录已取消")

                cookies = dict(credential.get_cookies())
                # Web QR login returns the account cookies. The SDK's SPI
                # endpoint fills device cookies required by a few endpoints.
                try:
                    cookies.update(await credential.get_buvid_cookies())
                except Exception:
                    # buvid3/buvid4 are optional in the existing project. A
                    # temporary SPI failure must not discard a valid account
                    # session obtained from an explicitly confirmed QR login.
                    on_status("账号凭据有效，设备 Cookie 暂未补全")
                if cancelled.is_set():
                    raise BiliQrLoginCancelled("扫码登录已取消")
                if not str(cookies.get("SESSDATA") or "").strip():
                    raise BiliQrLoginError("B 站登录成功，但响应中缺少 SESSDATA")

                saved_fields = save_bili_cookies(self.store, cookies)
                on_status("登录成功，凭据已安全保存")
                return BiliQrLoginResult(saved_fields=saved_fields)

            await asyncio.sleep(self.poll_interval)

        raise BiliQrLoginCancelled("扫码登录已取消")
