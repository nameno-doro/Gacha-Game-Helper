import io
import json
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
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


if __name__ == "__main__":
    unittest.main()
