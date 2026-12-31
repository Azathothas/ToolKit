# SPDX-License-Identifier: 0BSD
from pathlib import Path
from types import SimpleNamespace

import pytest

from dot_bridge import user_scheduler as scheduler


@pytest.fixture
def windows(tmp_path, monkeypatch):
    monkeypatch.setattr(
        scheduler, "os", SimpleNamespace(name="nt", path=scheduler.os.path, fsencode=scheduler.os.fsencode)
    )
    monkeypatch.setattr(scheduler, "sys", SimpleNamespace(platform="win32", base_prefix=str(tmp_path)))
    monkeypatch.setattr(scheduler, "state_dir", lambda name: tmp_path / "tasks" / name)
    return tmp_path, tmp_path / "dot_bridge.exe"


@pytest.mark.parametrize("kind", [scheduler.GATEWAY, scheduler.LEASES])
def test_windowless_interpreter(windows, kind):
    assert Path(scheduler.settings(*windows, kind)["python"]).name == "pythonw.exe"
