# SPDX-License-Identifier: 0BSD
"""An account whose Dot never started a worker learns what makes the first fork source (issue 185)."""

import json
from unittest.mock import Mock

import pytest
from test_fix32_f5 import MODEL
from test_fix_f import server, tool, wait_ready
from test_qa_blind_fixes import make_bundle
from test_worker_plane import FakeAsb

from dot_bridge.cli import main
from dot_bridge.doctor import source_discovery
from dot_bridge.errors import BridgeError


def test_a_missing_first_source_is_explained(tmp_path, monkeypatch, capsys):
    from dot_bridge.worker_plane import FIRST_SOURCE

    bundle = make_bundle(FakeAsb())
    bundle.backend.threads = []
    bundle.backend.send_message = Mock(side_effect=BridgeError("unavailable"))
    monkeypatch.setattr("dot_bridge.agents.run_dots", lambda *a: ("reply", [], {}))
    d = server(tmp_path, bundle)
    home = d.team.root.parent.parent
    try:
        assert source_discovery(home, None)["state"] == "missing"
        tool(d, "spawn", name="room", prompt="test")
        assert FIRST_SOURCE in wait_ready(d, ["room"])[0]["note"]
        pool = d.team._worker_pool(bundle)
        with pytest.raises(BridgeError) as refusal:
            pool.acquire("probe", model=MODEL, effort="low", context_window=None, tools=[], developer_instructions=None)
        # The seed that failed is tried again later, and the message says when.
        assert str(refusal.value).startswith(FIRST_SOURCE) and "starts a new seed worker in" in str(refusal.value)
    finally:
        d.close()
    status = source_discovery(home, None)
    assert (status["state"], status["severity"], status["next_step"]) == ("empty", "warning", FIRST_SOURCE)
    assert source_discovery(home, {"scan": {}, "source_count": 0})["next_step"] == FIRST_SOURCE
    main(["doctor", "--codex-home", str(home), "--json"])
    assert json.loads(capsys.readouterr().out)["advisories"].count(FIRST_SOURCE) == 1


def test_an_account_with_unusable_sources_is_not_told_to_make_a_first_one(tmp_path, monkeypatch):
    from dot_bridge.worker_plane import FIRST_SOURCE, WorkerPool

    bundle = make_bundle(FakeAsb())
    monkeypatch.setattr(WorkerPool, "_history_allowed", lambda *a: False)
    monkeypatch.setattr(WorkerPool, "_seed_sources", lambda *a, **k: [])
    d = server(tmp_path, bundle)
    try:
        pool = d.team._worker_pool(bundle)
        assert pool.discover_sources()
        with pytest.raises(BridgeError) as refusal:
            pool.acquire("probe", model=MODEL, effort="low", context_window=None, tools=[], developer_instructions=None)
        assert FIRST_SOURCE not in str(refusal.value)
        assert refusal.value.reasons[-1] == "fork:clean_seed_unavailable"
    finally:
        d.close()
