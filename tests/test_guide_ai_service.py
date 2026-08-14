import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import ai_analyzer
from bili_content_gateway import BiliAiConclusion, BiliContentGateway
from guide_ai_service import GuideAiAnalysisService


class FakeAiGateway:
    def __init__(self, conclusion):
        self.conclusion = conclusion
        self.calls = 0

    async def fetch_ai_conclusion(self, bvid, page=1):
        self.calls += 1
        return self.conclusion


class GuideAiServiceTests(unittest.TestCase):
    def _candidate(self):
        return SimpleNamespace(
            candidate_id="candidate-1",
            source_id="BVtest123",
            source_url="https://www.bilibili.com/video/BVtest123",
            query_text="测试游戏 活动攻略",
            primary_subject="活动",
        )

    def _conclusion(self):
        return BiliAiConclusion(
            bvid="BVtest123",
            page=1,
            result_type=2,
            summary="活动包含签到和兑换奖励。",
            outline=[{"title": "活动流程", "timestamp": 1, "part_outline": [{"timestamp": 2, "content": "先完成签到"}]}],
            subtitle=[{"title": "", "part_subtitle": [
                {"start_timestamp": 0, "end_timestamp": 2, "content": "先完成签到"},
                {"start_timestamp": 2, "end_timestamp": 5, "content": "再领取奖励"},
            ]}],
        )

    def test_gateway_normalizes_ai_conclusion(self):
        class Adapter:
            async def get_ai_conclusion(self, bvid, page):
                return {
                    "code": 0,
                    "status": 0,
                    "stid": "stid-1",
                    "model_result": {
                        "result_type": 2,
                        "summary": "摘要",
                        "outline": [{"title": "分段", "timestamp": 1, "part_outline": []}],
                        "subtitle": [{"title": "", "part_subtitle": [{"start_timestamp": 0, "end_timestamp": 1, "content": "字幕"}]}],
                    },
                }

        result = asyncio.run(BiliContentGateway(Adapter(), request_interval_ms=0).fetch_ai_conclusion("BVtest123"))
        self.assertEqual(result.summary, "摘要")
        self.assertEqual(result.outline[0]["title"], "分段")
        self.assertEqual(result.subtitle[0]["part_subtitle"][0]["content"], "字幕")

    def test_analysis_uses_all_inputs_and_cache_does_not_store_transcript(self):
        captured = {}

        def fake_analyze(title, summary, outline, transcript):
            captured.update(title=title, summary=summary, outline=outline, transcript=transcript)
            return "# 活动攻略\n\n## 核心结论\n先签到，再领取奖励。"

        with tempfile.TemporaryDirectory() as temp, patch.object(ai_analyzer, "_get_api_key", return_value="configured"), patch.object(ai_analyzer, "_get_provider", return_value="deepseek"), patch.object(ai_analyzer, "_get_model", return_value="deepseek-chat"), patch.object(ai_analyzer, "analyze_guide", side_effect=fake_analyze) as call:
            gateway = FakeAiGateway(self._conclusion())
            service = GuideAiAnalysisService(Path(temp), gateway)
            candidate = self._candidate()

            result = asyncio.run(service.analyze_candidate(candidate))
            self.assertEqual(result.status, "success")
            self.assertIn("先完成签到", captured["transcript"])
            self.assertIn("活动包含签到", captured["summary"])
            self.assertEqual(gateway.calls, 1)
            self.assertEqual(call.call_count, 1)

            cache_files = list((Path(temp) / "data" / "bili_guides" / "analysis").glob("*.json"))
            self.assertEqual(len(cache_files), 1)
            cached_json = json.loads(cache_files[0].read_text(encoding="utf-8"))
            self.assertNotIn("transcript", cached_json)
            self.assertNotIn("subtitle", cached_json)

            cached = asyncio.run(service.analyze_candidate(candidate))
            self.assertEqual(cached.content, result.content)
            self.assertEqual(gateway.calls, 1)
            self.assertEqual(call.call_count, 1)

    def test_force_refresh_calls_source_and_ai_again(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(ai_analyzer, "_get_api_key", return_value="configured"), patch.object(ai_analyzer, "_get_provider", return_value="deepseek"), patch.object(ai_analyzer, "_get_model", return_value="deepseek-chat"), patch.object(ai_analyzer, "analyze_guide", return_value="# 新分析") as call:
            gateway = FakeAiGateway(self._conclusion())
            service = GuideAiAnalysisService(Path(temp), gateway)
            candidate = self._candidate()
            asyncio.run(service.analyze_candidate(candidate))
            asyncio.run(service.analyze_candidate(candidate, force_refresh=True))
            self.assertEqual(gateway.calls, 2)
            self.assertEqual(call.call_count, 2)

    def test_no_source_reports_bilibili_error_code(self):
        conclusion = BiliAiConclusion(
            bvid="BVtest123",
            page=1,
            code=-1,
            status=0,
            stid="stid-1",
        )
        with tempfile.TemporaryDirectory() as temp, patch.object(ai_analyzer, "_get_api_key", return_value="configured"):
            service = GuideAiAnalysisService(Path(temp), FakeAiGateway(conclusion))
            result = asyncio.run(service.analyze_candidate(self._candidate()))

        self.assertEqual(result.status, "no_source")
        self.assertIn("code=-1", result.error)

    def test_generic_prompt_does_not_force_role_specific_sections(self):
        captured = {}

        def fake_call(messages, max_tokens=800):
            captured["system"] = messages[0]["content"]
            captured["user"] = messages[1]["content"]
            return "分析结果"

        with patch.object(ai_analyzer, "_get_api_key", return_value="configured"), patch.object(ai_analyzer, "_call_llm", side_effect=fake_call):
            result = ai_analyzer.analyze_guide("测试游戏活动攻略", "活动摘要", [{"title": "流程"}], "[00:00-00:01] 完成签到")

        self.assertEqual(result, "分析结果")
        self.assertIn("先判断视频属于哪类内容", captured["system"])
        self.assertIn("相关栏目才输出，不相关栏目直接省略", captured["system"])
        self.assertIn("完整字幕（仅用于分析，不要原样复述）", captured["user"])


if __name__ == "__main__":
    unittest.main()
