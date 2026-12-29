import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401

import errno
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock


from dot_bridge import compute_admission, compute_lifecycle as life


def test_full_journal_near_expiry_reads_service_before_repeating(tmp_path, monkeypatch, capsys):
    now = 1800000000
    grant = now + 90
    worker = "env-" + "a" * 32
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
            life.resume_grant(manager, worker, row, grant, now, automatic_ahead=1)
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
