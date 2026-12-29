import tempfile
import unittest
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from calendar_notification_service import CalendarNotificationService, build_summary_template
from config_service import ConfigService


@dataclass
class Event:
    game_id: str
    dynamic_id: str
    title: str
    start_time: datetime
    source_url: str = "https://example.invalid/event"
    event_type: str = "version"
    raw_text: str = ""


class Tracker:
    def __init__(self, events):
        self.events = events

    @staticmethod
    def is_notifiable_event(_event):
        return True

    @staticmethod
    def get_game_name(_game_id):
        return "测试游戏"

    def get_all_events(self):
        return self.events


class CalendarNotificationServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.config = ConfigService(Path(self.temp.name))
        self.config.load_all()
        self.messages = []
        self.now = datetime(2026, 7, 17, 9, 0)
        # 通知内容只测试模板/去重逻辑；AI 汇总会访问外部 LLM 接口，
        # 必须打桩回落到 build_summary_template，避免真实网络调用。
        self.ai_patch = patch("ai_analyzer.summarize_updates", return_value="")
        self.ai_patch.start()
        self.addCleanup(self.ai_patch.stop)
        self.service = CalendarNotificationService(
            self.config, now=lambda: self.now, send_markdown=lambda text: not self.messages.append(text)
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_summary_template_contains_game_date_and_link(self):
        event = Event("game", "1", "#版本更新", datetime(2026, 7, 17, 10, 0))
        text = build_summary_template([("测试游戏", event)])
        self.assertIn("测试游戏", text)
        self.assertIn("2026-07-17", text)
        self.assertIn("查看详情", text)

    def test_date_reminders_are_deduplicated(self):
        events = [
            Event("game", "today", "今日版本", datetime(2026, 7, 17, 10, 0)),
            Event("game", "tomorrow", "明日版本", datetime(2026, 7, 18, 10, 0)),
        ]
        tracker = Tracker(events)
        self.assertIn("2", self.service.push_date_reminders(tracker))
        self.assertEqual(1, len(self.messages))
        self.assertIn("已检查", self.service.push_date_reminders(tracker))
        self.assertEqual(1, len(self.messages))

    def test_date_reminders_wait_until_six_and_run_once_per_day(self):
        self.now = datetime(2026, 7, 17, 5, 59)
        tracker = Tracker([Event("game", "before-six", "今日版本", datetime(2026, 7, 17, 10, 0))])
        self.assertIn("等待每日", self.service.push_date_reminders(tracker))
        self.assertEqual([], self.messages)
        self.now = datetime(2026, 7, 17, 6, 0)
        self.assertIn("1", self.service.push_date_reminders(tracker))
        self.assertEqual(1, len(self.messages))
        self.assertIn("已检查", self.service.push_date_reminders(tracker))
        self.assertEqual(1, len(self.messages))

    def test_date_reminder_skips_event_already_sent_in_ai_summary(self):
        event = Event("game", "shared", "新版本", datetime(2026, 7, 17, 10, 0))
        config = self.config.load_all()
        config["state"]["bili_tracker"] = {"pushed_event_ids": ["shared"]}
        self.config.save_all(config)
        self.now = datetime(2026, 7, 17, 6, 0)
        self.assertIn("没有待发送", self.service.push_date_reminders(Tracker([event])))
        self.assertEqual(0, len(self.messages))

    def test_new_event_summary_is_persistently_deduplicated(self):
        event = Event("game", "new-event", "新版本", datetime(2026, 7, 20, 10, 0))
        tracker = Tracker([event])
        self.assertIn("1", self.service.push_new_event_summary([event], tracker))
        self.assertEqual(1, len(self.messages))
        self.assertIn("没有需要推送", self.service.push_new_event_summary([event], tracker))
        self.assertEqual(1, len(self.messages))


if __name__ == "__main__":
    unittest.main()
