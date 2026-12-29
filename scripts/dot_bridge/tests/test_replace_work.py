from types import SimpleNamespace

import pytest


def test_conflict_stops_copy_before_write(monkeypatch):
    from dot_bridge import compute_replace_work as work

    item = dict(handle="old", winner="new", candidates={"new": {"handle": "candidate"}})

    def remote(manager, item, worker, verb, *args):
        assert verb == "inventory"
        return {"file": ("a" if worker == "old" else "b") * 64}

    monkeypatch.setattr(work, "remote", remote)
    with pytest.raises(Exception, match="conflict"):
        work.copy(None, item, lambda: None)


def test_failed_setup_never_gets_a_fresh_request(monkeypatch):
    from dot_bridge import compute_replace_work as work

    digest = "a" * 64
    row = {"compute": {"setup_requests": {digest: {"result": {"exit_code": 1}, "failed": True}}}}
    item = dict(handle="old", winner="new", setup=digest, candidates={"new": {"handle": "candidate"}})
    with pytest.raises(Exception, match="setup"):
        work.setup(SimpleNamespace(record=lambda w: row), item)


@pytest.mark.parametrize("bad", [{"/": "a" * 64}, {"../home": "a" * 64}, {"repo": None}])
def test_scan_never_exempts_an_unverified_path(monkeypatch, bad):
    from dot_bridge import compute_replace_work as work

    monkeypatch.setattr(work, "remote", lambda *args: bad)
    with pytest.raises(Exception, match="inventory"):
        work.verify(None, dict(handle="old", winner="new", candidates={"new": {"handle": "n"}}, files=bad))
