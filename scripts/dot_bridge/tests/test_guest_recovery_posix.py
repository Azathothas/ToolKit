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

if __name__ == "__main__":
    unittest.main()
