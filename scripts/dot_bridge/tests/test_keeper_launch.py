import sys

import pytest

if sys.platform != "linux":
    pytest.skip("requires the Linux container launcher", allow_module_level=True)

from dot_bridge.guest_kit import keeper


def test_restricted_route(tmp_path):
    route = keeper.router_config(tmp_path, "https://test.openai.com/grpc")
    assert "    block_host: true" in route
    assert "    egress: restricted" in route
    assert "    via: warp" in route and "out:" not in route
    assert "      - test.openai.com:443" in route


def test_stage_checks_copy_against_pc_pin(tmp_path):
    import hashlib
    import pytest

    src = tmp_path / "source"
    dest = tmp_path / "installed"
    src.write_bytes(b"verified")
    pin = hashlib.sha256(src.read_bytes()).hexdigest()
    keeper.stage(src, dest, pin, 0o500)
    src.write_bytes(b"changed")
    with pytest.raises(ValueError, match="digest mismatch"):
        keeper.stage(src, dest, pin, 0o500)
    assert dest.read_bytes() == b"verified"


def test_start_without_separate_uid_refused(monkeypatch):
    import pytest

    monkeypatch.setattr(keeper.os, "geteuid", lambda: 1000)
    with pytest.raises(ValueError, match="Separate keeper UID"):
        keeper.supervise({})


def test_foreign_url_cannot_inject_router_rule(tmp_path):
    import pytest

    with pytest.raises(ValueError):
        keeper.router_config(tmp_path, "https://user@host/grpc")


def test_kernel_identity_uses_distinct_private_groups(monkeypatch):
    from types import SimpleNamespace

    user = SimpleNamespace(pw_uid=101, pw_gid=102, pw_name=keeper.USER, pw_shell="/usr/sbin/nologin")
    monkeypatch.setattr(keeper.pwd, "getpwnam", lambda name: user)
    monkeypatch.setattr(keeper.pwd, "getpwall", lambda: [user])
    monkeypatch.setattr(keeper.grp, "getgrgid", lambda gid: SimpleNamespace(gr_mem=[]))
    monkeypatch.setattr(keeper.grp, "getgrnam", lambda name: SimpleNamespace(gr_gid=103, gr_mem=[]))
    assert keeper.kernel_identity(1000) == (101, 102, 103)
    with pytest.raises(ValueError):
        keeper.kernel_identity(101)


def test_pin_verification_rejects_symlink(tmp_path):
    import hashlib

    real = tmp_path / "data"
    real.write_bytes(b"payload")
    link = tmp_path / "substitute"
    link.symlink_to(real)
    with pytest.raises(OSError):
        keeper.stage(link, tmp_path / "copy", hashlib.sha256(b"payload").hexdigest(), 0o444)


def test_stop_collects_recorded_orphan(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr(keeper, "RUN", tmp_path)
    with keeper.child(["sleep", "60"]) as p:
        (tmp_path / "kernel.json").write_text(json.dumps([p.pid, keeper.birth(p.pid)]))
        keeper.stop_supervisor()
        assert p.poll() == -keeper.signal.SIGKILL


def test_inspect_reports_only_live_boot_identity(tmp_path, monkeypatch, capsys):
    import json
    import os

    monkeypatch.setattr(keeper, "RUN", tmp_path)
    monkeypatch.setattr(keeper.os, "umask", lambda _: 0)
    record = {
        "pid": os.getpid(),
        "birth": keeper.birth(os.getpid()),
        "boot": keeper.BOOT.read_text().strip(),
        "event": "keeper_empty",
        "time": 123,
        "start": "fixture",
    }
    (tmp_path / "event").write_text(json.dumps(record))
    keeper.main(["inspect"])
    assert json.loads(capsys.readouterr().out) == {**record, "live": True}
    record["birth"] = "0"
    (tmp_path / "event").write_text(json.dumps(record))
    keeper.main(["inspect"])
    assert json.loads(capsys.readouterr().out)["live"] is False


def test_orphan_cleanup_terminates_kernel_helpers(tmp_path, monkeypatch):
    import os
    import subprocess

    monkeypatch.setattr(keeper, "RUN", tmp_path)
    with keeper.child(["sh", "-c", "sleep 60 & echo $!; wait"], stdout=subprocess.PIPE) as leader:
        helper = int(leader.stdout.readline())
        fd = os.pidfd_open(helper)
        try:
            keeper.record_pid(tmp_path / "kernel.json", leader.pid)
            keeper.stop_supervisor()
            with keeper.selectors.DefaultSelector() as events:
                events.register(fd, keeper.selectors.EVENT_READ)
                assert events.select(1)
        finally:
            os.close(fd)


def test_stop_checks_helpers_when_leader_exits_after_pidfd_open(tmp_path, monkeypatch):
    import os
    import subprocess

    monkeypatch.setattr(keeper, "RUN", tmp_path)
    with keeper.child(["sh", "-c", "sleep 60 & echo ready; wait"], stdout=subprocess.PIPE) as p:
        assert p.stdout.readline().strip() == b"ready"
        keeper.record_pid(tmp_path / "kernel.json", p.pid)

        def leader_exited(*args):
            os.kill(p.pid, keeper.signal.SIGKILL)
            p.wait(timeout=3)
            raise ProcessLookupError()

        monkeypatch.setattr(keeper.signal, "pidfd_send_signal", leader_exited)
        with pytest.raises(ValueError, match="helpers"):
            keeper.stop_supervisor()


def test_stop_shares_deadline_between_processes(tmp_path, monkeypatch):
    monkeypatch.setattr(keeper, "RUN", tmp_path)
    now = [100.0]
    monkeypatch.setattr(keeper.time, "monotonic", lambda: now[0])
    waits = []

    def record_wait(path, sig, deadline=None):
        waits.append(deadline - now[0] if deadline is not None else 15)
        now[0] += 12

    monkeypatch.setattr(keeper, "stop_recorded", record_wait)
    keeper.stop_supervisor()
    assert waits == [15, 3]


def test_inspect_reports_exited_unreaped_kernel(tmp_path, monkeypatch, capsys):
    import json
    import os

    monkeypatch.setattr(keeper, "RUN", tmp_path)
    monkeypatch.setattr(keeper.os, "umask", lambda _: 0)
    with keeper.child(["true"]) as p:
        os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOWAIT)
        (tmp_path / "event").write_text(
            json.dumps(
                {
                    "event": "keeper_empty",
                    "pid": p.pid,
                    "birth": keeper.birth(p.pid),
                    "boot": keeper.BOOT.read_text().strip(),
                }
            )
        )
        keeper.main(["inspect"])
        assert json.loads(capsys.readouterr().out)["live"] is False
