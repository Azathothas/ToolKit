# SPDX-License-Identifier: 0BSD
import os
import subprocess
import sys

import history
import pytest

from dot_bridge import updater


@pytest.mark.parametrize("version", [*(f"0.1.{n}" for n in range(14, 21)), "0.2.0", "0.2.1"])
def test_gateway_advice_matches_released_dispatch(tmp_path, monkeypatch, version):
    ref = "dot-bridge-v" + version if version != "0.2.1" else "c921732b"
    path = "src/dot_bridge/release_layout.py"
    history.unpack(tmp_path, ref, path)
    source = tmp_path / path
    scope = dict(__name__="dot_bridge.released_layout", __file__=str(source))
    exec(compile(source.read_bytes(), str(source), "exec"), scope)
    target = "dot-bridge-v0.2.2"
    versions = tmp_path / ".bridge-versions"
    folder = versions / target
    site = "Lib/site-packages" if os.name == "nt" else "lib/python3.13/site-packages"
    module = folder / "tools/dot-bridge" / site / "dot_bridge/autostart.py"
    module.parent.mkdir(parents=True)
    module.touch()
    (versions / "current").write_text(target)
    (folder / "lease").touch()
    scope.update(reconcile_releases=lambda _: None, public_launcher=lambda _: tmp_path / "dot_bridge")
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["dot_bridge", "gateway", "autostart", "check"])
    monkeypatch.setattr(subprocess, "call", lambda *_: 42)
    advice = updater.old_base("dot-bridge-v" + version, target)
    try:
        scope["forward"]("dot_bridge")
    except SystemExit as result:
        assert result.code == 42
        assert "gateway autostart check" not in (advice or {}).get("problem", "")
    else:
        assert "gateway autostart check" in advice["problem"]
    if version.startswith("0.1."):
        assert "configuration update" in advice["problem"]
    else:
        assert advice is None
