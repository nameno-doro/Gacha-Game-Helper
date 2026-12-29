import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bili_code_service import BiliCodeService, extract_codes
from bili_content_gateway import BiliComment, BiliImage, BiliPost, BiliContentGateway, GatewayError
from bili_guide_service import GuideCandidate, GuideDiscoveryService
from guide_media_extractor import GuideMediaExtractor, ImageAsset, MediaValidationError


class FakeBiliAdapter:
    def __init__(self):
        self.search_calls = 0
        self.video_calls = 0
        self.comment_calls = 0

    async def get_dynamics(self, uid, limit):
        return [BiliPost("dynamic", "dyn-1", uid, "官方账号", "兑换码公告", "兑换码：F5F4D3B2A2\n奖励：资源", datetime.now(), "https://www.bilibili.com/opus/dyn-1")]

    async def get_videos(self, uid, limit):
        self.video_calls += 1
        return []

    async def search(self, query, page_limit):
        self.search_calls += 1
        return [BiliPost("video", "BV1search", 987, "攻略作者", f"{query}分享", "兑换码 F5F4D3B2A2", datetime.now(), "https://www.bilibili.com/video/BV1search", bvid="BV1search")]

    async def get_comments(self, resource_id, resource_type, page_limit):
        self.comment_calls += 1
        return [BiliComment("r-1", 321, "普通用户", "兑换码：NOISE123", like_count=100)]


class FakeGuideMedia:
    def download_image(self, url):
        return ImageAsset("a" * 64, "f" * 64, 1280, 720, "image/jpeg", Path("preview.jpg"))

    def cleanup(self, **kwargs):
        return []


class DiscoveryModuleTests(unittest.TestCase):
    def test_code_extraction_rejects_identifiers_and_urls(self):
        text = "兑换码：F5F4D3B2A2；链接 https://www.bilibili.com/video/BV1abc123456；UID 1955897084；版本 3.5"
        self.assertEqual(extract_codes(text), ["F5F4D3B2A2"])

    # ------------------------------------------------------------------
    # 兑换码误报：URL 片段 / 提取码 / 纯字母单词
    # ------------------------------------------------------------------
    def test_code_extraction_ignores_fragments_inside_obfuscated_share_url(self):
        """回归：分享文案用「删汉字」混淆 URL 时，URL 内片段不得当成兑换码。

        旧实现只看命中点前 24 个字符里有没有 http，混淆后协议头距 token 过远
        就漏判，导致 pan.baidu.com/s/xxx、?pwd=xxx、quark.cn/s/xxx 全部进库。
        """
        text = (
            "【交错最新兑换码】世界杯决赛补给 免费5抽速来领取 SpainArgentina"
            " / 交错小开关&订单群 / 【度娘】"
            " / https://pan.删汉字baidu.com/s/删汉字1f91hPL1q2Fnr删汉字U3m7LnUAdw?pwd=zmxl"
            " 提取码: zmxl / 【夸某】"
            " / https://pan删汉字.quark删汉字.cn/s/988d829删汉字ab442"
        )
        self.assertEqual(extract_codes(text), ["SPAINARGENTINA"])

    def test_code_extraction_keeps_real_codes_next_to_urls(self):
        """URL 过滤不能误杀同一段文本里的真码（含纯字母前瞻码）。"""
        mixed = "白银之城官服下载\nhttps://silverpalace.leyuansu.com/zh-cn/home\n兑换码silverpalace1214"
        self.assertEqual(extract_codes(mixed), ["SILVERPALACE1214"])
        # 码在 URL 之前，URL 不得吞掉它。
        before = "LSXY520 https://example.com/path/abcdef123"
        self.assertEqual(extract_codes(before), ["LSXY520"])
        # 纯字母前瞻码（官方明说"都是字母没有数字"）必须保留。
        pure = "本次兑换码中都是字母，没有数字。\nFOGDENGAME\nEYEOFDELUSION\nSUMMERTIME"
        self.assertEqual(extract_codes(pure), ["FOGDENGAME", "EYEOFDELUSION", "SUMMERTIME"])

    def test_code_extraction_ignores_netdisk_extraction_password(self):
        """网盘「提取码: ab12」是分享口令，不是兑换码。"""
        self.assertEqual(extract_codes("链接：https://pan.baidu.com/s/xyz123 提取码: ab12"), [])

    def test_ai_reviewer_drops_words_and_guard_against_hallucination(self):
        """AI 复核只做删减：剔除英文单词，且不能凭空新增兑换码。"""
        from bili_code_service import CodeAiReviewer

        text = "记得上线检查下，别漏了星声 [doge] 下周六前瞻兑换码"
        codes = ["DOGE", "GTA6", "WAKINGMOON"]
        with tempfile.TemporaryDirectory() as temp:
            calls: list[list[str]] = []

            def review_fn(_text, candidates):
                calls.append(list(candidates))
                return '["WAKINGMOON", "FAKECODE999"]'

            reviewer = CodeAiReviewer(Path(temp), review_fn=review_fn)
            self.assertEqual(reviewer.review(text, codes), ["WAKINGMOON"])
            self.assertEqual(len(calls), 1)
            # 同一段文字 + 同一批候选命中缓存，不重复计费。
            self.assertEqual(reviewer.review(text, codes), ["WAKINGMOON"])
            self.assertEqual(len(calls), 1)
            # 候选集合变化（正则规则调整）时必须重新复核。
            reviewer.review(text, codes + ["NEWCODE1"])
            self.assertEqual(len(calls), 2)

    def test_ai_reviewer_falls_back_to_regex_when_ai_unavailable(self):
        """AI 未启用/回复无效时降级为纯正则结果，绝不把真码整批丢掉。"""
        from bili_code_service import CodeAiReviewer

        text = "本次兑换码：FOGDENGAME"
        codes = ["FOGDENGAME"]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            # AI 未启用（返回空）
            silent = CodeAiReviewer(root / "silent", review_fn=lambda _t, _c: "")
            self.assertEqual(silent.review(text, codes), codes)
            # AI 回复无法解读（既不是 JSON 数组也没提到候选）→ 同样降级
            noisy = CodeAiReviewer(root / "noisy", review_fn=lambda _t, _c: "这些看起来都不像兑换码")
            self.assertEqual(noisy.review(text, codes), codes)
            # 明确的空数组是有效判定：确实没有兑换码
            empty = CodeAiReviewer(root / "empty", review_fn=lambda _t, _c: "[]")
            self.assertEqual(empty.review(text, codes), [])

    def test_ai_reviewer_respects_per_run_budget(self):
        """单次扫描的 AI 调用有上限，预算用尽后沿用正则结果。"""
        from bili_code_service import CodeAiReviewer

        codes = ["FOGDENGAME"]
        calls: list[int] = []
        with tempfile.TemporaryDirectory() as temp:
            reviewer = CodeAiReviewer(
                Path(temp),
                review_fn=lambda _t, _c: (calls.append(1), '["FOGDENGAME"]')[1],
                max_calls_per_run=2,
            )
            for index in range(5):
                reviewer.review(f"文本{index}", codes)
            self.assertEqual(len(calls), 2)
            # 新一次扫描重置预算
            reviewer.reset_budget()
            reviewer.review("新文本", codes)
            self.assertEqual(len(calls), 3)

    def test_code_scan_merges_evidence_and_preserves_manual_invalid(self):
        adapter = FakeBiliAdapter()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service = BiliCodeService(base, BiliContentGateway(adapter, request_interval_ms=0))
            config = service.config.defaults()
            config["games"] = [{"id": "game", "name": "测试游戏", "path": "x"}]
            config["bili"]["games"] = {"game": {"uid": 100, "name": "测试游戏"}}
            service.config.save_all(config)
            records = asyncio.run(service.scan_game("game", force=True))
            self.assertEqual(len(records), 1)
            self.assertEqual(adapter.video_calls, 0)
            self.assertGreaterEqual(len(records[0].evidence), 2)
            self.assertTrue(any(item.author_uid == 100 for item in records[0].evidence))
            self.assertTrue(service.set_status(records[0].record_id, "invalid"))
            asyncio.run(service.scan_game("game", force=True))
            current = service.records("game", include_expired=True, include_low_confidence=True)[0]
            self.assertEqual(current.status, "invalid")

    def test_search_normalizer_accepts_string_and_dict_tags(self):
        raw = {
            "result": [{
                "bvid": "BV1abc",
                "aid": 123456,
                "mid": "123",
                "author": "测试作者",
                "title": "兑换码",
                "description": "CDK",
                "tag": ["活动", {"tag_name": "兑换码"}],
            }]
        }
        posts = BiliContentGateway.normalize_posts(raw, source_type="video")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].uid, 123)
        self.assertEqual(posts[0].aid, 123456)
        self.assertEqual(posts[0].comment_resource_id, "123456")
        self.assertEqual(posts[0].tags, ["活动", "兑换码"])
        string_tag_posts = BiliContentGateway.normalize_posts({
            "result": [{
                "bvid": "BVtags",
                "title": "兑换码",
                "tag": "活动,交错战线，兑换码",
            }]
        }, source_type="video")
        self.assertEqual(string_tag_posts[0].tags, ["活动", "交错战线", "兑换码"])

    def test_sdk_search_prefers_comprehensive_video_block(self):
        from bilibili_api import search as sdk_search

        raw = {
            "bvid": "BVcomprehensive",
            "mid": 123,
            "author": "测试作者",
            "title": "测试游戏兑换码",
            "description": "兑换码 TEST1234",
            "pubdate": int(datetime.now().timestamp()),
        }
        comprehensive = AsyncMock(return_value={
            "result": [
                {"result_type": "bili_user", "data": [{"mid": 1}]},
                {"result_type": "video", "data": [raw]},
            ]
        })
        video_fallback = AsyncMock(return_value={"result": []})
        gateway = BiliContentGateway(request_interval_ms=0)

        with patch.object(sdk_search, "search", comprehensive), patch.object(sdk_search, "search_by_type", video_fallback):
            results = asyncio.run(gateway.search("测试游戏兑换码", 1))

        self.assertEqual([item.source_id for item in results], ["BVcomprehensive"])
        comprehensive.assert_awaited_once_with("测试游戏兑换码", page=1)
        video_fallback.assert_not_awaited()

    def test_sdk_search_falls_back_when_comprehensive_search_is_unavailable(self):
        from bilibili_api import search as sdk_search

        raw = {
            "bvid": "BVfallback",
            "mid": 123,
            "author": "测试作者",
            "title": "测试游戏兑换码",
            "description": "兑换码 TEST1234",
            "pubdate": int(datetime.now().timestamp()),
        }
        video_fallback = AsyncMock(return_value={"result": [raw]})
        gateway = BiliContentGateway(request_interval_ms=0)

        with patch.object(sdk_search, "search", None), patch.object(sdk_search, "search_by_type", video_fallback):
            results = asyncio.run(gateway.search("测试游戏兑换码", 1))

        self.assertEqual([item.source_id for item in results], ["BVfallback"])
        self.assertEqual(video_fallback.await_count, 1)

    def test_sdk_comments_merge_uploader_pin_and_normalize_picture(self):
        from bilibili_api import comment as sdk_comment

        pinned = {
            "rpid_str": "305512561153",
            "member": {"mid": "6014992", "uname": "叫我棉被"},
            "content": {
                "message": "一图流奉上",
                "pictures": [{
                    "img_src": "http://i0.hdslb.com/bfs/new_dyn/guide.jpg",
                    "img_width": 1080,
                    "img_height": 15500,
                }],
            },
            "like": 902,
        }
        lazy_comments = AsyncMock(return_value={
            "cursor": {"is_end": True},
            "top": {"upper": pinned},
            "top_replies": [pinned],
            "replies": [pinned],
        })
        gateway = BiliContentGateway(request_interval_ms=0)

        with patch.object(sdk_comment, "get_comments_lazy", lazy_comments):
            comments = asyncio.run(gateway.fetch_comments("116893004403951", "video", 1))

        self.assertEqual(len(comments), 1)
        self.assertTrue(comments[0].is_pinned)
        self.assertTrue(comments[0].is_uploader)
        self.assertEqual(comments[0].message, "一图流奉上")
        self.assertEqual(len(comments[0].pictures), 1)
        self.assertEqual((comments[0].pictures[0].width, comments[0].pictures[0].height), (1080, 15500))

    def test_comment_picture_normalizer_accepts_protocol_relative_url(self):
        comment = BiliContentGateway.normalize_comment({
            "rpid_str": "r-protocol",
            "member": {"mid": "6014992", "uname": "攻略作者"},
            "content": {"message": "攻略图", "pictures": [{"img_src": "//i0.hdslb.com/bfs/new_dyn/guide.jpg"}]},
            "top": 1,
        })
        self.assertEqual(comment.pictures[0].url, "https://i0.hdslb.com/bfs/new_dyn/guide.jpg")
        self.assertTrue(comment.is_pinned)

    def test_guide_scans_pinned_comments_for_mechanism_titles_without_guide_word(self):
        class Adapter(FakeBiliAdapter):
            async def get_dynamics(self, uid, limit):
                return []

            async def search(self, query, page_limit):
                return [BiliPost(
                    "video", "BVmechanism", 6014992, "攻略作者", "鸣潮绯雪大招机制解析！", "",
                    datetime.now(), "https://www.bilibili.com/video/BVmechanism", bvid="BVmechanism",
                )]

            async def get_comments(self, resource_id, resource_type, page_limit):
                self.comment_calls += 1
                return [BiliComment(
                    "r-mechanism", 6014992, "攻略作者", "一图流奉上",
                    pictures=[BiliImage("//i0.hdslb.com/bfs/new_dyn/mechanism.jpg", 1080, 15500)],
                    is_pinned=True, is_uploader=True,
                )]

        adapter = Adapter()
        with tempfile.TemporaryDirectory() as temp:
            service = GuideDiscoveryService(Path(temp), BiliContentGateway(adapter, request_interval_ms=0), FakeGuideMedia())
            config = service.config.defaults()
            config["games"] = [{"id": "wuthering-waves", "name": "鸣潮", "path": "x"}]
            config["bili_guides"]["global"]["comment_post_limit"] = 1
            service.config.save_all(config)
            candidates = asyncio.run(service.discover_manual("wuthering-waves", "绯雪", "综合攻略"))

        self.assertEqual(adapter.comment_calls, 1)
        self.assertTrue(any(item.source_type == "comment_image" for item in candidates))

    def test_search_removes_keyword_highlight_html(self):
        class Adapter(FakeBiliAdapter):
            async def search(self, query, page_limit):
                return [BiliPost("video", "BVhtml", 987, "攻略作者", '<em class="keyword">兑换码</em> 3SV2BWRXXA', "合集", datetime.now(), "https://www.bilibili.com/video/BVhtml", bvid="BVhtml")]

        gateway = BiliContentGateway(Adapter(), request_interval_ms=0)
        results = asyncio.run(gateway.search("测试游戏 兑换码", 1))
        self.assertEqual(results[0].title, "兑换码 3SV2BWRXXA")
        self.assertNotIn("CLASS", extract_codes(results[0].title))
        self.assertNotIn("KEYWORD", extract_codes(results[0].title))

    def test_search_candidates_are_visible_and_comment_sources_are_limited(self):
        class Adapter(FakeBiliAdapter):
            async def get_dynamics(self, uid, limit):
                return []

            async def search(self, query, page_limit):
                self.search_calls += 1
                return [
                    BiliPost("video", f"BV{self.search_calls}A", 987, "攻略作者", f"{query}分享", "兑换码 3SV2BWRXXA", datetime.now(), f"https://www.bilibili.com/video/BV{self.search_calls}A", bvid=f"BV{self.search_calls}A"),
                    BiliPost("video", f"BV{self.search_calls}B", 988, "攻略作者", f"{query}分享", "兑换码 9SCSPWG9PL", datetime.now(), f"https://www.bilibili.com/video/BV{self.search_calls}B", bvid=f"BV{self.search_calls}B"),
                ]

            async def get_comments(self, resource_id, resource_type, page_limit):
                self.comment_calls += 1
                return []

        adapter = Adapter()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service = BiliCodeService(base, BiliContentGateway(adapter, request_interval_ms=0))
            config = service.config.defaults()
            config["games"] = [{"id": "game", "name": "测试游戏", "path": "x"}]
            config["bili"]["games"] = {"game": {"uid": 100, "name": "测试游戏"}}
            config["bili_codes"]["global"]["comment_post_limit"] = 2
            service.config.save_all(config)
            records = asyncio.run(service.scan_game("game", force=True))

        self.assertEqual(adapter.video_calls, 0)
        self.assertEqual(adapter.comment_calls, 2)
        self.assertEqual({record.code for record in records}, {"3SV2BWRXXA", "9SCSPWG9PL"})
        self.assertTrue(all(record.status == "candidate" for record in records))

    def test_code_search_uses_continuous_queries_and_rejects_other_games_before_comments(self):
        class Adapter(FakeBiliAdapter):
            def __init__(self):
                super().__init__()
                self.queries = []
                self.comment_resources = []

            async def get_dynamics(self, uid, limit):
                return []

            async def search(self, query, page_limit):
                self.queries.append((query, page_limit))
                return [
                    BiliPost("video", f"BVkeep{len(self.queries)}", 987, "攻略作者", f"{query}分享", "兑换码 KEEP1234", datetime.now(), f"https://www.bilibili.com/video/BVkeep{len(self.queries)}", bvid=f"BVkeep{len(self.queries)}"),
                    BiliPost("video", f"BVdrop{len(self.queries)}", 988, "其他作者", "其他游戏兑换码", "兑换码 DROP1234", datetime.now(), f"https://www.bilibili.com/video/BVdrop{len(self.queries)}", bvid=f"BVdrop{len(self.queries)}"),
                ]

            async def get_comments(self, resource_id, resource_type, page_limit):
                self.comment_resources.append(resource_id)
                return []

        adapter = Adapter()
        with tempfile.TemporaryDirectory() as temp:
            service = BiliCodeService(Path(temp), BiliContentGateway(adapter, request_interval_ms=0))
            config = service.config.defaults()
            config["games"] = [{"id": "game", "name": "测试游戏", "path": "x"}]
            service.config.save_all(config)
            records = asyncio.run(service.scan_game("game", force=True))
            status = service.get_game_status("game")

        self.assertEqual([query for query, _pages in adapter.queries], ["测试游戏兑换码", "测试游戏礼包码", "测试游戏cdk", "测试游戏前瞻兑换"])
        self.assertTrue(all(pages == 1 for _query, pages in adapter.queries))
        self.assertEqual({item.code for item in records}, {"KEEP1234"})
        self.assertTrue(all("BVdrop" not in resource for resource in adapter.comment_resources))
        self.assertEqual(status.get("filtered_irrelevant_sources"), 4)

    def test_code_sources_are_skipped_and_copied_codes_can_be_excluded(self):
        adapter = FakeBiliAdapter()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service = BiliCodeService(base, BiliContentGateway(adapter, request_interval_ms=0))
            config = service.config.defaults()
            config["games"] = [{"id": "game", "name": "测试游戏", "path": "x"}]
            config["bili"]["games"] = {"game": {"uid": 100, "name": "测试游戏"}}
            service.config.save_all(config)

            first = asyncio.run(service.scan_game("game", force=True))
            first_comment_calls = adapter.comment_calls
            second = asyncio.run(service.scan_game("game", force=True))
            status = service.get_game_status("game")

            self.assertEqual(adapter.comment_calls, first_comment_calls)
            self.assertEqual(status.get("processed_sources"), 0)
            self.assertGreaterEqual(status.get("skipped_sources", 0), 2)
            self.assertEqual([item.record_id for item in second], [item.record_id for item in first])

            self.assertTrue(service.set_copied(first[0].record_id, True))
            self.assertEqual(service.exclude_copied("game"), 1)
            visible = service.records("game", include_expired=True, include_low_confidence=True)
            self.assertNotIn(first[0].record_id, {item.record_id for item in visible})
            excluded = service.records("game", include_expired=True, include_low_confidence=True, include_excluded=True)
            excluded_record = next(item for item in excluded if item.record_id == first[0].record_id)
            self.assertIsNotNone(excluded_record.excluded_at)

    def test_code_cache_prunes_ordinary_records_and_sources_after_fourteen_days(self):
        adapter = FakeBiliAdapter()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service = BiliCodeService(base, BiliContentGateway(adapter, request_interval_ms=0))
            config = service.config.defaults()
            config["games"] = [{"id": "game", "name": "测试游戏", "path": "x"}]
            config["bili"]["games"] = {"game": {"uid": 100, "name": "测试游戏"}}
            service.config.save_all(config)
            asyncio.run(service.scan_game("game", force=True))

            index = service._read_index()
            stale_at = (datetime.now() - timedelta(days=15)).replace(microsecond=0).isoformat()
            for value in index["records"].values():
                value["last_seen_at"] = stale_at
            for key in list(index.get("seen_sources", {})):
                index["seen_sources"][key] = stale_at
            service._write_index(index)

            self.assertEqual(service.records("game", include_expired=True, include_low_confidence=True), [])
            self.assertEqual(service._read_index().get("seen_sources"), {})

    def test_code_scan_skips_posts_published_before_the_fourteen_day_boundary(self):
        class Adapter(FakeBiliAdapter):
            async def get_dynamics(self, uid, limit):
                return []

            async def search(self, query, page_limit):
                return [
                    BiliPost("video", "BVstale", 987, "攻略作者", "测试游戏兑换码", "兑换码 STALE15DAY", datetime.now() - timedelta(days=15), "https://www.bilibili.com/video/BVstale", bvid="BVstale"),
                    BiliPost("video", "BVboundary", 987, "攻略作者", "测试游戏兑换码", "兑换码 KEEP14DAY", datetime.now() - timedelta(days=14), "https://www.bilibili.com/video/BVboundary", bvid="BVboundary"),
                    BiliPost("video", "BVunknown", 987, "攻略作者", "测试游戏兑换码", "兑换码 UNKNOWNDATE", datetime.fromtimestamp(0), "https://www.bilibili.com/video/BVunknown", bvid="BVunknown"),
                ]

            async def get_comments(self, resource_id, resource_type, page_limit):
                return []

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service = BiliCodeService(base, BiliContentGateway(Adapter(), request_interval_ms=0))
            config = service.config.defaults()
            config["games"] = [{"id": "game", "name": "测试游戏", "path": "x"}]
            service.config.save_all(config)
            records = asyncio.run(service.scan_game("game", force=True))

        self.assertNotIn("STALE15DAY", {item.code for item in records})
        self.assertNotIn("UNKNOWNDATE", {item.code for item in records})
        self.assertIn("KEEP14DAY", {item.code for item in records})

    def test_current_local_codes_without_recent_publication_dates_are_not_visible(self):
        with tempfile.TemporaryDirectory() as temp:
            service = BiliCodeService(Path(temp))
            now = datetime.now().replace(microsecond=0).isoformat()
            base_record = {
                "game_id": "game",
                "status": "candidate",
                "confidence": 0.8,
                "first_seen_at": now,
                "last_seen_at": now,
                "copied_at": None,
                "excluded_at": None,
                "manually_edited": False,
            }
            missing = dict(
                base_record,
                record_id="missing",
                code="MISSINGDATE",
                normalized_code="MISSINGDATE",
                evidence=[{"source_type": "search", "source_id": "BVmissing", "seen_at": now, "published_at": None}],
            )
            epoch = dict(
                base_record,
                record_id="epoch",
                code="EPOCHDATE",
                normalized_code="EPOCHDATE",
                evidence=[{"source_type": "search", "source_id": "BVepoch", "seen_at": now, "published_at": datetime.fromtimestamp(0).isoformat()}],
            )
            service._write_index({
                "schema_version": 1,
                "publication_date_schema": 1,
                "records": {"missing": missing, "epoch": epoch},
                "games": {},
                "queue": [],
                "seen_sources": {},
            })

            self.assertEqual(service.records("game", include_low_confidence=True), [])
            self.assertEqual(service._read_index()["records"], {})

    def test_legacy_local_codes_without_publication_dates_are_rebuilt(self):
        with tempfile.TemporaryDirectory() as temp:
            service = BiliCodeService(Path(temp))
            now = datetime.now().replace(microsecond=0).isoformat()
            legacy_record = {
                "record_id": "legacy",
                "game_id": "game",
                "code": "LEGACY123",
                "normalized_code": "LEGACY123",
                "status": "candidate",
                "confidence": 0.5,
                "evidence": [{"source_type": "search", "source_id": "BVlegacy", "seen_at": now}],
                "first_seen_at": now,
                "last_seen_at": now,
                "manually_edited": False,
            }
            preserved_record = dict(legacy_record, record_id="excluded", code="EXCLUDED123", normalized_code="EXCLUDED123", excluded_at=now)
            service._write_index({
                "schema_version": 1,
                "records": {"legacy": legacy_record, "excluded": preserved_record},
                "games": {},
                "queue": [],
                "seen_sources": {"game:video:BVlegacy": now},
            })

            self.assertEqual(service.records("game", include_low_confidence=True), [])
            migrated = service._read_index()

        self.assertEqual(set(migrated["records"]), {"excluded"})
        self.assertEqual(migrated["seen_sources"], {})
        self.assertEqual(migrated["publication_date_schema"], 1)

    def test_rate_limit_retries_then_pauses_source(self):
        class RateLimitedAdapter:
            def __init__(self):
                self.calls = 0

            async def search(self, _query, _page_limit):
                self.calls += 1
                raise RuntimeError("HTTP 412")

        adapter = RateLimitedAdapter()
        gateway = BiliContentGateway(adapter, request_interval_ms=0)
        gateway._clear_rate_limit("search")
        with patch("bili_content_gateway.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(GatewayError) as context:
                asyncio.run(gateway.search("兑换码", 1))
        self.assertEqual(context.exception.code, "rate_limited_paused")
        self.assertEqual(adapter.calls, 2)
        self.assertGreater(gateway._rate_pause_remaining("search"), 0)
        gateway._clear_rate_limit("search")

    def test_manual_guide_query_uses_24_hour_cache_and_discovers_creator(self):
        class Adapter(FakeBiliAdapter):
            async def search(self, query, page_limit):
                self.search_calls += 1
                return [BiliPost("video", "BVguide", 555, "攻略作者", "game角色 一图流攻略", "角色 配队培养", datetime.now(), "https://www.bilibili.com/video/BVguide", attachments=[BiliImage("https://i0.hdslb.com/a.jpg", 1280, 720)], bvid="BVguide")]

        adapter = Adapter()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service = GuideDiscoveryService(base, BiliContentGateway(adapter, request_interval_ms=0), FakeGuideMedia())
            config = service.config.defaults()
            config["games"] = [{"id": "game", "name": "测试游戏", "path": "x"}]
            service.config.save_all(config)
            first = asyncio.run(service.discover_manual("game", "角色", "一图流"))
            second = asyncio.run(service.discover_manual("game", "角色", "一图流"))
            self.assertEqual(len(first), 1)
            self.assertEqual(len(second), 1)
            self.assertEqual(adapter.search_calls, 4)
            self.assertEqual(first[0].status, "candidate")
            self.assertEqual(first[0].author_uid, 555)
            self.assertTrue(service.set_creator_status("game", 555, "preferred", "攻略作者"))
            self.assertIn(555, service._module_config()["games"]["game"]["preferred_creators"])

    def test_guide_skips_video_without_selected_game_in_title_or_description(self):
        class Adapter(FakeBiliAdapter):
            async def get_dynamics(self, uid, limit):
                return []

            async def search(self, query, page_limit):
                return [
                    BiliPost(
                        "video", "BVwrong-game", 555, "攻略作者", "忘却前夜 配队攻略", "配队思路和角色培养攻略",
                        datetime.now(), "https://www.bilibili.com/video/BVwrong-game",
                        attachments=[BiliImage("https://i0.hdslb.com/wrong.jpg", 1280, 720)], bvid="BVwrong-game",
                    ),
                    BiliPost(
                        "video", "BVright-game", 556, "异环攻略作者", "异环 配队攻略", "异环开荒配队思路",
                        datetime.now(), "https://www.bilibili.com/video/BVright-game",
                        attachments=[BiliImage("https://i0.hdslb.com/right.jpg", 1280, 720)], bvid="BVright-game",
                    ),
                ]

            async def get_comments(self, resource_id, resource_type, page_limit):
                return []

        with tempfile.TemporaryDirectory() as temp:
            service = GuideDiscoveryService(Path(temp), BiliContentGateway(Adapter(), request_interval_ms=0), FakeGuideMedia())
            config = service.config.defaults()
            config["games"] = [{"id": "nte", "name": "异环", "path": "x"}]
            config["bili_guides"]["global"].update({"max_image_results": 4, "comment_post_limit": 0})
            config["bili_guides"]["games"]["nte"] = {
                "enabled": True,
                "game_aliases": ["异环"],
                "preferred_creators": [],
                "blocked_creators": [],
                "character_aliases": {},
                "guide_keywords": ["攻略", "配队"],
            }
            service.config.save_all(config)
            candidates = asyncio.run(service.discover_manual("nte", "配队", "综合攻略"))

        self.assertEqual([candidate.source_id for candidate in candidates], ["BVright-game"])

    def test_guide_search_stops_after_image_queue_limit(self):
        class Adapter(FakeBiliAdapter):
            async def get_dynamics(self, uid, limit):
                return []

            async def search(self, query, page_limit):
                self.search_calls += 1
                return [
                    BiliPost(
                        "video", f"BVqueue{index}", 555, "攻略作者", "角色 一图流攻略", "角色 配队培养",
                        datetime.now(), f"https://www.bilibili.com/video/BVqueue{index}",
                        attachments=[BiliImage(f"https://i0.hdslb.com/{index}.jpg", 1280, 720)], bvid=f"BVqueue{index}",
                    )
                    for index in range(10)
                ]

            async def get_comments(self, resource_id, resource_type, page_limit):
                self.comment_calls += 1
                return []

        adapter = Adapter()
        with tempfile.TemporaryDirectory() as temp:
            service = GuideDiscoveryService(Path(temp), BiliContentGateway(adapter, request_interval_ms=0), FakeGuideMedia())
            config = service.config.defaults()
            config["games"] = [{"id": "game", "name": "测试游戏", "path": "x"}]
            config["bili_guides"]["global"].update({"max_image_results": 1, "comment_post_limit": 0})
            service.config.save_all(config)
            candidates = asyncio.run(service.discover_manual("game", "角色", "一图流"))

        self.assertEqual(adapter.search_calls, 1)
        self.assertLessEqual(len(candidates), 1)
        self.assertTrue(any(status.get("search_truncated") for status in service.last_status.values()))

    def test_guide_allows_only_one_random_comment_image_per_video(self):
        class Adapter(FakeBiliAdapter):
            async def get_dynamics(self, uid, limit):
                return []

            async def search(self, query, page_limit):
                return [BiliPost(
                    "video", "BVsame", 555, "攻略作者", "game角色 一图流攻略", "角色 配队培养",
                    datetime.now(), "https://www.bilibili.com/video/BVsame", bvid="BVsame",
                )]

            async def get_comments(self, resource_id, resource_type, page_limit):
                return [
                    BiliComment(
                        "r-random", 777, "普通用户", "角色攻略图",
                        pictures=[
                            BiliImage("https://i0.hdslb.com/random-1.jpg", 1080, 1200),
                            BiliImage("https://i0.hdslb.com/random-2.jpg", 1080, 1200),
                        ], is_pinned=True,
                    ),
                    BiliComment(
                        "r-uploader", 555, "攻略作者", "补充攻略图",
                        pictures=[BiliImage("https://i0.hdslb.com/uploader.jpg", 1080, 1200)], is_uploader=True,
                    ),
                    BiliComment(
                        "r-unpinned", 888, "普通用户", "角色攻略图",
                        pictures=[BiliImage("https://i0.hdslb.com/unpinned.jpg", 1080, 1200)],
                    ),
                ]

        class UniqueGuideMedia(FakeGuideMedia):
            def __init__(self):
                self.calls = 0

            def download_image(self, url):
                self.calls += 1
                digest = f"{self.calls:02x}" * 32
                return ImageAsset(digest, digest, 1280, 720, "image/jpeg", Path(f"preview-{self.calls}.jpg"))

        adapter = Adapter()
        with tempfile.TemporaryDirectory() as temp:
            service = GuideDiscoveryService(Path(temp), BiliContentGateway(adapter, request_interval_ms=0), UniqueGuideMedia())
            config = service.config.defaults()
            config["games"] = [{"id": "game", "name": "测试游戏", "path": "x"}]
            config["bili_guides"]["global"].update({"max_image_results": 4, "comment_post_limit": 1})
            service.config.save_all(config)
            candidates = asyncio.run(service.discover_manual("game", "角色", "一图流"))

        self.assertEqual(len(candidates), 2)
        self.assertEqual({candidate.source_id for candidate in candidates}, {"BVsame"})
        self.assertEqual(sum("uploader" in candidate.original_image_url for candidate in candidates), 1)

    def test_guide_uses_video_cover_when_search_post_has_no_image(self):
        class Adapter(FakeBiliAdapter):
            async def get_dynamics(self, uid, limit):
                return []

            async def search(self, query, page_limit):
                return [BiliPost(
                    "video", "BVcover", 555, "攻略作者", "game角色 攻略讲解", "角色 配队培养",
                    datetime.now(), "https://www.bilibili.com/video/BVcover", bvid="BVcover",
                )]

            async def get_video_info(self, bvid):
                return {"pic": "https://i0.hdslb.com/archive/cover.jpg"}

            async def get_comments(self, resource_id, resource_type, page_limit):
                return []

        with tempfile.TemporaryDirectory() as temp:
            service = GuideDiscoveryService(Path(temp), BiliContentGateway(Adapter(), request_interval_ms=0), FakeGuideMedia())
            config = service.config.defaults()
            config["games"] = [{"id": "game", "name": "测试游戏", "path": "x"}]
            config["bili_guides"]["global"].update({"max_image_results": 1, "comment_post_limit": 0})
            service.config.save_all(config)
            candidates = asyncio.run(service.discover_manual("game", "角色", "攻略"))

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].source_type, "video_cover")

    def test_clear_subject_cache_removes_matching_records_and_files(self):
        with tempfile.TemporaryDirectory() as temp:
            service = GuideDiscoveryService(Path(temp))
            cache_root = service.media.cache_root
            cache_root.mkdir(parents=True, exist_ok=True)
            preview = cache_root / "target.jpg"
            thumbnail = cache_root / "thumbnails" / "target.webp"
            thumbnail.parent.mkdir(parents=True, exist_ok=True)
            preview.write_bytes(b"preview")
            thumbnail.write_bytes(b"thumbnail")
            candidate = GuideCandidate(
                "target", "manual_query", "query-target", None, "wuthering-waves", ["绯雪"], "鸣潮绯雪攻略",
                "comment_image", "BVtarget", "https://www.bilibili.com/video/BVtarget", 1, "攻略作者", datetime.now(),
                str(preview), "https://i0.hdslb.com/target.jpg", asset_sha256="a" * 64,
                thumbnail_path=str(thumbnail), primary_subject="绯雪",
            )
            service._write_index({
                "schema_version": 2,
                "candidates": {"target": service._candidate_to_dict(candidate)},
                "queries": {"query-target": {"game_id": "wuthering-waves", "subject_query": "绯雪"}},
                "triggers": {"query-target": {"status": "success"}},
                "queue": [],
                "exclusions": {},
                "review_events": [],
            })

            removed = service.clear_subject_cache("wuthering-waves", "绯雪")

            self.assertEqual({path.name for path in removed}, {"target.jpg", "target.webp"})
            self.assertEqual(service.list_candidates(), [])
            self.assertFalse(preview.exists())
            self.assertFalse(thumbnail.exists())

    def test_empty_manual_guide_result_is_not_cached_for_twenty_four_hours(self):
        class Adapter(FakeBiliAdapter):
            async def get_dynamics(self, uid, limit):
                return []

            async def search(self, query, page_limit):
                self.search_calls += 1
                return []

        adapter = Adapter()
        with tempfile.TemporaryDirectory() as temp:
            service = GuideDiscoveryService(Path(temp), BiliContentGateway(adapter, request_interval_ms=0), FakeGuideMedia())
            config = service.config.defaults()
            config["games"] = [{"id": "game", "name": "测试游戏", "path": "x"}]
            service.config.save_all(config)
            first = asyncio.run(service.discover_manual("game", "角色", "一图流"))
            first_calls = adapter.search_calls
            second = asyncio.run(service.discover_manual("game", "角色", "一图流"))

        self.assertEqual(first, [])
        self.assertEqual(second, [])
        self.assertGreater(adapter.search_calls, first_calls)

    def test_guide_skips_creator_videos_and_limits_comment_sources(self):
        class Adapter(FakeBiliAdapter):
            async def get_dynamics(self, uid, limit):
                return []

            async def search(self, query, page_limit):
                self.search_calls += 1
                return [
                    BiliPost("video", f"BVguide{self.search_calls}A", 555, "攻略作者", '<em class="keyword">测试游戏</em> 角色 一图流攻略', "角色 配队培养", datetime.now(), f"https://www.bilibili.com/video/BVguide{self.search_calls}A", attachments=[BiliImage("https://i0.hdslb.com/a.jpg", 1280, 720)], bvid=f"BVguide{self.search_calls}A"),
                    BiliPost("video", f"BVguide{self.search_calls}B", 556, "攻略作者二", "测试游戏角色 一图流攻略", "角色 配队培养", datetime.now(), f"https://www.bilibili.com/video/BVguide{self.search_calls}B", attachments=[BiliImage("https://i0.hdslb.com/b.jpg", 1280, 720)], bvid=f"BVguide{self.search_calls}B"),
                ]

            async def get_comments(self, resource_id, resource_type, page_limit):
                self.comment_calls += 1
                return []

        adapter = Adapter()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service = GuideDiscoveryService(base, BiliContentGateway(adapter, request_interval_ms=0), FakeGuideMedia())
            config = service.config.defaults()
            config["games"] = [{"id": "game", "name": "测试游戏", "path": "x"}]
            config["bili_guides"]["global"]["comment_post_limit"] = 1
            config["bili_guides"]["games"]["game"] = {
                "enabled": True,
                "game_aliases": ["测试游戏"],
                "preferred_creators": [555],
                "blocked_creators": [],
                "character_aliases": {},
                "guide_keywords": ["一图流", "攻略", "配队"],
            }
            service.config.save_all(config)
            candidates = asyncio.run(service.discover_manual("game", "角色", "一图流"))

        self.assertEqual(adapter.video_calls, 0)
        self.assertEqual(adapter.comment_calls, 1)
        self.assertTrue(candidates)
        self.assertTrue(all(candidate.status == "candidate" for candidate in candidates))
        self.assertTrue(all("<em" not in reason for candidate in candidates for reason in candidate.match_reasons))

    def test_guide_accepts_uploader_pinned_image_without_subject_in_comment(self):
        class Adapter(FakeBiliAdapter):
            async def get_dynamics(self, uid, limit):
                return []

            async def search(self, query, page_limit):
                return [BiliPost(
                    "video",
                    "BV11dNj6qEgF",
                    6014992,
                    "叫我棉被",
                    "【鸣潮】秧秧攻略",
                    "鸣潮秧秧培养攻略",
                    datetime.now(),
                    "https://www.bilibili.com/video/BV11dNj6qEgF",
                    comment_resource_id="116893004403951",
                    bvid="BV11dNj6qEgF",
                    aid=116893004403951,
                )]

            async def get_comments(self, resource_id, resource_type, page_limit):
                return [BiliComment(
                    "305512561153",
                    6014992,
                    "叫我棉被",
                    "一图流奉上",
                    pictures=[BiliImage("http://i0.hdslb.com/bfs/new_dyn/guide.jpg", 1080, 15500)],
                    like_count=902,
                    is_pinned=True,
                    is_uploader=True,
                )]

        with tempfile.TemporaryDirectory() as temp:
            service = GuideDiscoveryService(Path(temp), BiliContentGateway(Adapter(), request_interval_ms=0), FakeGuideMedia())
            config = service.config.defaults()
            config["games"] = [{"id": "wuthering-waves", "name": "鸣潮", "path": "x"}]
            config["bili_guides"]["games"]["wuthering-waves"] = {
                "enabled": True,
                "game_aliases": ["鸣潮"],
                "preferred_creators": [],
                "blocked_creators": [],
                "character_aliases": {},
                "guide_keywords": ["一图流", "培养攻略", "配队", "攻略"],
            }
            service.config.save_all(config)
            candidates = asyncio.run(service.discover_manual("wuthering-waves", "秧秧", "一图流"))

        self.assertTrue(any(item.source_type == "comment_image" for item in candidates))
        self.assertTrue(any("来源包含直接图片" in item.match_reasons for item in candidates))

    def test_guide_records_comment_failures_as_partial(self):
        class Adapter(FakeBiliAdapter):
            async def get_dynamics(self, uid, limit):
                return []

            async def search(self, query, page_limit):
                return [BiliPost(
                    "video", "BVpartial", 555, "攻略作者", "game角色一图流攻略", "角色培养攻略",
                    datetime.now(), "https://www.bilibili.com/video/BVpartial", bvid="BVpartial",
                )]

            async def get_comments(self, resource_id, resource_type, page_limit):
                raise RuntimeError("评论接口失败")

        with tempfile.TemporaryDirectory() as temp:
            service = GuideDiscoveryService(Path(temp), BiliContentGateway(Adapter(), request_interval_ms=0), FakeGuideMedia())
            config = service.config.defaults()
            config["games"] = [{"id": "game", "name": "测试游戏", "path": "x"}]
            service.config.save_all(config)
            query_id = service.create_manual_query("game", "角色", "一图流")
            with patch("bili_content_gateway.asyncio.sleep", new=AsyncMock()):
                asyncio.run(service.discover_manual("game", "角色", "一图流"))
            status = service.last_status[query_id]

        self.assertEqual(status.get("status"), "partial")
        self.assertEqual(status.get("error_code"), "comments_partial")
        self.assertIn("get_comments 请求失败", status.get("error_message", ""))

    def test_ordinary_calendar_activity_does_not_trigger_guide_scan(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service = GuideDiscoveryService(base)
            config = service.config.defaults()
            config["games"] = [{"id": "game", "name": "测试游戏", "path": "x"}]
            service.config.save_all(config)
            event = {"dynamic_id": "event-1", "game_id": "game", "event_type": "activity", "title": "签到活动", "start_time": datetime.now().isoformat()}
            result = asyncio.run(service.discover_for_event(event))
            self.assertEqual(result, [])
            self.assertEqual(service.last_status["event-1"]["status"], "not_triggered")

    def test_media_cache_path_cannot_escape_root(self):
        with tempfile.TemporaryDirectory() as temp:
            media = GuideMediaExtractor(temp)
            with self.assertRaises(MediaValidationError):
                media.cache_path("../escape")

    def test_guide_review_operations_are_idempotent_and_exclusion_is_reversible(self):
        with tempfile.TemporaryDirectory() as temp:
            service = GuideDiscoveryService(Path(temp))
            now = datetime.now().replace(microsecond=0)
            candidate = GuideCandidate(
                candidate_id="candidate-1",
                trigger_type="manual_query",
                trigger_id="query-1",
                event_id=None,
                game_id="game",
                subject_names=["秧秧"],
                query_text="测试游戏 秧秧 综合攻略",
                source_type="comment_image",
                source_id="BV1test",
                source_url="https://www.bilibili.com/video/BV1test",
                author_uid=123,
                author_name="攻略作者",
                published_at=now,
                asset_sha256="a" * 64,
                primary_subject="秧秧",
            )
            index = service._empty_index()
            index["candidates"][candidate.candidate_id] = service._candidate_to_dict(candidate)
            service._write_index(index)

            self.assertTrue(service.confirm_candidate(candidate.candidate_id))
            self.assertTrue(service.confirm_candidate(candidate.candidate_id))
            self.assertEqual(service.get_candidate(candidate.candidate_id).status, "confirmed")
            self.assertEqual(service._read_index()["creators"]["game:123"]["successful_candidates"], 1)

            self.assertTrue(service.hide_candidate(candidate.candidate_id, "不是攻略图"))
            self.assertTrue(service.is_excluded(game_id="game", asset_sha256="a" * 64))
            self.assertEqual(service.list_library(game_id="game"), [])
            self.assertTrue(service.restore_candidate(candidate.candidate_id))
            self.assertFalse(service.is_excluded(game_id="game", asset_sha256="a" * 64))
            self.assertEqual(service.get_candidate(candidate.candidate_id).status, "candidate")

    # ------------------------------------------------------------------
    # 攻略图重复抓取（跨 trigger 去重）
    # ------------------------------------------------------------------
    @staticmethod
    def _make_candidate(candidate_id, trigger_type, trigger_id, asset_sha, subject="角色", **overrides):
        """构造一条攻略候选替身，字段与 GuideCandidate 对齐。"""
        value = dict(
            candidate_id=candidate_id,
            trigger_type=trigger_type,
            trigger_id=trigger_id,
            event_id=None,
            game_id="game",
            subject_names=[subject],
            query_text=f"测试游戏 {subject} 综合攻略",
            source_type="comment_image",
            source_id="BV1test",
            source_url="https://www.bilibili.com/video/BV1test",
            author_uid=123,
            author_name="攻略作者",
            published_at=datetime.now().replace(microsecond=0),
            asset_sha256=asset_sha,
            primary_subject=subject,
        )
        value.update(overrides)
        return GuideCandidate(**value)

    def test_same_image_from_two_triggers_is_merged_into_one_candidate(self):
        """同一张图被手动搜索和日历触发分别抓到时，只保留一条候选。"""
        with tempfile.TemporaryDirectory() as temp:
            service = GuideDiscoveryService(Path(temp))
            shared_sha = "b" * 64
            manual = self._make_candidate("manual-1", "manual_query", "query-1", shared_sha)
            calendar = self._make_candidate("calendar-1", "calendar_event", "event-1", shared_sha)

            index = service._empty_index()
            index["candidates"][manual.candidate_id] = service._candidate_to_dict(manual)
            service._merge_candidates([calendar], index)
            service._write_index(index)

            self.assertEqual(len(index["candidates"]), 1)
            keeper = index["candidates"]["manual-1"]
            self.assertEqual(sorted(keeper["trigger_ids"]), ["event-1", "query-1"])
            # 两个入口都应能看到这条候选，否则其中一边会显示"没抓到图"。
            self.assertEqual(len(service.list_candidates("query-1")), 1)
            self.assertEqual(len(service.list_candidates("event-1")), 1)

    def test_dedupe_collapses_historical_duplicates_and_keeps_best_status(self):
        """历史索引里已有的重复候选在读取时收敛，保留最可信的那条。"""
        with tempfile.TemporaryDirectory() as temp:
            service = GuideDiscoveryService(Path(temp))
            shared_sha = "c" * 64
            low = self._make_candidate("dup-low", "manual_query", "query-1", shared_sha)
            high = self._make_candidate("dup-high", "calendar_event", "event-1", shared_sha, status="confirmed")
            index = service._empty_index()
            index["candidates"][low.candidate_id] = service._candidate_to_dict(low)
            index["candidates"][high.candidate_id] = service._candidate_to_dict(high)
            # 排除记录指向将被删除的那条，合并后必须跟着改指向保留条目。
            index["exclusions"]["ex-1"] = {
                "exclusion_id": "ex-1", "scope": "game", "game_id": "game",
                "candidate_id": "dup-low", "asset_sha256": shared_sha, "active": True,
            }
            service._write_index(index)

            candidates = service.list_candidates()

            self.assertEqual(len(candidates), 1)
            # confirmed 比 candidate 更可信，应保留它。
            self.assertEqual(candidates[0].candidate_id, "dup-high")
            self.assertEqual(sorted(candidates[0].trigger_ids), ["event-1", "query-1"])
            self.assertEqual(service._read_index()["exclusions"]["ex-1"]["candidate_id"], "dup-high")

    def test_dedupe_does_not_merge_different_images_or_games(self):
        """判重必须保守：不同图片、不同游戏都不能被合并。"""
        with tempfile.TemporaryDirectory() as temp:
            service = GuideDiscoveryService(Path(temp))
            first = self._make_candidate("a-1", "manual_query", "query-1", "d" * 64)
            other_image = self._make_candidate("a-2", "manual_query", "query-1", "e" * 64)
            other_game = self._make_candidate("a-3", "manual_query", "query-1", "d" * 64, game_id="other-game")
            index = service._empty_index()
            for candidate in (first, other_image, other_game):
                index["candidates"][candidate.candidate_id] = service._candidate_to_dict(candidate)

            service._dedupe_candidates(index)

            self.assertEqual(len(index["candidates"]), 3)

    def test_merged_candidate_recovers_from_failed_when_real_evidence_arrives(self):
        """先失败后成功：合并时拿到新证据应恢复为 candidate，避免图库显示"需要修复"。"""
        with tempfile.TemporaryDirectory() as temp:
            service = GuideDiscoveryService(Path(temp))
            shared_sha = "f" * 64
            failed = self._make_candidate("failed-1", "manual_query", "query-1", shared_sha,
                                          status="failed", failure_reason="图片下载失败")
            fresh = self._make_candidate("fresh-1", "calendar_event", "event-1", shared_sha)
            index = service._empty_index()
            index["candidates"][failed.candidate_id] = service._candidate_to_dict(failed)

            service._merge_candidates([fresh], index)

            keeper = index["candidates"]["failed-1"]
            self.assertEqual(keeper["status"], "candidate")
            self.assertIsNone(keeper["failure_reason"])


if __name__ == "__main__":
    unittest.main()
