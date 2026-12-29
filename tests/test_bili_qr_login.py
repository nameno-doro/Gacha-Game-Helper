import asyncio
import threading
import unittest
from http.cookiejar import CookieJar

from bilibili_api.login_v2 import QrCodeLoginEvents

from bili_qr_login import (
    BILI_COOKIE_SECRET_NAMES,
    BiliQrLoginCancelled,
    BiliQrLoginError,
    BiliQrLoginService,
    BiliWebQrLogin,
    clear_bili_cookies,
    extract_login_cookies,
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


class FakeHeaders:
    def __init__(self, set_cookie_headers):
        self.set_cookie_headers = set_cookie_headers

    def get_list(self, name):
        return list(self.set_cookie_headers) if name.lower() == "set-cookie" else []


class FakeResponse:
    def __init__(self, payload, set_cookie_headers=()):
        self.payload = payload
        self.headers = FakeHeaders(set_cookie_headers)

    def json(self):
        return self.payload


class FakeHttpSession:
    def __init__(self, response):
        self.response = response
        self.cookies = type("Cookies", (), {"jar": CookieJar()})()

    def get(self, *_args, **_kwargs):
        return self.response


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

    def test_extract_login_cookies_reads_callback_url_case_insensitively(self):
        cookies = extract_login_cookies(
            "https://passport.biligame.com/crossDomain?"
            "DedeUserID=123&sessdata=token%2Cvalue&BILI_JCT=csrf"
        )

        self.assertEqual(cookies, {
            "DedeUserID": "123",
            "SESSDATA": "token,value",
            "bili_jct": "csrf",
        })

    def test_extract_login_cookies_falls_back_to_set_cookie_headers(self):
        cookies = extract_login_cookies(
            "https://passport.biligame.com/crossDomain?gourl=https%3A%2F%2Fbilibili.com",
            [
                "SESSDATA=session-from-header; Path=/; Domain=bilibili.com; HttpOnly; Secure",
                "bili_jct=csrf-from-header; Path=/; Domain=bilibili.com",
                "DedeUserID=456; Path=/; Domain=bilibili.com",
            ],
        )

        self.assertEqual(cookies["SESSDATA"], "session-from-header")
        self.assertEqual(cookies["bili_jct"], "csrf-from-header")
        self.assertEqual(cookies["DedeUserID"], "456")

    def test_web_qr_poll_builds_credential_from_set_cookie_headers(self):
        response = FakeResponse(
            {
                "code": 0,
                "data": {
                    "code": 0,
                    "url": "https://passport.biligame.com/crossDomain?gourl=x",
                    "refresh_token": "refresh-value",
                },
            },
            [
                "SESSDATA=session-from-header; Path=/; Domain=bilibili.com; HttpOnly",
                "bili_jct=csrf-from-header; Path=/; Domain=bilibili.com",
                "DedeUserID=789; Path=/; Domain=bilibili.com",
            ],
        )
        login = BiliWebQrLogin(FakeHttpSession(response))
        login._qr_key = "test-key"

        state = asyncio.run(login.check_state())
        cookies = login.get_credential().get_cookies()

        self.assertEqual(state, QrCodeLoginEvents.DONE)
        self.assertEqual(cookies["SESSDATA"], "session-from-header")
        self.assertEqual(cookies["bili_jct"], "csrf-from-header")
        self.assertEqual(cookies["DedeUserID"], "789")
        self.assertEqual(cookies["ac_time_value"], "refresh-value")


if __name__ == "__main__":
    unittest.main()
