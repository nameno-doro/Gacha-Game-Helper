"""ok-script 任务结果识别（log_scanner）。

回归背景（2026-12-14，棕色尘埃2 / YES-BD2）：
总控台把已经完整跑完的日常判成 ``unfinished`` 并报「运行故障」，抽帧看
日志才发现两处格式差异让扫描器一个结果都读不到：

1. 其它 ok 系脚本写 ``info_set 已完成的任务列表 快速狩猎、公会…``，
   而 YES-BD2 写短格式 ``info_set 完成 快速狩猎、公会…``（没有「的」）。
   旧正则只认长格式 → ``has_task_result`` 恒为 False → 判 unfinished。
2. 没有失败时 YES-BD2 写 ``info_set 失败 -``。``-`` 是空占位符，
   不能被当成一条真实的失败记录，否则任务会被误判为 failed。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import log_scanner


def _write_log(root: Path, lines: list[str]) -> None:
    """在 root/logs/ok-script.log 写入给定日志行，供扫描器读取。"""
    logs = root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "ok-script.log").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _game(root: Path) -> SimpleNamespace:
    """构造只带 name/path/folder_path 的最小 game 对象。"""

    class _Game:
        name = "棕色尘埃2"
        path = str(root)

        @staticmethod
        def folder_path() -> Path:
            return root

    return _Game()


class OkScriptSummaryTests(unittest.TestCase):
    def test_short_completed_format_is_recognised(self) -> None:
        """YES-BD2 的短格式「完成 …」必须被识别为有效任务结果。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_log(root, [
                "2026-12-14 08:52:52,888 INFO TaskExecutor "
                "DailyBatchTask:info_set 完成 快速狩猎、公会、小屋",
                "2026-12-14 08:52:52,888 INFO TaskExecutor "
                "DailyBatchTask:info_set 失败 -",
                "2026-12-14 08:52:52,888 INFO TaskExecutor "
                "DailyBatchTask:info_set 跳过 跑商",
            ])
            summary = log_scanner.scan_task_summary(_game(root))

        self.assertTrue(summary["has_task_result"])
        self.assertEqual(summary["completed"], ["快速狩猎、公会、小屋"])
        self.assertEqual(summary["skipped"], ["跑商"])

    def test_dash_placeholder_is_not_a_real_failure(self) -> None:
        """「失败 -」表示没有失败项，不能当成一条失败记录。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_log(root, [
                "2026-12-14 08:52:52,888 INFO TaskExecutor "
                "DailyBatchTask:info_set 完成 快速狩猎",
                "2026-12-14 08:52:52,888 INFO TaskExecutor "
                "DailyBatchTask:info_set 失败 -",
            ])
            summary = log_scanner.scan_task_summary(_game(root))

        self.assertEqual(summary["failed"], [])

    def test_real_failure_is_still_reported(self) -> None:
        """真有失败项时必须照常报出来，不能被占位符过滤误伤。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_log(root, [
                "2026-12-14 08:52:52,888 INFO TaskExecutor "
                "DailyBatchTask:info_set 完成 快速狩猎",
                "2026-12-14 08:52:52,888 INFO TaskExecutor "
                "DailyBatchTask:info_set 失败 自动PVP",
            ])
            summary = log_scanner.scan_task_summary(_game(root))

        self.assertEqual(summary["failed"], ["自动PVP"])

    def test_legacy_long_format_still_supported(self) -> None:
        """老的「已完成的任务列表」写法不能被破坏。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_log(root, [
                "INFO TaskExecutor DailyTask:info_set 已完成的任务列表 ['快速狩猎', '公会']",
                "INFO TaskExecutor DailyTask:info_set 已失败的任务列表 ['自动PVP']",
                "INFO TaskExecutor DailyTask:info_set 已跳过的任务列表 ['跑商']",
            ])
            summary = log_scanner.scan_task_summary(_game(root))

        self.assertEqual(summary["completed"], ["快速狩猎", "公会"])
        self.assertEqual(summary["failed"], ["自动PVP"])
        self.assertEqual(summary["skipped"], ["跑商"])

    def test_current_subtask_label_is_not_a_result(self) -> None:
        """「当前子任务 -」只是进度标签，不能算任务结果。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_log(root, [
                "INFO TaskExecutor DailyBatchTask:info_set 当前子任务 -",
            ])
            summary = log_scanner.scan_task_summary(_game(root))

        self.assertFalse(summary["has_task_result"])


if __name__ == "__main__":
    unittest.main()
