# SPDX-License-Identifier: 0BSD
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_compute_draft import lease  # noqa: F401
from test_podssh_login import CANDIDATE, admitted, daemon, ssh_client  # noqa: F401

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


@pytest.mark.parametrize("end", ["down", "off", "deleted", "purged", "expired", "replaced", "lost_home", "killed"])
def test_real_cleanup(admitted, ssh_client, monkeypatch, end):  # noqa: F811
    from pathlib import Path
    import subprocess
    import sys

    manager, worker, row = admitted
    home = manager.home
    exe, (folder, *words) = ssh_client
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
        elif end == "purged":
            trash = home.with_name(home.name + "-trash")
            # The stand-in starts its processes in the profile. The caller of profile remove lives outside it.
            monkeypatch.chdir(Path(__file__).resolve().parent)
            subprocess.run(
                [sys.executable, "-I", "-m", "dot_bridge", "_move-profile-data", str(home), str(trash), str(home)],
                check=True,
                timeout=30,
            )
            assert not home.exists() and (trash / manager.path.relative_to(home)).is_file()
            assert (trash / identity[1].relative_to(home)).is_file()
            moved = trash / service.root.relative_to(home)
            assert not (moved / "active.json").exists() and not (moved / mux.home.name).exists()
            assert not (moved / "purging.json").exists()
            assert not any(map(pool.alive, [*owners, watcher]))
        elif end in ("deleted", "lost_home"):
            # Simulate a sudden loss of the name, even while the watcher or mux is writing.
            lost = service.root if end == "deleted" else mux.home
            detached = lost.with_name(lost.name + "-removed")
            lost.rename(detached)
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
        if end in ("deleted", "lost_home"):
            pool.remove_home(detached)
            pool.remove_home(lost)
            assert not detached.exists() and not lost.exists()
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


def test_purge_refuses_busy_login(admitted, monkeypatch):  # noqa: F811
    manager, worker, row = admitted
    fake_pool(monkeypatch, [])
    home = manager.home
    service = pool.Pool(home, home / "test")
    name = login.binding(home, worker, row, "auto", False)
    trash = home.with_name(home.name + "-trash")
    with service.use(worker, "auto", False, name, []):
        with pytest.raises(login.BridgeError, match="Close it") as refusal:
            pool.move_profile(home, trash, home)
        assert refusal.value.code == "cleanup_pending"
        assert not pool.read(service.path).get("drain") and not (service.root / "purging.json").exists()
        assert home.exists() and not trash.exists()


def test_purge_fences_a_new_generation(tmp_path, monkeypatch):
    from pathlib import Path

    home = tmp_path / "profile"
    trash = tmp_path / "trash"
    service = pool.Pool(home, home / "test")
    service.root.mkdir(parents=True)
    rename = Path.rename

    def move(source, destination):
        with pytest.raises(login.BridgeError, match="removal is in progress") as refused:
            with service.use("worker", "auto", False, ("login", None, None), []):
                pytest.fail("started a login during removal")
        assert refused.value.code == "cleanup_pending"
        return rename(source, destination)

    monkeypatch.setattr(Path, "rename", move)
    pool.move_profile(home, trash, home)
    assert trash.exists() and not home.exists()


@pytest.mark.parametrize("persistent", [False, True])
def test_late_file_at_mux_removal(tmp_path, monkeypatch, persistent):
    root = tmp_path / "mux"
    root.mkdir()
    rmdir = os.rmdir
    attempts = []

    def late(path, *args, **kwargs):
        if path == root or str(path) == str(root):
            attempts.append(path)
            if persistent or len(attempts) == 1:
                (root / "late.lock").touch()
        return rmdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "rmdir", late)
    if persistent:
        with pytest.raises(login.BridgeError, match="late.lock") as failure:
            pool.remove_home(root)
        assert failure.value.code == "cleanup_pending" and len(attempts) == 3
    else:
        pool.remove_home(root)
        assert not root.exists() and len(attempts) == 2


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


def test_capture_deadline(admitted, ssh_client, monkeypatch):  # noqa: F811
    import sys

    from dot_bridge import compute_admission, compute_calls

    manager, worker, _ = admitted
    (manager.home / "config.toml").write_text('[dot_bridge.compute]\nssh_backend="podssh"\npodssh_reuse=false')
    exe, (_, *words) = ssh_client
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
        manager, worker, [sys.executable, "-c", "import time;time.sleep(30)"], timeout_ms=6000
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
    codes, calls = iter([75, 77, 77]), []

    def control(self, verb, *args):
        calls.append(verb)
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
    assert calls == ["check", "check", "start"]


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


def test_unreadable_list_does_not_save_the_process(tmp_path, monkeypatch):
    mux = login.Mux(tmp_path / "exe", tmp_path / "home")
    seen = []

    def busy(path, missing_ok=False):
        raise PermissionError(path)

    monkeypatch.setattr(pool.Path, "unlink", busy)
    monkeypatch.setattr(pool, "reap", lambda owners, mux: seen.append(owners))
    pool.end([[1, 0]], mux)
    assert seen == [[[1, 0]]]


class StandIn:
    """The machines of a mux in its registry file, with the exit codes of podssh. `broken` answers nothing."""

    def __init__(self, monkeypatch, home):
        self.calls, self.broken = [], False
        monkeypatch.setattr(pool, "generation", lambda exe: [0])
        monkeypatch.setattr(pool, "launch", lambda *a: pool.identity(os.getpid()))
        monkeypatch.setattr(login.Mux, "control", lambda mux, *args, **options: self.control(mux, *args))
        self.service = pool.Pool(home, home / "test")

    def control(self, mux, verb, *args):
        self.calls.append(verb)
        if self.broken:
            raise login.subprocess.TimeoutExpired(verb, 3)
        registry = mux.home / "registry.json"
        machines = pool.read(registry)["machines"] if registry.exists() else []
        names = [machine["name"] for machine in machines]
        if verb == "add":
            machines.append({"name": args[0]})
        elif verb == "remove":
            if args[0] not in names:
                raise login.Unavailable(78, "unknown")
            machines = [machine for machine in machines if machine["name"] != args[0]]
        elif verb == "check":
            if args[-1] not in names:
                raise login.Unavailable(69, "nothing runs")
            return
        pool.write(registry, {"machines": machines})

    def warm(self, manager, worker, row, slot=None):
        name = login.binding(manager.home, worker, row, "auto", False)
        with login.connection(self.service.exe, manager.home, worker, "auto", False, name, slot) as mux:
            pass
        self.calls.clear()
        return mux, name[0]


def finish(manager, worker, row, how):
    from dot_bridge import compute_admission, compute_lifecycle
    from dot_bridge.compute_session import Replaced

    if how == "down":
        compute_lifecycle.request_retirement(manager, worker, True)
    if how == "replaced":
        compute_admission.record_failure(manager, worker, row, Replaced(["workspace_id"]))
    if how == "key":
        row["compute"]["ssh"]["host_key"] = "ssh-ed25519 " + "A" * 68
        manager._store(worker, row)
    if how == "expired":
        row["compute"]["grant"] = time.time() - 1
        manager._store(worker, row)
    if how == "gone":
        manager._store(worker, None)


@pytest.mark.parametrize("how", ["down", "replaced", "key", "expired", "gone"])
def test_ended_lease_returns_with_empty_queue(admitted, monkeypatch, how):  # noqa: F811
    manager, worker, row = admitted
    fake = StandIn(monkeypatch, manager.home)
    mux, name = fake.warm(manager, worker, row)
    manager._store(worker, row)
    assert fake.calls == [] and pool.registered(mux, name)  # An ordinary write leaves the login alone.
    finish(manager, worker, row, how)
    assert fake.calls == ["remove", "check"]
    assert not pool.registered(mux, name) and not pool.read(fake.service.path)["machines"]


@pytest.mark.parametrize("reason, message", [("command_refused", "Nothing sent"), ("not_running", "may have run")])
def test_a_waiting_command_hears_that_nothing_was_sent(admitted, monkeypatch, reason, message):  # noqa: F811
    """Nothing runs on the machine yet, so `compute down` goes on. The command in the queue must not start after it."""
    from pathlib import Path
    from test_compute_routes import args_for
    from dot_bridge import compute_lifecycle, compute_session, compute_writers

    manager, worker, row = admitted
    fake = StandIn(monkeypatch, manager.home)
    mux, name = fake.warm(manager, worker, row)
    monkeypatch.setattr(login, "install", lambda home: fake.service.exe)
    monkeypatch.setattr(compute_writers, "check_sessions", lambda *args: None)  # The machine: no command runs.
    monkeypatch.setattr(compute_session, "ssh", lambda *a, **k: pytest.fail("sent by OpenSSH after the end"))

    def execute(client, argv, capture, fence):
        with fence:
            client.launched = True
        compute_lifecycle.request_retirement(manager, worker, True)
        assert not pool.registered(client, name)
        Path(argv[argv.index("--result") + 1]).write_text(json.dumps(dict(sent=False, reason_code=reason)))
        return login.subprocess.CompletedProcess(argv, 69)

    monkeypatch.setattr(login, "execute", execute)
    args = args_for()
    args.ssh_backend = "podssh"
    with compute_writers.activity(manager, worker, "SSH"):
        with pytest.raises(login.BridgeError, match=message):
            login.run(manager, worker, row, "auto", args)
    assert manager.record(worker)["state"] == "cleanup_pending"


def test_queue_ends_while_an_installation_holds_the_lock(admitted, monkeypatch):  # noqa: F811
    from filelock import FileLock

    manager, worker, row = admitted
    fake = StandIn(monkeypatch, manager.home)
    mux, name = fake.warm(manager, worker, row)
    with FileLock(str(fake.service.root / "install.lock")):
        started = time.monotonic()
        finish(manager, worker, row, "down")
        assert time.monotonic() - started < 4
    assert fake.calls == ["remove", "check"] and not pool.registered(mux, name)
    data = pool.read(fake.service.path)  # The watcher tidies the list later, and does not ask for the machine again.
    data["machines"]["other"] = dict(data["machines"][name], worker="other")
    pool.sweep(fake.service, mux, data, {})
    assert fake.calls.count("remove") == 1


@pytest.mark.parametrize("stays", [False, True])
def test_silent_mux_ends_whole(admitted, monkeypatch, stays):  # noqa: F811
    manager, worker, row = admitted
    fake = StandIn(monkeypatch, manager.home)
    mux, _ = fake.warm(manager, worker, row)
    fake.broken = True
    data = pool.read(fake.service.path)
    data["owners"] = [pool.identity(os.getpid())]
    pool.write(fake.service.path, data)
    ended = []

    def reap(owners, mux):
        # A client that waits starts a killed mux again. By then the mux may know no machine any more.
        assert not (mux.home / "registry.json").exists()
        ended.extend(owners)

    monkeypatch.setattr(pool, "reap", reap)
    monkeypatch.setattr(pool, "alive", lambda owner: stays)
    if stays:
        with pytest.raises(login.BridgeError, match="can still start") as caught:
            finish(manager, worker, row, "down")
        assert caught.value.code == "cleanup_pending"
    else:
        finish(manager, worker, row, "down")
        assert not fake.service.path.exists()
    assert ended and mux.home.exists() == stays
    assert manager.record(worker)["state"] == "cleanup_pending"


@pytest.fixture
def silent(admitted, daemon, monkeypatch):  # noqa: F811
    """A warm login whose line is silent while `gate` exists, and a way to start commands into it."""
    import subprocess
    from pathlib import Path

    manager, worker, row = admitted
    folder, client, key, proxy, target = daemon
    gate, helper = folder / "gate", Path(proxy[-1])
    hold = f"import time\ndef held():\n    while os.path.exists({str(gate)!r}): time.sleep(.005)\n"
    text = helper.read_text().replace("        s.sendall(data)", "        held()\n        s.sendall(data)")
    text = text.replace("    sys.stdout.buffer.write(data)", "    held()\n    sys.stdout.buffer.write(data)")
    first, rest = text.split("\n", 1)
    helper.write_text(first + "\n" + hold + rest)
    add = login.Mux.add
    monkeypatch.setattr(login.Mux, "add", lambda self, name, *args: add(self, name, client, key, proxy, target))
    name = login.binding(manager.home, worker, row, "auto", False)
    service = pool.Pool(manager.home, CANDIDATE)
    with login.connection(CANDIDATE, manager.home, worker, "auto", False, name) as mux:
        subprocess.run(mux.exec(name[0], folder / "warm", "true"), check=True, timeout=10)
    owners = pool.read(service.path)["owners"]
    children = []

    def start(number):
        command = f"echo {number} >> '{folder}/started'"
        argv = mux.exec(name[0], folder / f"result{number}", command)
        children.append(subprocess.Popen(argv, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

    def results():
        for child in children:
            child.wait(15)
        return [json.loads((folder / f"result{n}").read_bytes())["sent"] for n in range(len(children))]

    yield manager, worker, row, folder, gate, owners, start, results
    gate.unlink(missing_ok=True)
    finish(manager, worker, manager.record(worker), "expired")
    for child in children:
        child.kill()
        child.wait()
    wait_until(lambda: not service.path.exists())


@pytest.mark.parametrize("how", ["down", "replaced", "key", "expired", "stopped"])
def test_no_late_start(silent, how):
    import signal

    manager, worker, row, folder, gate, owners, start, results = silent
    gate.touch()
    time.sleep(2.2)  # The mux has seen the silence, and keeps what comes now in its own queue.
    for number in range(5):
        start(number)
    time.sleep(0.5)
    if how == "stopped":
        for pid, _ in owners:
            os.kill(pid, signal.SIGSTOP)
    started = time.monotonic()
    finish(manager, worker, row, "down" if how == "stopped" else how)
    assert time.monotonic() - started < 6
    gate.unlink()
    if how != "stopped":
        assert results() == [False] * 5
    time.sleep(1.5)
    assert not (folder / "started").exists()


def test_silent_line_takes_no_command(silent):
    *_, gate, _, start, results = silent
    gate.touch()
    for number in range(4):
        start(number)
    time.sleep(1)
    finish(*silent[:3], "down")
    assert results() == [False] * 4  # Nothing is on its way, so nobody has to say that a command may have run.


def test_other_profile_took_over(admitted, monkeypatch):  # noqa: F811
    manager, worker, row = admitted
    fake = StandIn(monkeypatch, manager.home)
    slot = manager._reservation(row).path
    fake.warm(manager, worker, row, slot)
    (entry,) = pool.read(fake.service.path)["machines"].values()
    rows = {worker: row}
    assert pool.valid(manager.home, entry, rows, time.time())
    pool.write(slot, {"worker": "other", "session": "other"})
    assert not pool.valid(manager.home, entry, rows, time.time())
    slot.unlink()
    assert not pool.valid(manager.home, entry, rows, time.time())


@pytest.mark.parametrize("right", [True, False])
def test_old_refusal_is_asked_again(admitted, monkeypatch, right):  # noqa: F811
    from test_compute_routes import args_for

    manager, worker, row = admitted
    fake = StandIn(monkeypatch, manager.home)
    fake.warm(manager, worker, row)
    monkeypatch.setattr(login, "install", lambda _: fake.service.exe)

    def control(self, verb, *args, **options):
        fake.calls.append(verb)
        if verb == "check" or not right:
            failure = login.Unavailable(77, "refused")
            failure.word = "host_key_changed" if verb == "start" else None
            raise failure

    def command(self, name, result, command):
        result.write_text('{"sent":true,"exit_code":0}')
        return [login.sys.executable, "-c", "pass"]

    monkeypatch.setattr(login.Mux, "control", control)
    monkeypatch.setattr(login.Mux, "exec", command)
    args = args_for()
    args.ssh_backend = "podssh"
    if right:
        assert login.run(manager, worker, row, "auto", args).returncode == 0
    else:
        with pytest.raises(login.BridgeError, match="another SSH host key") as caught:
            login.run(manager, worker, row, "auto", args)
        assert caught.value.code == "environment_unverified" and "Nothing sent" in str(caught.value)
    assert fake.calls == ["check", "start"]


def test_real_host_key_change(admitted, daemon, monkeypatch, capsys):  # noqa: F811
    """Cold, then warm and broken: refused by name, never sent, and the right machine works again at once."""
    import shutil
    import socket
    import subprocess

    from test_compute_routes import args_for

    manager, worker, row = admitted
    folder, client, key, proxy, target = daemon
    stranger = folder / "stranger"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(stranger)], check=True)
    text = (folder / "sshd_config").read_text()
    port = text.split("Port ", 1)[1].split("\n", 1)[0]
    with socket.socket() as sock:
        sock.bind((socket.inet_ntoa(socket.INADDR_LOOPBACK.to_bytes(4, "big")), 0))
        second = str(sock.getsockname()[1])
    text = text.replace(f"Port {port}", f"Port {second}").replace(f'"{folder}/host"', f'"{stranger}"')
    with login.subprocess.Popen(
        [shutil.which("sshd"), "-D", "-e", "-f", "/dev/stdin", "-o", "PidFile=none"],
        stdin=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as other:
        try:
            other.stdin.write(text.encode())
            other.stdin.close()
            other.stdin = None
            helper = folder / "dial.py"
            right = helper.read_text()
            wrong = right.replace(port, second)
            add = login.Mux.add
            monkeypatch.setattr(login.Mux, "add", lambda self, name, *args: add(self, name, client, key, proxy, target))
            monkeypatch.setattr(login, "install", lambda _: CANDIDATE)
            args = args_for(command=["sh", "-c", f"echo x >> '{folder}/ran'"])
            args.ssh_backend = "podssh"

            def refused():
                with pytest.raises(login.BridgeError, match="another SSH host key"):
                    login.run(manager, worker, row, "auto", args)

            time.sleep(0.3)
            helper.write_text(wrong)
            refused()
            helper.write_text(right)
            assert login.run(manager, worker, row, "auto", args).returncode == 0
            helper.write_text(wrong)
            for child in pool.psutil.Process(int((folder / "pid").read_text())).children(recursive=True):
                child.kill()
            time.sleep(1)
            refused()
            helper.write_text(right)
            assert login.run(manager, worker, row, "auto", args).returncode == 0
            assert (folder / "ran").read_text() == "x\nx\n"
        finally:
            other.kill()
            finish(manager, worker, manager.record(worker), "expired")
            wait_until(lambda: not (manager.home / ".dot_bridge/podssh/active.json").exists())


def test_watcher_starts_before_first_registry_publication(tmp_path, monkeypatch):
    from contextlib import contextmanager

    exe = tmp_path / "program"
    exe.touch()
    service = pool.Pool(tmp_path, exe)
    token = "0" * 32
    (service.root / token).mkdir(parents=True)

    @contextmanager
    def publication():
        # reserve holds this lock while launching the watcher and then publishing active.json.
        pool.write(
            service.path,
            dict(
                token=token, watcher=pool.identity(os.getpid()), generation=pool.generation(exe), machines={}, owners=[]
            ),
        )
        yield

    service.lock = publication()
    monkeypatch.setattr(pool, "Pool", lambda *args: service)
    swept = []
    monkeypatch.setattr(pool, "sweep", lambda *args: swept.append(True))
    pool.watch(tmp_path, exe, token)
    assert swept == [True]


def test_profile_move_drains_watcher_started_before_first_publication(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    home, destination = tmp_path / "profile", tmp_path / "removed"
    exe = tmp_path / "client"
    exe.touch()
    service = pool.Pool(home, exe)
    token = "1" * 32
    (service.root / token).mkdir(parents=True)
    entering, draining = Event(), Event()
    lock = service.lock

    class FirstReservation:
        def __enter__(self):
            entering.set()
            assert draining.wait(5)
            return lock.__enter__()

        def __exit__(self, *exc):
            return lock.__exit__(*exc)

    service.lock = FirstReservation()
    monkeypatch.setattr(pool, "Pool", lambda *args: service)
    monkeypatch.setattr(login.Mux, "stop", lambda self: None)
    watcher = pool.identity(os.getpid())
    with ThreadPoolExecutor(max_workers=1) as executor:
        watching = executor.submit(pool.watch, home, exe, token)
        try:
            assert entering.wait(5)
            pool.write(
                service.path,
                dict(
                    token=token,
                    watcher=watcher,
                    version=str(exe),
                    generation=pool.generation(exe),
                    machines={},
                    owners=[],
                ),
            )

            def wait_for_watcher(owners, timeout):
                if owners:
                    assert owners == [watcher]
                    assert pool.read(service.path)["drain"]
                    draining.set()
                    watching.result(timeout=5)
                return True

            monkeypatch.setattr(pool, "wait_gone", wait_for_watcher)
            pool.move_profile(home, destination, home)
        finally:
            draining.set()
        watching.result(timeout=5)
    assert destination.is_dir() and not home.exists()
    assert not (destination / ".dot_bridge" / "podssh" / "active.json").exists()


def test_live_024_watcher_keeps_its_pool_during_upgrade(admitted, tmp_path, monkeypatch):  # noqa: F811
    import runpy
    import history

    manager, worker, row = admitted
    path = "src/dot_bridge/podssh_pool.py"
    history.unpack(tmp_path / "old", "dot-bridge-v0.2.4", path)
    prior = runpy.run_path(str(tmp_path / "old" / path), run_name="dot_bridge.prior_pool")
    calls = []
    generation = pool.generation
    fake_pool(monkeypatch, calls)
    monkeypatch.setattr(pool, "generation", generation)
    exe = tmp_path / "mux"
    exe.touch()
    service = pool.Pool(manager.home, exe)
    token = "a" * 32
    (service.root / token).mkdir(parents=True)
    registry = dict(
        token=token,
        version=str(exe),
        generation=prior["generation"](exe),
        watcher=pool.identity(os.getpid()),
        owners=[],
        machines={},
    )
    pool.write(service.path, registry)
    identity = login.binding(manager.home, worker, row, "portal", False)
    with pytest.raises(login.Unavailable):
        service.reserve(worker, "portal", False, identity, [], True)
    assert not calls and pool.read(service.path)["machines"] == {}


def test_abandoned_previous_pool_allows_a_new_reservation(admitted, tmp_path, monkeypatch):  # noqa: F811
    manager, worker, row = admitted
    generation = pool.generation
    fake_pool(monkeypatch, [])
    monkeypatch.setattr(pool, "generation", generation)
    exe = tmp_path / "mux"
    exe.touch()
    service = pool.Pool(manager.home, exe)
    token = "a" * 32
    (service.root / token).mkdir(parents=True)
    registry = dict(
        token=token,
        version=str(exe),
        generation=generation(exe)[:-1],
        watcher=[os.getpid(), 0],
        owners=[],
        machines={},
    )
    pool.write(service.path, registry)
    identity = login.binding(manager.home, worker, row, "portal", False)
    with pytest.raises(login.Unavailable):
        service.reserve(worker, "portal", False, identity, [], True)
    mux, _ = service.reserve(worker, "portal", False, identity, [], True)
    assert mux.home.name != token and not (service.root / token).exists()
