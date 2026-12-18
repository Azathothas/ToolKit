# SPDX-License-Identifier: 0BSD
"""0.1.14: the publication guard recognises the public launchers through a directory junction."""

import os
import subprocess
import sys

import pytest

from dot_bridge import upgrade_install

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="directory junctions are a Windows feature")


def test_junction_to_bin_matches_the_public_launchers(tmp_path):
    prefix, bins = tmp_path / "env", tmp_path / "bin"
    (prefix / "Lib/site-packages").mkdir(parents=True)
    bins.mkdir()
    for name in upgrade_install.NAMES:
        (bins / name).write_bytes(b"launcher")
    anchor = tmp_path / "state" / "selected"
    anchor.parent.mkdir()
    upgrade_install.install_guard(prefix, anchor, bins)
    junction = tmp_path / "bin-junction"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(bins)], check=True, capture_output=True)
    hook = (prefix / "Lib/site-packages" / "_dot_bridge_publication.pth").read_text(encoding="utf-8")
    # The hook's own test of the running launcher: `<expression> in <paths>`.
    expression = hook.split("sys.argv and ", 1)[1].split(" and os.path.isfile", 1)[0]
    for name in upgrade_install.NAMES:
        argv0 = str(junction / name)
        assert eval(expression, {"os": os, "sys": type("S", (), {"argv": [argv0]})}), (name, expression)
