# SPDX-License-Identifier: 0BSD
"""One guarded mux home per profile. A separate watcher owns expiry even after a CLI crash."""

import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path

import psutil
from filelock import FileLock, Timeout

from .windows_console import NO_WINDOW
from . import compute_switch
from .errors import BridgeError
from .fileio import _ensure_private_dir, atomic_write_bytes, read_shared_bytes
from .podssh_login import Mux, Unavailable, binding, environment

IDLE = 300
MAX_MACHINES = 60
MAX_PENDING = 64


def generation(exe):
    info = exe.stat()
    # The watcher and its clients must also agree on the login binding. Both
    # releases can use the same mux executable while hashing different fields.
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, 2]


def identity(pid):
    return [pid, psutil.Process(pid).create_time()]


def alive(owner):
    if not owner:
        return False
    try:
        proc = psutil.Process(owner[0])
        if proc.create_time() != owner[1]:
            return False
        # Windows has no zombies, and there the question takes 17 ms, three times for each command.
        return os.name == "nt" or proc.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def read(path):
    return json.loads(read_shared_bytes(path))


def write(path, data):
    atomic_write_bytes(path, json.dumps(data).encode(), require_private=True)


def owned(mux):
    """Never trust a pid alone, or scan other programs on the PC."""
    result = []
    for file, verb in (("guard.json", "guard"), ("m/all.json", "run")):
        try:
            proc = psutil.Process(read(mux.home / file)["pid"])
            args = proc.cmdline()
            if args[-4:] == ["mux", verb, "--home", str(mux.home)] and Path(proc.exe()) == Path(mux.argv[0]):
                result.append(identity(proc.pid))
        except (psutil.Error, OSError, ValueError, KeyError, TypeError):
            pass
    return result


def reap(owners, mux):
    for pid, birth in owners:
        with suppress(psutil.Error):
            proc = psutil.Process(pid)
            args = proc.cmdline()
            if (
                proc.create_time() == birth
                and args[-2:] == ["--home", str(mux.home)]
                and args[-4:-2] in (["mux", "guard"], ["mux", "run"])
                and Path(proc.exe()) == Path(mux.argv[0])
            ):
                proc.kill()
    wait_gone(owners, 2)


def wait_gone(owners, timeout):
    deadline = time.monotonic() + timeout
    while any(map(alive, owners)):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.025)
    return True


def remove_home(path):
    for _ in range(3):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            if not path.exists():
                return
        except OSError as exc:
            if exc.errno != errno.ENOTEMPTY and getattr(exc, "winerror", None) != 145:
                raise
    try:
        left = ", ".join(sorted(p.name for p in path.iterdir())) or "(empty)"
    except FileNotFoundError:
        return
    raise BridgeError(f"Shared SSH folder {path} still contains {left}. Retry cleanup.", code="cleanup_pending")


def end(owners, mux):
    """End the whole mux at once. A client that still waits starts a killed one again, so its machines go first."""
    with suppress(OSError):  # Windows keeps a file that somebody reads. The process ends all the same.
        (mux.home / "registry.json").unlink(missing_ok=True)
    reap(owners, mux)
    if remaining := next((owner for owner in owners if alive(owner)), None):
        raise BridgeError(
            f"The shared SSH client is still running. Queued commands can still start. End process {remaining[0]} and retry cleanup.",
            code="cleanup_pending",
        )
    remove_home(mux.home)


def retire(home, worker, row):
    """Give up what still waits to be sent to a lease that its new record does not carry any more.

    Called after every write of the record, so whoever ends, replaces or repins a lease returns with an empty queue.
    The mux answers for it: the machine is removed and unknown. Without that answer the whole mux ends, with the
    commands of other leases, whose callers then hear that the outcome is unknown."""
    path = home.resolve() / ".dot_bridge" / "podssh" / "active.json"

    def gone():
        try:
            data = read(path)
        except (OSError, ValueError):
            return None, []  # No mux, or the watcher ends one whose list it cannot read.
        rows = {worker: row or {}}
        return data, [
            name
            for name, entry in data["machines"].items()
            if entry["worker"] == worker and not valid(home, entry, rows, time.time())
        ]

    if not gone()[1]:
        return
    # An installation holds this lock during its download. The mux does not need it to forget a machine.
    lock = FileLock(str(path.with_name("install.lock")), mode=0o600)
    with suppress(Timeout):
        lock.acquire(timeout=2)
    try:
        data, names = gone()
        if not names:
            return
        mux = Mux(Path(data["version"]), path.parent / data["token"])
        try:
            for name in names:
                if registered(mux, name):
                    mux.control("remove", name, timeout=3)
                if registered(mux, name) or not forgotten(mux, name):
                    raise Unavailable("Machine not removed")
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            owners = [*data["owners"], *owned(mux)]
            end(owners, mux)
            path.unlink(missing_ok=True)
            return
        if lock.is_locked:
            for name in names:
                del data["machines"][name]
            write(path, data)
    finally:
        lock.release()


def forgotten(mux, name):
    """Its queue ends with the machine: the client answers that nothing of this name runs, or knows no such name."""
    try:
        mux.control("check", "--wait", "1", name, timeout=3)
    except Unavailable as exc:
        return exc.errno in (69, 78)
    return False


def launch(home, exe, token):
    flags = (
        {"creationflags": NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    watcher = subprocess.Popen(
        [sys.executable, "-I", "-m", "dot_bridge.podssh_pool", str(home), str(exe), token],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=environment(),
        **flags,
    )
    try:
        return identity(watcher.pid)
    except psutil.Error:
        raise Unavailable("Watcher stopped") from None


def move_profile(source, destination, home):
    """Move a profile to its recovery folder after its shared logins and their watcher have exited."""
    root = home / ".dot_bridge" / "podssh"
    relative = home.relative_to(source) / ".dot_bridge" / "podssh"
    if root.resolve() != root.absolute():
        raise BridgeError("The shared SSH folder is linked. Check the profile before removal.", code="cleanup_pending")
    if destination.exists():
        raise BridgeError("The recovery folder already exists. Retry profile removal.", code="cleanup_pending")
    if not root.is_dir():
        source.rename(destination)
        return
    active = root / "active.json"
    marker = root / "purging.json"
    lock = FileLock(str(root / "install.lock"), mode=0o600, timeout=10)
    marked = False
    try:
        with lock:
            if marker.exists() and alive(read(marker)):
                raise BridgeError("Another profile removal is running. Wait for it to finish.", code="cleanup_pending")
            data = read(active) if active.exists() else None
            if data:
                if (
                    not re.fullmatch(r"[0-9a-f]{32}", data["token"])
                    or (root / data["token"]).resolve() != root / data["token"]
                ):
                    raise BridgeError(
                        "Invalid shared SSH generation. Check the profile before removal.", code="cleanup_pending"
                    )
                if any(alive(client) for m in data["machines"].values() for client in m["clients"].values()):
                    raise BridgeError(
                        "A shared SSH command is running. Close it and retry removal.", code="cleanup_pending"
                    )
            write(marker, identity(os.getpid()))
            marked = True
            if data:
                # Warm callers observe drain. Cold callers observe the marker until the move finishes.
                write(active, data | {"drain": True})
        if data:
            watcher = data.get("watcher")
            if not wait_gone([watcher], 15):
                raise BridgeError("The shared SSH watcher is still running. Retry removal.", code="cleanup_pending")
            with lock:
                if active.exists() and read(active)["token"] != data["token"]:
                    raise BridgeError("Another shared SSH generation started. Retry removal.", code="cleanup_pending")
                mux = Mux(Path(data["version"]), root / data["token"])
                end([*data["owners"], *owned(mux)], mux)
                active.unlink(missing_ok=True)
        source.rename(destination)
        marker = destination / relative / marker.name
    finally:
        if marked:
            marker.unlink(missing_ok=True)


def registered(mux, name):
    """Bind the exact stored login options and pin. A name alone is insufficient."""
    for machine in read(mux.home / "registry.json")["machines"]:
        if machine.get("name") == name:
            return hashlib.sha256(json.dumps(machine, sort_keys=True).encode()).hexdigest()
    return None


def status(mux, name, entry):
    # The candidate gives 69 both for no mux and for a misspelled machine.
    if not entry.get("registered") or registered(mux, name) != entry["registered"]:
        return 78
    try:
        mux.control("check", "--wait", "1", name)
    except Unavailable as exc:
        # A login interruption is 75. A later 77 is a refusal, even on reconnect.
        return exc.errno
    return 0


class Pool:
    def __init__(self, home, exe):
        self.home = home.resolve()
        self.root = self.home / ".dot_bridge" / "podssh"
        self.path = self.root / "active.json"
        self.exe = exe
        self.lock = FileLock(str(self.root / "install.lock"), timeout=10, mode=0o600)

    def reserve(self, worker, route, container, login, proxy, reuse, slot=None):
        name, client, key = login
        expected = name
        if not reuse:
            name += "-" + secrets.token_hex(8)
        with self.lock:
            data = read(self.path) if self.path.exists() else None
            if not data or data.get("drain"):
                with suppress(FileNotFoundError):
                    if alive(read(self.root / "purging.json")):
                        raise BridgeError(
                            "Profile removal is in progress. Wait for it to finish.", code="cleanup_pending"
                        )
            if data is None:
                data = dict(
                    token=secrets.token_hex(16),
                    version=str(self.exe),
                    generation=generation(self.exe),
                    machines={},
                    owners=[],
                )
            token = data["token"]
            if not re.fullmatch(r"[0-9a-f]{32}", token):
                raise Unavailable("Invalid home")
            if data["version"] != str(self.exe) or data.get("drain"):
                data["drain"] = True
                write(self.path, data)
                raise Unavailable("Previous version draining")
            mux = Mux(self.exe, self.root / token)
            if generation(self.exe) != data["generation"]:
                # After a reboot nobody remains to retire the old registry. Keep every live user of it.
                if (
                    not alive(data.get("watcher"))
                    and not any(alive(client) for m in data["machines"].values() for client in m["clients"].values())
                    and not any(map(alive, data["owners"]))
                    and not owned(mux)
                ):
                    remove_home(mux.home)
                    self.path.unlink()
                raise Unavailable("Installed client changed")
            mux.machine = name
            if data["machines"] and not mux.home.is_dir():
                raise Unavailable("Mux home removed")
            _ensure_private_dir(mux.home)
            if not alive(data.get("watcher")):
                data.pop("watched", None)
                data["watcher"] = launch(self.home, self.exe, token)
            machines = data["machines"]
            if name not in machines:
                if len(machines) >= MAX_MACHINES:
                    raise Unavailable("Connection limit")
                machines[name] = dict(worker=worker, route=route, container=container, clients={}, expected=expected)
            entry = machines[name]
            entry["slot"] = slot and str(slot)
            if entry.get("discard"):
                raise Unavailable("Connection closing")
            if len(entry["clients"]) >= MAX_PENDING:
                raise Unavailable("Queue full")
            request = secrets.token_hex(12)
            entry["clients"][request] = identity(os.getpid())
            entry["used"] = time.time()
            mux.warm = entry.get("ready", False)
            write(self.path, data)
            try:
                if not entry.get("registered"):
                    mux.add(name, client, key, proxy, "agent@" + worker + ".dbr")
                    entry["registered"] = registered(mux, name)
                    if not entry["registered"]:
                        raise Unavailable(78, "Missing machine")
                    write(self.path, data)
            except BaseException:
                entry["clients"].pop(request)
                entry["discard"] = True
                write(self.path, data)
                raise
        return mux, request

    def ready(self, mux, name):
        # Wait for the first login of this binding only, never under the profile or lease lock.
        first = FileLock(str(mux.home / (name + ".lock")), timeout=35, mode=0o600)
        with nullcontext() if mux.warm else first:
            with self.lock:
                data = read(self.path)
                if data["token"] != mux.home.name:
                    raise Unavailable("Home changed")
                if name not in data["machines"]:
                    raise Unavailable("Lease retired")
                entry = data["machines"][name]
                warm = entry.get("ready")
                if warm and data["owners"] and not all(map(alive, data["owners"])):
                    entry["discard"] = True
                    write(self.path, data)
                    raise Unavailable(69, "Master ended")
            if warm:
                code = status(mux, name, entry)
                if code == 77:
                    # An old answer. The mux itself asks the machine again only after minutes, and a check never does.
                    # A start does, at most once in 5 s however many commands wait for it.
                    mux.start(name)
                    code = 0
                if not code and data.get("watched") == data["owners"]:
                    return
            else:
                mux.start(name)
                code = 0
            with self.lock:
                data = read(self.path)
                if data["token"] != mux.home.name:
                    raise Unavailable("Home changed")
                if name not in data["machines"]:
                    raise Unavailable("Lease retired")
                current = data["machines"][name]
                current["ready"] = True
                if code in (69, 78):
                    current["discard"] = True
                data["owners"] = owned(mux) or data["owners"]
                write(self.path, data)
            if code:
                raise Unavailable(code, "Connection unavailable")
            # A profile may be deleted immediately after the first successful channel.
            # Wait until the independent watcher holds the identities in memory.
            deadline = time.monotonic() + 5
            while data["owners"] and data.get("watched") != data["owners"]:
                if time.monotonic() > deadline:
                    raise Unavailable("Watcher unavailable")
                time.sleep(0.025)
                data = read(self.path)
                if data["token"] != mux.home.name:
                    raise Unavailable("Home changed")

    def release(self, mux, name, request):
        if not self.path.exists():
            return
        with self.lock:
            data = read(self.path)
            if data["token"] != mux.home.name:
                return
            entry = data["machines"].get(name)
            if entry:
                entry["clients"].pop(request, None)
                entry["used"] = time.time()
                if not entry.get("ready") or entry["expected"] != name:
                    entry["discard"] = True
                if not entry["clients"] and entry.get("discard") and len(data["machines"]) == 1:
                    sweep(self, mux, data, {})
                    return
                write(self.path, data)

    @contextmanager
    def use(self, worker, route, container, login, proxy, *, reuse=True, slot=None):
        _ensure_private_dir(self.root)
        mux, request = self.reserve(worker, route, container, login, proxy, reuse, slot)
        name = mux.machine
        try:
            self.ready(mux, name)
            yield mux
        finally:
            with suppress(OSError, ValueError, subprocess.SubprocessError):
                self.release(mux, name, request)


def valid(home, entry, rows, now):
    from .compute_admission import container_restarts

    worker = entry["worker"]
    row = rows.get(worker) or {}
    member = row.get("compute", {})
    if row.get("state") != "running" or member.get("replaced") or member.get("grant", 0) <= now:
        return False
    if entry["container"]:
        if container_restarts(member) or not (member.get("host_proof") or member.get("host_route", {}).get("ok")):
            return False
    elif member.get("admission") != "admitted" or member.get("restart") or not member.get("proof"):
        return False
    try:
        if slot := entry.get("slot"):  # Another profile can take the machine over. Its record is not in this home.
            held = read(slot)
            if not held["worker"] == held["session"] == worker:
                return False
        return binding(home, worker, row, entry["route"], entry["container"])[0] == entry["expected"]
    except (KeyError, ValueError, OSError, BridgeError):
        return False


def sweep(pool, mux, data, rows):
    now = time.time()
    machines = data["machines"]
    for name, entry in list(machines.items()):
        clients = entry["clients"]
        for key, owner in list(clients.items()):
            if not alive(owner):
                del clients[key]
                entry["discard"] = True
        idle = not clients and (entry.get("discard") or data.get("drain") or now - entry["used"] >= IDLE)
        if idle or not valid(pool.home, entry, rows, now):
            if len(machines) > 1 and entry.get("registered") and registered(mux, name):
                mux.control("remove", name)
            del machines[name]
    if machines:
        data["watched"] = data["owners"]
        if data != read(pool.path):
            write(pool.path, data)
        return True
    with suppress(OSError, subprocess.SubprocessError):
        mux.stop()
    end(data["owners"], mux)
    pool.path.unlink(missing_ok=True)
    return False


def watch(home, exe, token):
    pool = Pool(home, exe)
    mux = Mux(exe, pool.root / token)
    owners = []
    # A Windows environment starts Python through a launcher: the recorded process is then this one's parent.
    me = [identity(os.getpid())]
    with suppress(psutil.Error):
        me.append(identity(os.getppid()))
    leases = home / ".dot_bridge" / "env" / "leases.json"
    try:
        # reserve launches us under this lock before publishing the first active.json.
        while pool.root.is_dir():
            try:
                with pool.lock:
                    if not pool.path.is_file():
                        break
                    data = read(pool.path)
                    if data["token"] != token or data["watcher"] not in me:
                        return
                    owners = owned(mux) or data["owners"]
                    data["owners"] = owners
                    if not mux.home.is_dir() or not exe.is_file() or generation(exe) != data["generation"]:
                        end(owners, mux)
                        pool.path.unlink(missing_ok=True)
                        return
                    rows = read(leases) if leases.exists() and not compute_switch.is_off(home) else {}
                    if not sweep(pool, mux, data, rows):
                        return
            except Timeout:
                continue
            time.sleep(0.3 if owners else 0.05)
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError):
        # An unreadable registry cannot continue to authorize reconnects.
        if pool.path.exists():
            with suppress(OSError, ValueError, KeyError), pool.lock:
                data = read(pool.path)
                if data["token"] == token and data["watcher"] in me:
                    end(owners, mux)
                    pool.path.unlink(missing_ok=True)
                    return
    reap(owners, mux)


if __name__ == "__main__":
    watch(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
