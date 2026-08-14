import base64
import hashlib
import json
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import Mock, patch

import ai_analyzer
from notification_service import (
    DingTalkProvider,
    EmailProvider,
    FeishuProvider,
    NotificationMessage,
    NotificationService,
    QmsgProvider,
    ServerChanProvider,
    WeComProvider,
    WxPusherProvider,
)


class MemoryCredentials:
    def __init__(self, values=None):
        self.values = dict(values or {})

    def get_secret(self, name):
        return self.values.get(name)


class Response:
    def __init__(self, value):
        self.value = value

    def read(self):
        return json.dumps(self.value).encode("utf-8")


class NotificationProviderTests(unittest.TestCase):
    def message(self):
        return NotificationMessage(title="运行结果", content="任务已完成", ai_summary="无需补做")

    def opener_for(self, value):
        def opener(request, timeout=0):
            self.last_request = request
            self.last_timeout = timeout
            return Response(value)
        return opener

    def test_each_domestic_http_provider_uses_mock_request(self):
        cases = [
            (WeComProvider, {"wecom_webhook": "https://wecom.test",}, {"errcode": 0}),
            (DingTalkProvider, {"dingtalk_token": "token", "dingtalk_secret": "secret"}, {"errcode": 0}),
            (FeishuProvider, {"feishu_webhook": "https://feishu.test", "feishu_secret": "secret"}, {"code": 0}),
            (WxPusherProvider, {"wxpusher_app_token": "AT_x", "wxpusher_uids": "UID_x"}, {"code": 1000}),
            (ServerChanProvider, {"serverchan_sendkey": "SC_x"}, {"code": 0}),
            (QmsgProvider, {"qmsg_key": "key", "qmsg_qq": "10001", "qmsg_bot_qq": "10002"}, {"success": True}),
        ]
        for provider_type, credentials, response in cases:
            with self.subTest(provider=provider_type.name):
                provider = provider_type(MemoryCredentials(credentials), self.opener_for(response))
                self.assertTrue(provider.send(self.message()))
                request_data = urllib.parse.unquote(self.last_request.data.decode("utf-8"))
                self.assertIn("任务已完成", request_data)

    def test_wxpusher_simple_push_is_supported(self):
        provider = WxPusherProvider(MemoryCredentials({"wxpusher_spt": "SPT_x"}), self.opener_for({"code": 1000}))
        self.assertTrue(provider.send(self.message()))
        self.assertIn("spt", self.last_request.data.decode("utf-8"))

    def test_multiple_channels_are_isolated(self):
        class Good:
            name = "wecom"
            def send(self, message):
                return True

        class Bad:
            name = "dingtalk"
            def send(self, message):
                raise RuntimeError("mock network failure")

        result = NotificationService(providers=[Good(), Bad()]).send(self.message())
        self.assertEqual(result.succeeded, ["wecom"])
        self.assertIn("dingtalk", result.failed)

    def test_wecom_response_error_is_visible_without_webhook_value(self):
        provider = WeComProvider(
            MemoryCredentials({"wecom_webhook": "https://wecom.test"}),
            self.opener_for({"errcode": 40096, "errmsg": "invalid webhook"}),
        )
        result = NotificationService(providers=[provider]).send(self.message())
        self.assertIn("wecom", result.failed)
        self.assertIn("40096", result.failed["wecom"])
        self.assertIn("invalid webhook", result.failed["wecom"])
        self.assertNotIn("wecom.test", result.failed["wecom"])

    def test_wecom_sends_local_debug_screenshot_as_image_message(self):
        requests = []

        def opener(request, timeout=0):
            requests.append(request)
            return Response({"errcode": 0})

        with tempfile.TemporaryDirectory() as directory:
            screenshot = Path(directory) / "debug.png"
            raw = b"\x89PNG\r\n\x1a\nmock-debug-image"
            screenshot.write_bytes(raw)
            provider = WeComProvider(
                MemoryCredentials({"wecom_webhook": "https://wecom.test"}),
                opener,
            )

            self.assertTrue(provider.send(NotificationMessage(
                content="失败报告",
                attachments=(str(screenshot),),
            )))

        self.assertEqual(len(requests), 2)
        markdown_payload = json.loads(requests[0].data.decode("utf-8"))
        image_payload = json.loads(requests[1].data.decode("utf-8"))
        self.assertEqual(markdown_payload["msgtype"], "markdown")
        self.assertEqual(image_payload["msgtype"], "image")
        self.assertEqual(base64.b64decode(image_payload["image"]["base64"]), raw)
        self.assertEqual(image_payload["image"]["md5"], hashlib.md5(raw).hexdigest())

    def test_legacy_wecom_is_default_and_foreign_channels_are_not_created(self):
        with tempfile.TemporaryDirectory() as directory:
            service = NotificationService(directory)
            self.assertEqual(service.enabled_channels(), ["wecom"])
            config = service.base_dir / "config"
            config.mkdir(parents=True, exist_ok=True)
            (config / "scheduler.json").write_text(json.dumps({
                "notification_channels": ["wecom", "telegram", "discord", "onebot"]
            }), encoding="utf-8")
            self.assertEqual(service.enabled_channels(), ["wecom"])

    def test_ai_summary_is_in_common_message_body(self):
        body = NotificationMessage(content="正文", ai_summary="AI 诊断").text()
        self.assertIn("AI 诊断", body)

    @patch("notification_service.smtplib.SMTP_SSL")
    def test_email_uses_qq_ssl_and_authorization_code(self, smtp_ssl):
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        smtp_ssl.return_value = client
        provider = EmailProvider(MemoryCredentials({
            "email_account": "tester@qq.com",
            "email_to": "receiver@example.com",
            "email_authorization_code": "auth-code",
        }))
        self.assertTrue(provider.send(self.message()))
        smtp_ssl.assert_called_once_with("smtp.qq.com", 465, timeout=10)
        client.login.assert_called_once_with("tester@qq.com", "auth-code")

    @patch("notification_service.smtplib.SMTP_SSL")
    def test_email_attaches_debug_screenshot(self, smtp_ssl):
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        smtp_ssl.return_value = client
        # Valid 1x1 PNG so MIMEImage can identify the subtype.
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        with tempfile.TemporaryDirectory() as directory:
            screenshot = Path(directory) / "debug.png"
            screenshot.write_bytes(png)
            provider = EmailProvider(MemoryCredentials({
                "email_account": "tester@qq.com",
                "email_to": "receiver@example.com",
                "email_authorization_code": "auth-code",
            }))
            self.assertTrue(provider.send(NotificationMessage(
                content="失败报告",
                attachments=(str(screenshot),),
            )))

        raw_message = client.sendmail.call_args.args[2]
        self.assertIn('filename="debug.png"', raw_message)
        self.assertIn("Content-Type: image/png", raw_message)

    @patch("notification_service.smtplib.SMTP")
    def test_email_supports_starttls(self, smtp):
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        smtp.return_value = client
        provider = EmailProvider(MemoryCredentials({
            "email_account": "tester@163.com",
            "email_authorization_code": "auth-code",
            "smtp_port": "587",
        }))
        self.assertTrue(provider.send(self.message()))
        client.starttls.assert_called_once()


class AiProviderTests(unittest.TestCase):
    @patch.object(ai_analyzer, "_load_scheduler", return_value={
        "ai_enabled": True,
        "ai_provider": "qwen",
        "ai_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "ai_model": "qwen-plus",
    })
    @patch.object(ai_analyzer, "_get_api_key", return_value="qwen-key")
    @patch("ai_analyzer.urllib.request.urlopen")
    def test_openai_compatible_provider_route(self, urlopen, _key, _scheduler):
        urlopen.return_value = Response({"choices": [{"message": {"content": "分析结果"}}]})
        self.assertEqual(ai_analyzer._call_llm([{"role": "user", "content": "日志"}]), "分析结果")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions")
        self.assertIn("qwen-plus", request.data.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
