# SPDX-License-Identifier: 0BSD
from unittest.mock import Mock

import pytest
from test_running_way_out import stale_work
from test_pool_recovery import h as h, managed_client, without_pool

from dot_bridge import replay


@pytest.mark.parametrize("pooled", [True, False])
def test_ordinary_environment_io(h, monkeypatch, tmp_path, pooled):
    client = managed_client(h, monkeypatch, tmp_path)
    if not pooled:
        without_pool(h, "dot")
    # Count reads, writes and locks on the replay path and requests reaching the service.
    calls = {}
    for obj, name in [
        (replay, "read_shared"),
        (replay, "atomic_write_text"),
        (replay, "owned"),
        (h.service, "connect"),
    ]:
        calls[name] = Mock(wraps=getattr(obj, name))
        monkeypatch.setattr(obj, name, calls[name])
    assert client.post()
    counts = {k: v.call_count for k, v in calls.items()}
    assert counts == dict(read_shared=1 if pooled else 2, atomic_write_text=5, owned=3 if pooled else 1, connect=9)


@pytest.mark.parametrize("pooled", [True, False])
def test_ongoing_environment_keeps_original_worker(h, monkeypatch, tmp_path, pooled):
    work = stale_work(h, monkeypatch, tmp_path, pooled, "responses")
    first = work.next("check the earlier work")
    h.service.silent = False
    assert work.post(first).status_code == 503
    work.time.seconds = 960
    for msg in (first, first, work.next("check it again")):
        reply = work.post(msg)
        assert reply.status_code == 409, reply.text
        assert len(h.asb.added) == 1 and not h.asb.interrupts


def test_warning_dates_only_observed_progress(h, monkeypatch, tmp_path):
    from datetime import UTC, datetime

    work = stale_work(h, monkeypatch, tmp_path, True, "responses")
    items = []
    monkeypatch.setattr(h.asb, "list_items", lambda *a, **kw: {"items": list(items)})
    first = work.post(work.next("check the work")).text

    def stamp(t):
        return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d %H:%M")

    assert stamp(replay.Receipt(work.prior).data["created_at"]) in first
    assert "last sign of progress is unknown" in first
    work.time.seconds = 960
    items.append({"commandExecution": {"id": "build", "status": "in_progress", "command": "private-text"}})
    warning = work.post(work.next("check again")).text
    assert stamp(replay.time.time()) in warning and "last sign of progress" in warning
    work.time.seconds += 300
    unchanged = work.post(work.next("check once more")).text
    assert stamp(replay.time.time()) not in unchanged
    assert "private-text" not in work.prior.read_text() and "private-text" not in warning
