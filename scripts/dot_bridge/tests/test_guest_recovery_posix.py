"""Linux file descriptor checks for the shipped guest programs."""

import hashlib
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

BRIDGE = Path(__file__).resolve().parents[1]
KIT = BRIDGE / "src/dot_bridge/guest_kit"


def module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux guest filesystem")
class GuestRecovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()

    def test_daemon_refuses_public_log_before_launch(self):
        daemon = module(BRIDGE / "cloud_worker/lease-sshd.py")
        handle = "env-" + "a" * 32
        lease = self.home / ".local/state/dot-bridge-cloud-worker/leases" / handle
        lease.mkdir(mode=0o700, parents=True)
        lease.parent.chmod(0o700)
        (lease / "host").touch()
        (lease / "sshd_config").write_text("Port 2022\n")
        log = lease / "sshd.log"
        log.touch()
        log.chmod(0o644)
        user = Mock(pw_dir=str(self.home), pw_name="agent")
        with (
            patch.object(daemon.pwd, "getpwuid", return_value=user),
            patch.object(daemon.os, "geteuid", return_value=1000),
            patch.object(daemon.os, "umask"),
            patch.object(daemon, "ed25519", side_effect=lambda value: value),
            patch.object(daemon, "probe", return_value=False),
            patch.object(daemon.subprocess, "run"),
            patch.object(daemon.subprocess, "check_output", return_value="fixture host"),
            patch.object(daemon.subprocess, "Popen", side_effect=AssertionError("daemon launched")),
            self.assertRaisesRegex(ValueError, "unsafe lease log"),
        ):
            daemon.start(handle, "fixture client")

    def test_responsive_daemon_requires_confined_descriptors(self):
        daemon = module(BRIDGE / "cloud_worker/lease-sshd.py")
        handle = "env-" + "a" * 32
        lease = self.home / ".local/state/dot-bridge-cloud-worker/leases" / handle
        lease.mkdir(mode=0o700, parents=True)
        lease.parent.chmod(0o700)
        (lease / "host").touch()
        (lease / "sshd_config").write_text("Port 2022\n")
        (lease / "sshd.log").touch(mode=0o600)
        (lease / "sshd.pid").write_text(str(os.getpid()))
        original_read = Path.read_text

        def read(path, *args, **kwargs):
            if path == Path(f"/proc/{os.getpid()}/comm"):
                return "sshd"
            return original_read(path, *args, **kwargs)

        with (
            patch.object(Path, "read_text", read),
            patch.object(daemon.pwd, "getpwuid", return_value=Mock(pw_dir=str(self.home), pw_name="agent")),
            patch.object(daemon.os, "geteuid", return_value=1000),
            patch.object(daemon.os, "umask"),
            patch.object(daemon, "ed25519", side_effect=lambda value: value),
            patch.object(daemon, "probe", return_value=True),
            patch.object(daemon.subprocess, "run"),
            patch.object(daemon.subprocess, "check_output", return_value="fixture aG9zdA=="),
            self.assertRaisesRegex(ValueError, "unconfined"),
        ):
            daemon.start(handle, "fixture client")
        self.assertFalse((lease / "listener.json").exists())

    def test_restore_helper_directory(self):
        managed = module(KIT / "managed.py")
        prefix = self.home / ".dtn"
        prefix.mkdir()
        (prefix / "environment.sh").write_bytes(b"export SSL_CERT_FILE='/cert'\n")
        with patch.dict(os.environ, {"SSL_CERT_FILE": "/cert"}, clear=True):
            receipts = managed.reconcile(self.home, {}, b"fixture", False, True)
        path = prefix / "ssh-user-bin/id"
        path.unlink()
        path.parent.rmdir()
        self.assertEqual(managed.reconcile(self.home, receipts, b"fixture", False, True), receipts)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), receipts["ssh-user-bin/id"])

    def test_legacy_environment_matches_installer(self):
        managed = module(KIT / "managed.py")
        prefix = self.home / ".dtn"
        prefix.mkdir()
        env = prefix / "environment.sh"
        with patch.dict(os.environ, {"SSL_CERT_FILE": "/cert"}, clear=True):
            for content in (b"# damaged\n", b"export SSL_CERT_FILE='/wrong'\n"):
                env.write_bytes(content)
                with self.assertRaises(ValueError):
                    managed.reconcile(self.home, {}, b"", True, False)
            content = b"export SSL_CERT_FILE='/cert'\n"
            env.write_bytes(content)
            result = managed.reconcile(self.home, {}, b"", True, False)
            self.assertEqual(result["environment.sh"], hashlib.sha256(content).hexdigest())

    def test_legacy_first_use_and_existing_entry(self):
        portal = module(KIT / "portal.py")
        fixture = "ab" * 32
        verifier = hashlib.sha256(bytes.fromhex(fixture)).hexdigest()
        with patch.dict(os.environ, DBRELAY_FIRST_USE=fixture):
            self.assertEqual(portal.relay_credentials(self.home, verifier, True)["DBRELAY_LEASE_TOKEN"], fixture)
        path = self.home / "portal-token"
        path.write_text(fixture)
        path.chmod(0o600)
        self.assertEqual(portal.relay_credentials(self.home, verifier, True)["DBRELAY_LEASE_TOKEN"], fixture)
        path.chmod(0o644)
        with patch.dict(os.environ, DBRELAY_FIRST_USE=fixture), self.assertRaises(ValueError):
            portal.relay_credentials(self.home, verifier, True)

    def test_collect_replays_only_the_completed_attempt(self):
        collector = module(KIT.parent / "compute_checkpoint_guest.py")
        (self.home / "out").write_text("one")
        stage = self.home / "checkpoint-test"
        first = collector.collect_once(self.home, stage, ["out"])
        (self.home / "out").write_text("two")
        self.assertEqual(first, collector.collect_once(self.home, stage, ["out"]))


if __name__ == "__main__":
    unittest.main()
