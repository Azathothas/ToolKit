"""Offline Linux checks for file durability and isolation of two live supervisor processes."""

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from dot_bridge.guest_kit import guest_up, podnet, ssh_client, trust


@unittest.skipUnless(sys.platform == "linux", "Linux filesystem and process namespace checks")
class GuestFiles(unittest.TestCase):
    def test_repair_after_empty_file_and_preserve_other_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "anchor.crt"
            expected = b"fixture-file"
            self.assertTrue(trust.install(path, expected))
            path.write_bytes(b"")
            self.assertTrue(trust.install(path, expected))
            self.assertFalse(trust.install(path, expected))
            settings = root / "podnet-net.env"
            settings.write_text("old")
            settings.chmod(0o644)
            podnet.save_settings(root, "https://proxy.example:443")
            self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
            alternate = root / "outside"
            alternate.write_bytes(b"untouched")
            settings.unlink()
            settings.symlink_to(alternate)
            podnet.save_settings(root, "https://proxy.example:443")
            self.assertEqual(alternate.read_bytes(), b"untouched")
            with self.assertRaises(ValueError):
                trust.install(root / ".." / root.name / "outside", b"changed")
            ssh_client.pin(root, b"fixture-public-1")
            with self.assertRaises(ValueError):
                ssh_client.pin(root, b"fixture-public-2")

    @unittest.skipUnless(shutil.which("bwrap") and hasattr(os, "pidfd_open"), "requires bubblewrap and pidfds")
    def test_kill_is_confined_to_target_namespace(self):
        if os.getuid() == 0:
            self.skipTest("requires a non-root user")
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "compute-guest-in/releases").mkdir(parents=True, mode=0o700)
            active = []
            try:
                for name in ("one", "two"):
                    root = Path(temp) / name
                    root.mkdir(mode=0o700)
                    inbox = root / "in"
                    inbox.mkdir(mode=0o700)
                    shutil.copyfile(guest_up.HERE / "vm/setup.bash", inbox / "setup.sh")
                    for binary in ("debugfs", "e2fsck", "resize2fs"):
                        (inbox / binary).touch()
                    (root / "settings.json").write_text("{}")
                    active.append((root, guest_up.spawn(root)))
                for root, proc in active.copy():
                    self.assertEqual(guest_up.call(root, "kill"), {"state": "killed"})
                    proc.wait(timeout=10)
                    active.remove((root, proc))
            finally:
                for root, proc in active:
                    guest_up.call(root, "kill")
                    proc.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
