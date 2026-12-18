import hashlib
import io
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from dot_bridge import compute_checkpoint_guest as guest


@unittest.skipUnless(os.name == "posix" and hasattr(os, "O_NOFOLLOW"), "guest uses Linux no-follow opens")
class GuestCopyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = self.root / "outputs"
        self.output.mkdir()
        self.parts = self.root / "snapshot"

    def test_multipart(self):
        payload = os.urandom(guest.PART + 73)
        (self.output / "sample").write_bytes(payload)
        receipt = guest.collect(self.root, self.parts, ["outputs"])
        archive = b"".join((self.parts / str(i)).read_bytes() for i in range(2))
        self.assertEqual(receipt["sha256"], hashlib.sha256(archive).hexdigest())
        self.assertEqual(receipt["bytes"], len(archive))
        with zipfile.ZipFile(io.BytesIO(archive)) as snapshot:
            self.assertEqual(snapshot.read("outputs/sample"), payload)

    def test_changed_set_preserves_previous_copy(self):
        original = guest.scan

        def race(workspace, declared, archive=None):
            manifest = original(workspace, declared, archive)
            if archive is not None:
                (self.output / "late").write_bytes(b"new")
            return manifest

        with patch.object(guest, "scan", race), self.assertRaises(ValueError):
            guest.collect(self.root, self.parts, ["outputs"])
        self.assertFalse(self.parts.exists())

    def test_symlink(self):
        (self.output / "link").symlink_to(self.root)
        with self.assertRaises(ValueError):
            guest.collect(self.root, self.parts, ["outputs"])
        self.assertFalse(self.parts.exists())

    def test_empty_and_missing_distinguished(self):
        receipt = guest.collect(self.root, self.parts, ["outputs"])
        self.assertEqual(receipt["files"], 0)
        with self.assertRaises(FileNotFoundError):
            guest.collect(self.root, self.root / "next", ["missing"])


if __name__ == "__main__":
    unittest.main()
