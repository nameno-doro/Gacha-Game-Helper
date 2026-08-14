"""Domestic notification providers used by the scheduler.

The scheduler only depends on :class:`NotificationService`.  Provider
credentials are read from ``CredentialStore`` and never from JSON config.
The implementation deliberately does not import MFAAvalonia or depend on its
binary; its HTTP payloads are compatible with the external-notification
protocol used by MFAAvalonia.
"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import hmac
import io
import json
import re
import smtplib
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from email.header import Header
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

from credential_store import CredentialStore


TIMEOUT_SEC = 10
MAX_RETRIES = 2
DEFAULT_CHANNELS = ["wecom"]
DOMESTIC_CHANNELS = (
    "wecom",
    "dingtalk",
    "feishu",
    "wxpusher",
    "serverchan",
    "qmsg",
    "email",
)
EXCLUDED_CHANNELS = ("telegram", "discord", "discord_webhook", "webhook", "onebot")


@dataclass(frozen=True)
class NotificationMessage:
    """Common message shape passed to every provider."""

    title: str = "手游脚本通知"
    content: str = ""
    status: str = ""
    ai_summary: str = ""
    attachments: tuple[str, ...] = ()

    def text(self) -> str:
        parts = [part for part in (self.title, self.content) if part]
        if self.status:
            parts.append(f"状态：{self.status}")
        if self.ai_summary and self.ai_summary not in self.content:
            parts.append(f"AI 摘要：\n{self.ai_summary}")
        return "\n\n".join(parts)


@dataclass
class NotificationResult:
    succeeded: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return bool(self.succeeded)


class NotificationProvider(Protocol):
    name: str

    def send(self, message: NotificationMessage) -> bool:
        """Send a message and return whether the provider accepted it."""


def _safe_error(exc: Exception) -> str:
    """Return provider diagnostics without exposing webhook/query secrets."""
    text = str(exc).strip() or exc.__class__.__name__
    text = re.sub(r"https?://\S+", "<redacted-url>", text)
    text = re.sub(r"(?i)(access_token|key|sign|token|secret)=([^&\s]+)", r"\1=<redacted>", text)
    return text[:240]


def _json_request(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    timeout: int = TIMEOUT_SEC,
    retries: int = MAX_RETRIES,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    open_url = opener or urllib.request.urlopen
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            response = open_url(request, timeout=timeout)
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(0.2)
    raise RuntimeError(str(last_error or "notification request failed"))


def _form_request(
    url: str,
    values: dict[str, str],
    *,
    timeout: int = TIMEOUT_SEC,
    retries: int = MAX_RETRIES,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(values).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    open_url = opener or urllib.request.urlopen
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            response = open_url(request, timeout=timeout)
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(0.2)
    raise RuntimeError(str(last_error or "notification request failed"))


class _CredentialProvider:
    name = ""

    def __init__(self, credentials: CredentialStore, opener: Callable[..., Any] | None = None) -> None:
        self.credentials = credentials
        self.opener = opener

    def secret(self, name: str, *fallbacks: str) -> str:
        for candidate in (name, *fallbacks):
            value = (self.credentials.get_secret(candidate) or "").strip()
            if value:
                return value
        return ""


def _attachment_paths(message: NotificationMessage) -> list[Path]:
    """Return existing attachment files once, preserving caller order."""
    result: list[Path] = []
    seen: set[str] = set()
    for value in message.attachments:
        path = Path(str(value or "")).expanduser()
        try:
            key = str(path.resolve()).lower()
        except OSError:
            key = str(path).lower()
        if key in seen or not path.is_file():
            continue
        seen.add(key)
        result.append(path)
    return result


WECOM_MAX_IMAGE_BYTES = 2 * 1024 * 1024


def _wecom_image_bytes(path: Path) -> bytes:
    """Return JPG/PNG bytes that fit the WeCom robot's 2 MiB limit."""
    raw = path.read_bytes()
    if len(raw) <= WECOM_MAX_IMAGE_BYTES and path.suffix.lower() in {".jpg", ".jpeg", ".png"}:
        return raw
    try:
        from PIL import Image

        with Image.open(path) as source:
            image = source.convert("RGB")
            resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
            for max_dimension in (2560, 2048, 1600, 1280):
                candidate = image.copy()
                candidate.thumbnail((max_dimension, max_dimension), resampling)
                for quality in (88, 78, 68, 58, 48):
                    buffer = io.BytesIO()
                    candidate.save(buffer, format="JPEG", quality=quality, optimize=True)
                    data = buffer.getvalue()
                    if len(data) <= WECOM_MAX_IMAGE_BYTES:
                        return data
    except Exception as exc:
        raise RuntimeError(f"cannot prepare image {path.name}: {exc}") from exc
    raise RuntimeError(f"image remains larger than 2 MiB after compression: {path.name}")


class WeComProvider(_CredentialProvider):
    name = "wecom"

    def send(self, message: NotificationMessage) -> bool:
        webhook = self.secret("wecom_webhook")
        if not webhook:
            return False
        content = message.content or message.text()
        encoded = content.encode("utf-8")
        if len(encoded) > 4000:
            content = content[:3500] + "\n\n> ...（内容已截断）"
        result = _json_request(
            webhook,
            {"msgtype": "markdown", "markdown": {"content": content}},
            retries=MAX_RETRIES,
            opener=self.opener,
        )
        if result.get("errcode") != 0:
            raise RuntimeError(
                f"企业微信 errcode={result.get('errcode', 'unknown')} "
                f"errmsg={result.get('errmsg', 'unknown')}"
            )
        for path in _attachment_paths(message):
            image = _wecom_image_bytes(path)
            image_result = _json_request(
                webhook,
                {
                    "msgtype": "image",
                    "image": {
                        "base64": base64.b64encode(image).decode("ascii"),
                        "md5": hashlib.md5(image).hexdigest(),
                    },
                },
                retries=MAX_RETRIES,
                opener=self.opener,
            )
            if image_result.get("errcode") != 0:
                raise RuntimeError(
                    f"企业微信图片 errcode={image_result.get('errcode', 'unknown')} "
                    f"errmsg={image_result.get('errmsg', 'unknown')}"
                )
        return True


class DingTalkProvider(_CredentialProvider):
    name = "dingtalk"

    def send(self, message: NotificationMessage) -> bool:
        token = self.secret("dingtalk_token")
        webhook = self.secret("dingtalk_webhook")
        if not webhook and token:
            webhook = f"https://oapi.dingtalk.com/robot/send?access_token={urllib.parse.quote(token)}"
        if not webhook:
            return False
        secret = self.secret("dingtalk_secret")
        if secret:
            timestamp = str(int(time.time() * 1000))
            sign_text = f"{timestamp}\n{secret}".encode("utf-8")
            sign = base64.b64encode(hmac.new(secret.encode("utf-8"), sign_text, hashlib.sha256).digest()).decode()
            separator = "&" if "?" in webhook else "?"
            webhook += f"{separator}timestamp={timestamp}&sign={urllib.parse.quote(sign)}"
        result = _json_request(
            webhook,
            {"msgtype": "text", "text": {"content": message.text()}},
            opener=self.opener,
        )
        return result.get("errcode", result.get("code", 0)) == 0


class FeishuProvider(_CredentialProvider):
    name = "feishu"

    def send(self, message: NotificationMessage) -> bool:
        webhook = self.secret("feishu_webhook", "lark_webhook")
        if not webhook:
            return False
        secret = self.secret("feishu_secret", "lark_secret")
        if secret:
            timestamp = str(int(time.time()))
            sign_text = f"{timestamp}\n{secret}".encode("utf-8")
            sign = base64.b64encode(hmac.new(sign_text, b"", hashlib.sha256).digest()).decode()
            separator = "&" if "?" in webhook else "?"
            webhook += f"{separator}timestamp={timestamp}&sign={urllib.parse.quote(sign)}"
        result = _json_request(
            webhook,
            {"msg_type": "text", "content": {"text": message.text()}},
            opener=self.opener,
        )
        return result.get("code", 0) == 0


class WxPusherProvider(_CredentialProvider):
    name = "wxpusher"

    def send(self, message: NotificationMessage) -> bool:
        spt = self.secret("wxpusher_spt")
        if spt:
            result = _json_request(
                "https://wxpusher.zjiecode.com/api/send/message",
                {"content": message.text(), "summary": message.title, "contentType": 1, "spt": spt},
                opener=self.opener,
            )
        else:
            token = self.secret("wxpusher_app_token")
            uids = [item.strip() for item in self.secret("wxpusher_uids", "wxpusher_uid").split(",") if item.strip()]
            if not token or not uids:
                return False
            result = _json_request(
                "https://wxpusher.zjiecode.com/api/send/message",
                {"appToken": token, "content": message.text(), "summary": message.title, "contentType": 1, "uids": uids},
                opener=self.opener,
            )
        return result.get("code") == 1000 or result.get("success") is True


class ServerChanProvider(_CredentialProvider):
    name = "serverchan"

    def send(self, message: NotificationMessage) -> bool:
        key = self.secret("serverchan_sendkey", "server_chan_sendkey")
        if not key:
            return False
        result = _form_request(
            f"https://sctapi.ftqq.com/{urllib.parse.quote(key)}.send",
            {"title": message.title, "desp": message.content or message.text()},
            opener=self.opener,
        )
        return result.get("code") == 0


class QmsgProvider(_CredentialProvider):
    name = "qmsg"

    def send(self, message: NotificationMessage) -> bool:
        server = self.secret("qmsg_server") or "https://qmsg.zendee.cn"
        key = self.secret("qmsg_key")
        qq = self.secret("qmsg_qq", "qmsg_user")
        bot_qq = self.secret("qmsg_bot_qq", "qmsg_bot")
        if not key or not qq:
            return False
        payload: dict[str, Any] = {"msg": message.text(), "qq": qq}
        if bot_qq:
            payload["bot"] = bot_qq
        result = _json_request(
            f"{server.rstrip('/')}/send/{urllib.parse.quote(key)}",
            payload,
            opener=self.opener,
        )
        return result.get("success") is True or result.get("code") in (0, 200)


class EmailProvider(_CredentialProvider):
    name = "email"

    def send(self, message: NotificationMessage) -> bool:
        account = self.secret("email_account", "smtp_email")
        recipient = self.secret("email_to", "smtp_to") or account
        password = self.secret("email_authorization_code", "smtp_password", "email_password")
        if not account or not recipient or not password:
            return False
        domain = account.rsplit("@", 1)[-1].lower()
        host = self.secret("smtp_host")
        if not host:
            host = {"qq.com": "smtp.qq.com", "163.com": "smtp.163.com"}.get(domain, "")
        if not host:
            return False
        try:
            port = int(self.secret("smtp_port") or (465 if self.secret("smtp_ssl") != "0" else 25))
        except ValueError:
            port = 465
        use_ssl = self.secret("smtp_ssl") != "0" and port == 465
        starttls = self.secret("smtp_starttls") == "1" or (not use_ssl and port == 587)
        attachments = _attachment_paths(message)
        if attachments:
            msg = MIMEMultipart("mixed")
            msg.attach(MIMEText(message.content or message.text(), "plain", "utf-8"))
            for path in attachments:
                part = MIMEImage(path.read_bytes())
                part.add_header("Content-Disposition", "attachment", filename=path.name)
                msg.attach(part)
        else:
            msg = MIMEText(message.content or message.text(), "plain", "utf-8")
        msg["Subject"] = Header(message.title, "utf-8")
        msg["From"] = account
        msg["To"] = recipient
        try:
            client: smtplib.SMTP = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT_SEC) if use_ssl else smtplib.SMTP(host, port, timeout=TIMEOUT_SEC)
            with client:
                client.ehlo()
                if starttls:
                    client.starttls()
                    client.ehlo()
                client.login(account, password)
                client.sendmail(account, [recipient], msg.as_string())
            return True
        except (OSError, smtplib.SMTPException):
            return False


PROVIDER_TYPES = {
    "wecom": WeComProvider,
    "dingtalk": DingTalkProvider,
    "feishu": FeishuProvider,
    "wxpusher": WxPusherProvider,
    "serverchan": ServerChanProvider,
    "qmsg": QmsgProvider,
    "email": EmailProvider,
}


class NotificationService:
    """Dispatch one message to all configured domestic providers.

    A failed provider is isolated: other providers are still attempted.  The
    last result is exposed for UI/logging without exposing credential values.
    """

    def __init__(
        self,
        base_dir: Path | str | None = None,
        *,
        credential_store: CredentialStore | None = None,
        providers: Iterable[NotificationProvider] | None = None,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.base_dir = Path(base_dir or Path(__file__).resolve().parent)
        self.credentials = credential_store or CredentialStore()
        self.opener = opener
        self.last_result = NotificationResult()
        self._providers = list(providers) if providers is not None else None

    def enabled_channels(self) -> list[str]:
        try:
            from config_service import ConfigService
            scheduler = ConfigService(self.base_dir).load_all().get("scheduler", {})
            channels = scheduler.get("notification_channels", DEFAULT_CHANNELS)
            if isinstance(channels, str):
                channels = [item.strip() for item in channels.split(",")]
            if isinstance(channels, list):
                return [str(item).strip().lower() for item in channels if str(item).strip() in PROVIDER_TYPES]
        except Exception:
            pass
        return list(DEFAULT_CHANNELS)

    def providers(self) -> list[NotificationProvider]:
        if self._providers is not None:
            return self._providers
        return [PROVIDER_TYPES[name](self.credentials, self.opener) for name in self.enabled_channels()]

    def send(self, message: NotificationMessage) -> NotificationResult:
        result = NotificationResult()
        providers = self.providers()
        if not providers:
            self.last_result = result
            return result
        # Providers are independent network calls.  Run them in parallel so a
        # slow or unavailable channel does not delay every other notification.
        with ThreadPoolExecutor(max_workers=len(providers), thread_name_prefix="notify") as pool:
            futures = {pool.submit(provider.send, message): provider for provider in providers}
            for future in as_completed(futures):
                provider = futures[future]
                try:
                    if future.result():
                        result.succeeded.append(provider.name)
                    else:
                        result.failed[provider.name] = "未配置凭据或服务拒绝请求"
                except Exception as exc:
                    result.failed[provider.name] = _safe_error(exc)
        # Make logs and tests stable even though completion order is not.
        result.succeeded.sort(key=lambda name: [provider.name for provider in providers].index(name))
        self.last_result = result
        return result


def send_domestic_notification_result(
    content: str,
    *,
    title: str = "手游脚本通知",
    status: str = "",
    ai_summary: str = "",
    attachments: Iterable[str] | None = None,
    base_dir: Path | str | None = None,
) -> NotificationResult:
    """Send a message and expose provider-level diagnostics to callers."""
    return NotificationService(base_dir).send(
        NotificationMessage(
            title=title,
            content=content,
            status=status,
            ai_summary=ai_summary,
            attachments=tuple(str(item) for item in (attachments or ()) if str(item).strip()),
        )
    )


def send_domestic_notification(
    content: str,
    *,
    title: str = "手游脚本通知",
    status: str = "",
    ai_summary: str = "",
    attachments: Iterable[str] | None = None,
    base_dir: Path | str | None = None,
) -> bool:
    """Compatibility helper used by the existing WeCom notification module."""
    result = send_domestic_notification_result(
        content,
        title=title,
        status=status,
        ai_summary=ai_summary,
        attachments=attachments,
        base_dir=base_dir,
    )
    if result.failed:
        print("[NotificationService] provider failures: " + "; ".join(
            f"{name}: {reason}" for name, reason in result.failed.items()
        ))
    return result.ok
