import tempfile
import unittest
from pathlib import Path

from discovery_service import DiscoveryService


class DiscoveryServiceTests(unittest.TestCase):
    def test_inspect_external_python_script_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "external-script"
            folder.mkdir()
            (folder / "main.py").write_text("print('ok')", encoding="utf-8")
            candidate = DiscoveryService().inspect_script_directory(folder)
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.kind, "python-script")
        self.assertEqual(candidate.path, str(folder))
