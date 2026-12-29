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
