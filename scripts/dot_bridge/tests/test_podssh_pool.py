# SPDX-License-Identifier: 0BSD
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_compute_draft import lease  # noqa: F401
from test_podssh_login import admitted, client, daemon  # noqa: F401

from dot_bridge import podssh_login as login
from dot_bridge import podssh_pool as pool


def test_one_home_and_first_start(admitted, monkeypatch):  # noqa: F811
    manager, worker, row = admitted
    home = manager.home
    calls = []
    fake_pool(monkeypatch, calls)
    identity = login.binding(home, worker, row, "auto", False)

    def use(_):
        with login.connection(home / "test", home, worker, "auto", False, identity) as mux:
            return mux.home

    with ThreadPoolExecutor(4) as owners:
        paths = list(owners.map(use, range(8)))
    assert len(set(paths)) == 1
    assert calls.count("add") == calls.count("start") == 1


def fake_pool(monkeypatch, calls):
    monkeypatch.setattr(pool, "generation", lambda exe: [0])
    monkeypatch.setattr(pool, "launch", lambda *a: pool.identity(os.getpid()))

    def control(self, *args):
        calls.append(args[0])
        if args[0] == "add":
            registry = self.home / "registry.json"
            machines = json.loads(registry.read_bytes())["machines"] if registry.exists() else []
            machines.append({"name": args[1]})
            registry.write_text(json.dumps({"machines": machines}))

    monkeypatch.setattr(login.Mux, "control", control)


@pytest.mark.parametrize("recorded, serves", [("getpid", True), ("getppid", True), ("other", False)])
def test_watcher_behind_a_launcher(tmp_path, monkeypatch, recorded, serves):
    """The python.exe of a Windows environment is a launcher. Its process is recorded, its child watches."""
    exe = tmp_path / "test"
    exe.write_bytes(b"")
    service = pool.Pool(tmp_path, exe)
    token = "0" * 32
    (service.root / token).mkdir(parents=True)
    watcher = [0, 0] if recorded == "other" else pool.identity(getattr(os, recorded)())
    data = dict(token=token, watcher=watcher, generation=pool.generation(exe), machines={}, owners=[])
    service.path.write_text(json.dumps(data))
    swept = []
    monkeypatch.setattr(pool, "sweep", lambda *a: swept.append(a) and False)
    pool.watch(tmp_path, exe, token)
    assert bool(swept) is serves


def wait_until(predicate):
    for _ in range(160):
        if predicate():
            return
        time.sleep(0.1)
    pytest.fail("cleanup timed out")


@pytest.mark.parametrize("end", ["down", "off", "deleted", "expired", "replaced", "lost_home", "killed"])
def test_real_cleanup(admitted, client, monkeypatch, end):  # noqa: F811
    import shutil
    import subprocess
    import sys

    manager, worker, row = admitted
    home = manager.home
    exe, (folder, *words) = client
    identity = login.binding(home, worker, row, "auto", False)
    add = login.Mux.add
    monkeypatch.setattr(login.Mux, "add", lambda self, name, *args: add(self, name, *words))
    service = pool.Pool(home, exe)
    owners = []
    try:
        for _ in range(2):
            with login.connection(exe, home, worker, "auto", False, identity) as mux:
                data = pool.read(service.path)
                current = data["owners"]
                assert len(current) == 2
                assert not owners or current == owners
                owners = current
                watcher = data["watcher"]
                proc = subprocess.run(mux.exec(identity[0], folder / "out", "true"), capture_output=True, timeout=15)
                assert proc.returncode == 0
        if end == "down":
            other = login.binding(home, worker, row, "portal", False)
            with login.connection(exe, home, worker, "portal", False, other) as second:
                assert mux.home == second.home
                assert pool.read(service.path)["owners"] == owners
                assert other[0] != identity[0]
                assert (
                    subprocess.run(
                        second.exec(other[0], folder / "other", "true"), capture_output=True, timeout=15
                    ).returncode
                    == 0
                )
        if end == "expired":
            from test_compute_routes import args_for
            from dot_bridge.compute_calls import Capture

            monkeypatch.setattr(login, "install", lambda _: exe)
            args = args_for(command=[sys.executable, "-c", "print(end='ok', flush=True);raise SystemExit(255)"])
            args.ssh_backend = "podssh"
            args.capture = Capture(5)
            proc = login.run(manager, worker, row, "auto", args)
            assert proc.remote_exit and proc.returncode == 255 and proc.stdout == b"ok"
        if end == "off":
            pool.compute_switch.command(home, "off")
        elif end == "deleted":
            shutil.rmtree(service.root)
        elif end == "lost_home":
            shutil.rmtree(mux.home)
        elif end == "killed":
            # Kill a real caller holding a warm reservation. The detached watcher must notice
            # without a subsequent command, a timer or a normal context-manager exit.
            code = """
import sys, time
from pathlib import Path
from dot_bridge.podssh_pool import Pool
home,exe,worker,name=sys.argv[1:]
with Pool(Path(home),Path(exe)).use(worker,"auto",False,(name,None,None),[]) as mux:
    print("ready",flush=True)
    time.sleep(30)
"""
            with subprocess.Popen(
                [sys.executable, "-I", "-c", code, str(home), str(exe), worker, identity[0]],
                stdout=subprocess.PIPE,
            ) as child:
                try:
                    assert child.stdout.readline().strip() == b"ready"
                finally:
                    child.kill()
        else:
            if end == "down":
                row["state"] = "cleanup_pending"
            if end == "expired":
                row["compute"]["grant"] = time.time() - 1
            if end == "replaced":
                row["compute"]["replaced"] = {"changed": ["boot_id"]}
            manager._store(worker, row)
        wait_until(lambda: not any(map(pool.alive, [*owners, watcher])))
        assert not service.path.exists() and not mux.home.exists()
    finally:
        if service.path.exists():
            with pool.suppress(OSError):
                mux.stop()
        pool.reap(owners, mux)


@pytest.mark.parametrize(
    "change", ["pin", "proof", "profile", "boot", "workspace", "route", "ended", "expired", "revoked"]
)
def test_change_at_dispatch(admitted, change):  # noqa: F811
    manager, worker, row = admitted
    name, *_ = login.binding(manager.home, worker, row, "portal", False)
    login.authorize(manager, worker, "portal", False, name)
    member = row["compute"]
    if change == "pin":
        member["ssh"]["host_key"] = None
    if change == "proof":
        member["proof"]["wall"] -= 301
    if change == "profile":
        member["context"]["profile"] = "other"
    if change == "boot":
        member["ssh"]["boot_id"] = "other"
    if change == "workspace":
        member["workspace_id"] = "different"
    if change == "route":
        member["routes"]["portal"]["ok"] = False
    if change == "ended":
        row["state"] = "cleanup_pending"
    if change == "expired":
        member["grant"] = 1
    if change == "revoked":
        member["replaced"] = {"changed": ["workspace"]}
    manager._store(worker, row)
    with pytest.raises(login.BridgeError):
        with login.dispatch(manager, worker, "portal", False, name):
            pytest.fail("must not dispatch")


def test_capacity_profiles_versions_and_idle(tmp_path, monkeypatch):
    calls = []
    fake_pool(monkeypatch, calls)
    homes = []
    for home in (tmp_path / "first", tmp_path / "second"):
        service = pool.Pool(home, home / "test")
        for n in range(60):
            identity = (str(n), None, None)
            with service.use(str(n), "auto", False, identity, []) as mux:
                if not n:
                    homes.append(mux.home)
                assert mux.home == homes[-1]
        assert len(pool.read(service.path)["machines"]) == 60
        with pytest.raises(login.Unavailable):
            with service.use("more", "auto", False, ("more", None, None), []):
                pytest.fail()
        other = pool.Pool(home, home / "new")
        with pytest.raises(login.Unavailable):
            with other.use("0", "auto", False, ("0", None, None), []):
                pytest.fail()
        assert pool.read(service.path)["drain"]
        assert not pool.sweep(service, mux, pool.read(service.path), {})
        assert not mux.home.exists()
    assert len(set(homes)) == 2
    assert calls.count("stop") == 2


def test_check_codes(tmp_path, monkeypatch):
    mux = login.Mux(tmp_path / "test", tmp_path)
    pool.write(tmp_path / "registry.json", {"machines": [{"name": "known"}]})
    status = 77

    def check(*args):
        raise login.Unavailable(status, "ignored")

    monkeypatch.setattr(mux, "control", check)
    entry = {"registered": pool.registered(mux, "known")}
    assert pool.status(mux, "missing", entry) == 78
    assert pool.status(mux, "known", entry) == 77
    status = 75
    assert pool.status(mux, "known", entry) == 75
    status = 77
    assert pool.status(mux, "known", entry) == 77
    entry["break"] = time.time()  # An older bridge recorded a recent disconnect.
    assert pool.status(mux, "known", entry) == 77
    status = 69
    assert pool.status(mux, "known", entry) == 69
    pool.write(tmp_path / "registry.json", {"machines": [{"name": "known", "args": ["changed"]}]})
    assert pool.status(mux, "known", entry) == 78


def test_idle_and_busy_upgrade(admitted, monkeypatch):  # noqa: F811
    manager, worker, row = admitted
    home = manager.home
    fake_pool(monkeypatch, [])
    service = pool.Pool(home, home / "first")
    login_id = login.binding(home, worker, row, "auto", False)
    with service.use(worker, "auto", False, login_id, []) as mux:
        data = pool.read(service.path)
        data["drain"] = True
        assert pool.sweep(service, mux, data, {worker: row})
    data = pool.read(service.path)
    assert data.pop("drain")
    data["machines"][login_id[0]]["used"] -= pool.IDLE + 1
    assert not pool.sweep(service, mux, data, {worker: row})


def test_missing_master(admitted, monkeypatch, capsys):  # noqa: F811
    from test_compute_routes import args_for

    manager, worker, row = admitted
    fake_pool(monkeypatch, [])
    home = manager.home
    login_id = login.binding(home, worker, row, "auto", False)
    exe = home / "test"
    monkeypatch.setattr(login, "install", lambda _: exe)
    with login.connection(exe, home, worker, "auto", False, login_id):
        pass
    monkeypatch.setattr(pool, "status", lambda *a: 69)
    args = args_for()
    args.ssh_backend = "podssh"
    assert login.run(manager, worker, row, "auto", args) is None
    assert capsys.readouterr().err.count("Using OpenSSH") == 1


def test_capture_deadline(admitted, client, monkeypatch):  # noqa: F811
    import sys

    from dot_bridge import compute_admission, compute_calls

    manager, worker, _ = admitted
    (manager.home / "config.toml").write_text('[dot_bridge.compute]\nssh_backend="podssh"\npodssh_reuse=false')
    exe, (_, *words) = client
    add = login.Mux.add
    monkeypatch.setattr(login.Mux, "add", lambda self, name, *args: add(self, name, *words))
    monkeypatch.setattr(login, "install", lambda home: exe)
    monkeypatch.setattr(compute_calls, "ensure_for_leases", lambda manager: None)
    monkeypatch.setattr(compute_admission, "prove", lambda manager, worker, row: row["compute"]["grant"])
    watchers = []
    launch = pool.launch

    def track(*args):
        watchers.append(launch(*args))
        return watchers[-1]

    monkeypatch.setattr(pool, "launch", track)
    report, code = compute_calls.run(
        manager, worker, [sys.executable, "-c", "import time;time.sleep(3)"], timeout_ms=1000
    )
    assert len(watchers) == 1
    wait_until(lambda: not pool.alive(watchers[0]))
    assert code != 0
    assert report["reason"] == "timeout"
    assert report["state"] == "unknown" and "may have run" in report["detail"]


@pytest.mark.parametrize("fallback", [False, True])
def test_login_consumes_command_budget(admitted, monkeypatch, fallback):  # noqa: F811
    import sys
    from test_compute_routes import args_for
    from dot_bridge.compute_calls import Capture

    manager, worker, row = admitted
    args = args_for()
    args.ssh_backend = "podssh"
    args.capture = Capture(1)
    fake_pool(monkeypatch, [])
    monkeypatch.setattr(login, "install", lambda home: home / "test")

    def slow_start(self, name):
        time.sleep(1.1)
        if fallback:
            raise login.Unavailable(69, "unavailable")

    def command(self, name, result, command):
        result.write_text('{"sent":true,"exit_code":0}')
        return [sys.executable, "-c", "pass"]

    monkeypatch.setattr(login.Mux, "start", slow_start)
    monkeypatch.setattr(login.Mux, "exec", command)
    with pytest.raises(login.BridgeError, match="Nothing sent") as caught:
        if login.run(manager, worker, row, "auto", args) is None:
            args.capture([sys.executable, "-c", "pass"], None)
    assert caught.value.code == "timeout"


def test_refusal_after_transient_does_not_fall_back(admitted, monkeypatch, capsys):  # noqa: F811
    from test_compute_routes import args_for

    manager, worker, row = admitted
    fake_pool(monkeypatch, [])
    exe = manager.home / "test"
    monkeypatch.setattr(login, "install", lambda _: exe)
    identity = login.binding(manager.home, worker, row, "auto", False)
    with login.connection(exe, manager.home, worker, "auto", False, identity):
        pass
    codes = iter([75, 77])

    def control(self, verb, *args):
        assert verb == "check"
        raise login.Unavailable(next(codes), "fixture")

    monkeypatch.setattr(login.Mux, "control", control)
    args = args_for()
    args.ssh_backend = "podssh"
    assert login.run(manager, worker, row, "auto", args) is None
    assert "Using OpenSSH" in capsys.readouterr().err
    with pytest.raises(login.BridgeError, match="Nothing sent") as error:
        login.run(manager, worker, row, "auto", args)
    assert error.value.code == "environment_unverified"
    assert f"compute status {worker}" in str(error.value)
    assert "Using OpenSSH" not in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
@pytest.mark.parametrize("mask", [0o022, 0])
def test_private_pool_locks(tmp_path, monkeypatch, mask):
    fake_pool(monkeypatch, [])
    service = pool.Pool(tmp_path, tmp_path / "test")
    previous = os.umask(mask)
    try:
        with service.use("test", "auto", False, ("test", None, None), []) as mux:
            modes = [(path.stat().st_mode & 0o777) for path in (service.root / "install.lock", mux.home / "test.lock")]
    finally:
        os.umask(previous)
    assert modes == [0o600, 0o600]

def test_killed_mux_knows_no_machine(tmp_path, monkeypatch):
    """A client that waits starts a killed mux again and sends its command, as long as the home names the machine."""
    exe, root = tmp_path / "gone", tmp_path / ".dot_bridge" / "podssh"
    mux = login.Mux(exe, root / ("a" * 32))
    mux.home.mkdir(parents=True)
    pool.write(mux.home / "registry.json", {"machines": [{"name": "known"}]})
    data = dict(token=mux.home.name, watcher=pool.identity(os.getpid()), owners=[[1, 0]], machines={}, generation=[0])
    pool.write(root / "active.json", data)
    seen = []
    monkeypatch.setattr(pool, "owned", lambda mux: [])
    monkeypatch.setattr(pool, "reap", lambda owners, mux: seen.append((mux.home / "registry.json").exists()))
    pool.watch(tmp_path, exe, mux.home.name)
    assert seen[0] is False and not mux.home.exists()
