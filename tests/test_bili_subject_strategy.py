import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import ai_analyzer
from bili_guide_service import GuideDiscoveryService, normalize_subject_query


def _event(raw_text: str, title: str = ""):
    return SimpleNamespace(
        title=title,
        raw_text=raw_text,
        ai_summary="第二期活动开放",
        ai_subjects=[],
    )


def test_legacy_mixed_pool_notice_does_not_use_marketing_pool_names():
    event = _event(
        "「斟雨祝荷风」、「飞星自春天启航」角色活动唤取，"
        "「栖霞饮露」、「永远的启明星」武器活动唤取限时开启！"
    )
    assert GuideDiscoveryService.event_subjects(event, {}) == []


def test_legacy_specific_pool_notice_extracts_named_objects():
    event = _event(
        "活动期间，5星角色「穗穗」，4星角色「白芷」、「莫特斐」、「灯灯」"
        "唤取概率限时提升！"
    )
    subjects = GuideDiscoveryService.event_subjects(event, {})
    assert subjects == ["穗穗"]
    records = GuideDiscoveryService.event_subject_records(event, {})
    assert [item["name"] for item in records] == ["穗穗"]
    assert records[0]["is_up"] is True


def test_single_character_up_name_is_not_dropped():
    event = _event("全新干员「诀」「梨诺」即将登场")
    assert GuideDiscoveryService.event_subjects(event, {}) == ["诀", "梨诺"]


def test_normalize_subject_query_removes_boundary_whitespace_and_invisible_chars():
    value = "\ufeff\u200b\r\n  克莱妲\t\u200b\n"
    assert normalize_subject_query(value) == "克莱妲"


def test_ai_subjects_are_game_agnostic_and_take_priority():
    event = _event("版本活动", title="宣传标题")
    event.ai_subjects = [
        {"name": "星际干员·甲", "kind": "operator", "evidence": "原文明确"},
        {"name": "限定卡牌乙", "kind": "card", "evidence": "原文明确"},
    ]
    assert GuideDiscoveryService.event_subjects(event, {}) == ["星际干员·甲", "限定卡牌乙"]


def test_queries_are_generated_per_subject_without_generic_summary_terms(tmp_path: Path):
    service = GuideDiscoveryService(tmp_path)
    with patch.object(service, "_module_config", return_value={
        "games": {"game": {"game_aliases": ["测试游戏"], "guide_keywords": ["攻略", "养成"]}},
        "global": {},
    }):
        queries = service._queries_for("game", ["穗穗", "栖霞饮露"])
    assert queries[:4] == [
        "测试游戏穗穗攻略",
        "测试游戏 穗穗 攻略",
        "测试游戏 穗穗 养成",
        "测试游戏栖霞饮露攻略",
    ]
    assert all("第二期" not in query and "角色" not in query for query in queries)


def test_queries_keep_single_character_subjects(tmp_path: Path):
    service = GuideDiscoveryService(tmp_path)
    with patch.object(service, "_module_config", return_value={
        "games": {"game": {"game_aliases": ["测试游戏"], "guide_keywords": ["攻略"]}},
        "global": {},
    }):
        queries = service._queries_for("game", ["诀"])
    assert queries == ["测试游戏诀攻略", "测试游戏 诀 攻略"]


def test_theme_queries_do_not_append_guide_keywords(tmp_path: Path):
    service = GuideDiscoveryService(tmp_path)
    with patch.object(service, "_module_config", return_value={
        "games": {"game": {"game_aliases": ["测试游戏"], "guide_keywords": ["攻略", "养成"]}},
        "global": {},
    }):
        queries = service._queries_for("game", ["夏日活动攻略"], subject_kind="theme")
    assert queries == ["测试游戏 夏日活动攻略"]


def test_game_filter_accepts_common_full_name_variants(tmp_path: Path):
    service = GuideDiscoveryService(tmp_path)
    titles = [
        "【终末地】庄方宜养成攻略",
        "明日方舟终末地：庄方宜配队",
        "明日方舟·终末地 诀攻略",
    ]
    for title in titles:
        assert service._video_matches_game(SimpleNamespace(title=title, description=""), ["明日方舟：终末地"])
    assert not service._video_matches_game(SimpleNamespace(title="明日方舟攻略", description=""), ["明日方舟：终末地"])


def test_ai_enrichment_normalizes_generic_subjects():
    response = json.dumps({
        "1": {
            "type": "活动",
            "subtype": "卡池开放",
            "summary": "限定活动开放",
            "subjects": [
                {"name": "限定对象", "kind": "card", "evidence": "原文明确"},
                {"name": "版本", "kind": "phase", "evidence": "结构词"},
            ],
            "start": "2026-08-01",
            "end": "",
        }
    }, ensure_ascii=False)
    event_data = [{
        "dynamic_id": "event-1",
        "game_name": "测试游戏",
        "event_type": "activity",
        "title": "活动",
        "raw_text": "限定对象活动",
    }]
    with patch.object(ai_analyzer, "_get_api_key", return_value="key"), patch.object(ai_analyzer, "_call_llm", return_value=response):
        result = ai_analyzer.enrich_events(event_data)
    assert result["event-1"]["subjects"] == [{
        "name": "限定对象",
        "kind": "card",
        "rank": "",
        "is_up": False,
        "evidence": "原文明确",
    }, {
        "name": "版本",
        "kind": "phase",
        "rank": "",
        "is_up": False,
        "evidence": "结构词",
    }]


def test_manual_query_accepts_single_character_subject(tmp_path: Path):
    """手动查询不设最少字数下限：单字角色名通过校验，空游戏名/空输入仍被拒绝。"""
    service = GuideDiscoveryService(tmp_path)
    with patch.object(service.config, "load_all", return_value={"games": [{"id": "game", "name": "测试游戏"}]}):
        valid, message = service.validate_manual_query("game", "诀")
        assert valid is True, message
        assert message == ""
        # 只有空白或零宽字符（归一化后为空）仍算空输入
        assert service.validate_manual_query("game", "\ufeff\u200b \r\n")[0] is False
        # 游戏不在库中依然被拒绝
        assert service.validate_manual_query("missing-game", "诀")[0] is False
