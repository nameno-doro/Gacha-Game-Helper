"""脚本更新进度回调用例：验证 updater 会向 UI 上报分阶段进度。"""
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import updater


def _release_zip(*entries: str) -> bytes:
    """构造一个以 project-v1 为根目录的 release zip 字节流。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for entry in entries or ("project-v1/file.txt",):
            archive.writestr(entry, "updated")
    return buffer.getvalue()


class UpdateProgressTests(unittest.TestCase):
    def test_update_reports_increasing_progress_with_messages(self):
        """更新成功时应上报 0~100 递增进度，且每条消息非空。"""
        events: list[tuple[int, str]] = []
        api_payload = json.dumps({
            "tag_name": "v2.4.1",
            "zipball_url": "https://github.com/archive.zip",
        }).encode("utf-8")

        def fake_download(url: str, timeout: int = 120, on_chunk=None) -> bytes:
            """按 URL 区分返回内容：API 查询返回 JSON，更新包返回 zip 字节。"""
            if url.endswith("/latest"):
                if on_chunk is not None:
                    on_chunk(len(api_payload), len(api_payload))
                return api_payload
            payload = _release_zip()
            if on_chunk is not None:
                on_chunk(len(payload), len(payload))
            return payload

        with tempfile.TemporaryDirectory() as directory:
            game = SimpleNamespace(path=directory, name="测试游戏")
            with patch.object(updater, "github_mirror_urls", side_effect=lambda url, *a, **k: [url]), \
                 patch.object(updater, "_download_bytes", side_effect=fake_download):
                ok, message = updater.update_game(
                    game, "owner/project", progress=lambda p, m: events.append((p, m))
                )

        self.assertTrue(ok, message)
        self.assertTrue(events, "更新过程中必须产生进度事件")
        percentages = [percent for percent, _ in events if percent >= 0]
        self.assertEqual(percentages, sorted(percentages), "进度百分比不应回退")
        self.assertEqual(percentages[0], 5, "首个阶段应为「开始更新」")
        self.assertIn(10, percentages, "应上报查询版本阶段进度")
        self.assertIn(30, percentages, "查询成功应上报最新版本号")
        self.assertIn(70, percentages, "下载完成应上报解压阶段进度")
        self.assertEqual(percentages[-1], 100, "最终进度应为 100%")
        self.assertTrue(all(text.strip() for _, text in events), "进度消息不应为空")

    def test_progress_never_goes_backwards_across_phases(self):
        """多文件更新时各阶段百分比区间不得重叠，否则进度条会回退。

        回归背景：解压占 70~95、写入占 80~95 曾发生区间重叠。
        """
        events: list[tuple[int, str]] = []
        api_payload = json.dumps({
            "tag_name": "v2.4.1",
            "zipball_url": "https://github.com/archive.zip",
        }).encode("utf-8")
        entries = [f"project-v1/f{i:03d}.txt" for i in range(60)]
        zip_payload = _release_zip(*entries)

        def fake_download(url: str, timeout: int = 120, on_chunk=None) -> bytes:
            """按 URL 返回 API JSON 或多文件 zip，并驱动分块回调。"""
            payload = api_payload if url.endswith("/latest") else zip_payload
            if on_chunk is not None:
                on_chunk(len(payload), len(payload))
            return payload

        with tempfile.TemporaryDirectory() as directory:
            game = SimpleNamespace(path=directory, name="测试游戏")
            with patch.object(updater, "github_mirror_urls", side_effect=lambda url, *a, **k: [url]), \
                 patch.object(updater, "_download_bytes", side_effect=fake_download):
                ok, message = updater.update_game(
                    game, "owner/project", progress=lambda p, m: events.append((p, m))
                )

        self.assertTrue(ok, message)
        percentages = [percent for percent, _ in events if percent >= 0]
        self.assertEqual(percentages, sorted(percentages), "进度百分比不得回退")
        self.assertEqual(percentages[-1], 100, "最终进度应为 100%")

    def test_progress_callback_exception_does_not_break_update(self):
        """进度回调抛异常也不能中断真正的更新流程。"""
        def broken_progress(_percent: int, _message: str) -> None:
            raise RuntimeError("UI 已销毁")

        with tempfile.TemporaryDirectory() as directory:
            game = SimpleNamespace(path=directory, name="测试游戏")
            release = {"tag_name": "v3.0.0", "zipball_url": "https://github.com/archive.zip"}
            with patch.object(updater, "github_mirror_urls", return_value=["https://github.com/archive.zip"]), \
                 patch.object(updater, "latest_release", return_value=(release, "")), \
                 patch.object(updater, "_download_bytes", return_value=_release_zip()):
                ok, message = updater.update_game(game, "owner/project", progress=broken_progress)

            self.assertTrue(ok, message)
            self.assertEqual((Path(directory) / "file.txt").read_text(encoding="utf-8"), "updated")

    def test_failed_api_query_reports_progress_before_returning(self):
        """版本查询失败时也要给出可见提示，否则用户不知道卡在哪一步。"""
        events: list[tuple[int, str]] = []
        with tempfile.TemporaryDirectory() as directory:
            game = SimpleNamespace(path=directory, name="测试游戏")
            with patch.object(updater, "github_mirror_urls", return_value=["https://github.com/api"]), \
                 patch.object(updater, "latest_release", return_value=(None, "HTTP 403")):
                ok, message = updater.update_game(
                    game, "owner/project", progress=lambda p, m: events.append((p, m))
                )

        self.assertFalse(ok)
        self.assertIn("403", message)
        self.assertTrue(events, "失败路径也必须上报进度")
        self.assertTrue(any("403" in text for _, text in events), "进度消息应带上失败原因")

    def test_download_reports_percentage_while_streaming_chunks(self):
        """分块下载时应把已下载字节换算成百分比，而不是一直转圈。"""
        events: list[tuple[int, str]] = []
        zip_bytes = _release_zip("project-v1/a.txt", "project-v1/b.txt")

        class FakeResponse:
            """最小化的 urlopen 响应替身，用于驱动 on_chunk 分块回调。"""
            def __init__(self, payload: bytes) -> None:
                self._payload = payload
                self._offset = 0
                self.headers = {"Content-Length": str(len(payload))}

            def read(self, size: int = -1) -> bytes:
                if size is None or size < 0:
                    size = len(self._payload) - self._offset
                chunk = self._payload[self._offset:self._offset + size]
                self._offset += len(chunk)
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "project"
            with patch.object(updater.urllib.request, "urlopen", return_value=FakeResponse(zip_bytes)):
                ok = updater.download_release(
                    "https://github.com/archive.zip",
                    destination,
                    ["https://github.com/archive.zip"],
                    progress=lambda p, m: events.append((p, m)),
                )

            self.assertTrue(ok)
            self.assertEqual((destination / "a.txt").read_text(encoding="utf-8"), "updated")
        self.assertTrue(any(percent >= 0 for percent, _ in events), "下载过程应有可量化进度")
        self.assertTrue(any(percent == 70 for percent, _ in events), "下载完成后应上报解压阶段进度")

    def test_download_progress_is_throttled_for_large_payloads(self):
        """大文件分块下载必须节流：不能每 64KB 都推一条 UI 信号与日志。

        更新包常有几十 MB，若每块都上报会产生上千条信号和日志刷屏。
        """
        events: list[tuple[int, str]] = []
        # 8MB 有效载荷 → 64KB 分块约 128 次回调；节流后百分比最多变化 30 次。
        payload = b"x" * (8 * 1024 * 1024)

        class BigResponse:
            """返还能驱动分块回调的大响应替身。"""
            def __init__(self) -> None:
                self._offset = 0
                self.headers = {"Content-Length": str(len(payload))}

            def read(self, size: int = -1) -> bytes:
                chunk = payload[self._offset:self._offset + size]
                self._offset += len(chunk)
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with tempfile.TemporaryDirectory() as directory:
            # download_release 会校验 zip 根目录，这里只验证下载阶段的进度节流，
            # 因此让解压失败不影响断言：捕获异常后检查事件数量。
            with patch.object(updater.urllib.request, "urlopen", return_value=BigResponse()):
                updater.download_release(
                    "https://github.com/archive.zip",
                    Path(directory) / "project",
                    ["https://github.com/archive.zip"],
                    progress=lambda p, m: events.append((p, m)),
                )

        download_events = [(p, m) for p, m in events if "下载更新包" in m and "MB" in m]
        self.assertTrue(download_events, "应有下载阶段进度事件")
        self.assertLessEqual(len(download_events), 35, "下载进度必须节流，不应每块都上报")
        # 同一百分比不应重复上报。
        reported = [percent for percent, _ in download_events]
        self.assertEqual(len(reported), len(set(reported)), "同一百分比应只上报一次")

    def test_download_reports_total_size_from_content_length(self):
        """有 Content-Length 时必须显示「已下载/总大小」，而不是只有已下载量。"""
        events: list[tuple[int, str]] = []
        payload = _release_zip("project-v1/a.txt")

        class SizedResponse:
            """带 Content-Length 的响应替身。"""
            def __init__(self) -> None:
                self._offset = 0
                self.headers = {"Content-Length": str(len(payload))}

            def read(self, size: int = -1) -> bytes:
                chunk = payload[self._offset:self._offset + size]
                self._offset += len(chunk)
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(updater.urllib.request, "urlopen", return_value=SizedResponse()):
                ok = updater.download_release(
                    "https://github.com/archive.zip",
                    Path(directory) / "project",
                    ["https://github.com/archive.zip"],
                    progress=lambda p, m: events.append((p, m)),
                )

        self.assertTrue(ok)
        sized = [m for _, m in events if "MB" in m and "/" in m]
        self.assertTrue(sized, f"应显示 已下载/总大小 文案，实际：{events}")

    def test_chunked_download_without_content_length_still_shows_bytes(self):
        """GitHub zipball 是 chunked（无 Content-Length）：仍需显示累计已下载量。

        实测 codeload.github.com 只返回 Transfer-Encoding: chunked，
        因此不能要求一定有总大小，但必须让用户看到下载在推进。
        """
        events: list[tuple[int, str]] = []
        payload = b"x" * (3 * 1024 * 1024)

        class ChunkedResponse:
            """模拟 chunked 响应：没有 Content-Length 头。"""
            def __init__(self) -> None:
                self._offset = 0
                self.headers = {"Transfer-Encoding": "chunked"}

            def read(self, size: int = -1) -> bytes:
                chunk = payload[self._offset:self._offset + size]
                self._offset += len(chunk)
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(updater.urllib.request, "urlopen", return_value=ChunkedResponse()):
                updater.download_release(
                    "https://github.com/archive.zip",
                    Path(directory) / "project",
                    ["https://github.com/archive.zip"],
                    progress=lambda p, m: events.append((p, m)),
                )

        downloaded = [m for _, m in events if "已下载" in m and "MB" in m]
        self.assertTrue(downloaded, f"chunked 下载应显示累计已下载量，实际：{events}")
        # 总量未知时进度不确定（-1），避免给出假的百分比。
        self.assertTrue(
            any(percent == -1 for percent, _ in events),
            "总大小未知时应上报不确定进度",
        )


if __name__ == "__main__":
    unittest.main()
