import os
from pathlib import Path
import subprocess
import tempfile
import unittest


BOOTSTRAP = Path(__file__).with_name("bootstrap.sh")
APPIMAGE = b"\x7fELF\x02\x01\x01\x00AI\x02AppImage fixture"


class BootstrapTest(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.source = self.root / "download.AppImage"
        self.destination = self.root / "Epic Games" / "launcher.AppImage"

    def bootstrap(self, env=None):
        return subprocess.run(
            ["bash", BOOTSTRAP, self.destination, self.source.as_uri()],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )

    def test_installs_executable_appimage(self):
        self.source.write_bytes(APPIMAGE)

        result = self.bootstrap()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.destination.read_bytes(), APPIMAGE)
        self.assertTrue(os.access(self.destination, os.X_OK))

    def test_preserves_vendor_update_without_fetching(self):
        self.source.write_bytes(APPIMAGE)
        result = self.bootstrap()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.destination.write_bytes(APPIMAGE + b" vendor update")

        curl = self.root / "curl"
        fetch_log = self.root / "attempted-download"
        curl.write_text('#!/bin/sh\ntouch "$FETCH_LOG"\nexit 1\n')
        curl.chmod(0o755)
        env = os.environ | {
            "PATH": f"{self.root}:{os.environ['PATH']}",
            "FETCH_LOG": str(fetch_log),
        }

        result = self.bootstrap(env)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.destination.read_bytes(), APPIMAGE + b" vendor update")
        self.assertFalse(fetch_log.exists())

    def test_rejects_invalid_appimage_and_removes_temporary_file(self):
        self.source.write_bytes(b"\x7fELF\x02\x01\x01\x00AI\x01Wrong AppImage type")

        result = self.bootstrap()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid AppImage", result.stderr)
        self.assertFalse(self.destination.exists())
        self.assertEqual(
            list(self.destination.parent.iterdir()),
            [self.destination.with_name(self.destination.name + ".lock")],
        )

    def test_rejects_a_symlink_destination(self):
        self.source.write_bytes(APPIMAGE)
        self.destination.parent.mkdir()
        self.destination.symlink_to(self.source)

        result = self.bootstrap()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AppImage destination", result.stderr)
        self.assertTrue(self.destination.is_symlink())
        self.assertEqual(self.source.read_bytes(), APPIMAGE)


if __name__ == "__main__":
    unittest.main()
