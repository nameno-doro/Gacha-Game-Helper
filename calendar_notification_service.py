"""Calendar notification policy shared by the Fluent UI and tests."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable, Iterable

import ai_analyzer
import wecom_bot


def event_id(event: object) -> str:
    """Return a stable identifier for notification de-duplication."""
    return str(
        getattr(event, "dynamic_id", "")
        or getattr(event, "source_url", "")
        or f"{getattr(event, 'game_id', '')}|{getattr(event, 'event_type', '')}|{getattr(event, 'title', '')}"
    )


def event_payload(event: object, game_name: str) -> dict[str, str]:
    start = getattr(event, "start_time", None)
    return {
        "game_name": game_name,
        "event_type": str(getattr(event, "event_type", getattr(event, "type", ""))),
        "title": str(getattr(event, "title", "")),
        "raw_text": str(getattr(event, "raw_text", "")),
        "start_time": start.strftime("%Y-%m-%d") if start else "",
        "source_url": str(getattr(event, "source_url", "")),
    }


def build_summary_template(items: Iterable[tuple[str, object]], title: str = "游戏更新汇总") -> str:
    lines = [f"## {title}\n"]
    seen: set[str] = set()
    for game_name, event in items:
        key = event_id(event)
        if key in seen:
            continue
        seen.add(key)
        event_title = str(getattr(event, "title", "新内容即将上线")).replace("#", "").strip()[:80]
        source_url = str(getattr(event, "source_url", ""))
        start = getattr(event, "start_time", None)
        date_text = start.strftime("%Y-%m-%d") if start else "日期待定"
        lines.append(f"**{game_name}** · {date_text}\n> {event_title or '新内容即将上线'}")
        if source_url:
            lines.append(f"> [查看详情]({source_url})")
        lines.append("")
    return "\n".join(lines) if len(lines) > 1 else ""


class CalendarNotificationService:
    """Send de-duplicated calendar summaries and date reminders."""

    def __init__(
        self,
        config_service: object,
        now: Callable[[], datetime] = datetime.now,
        send_markdown: Callable[[str], bool] = wecom_bot._send_markdown,
    ) -> None:
        self.config_service = config_service
        self.now = now
        self.send_markdown = send_markdown

    def _state(self) -> tuple[dict, dict]:
        config = self.config_service.load_all()
        return config, config["state"].setdefault("bili_tracker", {})

    def _save(self, config: dict) -> None:
        self.config_service.save_all(config)

    @staticmethod
    def _notifiable(tracker: object, event: object) -> bool:
        checker = getattr(tracker, "is_notifiable_event", None)
        return bool(checker(event)) if checker else True

    def push_new_event_summary(self, events: Iterable[object], tracker: object) -> str:
        config, state = self._state()
        if not config["scheduler"].get("notify_calendar", True):
            return "日历通知已关闭"
        pushed_ids = set(map(str, state.get("pushed_event_ids", [])))
        items = [
            (tracker.get_game_name(event.game_id), event)
            for event in events
            if self._notifiable(tracker, event) and event_id(event) not in pushed_ids
        ]
        if not items:
            return "没有需要推送的新事件"

        today = self.now().date().isoformat()
        if state.get("last_summary_push") == today:
            return "今日已发送过更新汇总"
        payloads = [event_payload(event, game_name) for game_name, event in items]
        content = ai_analyzer.summarize_updates(payloads) or build_summary_template(items)
        if not content or not self.send_markdown(content):
            return "更新汇总发送失败"

        pushed_ids.update(event_id(event) for _, event in items)
        state["last_summary_push"] = today
        state["pushed_event_ids"] = sorted(pushed_ids)[-2000:]
        self._save(config)
        return f"已汇总推送 {len(items)} 条新事件"

    def push_date_reminders(self, tracker: object) -> str:
        config, state = self._state()
        if not config["scheduler"].get("notify_calendar", True):
            return "日历通知已关闭"
        now = self.now()
        today = now.date()
        tomorrow = today + timedelta(days=1)
        sent = dict(state.get("calendar_sent", {}))
        today_items: list[tuple[str, object]] = []
        tomorrow_items: list[tuple[str, object]] = []
        for event in tracker.get_all_events():
            start = getattr(event, "start_time", None)
            if not start or not self._notifiable(tracker, event):
                continue
            game_name = tracker.get_game_name(event.game_id)
            if start.date() == today and sent.get(f"today|{event_id(event)}") != today.isoformat():
                today_items.append((game_name, event))
            elif start.date() == tomorrow and sent.get(f"tomorrow|{event_id(event)}") != today.isoformat():
                tomorrow_items.append((game_name, event))

        sent_count = 0
        for label, items, prefix in (
            ("今日更新提醒", today_items, "today"),
            ("明天更新预告", tomorrow_items, "tomorrow"),
        ):
            content = build_summary_template(items, label)
            if content and self.send_markdown(content):
                sent_count += len(items)
                for _, event in items:
                    sent[f"{prefix}|{event_id(event)}"] = today.isoformat()
        if sent_count:
            state["calendar_sent"] = sent
            self._save(config)
        return f"已发送 {sent_count} 条日期提醒" if sent_count else "没有待发送的日期提醒"
