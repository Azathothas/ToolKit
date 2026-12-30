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


@pytest.mark.skipif(not hasattr(signal, "SIGSTOP"), reason="POSIX job control")
def test_termination_cleans_up_the_owned_pytest_child(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    script = """
import os, signal, sys
from pathlib import Path
from unittest.mock import MagicMock
sys.path.insert(0, sys.argv.pop(1))
import pause_pytest
child = MagicMock()
child.__enter__.return_value = child
child.wait.side_effect = lambda **kwargs: os.kill(os.getpid(), signal.SIGTERM)
child.poll.return_value = None
child.kill.side_effect = lambda: Path("cleaned").touch()
pause_pytest.subprocess.Popen = lambda args: child
pause_pytest.main()
"""
    testfile = Path(__file__).resolve()
    result = subprocess.run(
        [sys.executable, "-c", script, str(testfile.parent), "--seed", "1", str(testfile)], cwd=tmp_path, timeout=30
    )
    assert (tmp_path / "cleaned").is_file()
    assert result.returncode == 128 + signal.SIGTERM
