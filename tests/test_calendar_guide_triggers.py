"""日历卡池开放 → 攻略图自动搜索链路的回归测试。

对应 2026-10-15 排查出的四个问题：
1. UI 侧与服务侧卡池判定口径不一致（UI 只认标题里的「卡池」两字），实测一天里
   119 条卡池事件中有 42 条被 UI 漏判；
2. 「每天只检查一次」的内存标记导致当天较晚同步入库的事件永久漏掉
   （当天 12:53 检查时事件还没入库，12:55 入库后不再检查）；
3. 检索请求间歇性失败（search 请求失败）后当天不再重试；
4. 跳过与失败分支只写内存状态，索引与界面日志都无痕。
"""

import asyncio
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from bili_guide_service import (
    MAX_TRIGGER_ATTEMPTS,
    GuideDiscoveryService,
    due_calendar_guide_events,
    is_pool_event,
    should_retry_trigger,
)

TODAY = date(2026, 10, 15)


def _event(
    trigger_id: str = "1",
    *,
    title: str = "",
    raw_text: str = "",
    ai_summary: str = "",
    ai_subtype: str | None = None,
    event_type: str = "activity",
    ai_start: str | None = "2026-10-15T00:00:00",
    start_time: str | None = None,
    hidden: bool = False,
):
    """构造一个最小可用的事件对象（字段与 GameUpdateEvent 对齐）。"""
    return SimpleNamespace(
        dynamic_id=trigger_id,
        game_id="game",
        event_type=event_type,
        title=title,
        raw_text=raw_text,
        ai_summary=ai_summary,
        ai_subtype=ai_subtype,
        ai_start=ai_start,
        start_time=start_time,
        calendar_hidden=hidden,
    )


# ---- ① 判定口径统一 -------------------------------------------------


def test_pool_event_detection_accepts_ai_subtype_and_keyword_variants():
    """AI 分类为卡池开放，或 activity 类公告命中抽取关键词，都算卡池事件。"""
    assert is_pool_event(_event(ai_subtype="卡池开放", title="任意标题"))
    # 这类公告标题里没有「卡池」两字，正是旧 UI 判定会漏掉的形态。
    assert is_pool_event(_event(title="「万物更新」特许寻访开放期间，6星干员【祀】获取概率提升！"))
    assert is_pool_event(_event(title="限定唤取开启"))
    assert is_pool_event(_event(raw_text="招募概率提升"))


def test_pool_event_detection_rejects_ordinary_events():
    """普通活动、版本更新、皮肤售卖不得被误判成卡池。"""
    assert not is_pool_event(_event(title="限时活动「遥远的塔」现已开启"))
    assert not is_pool_event(_event(event_type="version", title="版本更新说明"))
    assert not is_pool_event(_event(event_type="maintenance", title="预下载现已开启"))


# ---- ② 重试策略 -----------------------------------------------------


def test_should_retry_trigger_retries_transient_failures_but_not_terminal_states():
    """首次触发与瞬时失败可重试；已完成或事件本身不适合检索的终态不重试。"""
    assert should_retry_trigger({})[0] is True
    assert should_retry_trigger({"status": "success"})[0] is False
    assert should_retry_trigger({"status": "partial"})[0] is False
    assert should_retry_trigger({"status": "no_search_subjects"})[0] is False
    assert should_retry_trigger({"status": "not_triggered"})[0] is False
    # request_failed 这类失败在尝试次数未用尽前应重试（原来的行为是当天直接放弃）
    retry, reason = should_retry_trigger({"status": "failed", "attempt_count": 1})
    assert retry is True
    assert "2" in reason
    retry, reason = should_retry_trigger({"status": "failed", "attempt_count": MAX_TRIGGER_ATTEMPTS})
    assert retry is False
    assert str(MAX_TRIGGER_ATTEMPTS) in reason


# ---- ③ 增量补触发（晚入库事件） --------------------------------------


def test_due_events_include_late_synced_pool_events_and_skip_finished_ones():
    """当天晚些时候才入库、从未触发过的卡池事件必须被补触发。"""
    events = [
        _event("late", ai_subtype="卡池开放", title="「灿烂的星」限定棋盘即将开启"),
        _event("done", ai_subtype="卡池开放", title="已检索完成的卡池"),
        _event("yesterday", ai_subtype="卡池开放", ai_start="2026-10-14T00:00:00", title="昨天开启的卡池"),
        _event("hidden", ai_subtype="卡池开放", hidden=True, title="被隐藏的卡池"),
        _event("plain", title="限时签到活动"),
        _event("", ai_subtype="卡池开放"),  # 缺少 dynamic_id，无法作为触发键
    ]
    statuses = {"done": {"status": "success"}, "failed-once": {"status": "failed", "attempt_count": 1}}
    due = due_calendar_guide_events(events, TODAY, statuses.get)
    assert [event.dynamic_id for event, _ in due] == ["late"]


def test_due_events_retry_failed_pool_event_until_attempts_exhausted():
    """上次请求失败的事件应重新进入待触发列表，用尽尝试次数后退出。"""
    events = [_event("flaky", ai_subtype="卡池开放", title="检索失败过的卡池")]
    retry_due = due_calendar_guide_events(events, TODAY, lambda _tid: {"status": "failed", "attempt_count": 1})
    assert [event.dynamic_id for event, _ in retry_due] == ["flaky"]
    give_up = due_calendar_guide_events(
        events, TODAY, lambda _tid: {"status": "failed", "attempt_count": MAX_TRIGGER_ATTEMPTS}
    )
    assert give_up == []


# ---- ④ 状态留痕（可观测 / 可重试的前提） -----------------------------


def test_trigger_status_and_attempt_count_are_persisted(tmp_path: Path):
    """尝试次数与状态都落盘；更新状态不会清空尝试次数，重启后依然可读。"""
    service = GuideDiscoveryService(tmp_path)
    assert service.get_trigger_status("evt") == {}
    assert service.mark_trigger_attempt("evt") == 1
    assert service.mark_trigger_attempt("evt") == 2
    service._record_trigger_status("evt", {"status": "no_search_subjects", "error_message": "无对象"})
    status = service.get_trigger_status("evt")
    assert status["status"] == "no_search_subjects"
    assert status["attempt_count"] == 2
    assert status["error_message"] == "无对象"
    # 新建实例（模拟重启程序）读取同一份索引，计数与状态都不丢
    reloaded = GuideDiscoveryService(tmp_path).get_trigger_status("evt")
    assert reloaded["status"] == "no_search_subjects"
    assert reloaded["attempt_count"] == 2


def test_discover_for_event_records_skipped_reasons_in_index(tmp_path: Path):
    """非卡池事件与隐藏事件的跳过原因必须落盘，不再静默。"""
    service = GuideDiscoveryService(tmp_path)
    plain = {
        "dynamic_id": "plain-1",
        "game_id": "game",
        "event_type": "activity",
        "title": "限时签到活动",
        "raw_text": "",
        "ai_summary": "",
    }
    asyncio.run(service.discover_for_event(plain))
    assert service.get_trigger_status("plain-1")["status"] == "not_triggered"

    hidden = dict(plain, dynamic_id="hidden-1", calendar_hidden=True)
    asyncio.run(service.discover_for_event(hidden))
    assert service.get_trigger_status("hidden-1")["status"] == "hidden_event"


def test_discover_for_event_records_missing_subjects_instead_of_silence(tmp_path: Path):
    """卡池事件但提取不出检索对象时，要记录 no_search_subjects 而不是无痕跳过。"""
    service = GuideDiscoveryService(tmp_path)
    event = {
        "dynamic_id": "pool-1",
        "game_id": "game",
        "event_type": "version",
        "title": "· 开放时间：版本更新后开启",
        "raw_text": "· 开放时间：版本更新后开启",
        "ai_subtype": "卡池开放",
        "start_time": "2026-10-15T00:00:00",
    }
    asyncio.run(service.discover_for_event(event))
    status = service.get_trigger_status("pool-1")
    assert status["status"] == "no_search_subjects"
    assert status["error_message"]


def test_is_queued_detects_pending_event(tmp_path: Path):
    """两条触发路径靠 is_queued 互斥，避免同一事件重复检索。"""
    service = GuideDiscoveryService(tmp_path)
    assert service.is_queued("evt-1") is False
    assert service.enqueue("calendar_event", "evt-1", game_id="game", event_snapshot={"dynamic_id": "evt-1"}) is True
    assert service.is_queued("evt-1") is True
