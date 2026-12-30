"""Exercise the pause driver without sending a signal outside its child."""

import random
import signal
from subprocess import TimeoutExpired
from unittest.mock import Mock

import pytest

from pause_pytest import exercise


@pytest.mark.skipif(not hasattr(signal, "SIGSTOP"), reason="POSIX job control")
def test_resume_before_propagating_interruption():
    proc = Mock()
    proc.wait.side_effect = TimeoutExpired("pytest", 1)
    slept = Mock(side_effect=KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        exercise(proc, random.Random(7), slept)
    assert [args.args for args in proc.send_signal.call_args_list] == [(signal.SIGSTOP,), (signal.SIGCONT,)]
    assert 0.3 <= slept.call_args.args[0] <= 2


@pytest.mark.skipif(not hasattr(signal, "SIGSTOP"), reason="POSIX job control")
def test_background_launch_preserves_interrupts_in_pytest_children(monkeypatch):
    import subprocess
    import sys
    from pathlib import Path

    from pause_pytest import main

    popen = subprocess.Popen
    check = "import signal, sys; sys.exit(signal.getsignal(signal.SIGINT) == signal.SIG_IGN)"
    monkeypatch.setattr(subprocess, "Popen", lambda argv: popen([sys.executable, "-c", check]))
    monkeypatch.setattr(sys, "argv", ["pause_pytest", "--seed", "1", str(Path(__file__))])
    original = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        assert main() == 0
    finally:
        signal.signal(signal.SIGINT, original)
