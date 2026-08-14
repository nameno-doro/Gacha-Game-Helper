from types import SimpleNamespace
from unittest.mock import Mock, patch

from bili_tracker import BiliTracker


def test_ai_enrichment_runs_automatically_when_key_is_available():
    tracker = object.__new__(BiliTracker)
    fetched = SimpleNamespace(
        dynamic_id="event-1",
        ai_type="",
        ai_subtype="",
        ai_summary="",
        ai_start=None,
        ai_end=None,
    )
    persisted = SimpleNamespace(
        dynamic_id="event-1",
        ai_type="activity",
        ai_subtype="卡池开放",
        ai_summary="AI 摘要",
        ai_start="2026-08-01",
        ai_end="2026-08-08",
    )
    tracker.ai_enrich = Mock(return_value=1)
    tracker.get_all_events = Mock(return_value=[persisted])

    with patch("ai_analyzer._get_api_key", return_value="test-key"):
        assert tracker._auto_ai_enrich([fetched]) == 1

    tracker.ai_enrich.assert_called_once_with()
    assert fetched.ai_summary == "AI 摘要"
    assert fetched.ai_subtype == "卡池开放"


def test_ai_enrichment_is_skipped_without_enabled_key():
    tracker = object.__new__(BiliTracker)
    tracker.ai_enrich = Mock(return_value=1)

    with patch("ai_analyzer._get_api_key", return_value=""):
        assert tracker._auto_ai_enrich([]) == 0

    tracker.ai_enrich.assert_not_called()
