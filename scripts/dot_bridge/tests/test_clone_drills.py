# SPDX-License-Identifier: 0BSD
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("script", ["live_clone_copy.py", "live_clone_cancel.py"])
def test_drill_without_purchase_authorization_always_finishes_with_fail(tmp_path, script):
    result = subprocess.run(
        [sys.executable, "-S", str(Path(__file__).with_name(script))],
        cwd=tmp_path,
        env=dict(os.environ, PYTHONPATH=""),
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 1 and result.stdout.splitlines() == [b"FAIL"]
    assert b"No machines bought" in result.stderr
