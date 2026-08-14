from types import SimpleNamespace

from app_ui.main_window import calendar_event_blocks_scheduling


def test_activity_ai_classification_overrides_stale_version_type():
    event = SimpleNamespace(event_type="version", ai_type="活动")

    assert calendar_event_blocks_scheduling(event) is False


def test_version_or_maintenance_ai_classification_blocks_scheduling():
    assert calendar_event_blocks_scheduling(
        SimpleNamespace(event_type="activity", ai_type="版本更新")
    ) is True
    assert calendar_event_blocks_scheduling(
        SimpleNamespace(event_type="activity", ai_type="维护")
    ) is True


def test_parser_type_is_used_when_ai_classification_is_missing():
    assert calendar_event_blocks_scheduling(
        SimpleNamespace(event_type="version", ai_type="")
    ) is True
    assert calendar_event_blocks_scheduling(
        SimpleNamespace(event_type="maintenance", ai_type=None)
    ) is True
    assert calendar_event_blocks_scheduling(
        SimpleNamespace(event_type="activity", ai_type=None)
    ) is False


def test_version_preview_does_not_block_daily_scheduling():
    assert calendar_event_blocks_scheduling(
        SimpleNamespace(event_type="version", ai_type="版本更新", ai_subtype="版本前瞻")
    ) is False
    assert calendar_event_blocks_scheduling(
        SimpleNamespace(event_type="maintenance", title="版本前瞻：新内容介绍", raw_text="")
    ) is False
