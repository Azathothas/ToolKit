# SPDX-License-Identifier: 0BSD
"""One guarded mux home per profile. A separate watcher owns expiry even after a CLI crash."""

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

from . import compute_switch
from .errors import BridgeError
from .fileio import _ensure_private_dir, atomic_write_bytes, read_shared_bytes
from .podssh_login import Mux, Unavailable, binding, environment
from .podssh_package import HIDDEN

IDLE = 300
MAX_MACHINES = 60
MAX_PENDING = 64


def generation(exe):
    info = exe.stat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def identity(pid):
    return [pid, psutil.Process(pid).create_time()]


def alive(owner):
    if not owner:
        return False
    try:
        proc = psutil.Process(owner[0])
        return proc.create_time() == owner[1] and proc.status() != psutil.STATUS_ZOMBIE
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
    deadline = time.monotonic() + 2
    while any(map(alive, owners)) and time.monotonic() < deadline:
        time.sleep(0.025)


def launch(home, exe, token):
    flags = (
        {"creationflags": HIDDEN | subprocess.CREATE_NEW_PROCESS_GROUP}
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
        code = exc.errno
        if code == 75:
            entry.setdefault("break", time.time())
        if code == 77 and 0 <= time.time() - entry.get("break", 0) < 60:
            return 75
        return code
    entry.pop("break", None)
    return 0


class Pool:
    def __init__(self, home, exe):
        self.home = home.resolve()
        self.root = self.home / ".dot_bridge" / "podssh"
        self.path = self.root / "active.json"
        self.exe = exe
        self.lock = FileLock(str(self.root / "install.lock"), timeout=10)

    def reserve(self, worker, route, container, login, proxy, reuse):
        name, client, key = login
        expected = name
        if not reuse:
            name += "-" + secrets.token_hex(8)
        with self.lock:
            if self.path.exists():
                data = read(self.path)
            else:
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
            if generation(self.exe) != data["generation"]:
                raise Unavailable("Installed client changed")
            mux = Mux(self.exe, self.root / token)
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
        first = FileLock(str(mux.home / (name + ".lock")), timeout=35)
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
                recovering = "break" in entry
                code = status(mux, name, entry)
                if not code and not recovering and data.get("watched") == data["owners"]:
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
                if "break" in entry:
                    current["break"] = entry["break"]
                else:
                    current.pop("break", None)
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
                if mux.lost:
                    entry.setdefault("break", time.time())
                if not entry.get("ready") or entry["expected"] != name:
                    entry["discard"] = True
                if not entry["clients"] and entry.get("discard") and len(data["machines"]) == 1:
                    sweep(self, mux, data, {})
                    return
                write(self.path, data)

    @contextmanager
    def use(self, worker, route, container, login, proxy, *, reuse=True):
        _ensure_private_dir(self.root)
        mux, request = self.reserve(worker, route, container, login, proxy, reuse)
        name = mux.machine
        try:
            self.ready(mux, name)
            yield mux
        finally:
            with suppress(OSError, ValueError, subprocess.SubprocessError):
                self.release(mux, name, request)


def valid(home, entry, rows, now):
    worker = entry["worker"]
    row = rows.get(worker) or {}
    member = row.get("compute", {})
    if row.get("state") != "running" or member.get("replaced") or member.get("grant", 0) <= now:
        return False
    if entry["container"]:
        if not member.get("host_route", {}).get("ok"):
            return False
    elif member.get("admission") != "admitted" or member.get("restart") or not member.get("proof"):
        return False
    try:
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
            if len(machines) > 1 and entry.get("registered"):
                mux.control("remove", name)
            del machines[name]
    if machines:
        data["watched"] = data["owners"]
        if data != read(pool.path):
            write(pool.path, data)
        return True
    with suppress(OSError, subprocess.SubprocessError):
        mux.stop()
    reap(data["owners"], mux)
    shutil.rmtree(mux.home, ignore_errors=True)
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
        while pool.path.is_file():
            try:
                with pool.lock:
                    data = read(pool.path)
                    if data["token"] != token or data["watcher"] not in me:
                        return
                    owners = owned(mux) or data["owners"]
                    data["owners"] = owners
                    if not mux.home.is_dir() or not exe.is_file() or generation(exe) != data["generation"]:
                        reap(owners, mux)
                        shutil.rmtree(mux.home, ignore_errors=True)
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
                    reap(owners, mux)
                    shutil.rmtree(mux.home, ignore_errors=True)
                    pool.path.unlink(missing_ok=True)
                    return
    reap(owners, mux)


if __name__ == "__main__":
    watch(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
