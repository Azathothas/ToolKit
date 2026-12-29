# SPDX-License-Identifier: 0BSD
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from dot_bridge import compute_replace as swap, compute_unsaved


def test_unscanned_settings_require_consent_before_reservation(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    (home / ".config" / "settings").write_text("only copy")
    work = tmp_path / "work"
    work.mkdir()
    scan = json.loads(
        subprocess.check_output(
            [sys.executable, "-IB", "-c", compute_unsaved.LOOK, "[]", "10", "old", str(work), str(tmp_path / "shm")],
            env=dict(os.environ, HOME=str(home), USERPROFILE=str(home)),
        )
    )
    assert scan["complete"] and not scan["data"]
    manager = SimpleNamespace(path=tmp_path / "leases.json", record=lambda _: {"compute": {}}, records=lambda: {})
    monkeypatch.setattr(swap, "snapshot", lambda *a: [dict(handle="old", alias="work")])
    monkeypatch.setattr(swap, "reserve", lambda *a: pytest.fail("began replacement without consent"))
    report, code = swap.command(manager, "work")
    assert code and not swap.Plan(tmp_path).path.exists()
    for word in (
        "--yes",
        "paid",
        "/workspace",
        ".config",
        ".ssh",
        "/etc",
        "/opt",
        "/var/lib",
        "cron",
        "systemd",
        "packages",
        "Docker",
        "tmux",
        "editor",
        "logins",
        "rollback",
    ):
        assert word in swap.display(report)


def test_confirmation_in_both_interfaces(tmp_path, monkeypatch):
    from dot_bridge.cli import _build_parser
    from test_mcp_compute import call, server

    seen = []
    monkeypatch.setattr(swap, "command", lambda *a, **kw: (seen.append(kw["yes"]) or {"machines": []}, 0))
    d = server(tmp_path)
    try:
        for options in ({}, {"yes": True}):
            _, failed = call(d, "compute_replace", lease="work", **options)
            assert not failed
        assert seen == [False, True]
    finally:
        d.close()
    parser = _build_parser()
    assert parser.parse_args(["compute", "replace", "work", "--yes"]).yes
    assert not parser.parse_args(["compute", "replace", "--unfit"]).yes


@pytest.mark.parametrize(
    "receipt", [None, {"replacement_id": "other", "status": "released"}, {"replacement_id": "op", "status": "released"}]
)
def test_spare_release_needs_matching_receipt(receipt):
    from dot_bridge.errors import BridgeError

    manager = SimpleNamespace(record=lambda _: None, released_status=lambda _: receipt)
    item = dict(id="op", candidates={"unused": {"handle": "missing"}})
    if receipt and receipt["replacement_id"] == "op":
        swap.candidates.spares(manager, item, lambda: None)
        assert item["candidates"]["unused"]["ended"]
    else:
        with pytest.raises(BridgeError, match="release"):
            swap.candidates.spares(manager, item, lambda: None)
        assert not item["candidates"]["unused"].get("ended")


def test_one_unsettled_spare_does_not_strand_the_rest(monkeypatch):
    from dot_bridge.errors import BridgeError

    item = dict(id="op", candidates={s: dict(handle=s) for s in ("busy", "second", "third", "fourth")})
    manager = SimpleNamespace(
        record=lambda _: None, released_status=lambda _: dict(replacement_id="op", status="released")
    )
    ended = []

    def end(m, fleet, handle):
        if handle == "busy":
            raise BridgeError("busy", code="cleanup_pending")
        ended.append(handle)

    monkeypatch.setattr(swap.candidates.compute_fleet, "end_one", end)
    with pytest.raises(BridgeError, match="busy"):
        swap.candidates.spares(manager, item, lambda: None)
    assert ended == ["second", "third", "fourth"]
    assert all(item["candidates"][s]["ended"] for s in ended)
