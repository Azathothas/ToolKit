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
