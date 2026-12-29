# SPDX-License-Identifier: 0BSD
import time
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import spec
from test_replace_handover import records, receipt
from dot_bridge import compute_lifecycle as life, compute_replace_end as end, runtime_env


@pytest.fixture
def previous(lease, monkeypatch):  # noqa: F811
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(runtime_env, "_SKEW", {})

    def start(left=10000):
        rows, item = records(), receipt()
        item.update(handle=HANDLE, files={"work": "a" * 64})
        rows[HANDLE] = row = lease.row
        row["create_at"] = now - 5000
        row["compute"].update(
            grant=now + left, alias="dev", workspace_id="disk1", admission="admitted", ttl_seconds=30000
        )
        rows["new"]["compute"]["service_allocated_at"] = now
        end.transfer(rows, item)
        lease.m._store(HANDLE, row)
        service = SimpleNamespace(now=now, grant=now + left, resumes=0, fail=False, manager=lease.m)

        def unary(method, data, **kw):
            if method.endswith("ResumeManagedEnvironment"):
                service.resumes += 1
                service.grant += 18000
                if service.fail:
                    raise KeyboardInterrupt
                return {}
            assert method.endswith("ReadEnvironmentSpec")
            return spec(row, service.grant)

        lease.m.asb.unary.side_effect = unary
        return service

    return start


@pytest.mark.parametrize("left", [5399, 5400, 5401])
def test_timer_can_finish_short_grant_after_handover_exit(previous, left):
    s = previous(left)
    assert life.renew(s.manager, HANDLE, s.now) == (left < 5400)
    assert not life.renew(s.manager, HANDLE, s.now + 1)
    assert s.resumes == int(left < 5400)
    assert s.manager.record(HANDLE)["compute"]["grant"] == s.grant


def test_lost_grace_reply_is_confirmed_by_read(previous):
    s = previous(2000)
    s.fail = True
    with pytest.raises(KeyboardInterrupt):
        life.renew(s.manager, HANDLE, s.now)
    assert s.resumes == 1
    life.renew(s.manager, HANDLE, s.now + 1)
    assert s.resumes == 1 and s.manager.record(HANDLE)["compute"]["grant"] == s.grant


def test_publish_grants_time_before_waiting_for_external_names(previous, tmp_path, monkeypatch):
    from dot_bridge import compute_replace as swap

    s = previous(1200)
    plan = swap.Plan(tmp_path)
    data = plan.open("work", lambda: [dict(handle=HANDLE, alias="dev")])
    item = data["sources"][0]
    item.update(stage="publish")

    def pause(*args, **kwargs):
        assert s.resumes == 1
        raise KeyboardInterrupt

    monkeypatch.setattr(swap.tailnet, "move", pause)
    with pytest.raises(KeyboardInterrupt):
        swap.proceed(s.manager, plan, data, item)
    assert item["stage"] == "park"
