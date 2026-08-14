import asyncio
import threading
import unittest

from bilibili_api.login_v2 import QrCodeLoginEvents

from bili_qr_login import (
    BILI_COOKIE_SECRET_NAMES,
    BiliQrLoginCancelled,
    BiliQrLoginError,
    BiliQrLoginService,
    clear_bili_cookies,
    has_bili_cookies,
)


class MemoryStore:
    def __init__(self):
        self.values = {"bili_cookie": "legacy-cookie"}

    def set_secret(self, name, value):
        if value:
            self.values[name] = value
        else:
            self.values.pop(name, None)

    def get_secret(self, name):
        return self.values.get(name)

    def delete_secret(self, name):
        self.values.pop(name, None)


class FakePicture:
    content = b"fake-png"


class FakeCredential:
    def __init__(self, *, valid=True, buvid_error=False):
        self.valid = valid
        self.buvid_error = buvid_error

    async def check_valid(self):
        return self.valid

    def get_cookies(self):
        return {
            "SESSDATA": "session-value",
            "bili_jct": "csrf-value",
            "DedeUserID": "12345",
            "ac_time_value": "refresh-value",
        }

    async def get_buvid_cookies(self):
        if self.buvid_error:
            raise RuntimeError("SPI unavailable")
        return {"buvid3": "device-3", "buvid4": "device-4"}


class FakeLogin:
    def __init__(self, states, credential=None):
        self.states = list(states)
        self.credential = credential or FakeCredential()

    async def generate_qrcode(self):
        return None

    def get_qrcode_picture(self):
        return FakePicture()

    async def check_state(self):
        return self.states.pop(0)

    def get_credential(self):
        return self.credential


class BiliQrLoginTests(unittest.TestCase):
    def test_qr_login_saves_all_supported_cookie_fields_without_exposing_values(self):
        store = MemoryStore()
        login = FakeLogin([
            QrCodeLoginEvents.SCAN,
            QrCodeLoginEvents.CONF,
            QrCodeLoginEvents.DONE,
        ])
        qr_images = []
        statuses = []

        result = asyncio.run(BiliQrLoginService(
            store,
            login_factory=lambda: login,
            poll_interval=0,
        ).login(
            on_qrcode=qr_images.append,
            on_status=statuses.append,
            cancel_event=threading.Event(),
        ))

        self.assertEqual(qr_images, [b"fake-png"])
        self.assertEqual(set(result.saved_fields), set(BILI_COOKIE_SECRET_NAMES))
        self.assertEqual(store.values, {
            "bili_sessdata": "session-value",
            "bili_jct": "csrf-value",
            "bili_buvid3": "device-3",
            "bili_buvid4": "device-4",
            "bili_dedeuserid": "12345",
            "bili_ac_time_value": "refresh-value",
        })
        combined_status = " ".join(statuses)
        self.assertNotIn("session-value", combined_status)
        self.assertNotIn("csrf-value", combined_status)

    def test_qr_login_rejects_invalid_credential_before_saving(self):
        store = MemoryStore()
        login = FakeLogin([QrCodeLoginEvents.DONE], FakeCredential(valid=False))

        with self.assertRaisesRegex(BiliQrLoginError, "凭据无效"):
            asyncio.run(BiliQrLoginService(
                store,
                login_factory=lambda: login,
                poll_interval=0,
            ).login(
                on_qrcode=lambda _image: None,
                on_status=lambda _message: None,
                cancel_event=threading.Event(),
            ))

        self.assertEqual(store.values, {"bili_cookie": "legacy-cookie"})

    def test_qr_login_keeps_valid_account_cookies_when_buvid_lookup_fails(self):
        store = MemoryStore()
        login = FakeLogin([QrCodeLoginEvents.DONE], FakeCredential(buvid_error=True))

        result = asyncio.run(BiliQrLoginService(
            store,
            login_factory=lambda: login,
            poll_interval=0,
        ).login(
            on_qrcode=lambda _image: None,
            on_status=lambda _message: None,
            cancel_event=threading.Event(),
        ))

        self.assertIn("SESSDATA", result.saved_fields)
        self.assertEqual(store.values["bili_sessdata"], "session-value")
        self.assertNotIn("bili_buvid3", store.values)
        self.assertNotIn("bili_buvid4", store.values)

    def test_qr_login_honors_cancellation_before_requesting_qrcode(self):
        cancelled = threading.Event()
        cancelled.set()

        with self.assertRaises(BiliQrLoginCancelled):
            asyncio.run(BiliQrLoginService(
                MemoryStore(),
                login_factory=lambda: FakeLogin([]),
                poll_interval=0,
            ).login(
                on_qrcode=lambda _image: None,
                on_status=lambda _message: None,
                cancel_event=cancelled,
            ))

    def test_clear_bili_cookies_removes_current_and_legacy_secrets(self):
        store = MemoryStore()
        store.values.update({name: "secret" for name in BILI_COOKIE_SECRET_NAMES.values()})

        self.assertTrue(has_bili_cookies(store))
        clear_bili_cookies(store)

        self.assertEqual(store.values, {})
        self.assertFalse(has_bili_cookies(store))


if __name__ == "__main__":
    unittest.main()
