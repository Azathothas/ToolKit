import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401

import errno
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock


from dot_bridge import compute_admission, compute_lifecycle as life
from dot_bridge.env_access import Environments


def test_full_journal_near_expiry_reads_service_before_repeating(tmp_path, monkeypatch, capsys):
    now = 1800000000
    grant = now + 90
    row = dict(
        environment_id="lease-id",
        state="running",
        create_at=now - 3600,
        compute=dict(grant=grant, ttl_seconds=8 * 3600),
    )
    path = tmp_path / ".dot_bridge" / "env" / "leases.json"
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    manager = SimpleNamespace(
        home=tmp_path,
        path=path,
        asb=Mock(),
        record=lambda _: row,
        _lease_lock=Environments(tmp_path, None, None)._lease_lock,
        _stop_request=lambda _: tmp_path / "stop",
        _store=Mock(side_effect=OSError(errno.ENOSPC, "full")),
    )
    monkeypatch.setattr(life, "local", lambda *args: None)
    monkeypatch.setattr(life, "proof", lambda *args, **kwargs: None)
    monkeypatch.setattr(compute_admission, "authority_check", lambda *args: nullcontext())
    observed = grant

    def resume(method, request, **kwargs):
        nonlocal observed
        assert method.endswith("/ResumeManagedEnvironment") and request == {"environment_id": "lease-id"}
        observed = grant + 3600

    manager.asb.unary.side_effect = resume
    monkeypatch.setattr(life, "grant_deadline", lambda *args: observed)
    for _ in range(2):
        row["compute"].pop("renewal", None)  # Next process sees only the old journal.
        try:
            life.resume_grant(manager, HANDLE, row, grant, now, automatic_ahead=1)
        except OSError as exc:
            assert exc.errno == errno.ENOSPC
    assert manager.asb.unary.call_count == 1
    from dot_bridge.lease_space import warn_command

    for _ in range(2):
        capsys.readouterr()
        warn_command(["--codex-home", str(tmp_path), "status"])
        assert "Free space" in capsys.readouterr().err


@pytest.mark.parametrize("marker_full", [False, True])
def test_timer_reconciles_the_journal_after_disk_space_returns(lease, monkeypatch, marker_full):  # noqa: F811
    from test_compute_lifecycle import spec
    from test_lease_repair import admitted_row

    manager = lease.m
    now = 1800000000
    row = admitted_row(lease, clock=now - 3600)
    grant = now + 90
    row["compute"].update(ttl_seconds=8 * 3600, grant=grant)
    manager._store(HANDLE, row)
    save = manager._save
    monkeypatch.setattr(manager, "_save", Mock(side_effect=OSError(errno.ENOSPC, "full")))
    if marker_full:
        from pathlib import Path

        touch = Path.touch

        def touch_marker(path, *args, **kwargs):
            if path.suffix == ".renewal-warning":
                raise OSError(errno.ENOSPC, "no free inodes")
            return touch(path, *args, **kwargs)

        monkeypatch.setattr(Path, "touch", touch_marker)
    resumes = []
    observed = grant

    def rpc(method, args, **kwargs):
        nonlocal observed
        if method.endswith("/ReadEnvironmentSpec"):
            return spec(row, observed)
        assert method.endswith("/ResumeManagedEnvironment")
        resumes.append(args)
        observed = now + 6 * 3600
        return {}

    manager.asb.unary.side_effect = rpc
    for _ in range(2):
        with pytest.raises(OSError) as full:
            life.renew(manager, HANDLE, now, ahead=1)
        assert full.value.errno == errno.ENOSPC
        assert resumes == [{"environment_id": row["environment_id"]}]
        assert manager.record(HANDLE)["compute"]["grant"] == grant
    monkeypatch.setattr(manager, "_save", save)
    assert life.renew(manager, HANDLE, now, ahead=1)
    assert manager.record(HANDLE)["compute"]["grant"] == observed
    assert resumes == [{"environment_id": row["environment_id"]}]
    from dot_bridge.lease_space import marker

    assert not marker(manager.home, HANDLE).exists()


def test_quota_runs_out_when_saving_verified_renewal(lease, monkeypatch, capsys):  # noqa: F811
    from test_compute_lifecycle import spec
    from test_compute_routes import admitted_row
    from dot_bridge import lease_space

    manager = lease.m
    now = 1800000000
    grant = now + 90
    row = admitted_row(lease, clock=now - 3600, grant=grant)
    observed = grant

    def rpc(method, request, **options):
        nonlocal observed
        if method.endswith("/ReadEnvironmentSpec"):
            return spec(row, observed)
        assert method.endswith("/ResumeManagedEnvironment")
        observed += 3600
        monkeypatch.setattr(manager, "_save", Mock(side_effect=OSError(errno.ENOSPC, "full")))
        return {}

    manager.asb.unary.side_effect = rpc
    with pytest.raises(OSError) as full:
        life.renew(manager, HANDLE, now, ahead=1)
    assert full.value.errno == errno.ENOSPC
    assert manager.record(HANDLE)["compute"]["renewal"]["dispatched"]
    assert observed == grant + 3600
    assert "Free space" in capsys.readouterr().err
    lease_space.warn_command(["--codex-home", str(manager.home), "status"])
    assert "Free space" in capsys.readouterr().err


def test_successor_checks_service_even_when_its_clock_leaves_the_urgent_window(lease):  # noqa: F811
    from test_compute_routes import admitted_row
    from test_compute_lifecycle import spec

    now = 1800000000
    grant = now + 1200
    row = admitted_row(lease, clock=now - 3600, grant=grant, ttl_seconds=12 * 3600)
    renewed = grant + 6 * 3600

    # A prior emergency dispatch could save neither its journal nor its marker.
    # After restart the service already has the extension, but the local clock
    # leaves more than ten minutes until the cached grant.
    def read(method, *args, **kw):
        assert method.endswith("/ReadEnvironmentSpec"), method
        return spec(row, renewed)

    lease.m.asb.unary.side_effect = read
    assert life.renew(lease.m, HANDLE, now, ahead=3600)
    assert lease.m.record(HANDLE)["compute"]["grant"] == renewed


def test_newly_observed_short_grant_gets_its_attempt_in_the_same_pass(lease):  # noqa: F811
    from test_compute_routes import admitted_row
    from test_compute_lifecycle import spec

    now = 1800000000
    row = admitted_row(lease, clock=now - 3600, grant=now + 1200, ttl_seconds=12 * 3600)
    service = [now + 3]

    def rpc(method, req, **kwargs):
        if method.endswith("/ResumeManagedEnvironment"):
            assert lease.m.record(HANDLE)["compute"]["grant"] == now + 3
            service[0] = now + 21600
            return {}
        assert method.endswith("/ReadEnvironmentSpec")
        return spec(row, service[0])

    lease.m.asb.unary.side_effect = rpc
    assert life.renew(lease.m, HANDLE, now, ahead=3600)
    assert lease.m.record(HANDLE)["compute"]["grant"] == now + 21600


def test_quiet_successor_recovers_an_unjournaled_live_grant_after_cached_expiry(lease):  # noqa: F811
    from test_compute_routes import admitted_row
    from test_compute_lifecycle import spec

    now = 1800000000
    expired = now - 90
    row = admitted_row(lease, clock=now - 3600, grant=expired, quiet_until=now + 12 * 3600)
    lease.m.asb.unary.side_effect = [spec(row, now + 21600)]
    assert life.renew(lease.m, HANDLE, now, ahead=3600)
    assert lease.m.record(HANDLE)["compute"]["grant"] == now + 21600


@pytest.mark.parametrize("number", [errno.ENOSPC, errno.EIO])
def test_timer_sends_before_emergency_window(lease, monkeypatch, number):  # noqa: F811
    from test_compute_lifecycle import spec
    from test_compute_routes import admitted_row

    now = 1800000000
    grant = now + 2700
    row = admitted_row(lease, clock=now - 3600, grant=grant, ttl_seconds=12 * 3600)
    lease.m.asb.unary.side_effect = [spec(row, grant), {}, spec(row, grant + 18000)]
    monkeypatch.setattr(lease.m, "_save", Mock(side_effect=OSError(number, "write failed")))
    with pytest.raises(OSError):
        life.renew(lease.m, HANDLE, now, ahead=5400)
    assert any(c.args[0].endswith("/ResumeManagedEnvironment") for c in lease.m.asb.unary.call_args_list)


def test_registry_lock_write_failure_leaves_verified_grant_visible(lease, monkeypatch, capsys):  # noqa: F811
    from test_compute_lifecycle import spec
    from test_compute_routes import admitted_row
    from dot_bridge.events import read

    now = 1800000000
    manager = lease.m
    row = admitted_row(lease, clock=now - 3600, grant=now + 2700, ttl_seconds=43200)
    manager.asb.unary.side_effect = [spec(row, now + 2700), {}, spec(row, now + 21600)]
    monkeypatch.setattr(manager.lock, "acquire", Mock(side_effect=OSError(errno.EIO, "lock write failed")))
    with pytest.raises(OSError) as problem:
        life.renew(manager, HANDLE, now, ahead=5400)
    assert problem.value.verified_grant == now + 21600
    assert "I/O errors" in capsys.readouterr().err
    assert "journal volume" in life.projection(manager.home, HANDLE, manager.record(HANDLE))["warning"]
    assert any(event["kind"] == "lease.journal_failed" for event in read(manager.home, None, fitness="route"))
