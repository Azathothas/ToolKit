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


@pytest.mark.parametrize("failure", ["collision", "refusal", "lost_restore"])
def test_claim_recovers_without_moving_ssh_back(tmp_path, monkeypatch, failure):
    from dot_bridge import compute_replace_tailnet as tail
    from replace_access_rig import Rig

    old, new = ["env-" + c * 32 for c in "ab"]
    rig = Rig(tmp_path, old, lambda at: None)
    rows = {
        h: dict(
            state="running",
            compute=dict(
                generation=h,
                alias="work" if h == new else "work-old",
                replacement_retire="op",
                replacement_receipt="op",
                **rig.enroll(h),
            ),
        )
        for h in (old, new)
    }
    m = SimpleNamespace(record=rows.get)
    monkeypatch.setattr(tail.guest, "workers", rig.service)
    monkeypatch.setattr(tail.compute_guest, "direct", rig.rename)
    monkeypatch.setattr(tail, "change", lambda m, h, edit: edit(rows[h]["compute"]))
    old_node = tail.preflight(m, rows[old]["compute"], "a" * 24)
    item = dict(
        handle=old,
        id="op",
        disk=old[4:],
        tailnet=old_node,
        winner="slot",
        candidates={"slot": {"handle": new, "disk": new[4:]}},
    )
    tail.prepare(m, item)
    tail.move(m, item, park=True)
    public = tail.public_name(old_node)
    if failure == "collision":
        rig.store_device("third", public)
        with pytest.raises(BridgeError, match="third"):
            tail.move(m, item, park=False)
        assert rig.inventory()["third"]["hostname"] == public
        rig.service().require_api().delete_device("third")
    else:

        def refuse(m, row, argv):
            if row["compute"]["generation"] == new:
                return {"exit_code": 1}
            result = rig.rename(m, row, argv)
            if failure == "lost_restore":
                raise KeyboardInterrupt
            return result

        monkeypatch.setattr(tail.compute_guest, "direct", refuse)
        with pytest.raises(KeyboardInterrupt if failure == "lost_restore" else BridgeError):
            tail.move(m, item, park=False)
        assert rig.inventory()[old_node["device"]]["hostname"] == public
        monkeypatch.setattr(tail.compute_guest, "direct", rig.rename)
    assert rows[new]["compute"]["alias"] == "work"
    tail.move(m, item, park=False)
    tail.verify(m, item)
    assert rig.inventory()[old_node["device"]]["hostname"] == old_node["parked"]
