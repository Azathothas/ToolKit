# SPDX-License-Identifier: 0BSD
from types import SimpleNamespace

import pytest

from dot_bridge import compute_replace_end as end, runtime_env
from dot_bridge.errors import BridgeError
from test_replace_handover import records, receipt


@pytest.mark.parametrize("sample", [None, "stale", "token", "fresh"])
def test_pair_cannot_expire_by_local_clock_alone(monkeypatch, sample):
    rows, item = records(), receipt()
    item["group"] = dict(name="team")
    rows["old"]["compute"]["group"] = dict(name="team", revision=1, others=["away"], expires=500)
    monkeypatch.setattr(runtime_env, "_SKEW", {})
    monkeypatch.setattr(runtime_env, "_sample_clock", lambda: 0)
    monkeypatch.setattr(end.time, "time", lambda: 100)
    if sample:
        runtime_env.note_clock_offset(0, "token_iat" if sample == "token" else "date_header")
    end.transfer(rows, item)
    rows["new"]["compute"]["group"].update(told="ready", host="fresh", client="own")
    m = SimpleNamespace(home="profile", record=rows.get)
    crew = {"dev": dict(place="profile", worker="new", host="fresh", client="own")}
    monkeypatch.setattr(end.compute_group, "members", lambda *a: (crew, True))
    monkeypatch.setattr(end.compute_group, "leases", lambda *a: ([("profile", "new", rows["new"])], True))
    monkeypatch.setattr(end.compute_group, "digest", lambda *a: "ready")
    with pytest.raises(BridgeError):
        end.confirm_group(m, item)
    monkeypatch.setattr(end.time, "time", lambda: 600)
    monkeypatch.setattr(runtime_env, "_sample_clock", lambda: 25000 if sample == "stale" else 0)
    with pytest.raises(BridgeError):
        end.confirm_group(m, item)
