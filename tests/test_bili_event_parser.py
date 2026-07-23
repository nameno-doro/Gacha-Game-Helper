import sys
import types
import unittest
from datetime import timedelta
from unittest.mock import patch


try:
    import bilibili_api  # noqa: F401
except ModuleNotFoundError:
    # 解析器本身不需要网络 SDK；让最小测试环境可以独立覆盖正则。
    sys.modules["bilibili_api"] = types.SimpleNamespace(user=types.SimpleNamespace())

from bili_tracker import BiliTracker, EventParser, RawDynamic


class BiliEventParserTests(unittest.TestCase):
    @staticmethod
    def dynamic(text: str) -> RawDynamic:
        return RawDynamic("test-dynamic", 1, text, 0, "https://example.invalid")

    def test_date_range_accepts_spaces_and_same_day_end_time(self):
        start, end = EventParser._extract_dates(
            "维护时间：2026 年 7 月 16 日（四）07:50 ～ 12:30"
        )
        self.assertEqual(start.isoformat(), "2026-07-16T07:50:00")
        self.assertEqual(end.isoformat(), "2026-07-16T12:30:00")

    def test_date_range_accepts_mixed_year_and_chinese_time(self):
        start, end = EventParser._extract_dates(
            "活动时间：2026年4月25日 - 5月5日晚上11点59分"
        )
        self.assertEqual(start.isoformat(), "2026-04-25T00:00:00")
        self.assertEqual(end.isoformat(), "2026-05-05T23:59:00")

    def test_relative_date_and_duration(self):
        start, end = EventParser._extract_dates("即日起至2026年7月27日2:59")
        self.assertEqual(start.hour, 0)
        self.assertEqual(end.isoformat(), "2026-07-27T02:59:00")

        start, end = EventParser._extract_dates("7月10日起，活动持续3天")
        self.assertEqual(end - start, timedelta(days=3))

    def test_cross_year_range_rolls_end_year_forward(self):
        start, end = EventParser._extract_dates("12月20日～1月5日")
        self.assertEqual(end.year, start.year + 1)
        self.assertEqual((end.month, end.day), (1, 5))

    def test_version_number_is_not_parsed_as_numeric_date(self):
        self.assertEqual(EventParser._extract_dates("3.5版本已开启"), (None, None))
        self.assertEqual(
            EventParser._extract_dates("下载地址：https://example.invalid/2026/07/21"),
            (None, None),
        )

    def test_ai_end_date_is_inclusive_for_gantt_duration(self):
        end = BiliTracker._parse_ai_datetime("2026-08-06", end=True)
        self.assertEqual(end.isoformat(), "2026-08-06T23:59:59")

    def test_activity_wins_over_fixed_version_footer(self):
        event = EventParser.parse_one(self.dynamic(
            "《游戏》限时活动开启！\n"
            "活动时间：2026年7月16日10:00 ~ 2026年8月6日03:59\n"
            "————————\n"
            "《游戏》全新版本已上线！游戏下载地址：https://example.invalid"
        ))
        self.assertIsNotNone(event)
        self.assertEqual(event.event_type, "activity")
        self.assertEqual(event.end_time.isoformat(), "2026-08-06T03:59:00")

    def test_maintenance_end_qualifier_does_not_turn_skin_sale_into_maintenance(self):
        event = EventParser.parse_one(self.dynamic(
            "时装商店将上架限定时装，售卖时间：2026/07/21更新维护结束后"
            " ~ 2026/08/11 10:59"
        ))
        self.assertIsNotNone(event)
        self.assertEqual(event.event_type, "activity")

    def test_display_only_dynamic_is_not_promoted_by_version_tag(self):
        event = EventParser.parse_one(self.dynamic(
            "#游戏# #游戏3.5版本#\n《游戏》过场动画 | 终局\n"
            "————————\n《游戏》3.5版本已开启！"
        ))
        self.assertIsNone(event)

    def test_calendar_hidden_event_is_excluded_from_notifications(self):
        event = types.SimpleNamespace(
            calendar_hidden=True,
            ai_subtype="游戏内活动",
            ai_type="活动",
            event_type="activity",
        )
        self.assertFalse(BiliTracker.is_notifiable_event(event))

    def test_calendar_soft_delete_keeps_cached_event(self):
        tracker = object.__new__(BiliTracker)
        tracker.config = {
            "events": {
                "game": {
                    "events": [{"dynamic_id": "dynamic-1", "title": "测试事件"}],
                },
            },
        }
        with patch("bili_tracker.ConfigManager.save") as save:
            self.assertTrue(tracker.set_calendar_hidden("dynamic-1"))
        self.assertEqual(
            tracker.config["events"]["game"]["events"],
            [{"dynamic_id": "dynamic-1", "title": "测试事件", "calendar_hidden": True}],
        )
        save.assert_called_once_with(tracker.config)


if __name__ == "__main__":
    unittest.main()
