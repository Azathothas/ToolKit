import pytest


def sample(cpu, rate=10, *, failed=0, asked=8):
    return dict(
        seconds=cpu,
        network=dict(asked=asked, failed=failed, slow=0),
        download=dict(mb_s=rate, state="complete", target="a"),
        boot="boot",
    )


def test_select_uses_clear_improvement_and_clean_results():
    from dot_bridge.compute_replace_candidates import select

    source = sample(4)
    candidates = {"a": sample(3.8), "b": sample(1, failed=1), "c": sample(2, asked=0)}
    assert select(source, candidates, {}) is None
    candidates.update(d=sample(2), e=sample(1))
    assert select(source, candidates, {}) == "e"
    candidates.update(f=sample(3, 30), g=sample(2, 30))
    assert select(source, candidates, {"download": {}}) == "g"


def test_candidate_recovery_does_not_adopt_by_alias():
    from dot_bridge.compute_replace_candidates import owned

    row = dict(compute=dict(alias="spare", fleet="someone"))
    with pytest.raises(Exception, match="Another"):
        owned({"handle": row}, "spare", "ours")
    row["compute"].update(fleet="ours", replacement_id="ours")
    assert owned({"handle": row}, "spare", "ours") == "handle"


def test_partial_https_evidence_cannot_win():
    from dot_bridge.compute_replace_candidates import select

    assert select(sample(4, asked=6), {"short": sample(1, asked=1)}, {}) is None


def test_binding_survives_lost_create_and_missing_local_row(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_candidates as candidates

    source = dict(compute={"ttl_seconds": 3600})
    m = SimpleNamespace(record=lambda w: source, records=lambda: {})
    item = dict(handle="old", id="op", names=["spare"], candidates={}, deadline=10**10)
    writes = []

    def launch(m, args):
        assert callable(args.on_compute_claim)
        args.on_compute_claim("first")
        assert writes[-1] == "first"
        raise KeyboardInterrupt

    monkeypatch.setattr(candidates.compute_admission, "launch", launch)
    persist = lambda: writes.append(item["candidates"]["spare"]["handle"])
    with pytest.raises(KeyboardInterrupt):
        candidates.admit(m, item, persist)
    monkeypatch.setattr(candidates.compute_admission, "launch", lambda *a: pytest.fail("dispatched twice"))
    with pytest.raises(Exception, match="changed"):
        candidates.admit(m, item, persist)


def test_confirmed_start_resumes_same_handle_before_admission(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from contextlib import nullcontext
    from dot_bridge import compute_replace_candidates as candidates, compute_draft

    worker = "env-" + "b" * 32
    row = {
        "state": "starting",
        "compute": {
            "generation": worker,
            "replacement_id": "op",
            "fleet": "op",
            "alias": "spare",
            "response": {"draft_id": "asdraft_ok", "environment_id": "env_ok"},
        },
    }
    finished = []
    manager = SimpleNamespace(
        record=lambda w: row,
        _operation=lambda w: nullcontext(),
        _reservation=lambda r: None,
        _stop_request=lambda w: tmp_path / "stop",
        _store=lambda w, r: None,
        _ready_container=lambda *a, **kw: finished.append(a),
    )
    monkeypatch.setattr(compute_draft, "local", lambda *a: None)
    monkeypatch.setattr(compute_draft, "identities", lambda r: ("asdraft_ok", "env_ok"))
    candidates.resume_start(manager, worker, "spare", "op")
    assert row["state"] == "running" and row["environment_id"] == "env_ok" and len(finished) == 1
