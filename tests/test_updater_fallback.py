import io
import json
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import updater


class UpdaterFallbackTests(unittest.TestCase):
    def test_latest_release_retries_configured_api_mirror(self):
        payload = json.dumps({"tag_name": "v1.2.3", "zipball_url": "https://github.com/a/b/archive/v1.2.3.zip"}).encode()
        with patch.object(updater, "github_mirror_urls", return_value=["https://github.com/api", "https://mirror/api"]), \
             patch.object(updater, "_download_bytes", side_effect=[urllib.error.URLError("EOF"), payload]):
            release, error = updater.latest_release("a/b")

        self.assertEqual(error, "")
        self.assertEqual(release["tag_name"], "v1.2.3")

    def test_download_release_retries_configured_zip_mirror(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("project-v1/file.txt", "updated")
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "project"
            with patch.object(updater, "_download_bytes", side_effect=[urllib.error.URLError("EOF"), buffer.getvalue()]):
                ok = updater.download_release(
                    "https://github.com/archive.zip",
                    destination,
                    ["https://github.com/archive.zip", "https://mirror/archive.zip"],
                )

            self.assertTrue(ok)
            self.assertEqual((destination / "file.txt").read_text(encoding="utf-8"), "updated")

    def test_successful_update_exposes_release_version_for_persistence(self):
        with tempfile.TemporaryDirectory() as directory:
            game = SimpleNamespace(path=directory)
            release = {"tag_name": "v2.4.1", "zipball_url": "https://github.com/archive.zip"}
            with patch.object(updater, "latest_release", return_value=(release, "")), \
                 patch.object(updater, "download_release", return_value=True):
                ok, message = updater.update_game(game, "owner/project")

            self.assertTrue(ok, message)
            self.assertEqual(game.script_version, "2.4.1")
            self.assertEqual(game.script_latest_version, "2.4.1")
            self.assertEqual(game.script_version_status, "latest")


if __name__ == "__main__":
    unittest.main()
