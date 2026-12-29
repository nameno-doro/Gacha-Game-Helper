"""本地脚本版本探测（update_checker.get_local_version）。

回归背景：ok-script 新项目（如 YES-BD2 棕色尘埃2）把版本交给 PyAppify 的
发布 tag，config.py 里只剩 `release-tag-unset` 占位符，真实版本在
pyproject.toml 与 git tag 中。旧实现按 config.py 正则取到占位符，于是
每次检查都把它当成 `unknown` 并永久误报「过时」。
"""
from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import update_checker
import updater


def _game(path: Path) -> SimpleNamespace:
    """构造只带 path 字段的极简 game 对象，供 get_local_version 使用。"""
    return SimpleNamespace(path=str(path))


class LocalVersionProbeTests(unittest.TestCase):
    def test_placeholder_config_version_is_ignored(self) -> None:
        """config.py 只有 release-tag-unset 占位符时不得返回该占位符。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config.py").write_text('version = "release-tag-unset"\n', encoding="utf-8")
            self.assertEqual(update_checker.get_local_version(_game(root)), "unknown")

    def test_pyproject_version_used_when_no_git_tag(self) -> None:
        """无 git 元数据时回退到 pyproject.toml 的 project.version。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pyproject.toml").write_text(
                '[project]\nname = "ok-bd2"\nversion = "0.5.0"\n',
                encoding="utf-8",
            )
            self.assertEqual(update_checker.get_local_version(_game(root)), "0.5.0")

    def test_git_tag_wins_over_pyproject_version(self) -> None:
        """有 git tag 时必须取 tag：它与 releases/latest 的 tag_name 同源。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".git").mkdir()
            (root / "pyproject.toml").write_text(
                '[project]\nversion = "0.5.0"\n', encoding="utf-8"
            )
            completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="v0.5.39\n")
            with patch.object(update_checker.subprocess, "run", return_value=completed):
                self.assertEqual(update_checker.get_local_version(_game(root)), "v0.5.39")

    def test_git_failure_falls_back_to_pyproject(self) -> None:
        """git 不可用或没有 tag 时不能抛异常，应回退到 pyproject.toml。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".git").mkdir()
            (root / "pyproject.toml").write_text(
                '[project]\nversion = "1.2.3"\n', encoding="utf-8"
            )
            failed = subprocess.CompletedProcess(args=[], returncode=128, stdout="")
            with patch.object(update_checker.subprocess, "run", return_value=failed):
                self.assertEqual(update_checker.get_local_version(_game(root)), "1.2.3")

    def test_interface_version_still_takes_precedence(self) -> None:
        """MaaFramework 项目的 interface.json version 优先级保持不变。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "interface.json").write_text('{"version": "4.9.5"}', encoding="utf-8")
            (root / "pyproject.toml").write_text(
                '[project]\nversion = "0.1.0"\n', encoding="utf-8"
            )
            self.assertEqual(update_checker.get_local_version(_game(root)), "4.9.5")

    def test_release_tag_compared_with_latest(self) -> None:
        """release tag 必须能和 releases/latest 直接比较，不再永久误报。"""
        self.assertFalse(update_checker.needs_update("v0.5.39", "0.5.39"))
        self.assertTrue(update_checker.needs_update("v0.5.39", "0.5.40"))


class VersionMarkerTests(unittest.TestCase):
    """更新成功后写入的版本标记必须优先于残留的旧 .git tag。"""

    def test_version_marker_wins_over_stale_git_tag(self) -> None:
        """git clone 目录被 zipball 覆盖后 .git 仍是旧 tag，标记文件才是真相。

        回归背景：更新后再次「检查更新」仍显示旧版本（可更新），因为
        ``get_local_version`` 优先读了残留 ``.git`` 里的旧 tag。
        """
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".git").mkdir()
            (root / "pyproject.toml").write_text(
                '[project]\nversion = "0.0.1"\n', encoding="utf-8"
            )
            (root / updater.VERSION_MARKER_NAME).write_text(
                '{"version": "2.0.44", "tag": "v2.0.44"}', encoding="utf-8"
            )
            completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="v1.0.86\n")
            with patch.object(update_checker.subprocess, "run", return_value=completed):
                self.assertEqual(update_checker.get_local_version(_game(root)), "2.0.44")

    def test_missing_marker_falls_back_to_git_tag(self) -> None:
        """没有版本标记文件时行为不变：仍读 git tag。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".git").mkdir()
            completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="v0.5.39\n")
            with patch.object(update_checker.subprocess, "run", return_value=completed):
                self.assertEqual(update_checker.get_local_version(_game(root)), "v0.5.39")

    def test_corrupt_marker_is_ignored(self) -> None:
        """标记文件损坏不应抛异常，应回退其它来源。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / updater.VERSION_MARKER_NAME).write_text("{not json", encoding="utf-8")
            (root / "pyproject.toml").write_text(
                '[project]\nversion = "1.2.3"\n', encoding="utf-8"
            )
            self.assertEqual(update_checker.get_local_version(_game(root)), "1.2.3")

    def test_newer_git_tag_wins_over_older_marker(self) -> None:
        """用户之后手动 git pull 到更新版本时，不能被旧标记把版本拉回去。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".git").mkdir()
            (root / updater.VERSION_MARKER_NAME).write_text(
                '{"version": "1.0.0", "tag": "v1.0.0"}', encoding="utf-8"
            )
            completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="v2.0.0\n")
            with patch.object(update_checker.subprocess, "run", return_value=completed):
                self.assertEqual(update_checker.get_local_version(_game(root)), "v2.0.0")


class ChangelogVersionTests(unittest.TestCase):
    """脚本自带的 pyappify 更新器会绕过本工具更新，CHANGELOG 顶部是它的版本凭据。"""

    def test_changelog_top_version_used_when_marker_is_older(self) -> None:
        """标记落后于实际内容时（pyappify 更新过），应取 CHANGELOG 的更新版本。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / updater.VERSION_MARKER_NAME).write_text(
                '{"version": "3.5.27", "tag": "v3.5.27"}', encoding="utf-8"
            )
            (root / "CHANGELOG.md").write_text(
                "# Changelog\n\n## v3.8.21 (2026-12-07)\n- something\n\n## v3.8.20\n- older\n",
                encoding="utf-8",
            )
            self.assertEqual(update_checker.get_local_version(_game(root)), "3.8.21")

    def test_changelog_can_be_the_only_signal(self) -> None:
        """没有标记、没有 git tag 时，CHANGELOG 顶部就是唯一版本来源。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "CHANGELOG.md").write_text(
                "# Changelog\n\n## 1.4.2\n- x\n", encoding="utf-8"
            )
            self.assertEqual(update_checker.get_local_version(_game(root)), "1.4.2")

    def test_older_changelog_does_not_override_marker(self) -> None:
        """CHANGELOG 只在「更新的版本」时生效，旧的不该把版本拉低。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / updater.VERSION_MARKER_NAME).write_text(
                '{"version": "9.0.0", "tag": "v9.0.0"}', encoding="utf-8"
            )
            (root / "CHANGELOG.md").write_text(
                "# Changelog\n\n## v1.0.0\n- old\n", encoding="utf-8"
            )
            self.assertEqual(update_checker.get_local_version(_game(root)), "9.0.0")

    def test_changelog_without_version_heading_is_ignored(self) -> None:
        """CHANGELOG 没有版本标题时不得误取数字（如日期）。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "CHANGELOG.md").write_text(
                "# Changelog\n\nRelease history starts at v3.0.0.\n", encoding="utf-8"
            )
            (root / "pyproject.toml").write_text(
                '[project]\nversion = "0.1.0"\n', encoding="utf-8"
            )
            self.assertEqual(update_checker.get_local_version(_game(root)), "0.1.0")

    def test_localized_changelog_is_supported(self) -> None:
        """只有 CHANGELOG.zh-CN.md 时也要能取到版本。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "CHANGELOG.zh-CN.md").write_text(
                "# 更新日志\n\n## v2.5.0 (2026-01-01)\n- 中文说明\n", encoding="utf-8"
            )
            self.assertEqual(update_checker.get_local_version(_game(root)), "2.5.0")

    def test_changelog_does_not_override_higher_git_tag(self) -> None:
        """git tag 比 CHANGELOG 新时（用户 git pull），不能退回 CHANGELOG 版本。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".git").mkdir()
            (root / "CHANGELOG.md").write_text(
                "# Changelog\n\n## v1.0.0\n- old\n", encoding="utf-8"
            )
            completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="v4.0.0\n")
            with patch.object(update_checker.subprocess, "run", return_value=completed):
                self.assertEqual(update_checker.get_local_version(_game(root)), "v4.0.0")

    def test_update_game_writes_version_marker(self) -> None:
        """更新成功后必须在脚本目录写入版本标记，供后续版本检查使用。"""
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("project-v1/file.txt", "updated")
        release = {"tag_name": "v2.4.1", "zipball_url": "https://github.com/archive.zip"}
        with tempfile.TemporaryDirectory() as directory:
            game = SimpleNamespace(path=directory)
            with patch.object(updater, "github_mirror_urls", return_value=["https://github.com/archive.zip"]), \
                 patch.object(updater, "latest_release", return_value=(release, "")), \
                 patch.object(updater, "_download_bytes", return_value=buffer.getvalue()):
                ok, message = updater.update_game(game, "owner/project")

            self.assertTrue(ok, message)
            marker = json.loads(
                (Path(directory) / updater.VERSION_MARKER_NAME).read_text(encoding="utf-8")
            )
            self.assertEqual(marker["version"], "2.4.1")
            self.assertEqual(marker["tag"], "v2.4.1")


class DisabledGameCheckTests(unittest.TestCase):
    """已禁用 / 仅追踪的游戏不应参与版本检查。"""

    def test_disabled_games_are_skipped_without_network(self) -> None:
        """禁用游戏必须返回 skipped，且不得发起任何网络请求。"""
        games = [
            SimpleNamespace(id="on", name="启用", path="x", github_repo="a/b",
                            enabled=True, tracking_only=False),
            SimpleNamespace(id="off", name="禁用", path="y", github_repo="c/d",
                            enabled=False, tracking_only=False),
            SimpleNamespace(id="track", name="仅追踪", path="z", github_repo="e/f",
                            enabled=True, tracking_only=True),
        ]
        checked: list[str] = []

        def fake_check_latest(repository: str) -> dict:
            """记录被查询的仓库，返回一个「已是最新」的结果。"""
            checked.append(repository)
            return {"latest_tag": "v1.0.0", "latest_version": "1.0.0",
                    "zip_url": "https://github.com/x.zip", "published_at": ""}

        with patch.object(update_checker, "get_local_version", return_value="1.0.0"), \
             patch.object(update_checker, "check_latest_version", side_effect=fake_check_latest):
            pairs = update_checker.check_all(games)

        by_id = {game.id: info for game, info in pairs}
        self.assertEqual(by_id["off"]["status"], "skipped")
        self.assertEqual(by_id["track"]["status"], "skipped")
        self.assertEqual(by_id["on"]["status"], "latest")
        self.assertEqual(checked, ["a/b"], "只为启用的游戏查询 GitHub")



if __name__ == "__main__":
    unittest.main()
