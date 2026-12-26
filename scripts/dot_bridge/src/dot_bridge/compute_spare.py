# SPDX-License-Identifier: 0BSD
"""One open connection for each machine that was used in the last minutes, so that the next login need not dial.

The first login over the portal starts this helper, one for each profile. It opens the connection ahead: the portal
answers at once and reaches the SSH server of the machine at the first byte (podportal, `dial=lazy`). It also keeps the
proof of the lease young. The next login asks for the connection (compute_ask) and the helper carries its bytes. It
decides about each login with the rules of every other one (compute_admission.authorize), and it never asks the service
for that: a login that needs more than a standing proof goes its own way.

All logins of a profile live in this one process. So it runs only where the end of the program that happened to start
it cannot end it (`start`). Else there is no helper, and each login dials for itself.

It ends KEEP_S after the last login, with the last one that it carries, and with its home. `open_ahead = false` under
[dot_bridge.compute] in config.toml turns it off.
"""

import contextvars
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from contextlib import nullcontext, suppress
from pathlib import Path

from filelock import FileLock, Timeout

from . import (
    compute_ask,
    compute_keys,
    compute_maintenance,
    compute_platform,
    compute_switch,
    compute_transport,
    registry,
    renewal,
)
from .compute_ask import DATA, END, SAY, TALK, frame, pack, read_frame, unpack
from .fileio import atomic_write_text

KEEP_S = 600
LOOK_S = 5
PROVE_S = 120  # A standing proof counts for 180 s, and a new one takes about 4 s.
QUIET_S = 45  # podportal pings each 20 s. After this long without one the connection can be dead.
AGAIN_S = 60  # After a fault.
SETUP_S = 120
START_S = 3  # Until a new helper has its lock.
UNITS = Path("/proc/self/cgroup")


def door(home):
    return home / ".dot_bridge/env/compute-spare.door"


def lock(home, name="lock"):
    return FileLock(str(door(home).with_suffix("." + name)), timeout=0)


def without(home):
    """The machines whose portal cannot do it, each with the boot in which that was seen."""
    return json.loads(door(home).read_text(encoding="ascii"))["none"]


def wanted(home):
    import tomllib

    try:
        settings = tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig"))
        return settings.get("dot_bridge", {}).get("compute", {}).get("open_ahead", True) is not False
    except FileNotFoundError:
        return True
    except (OSError, ValueError, AttributeError):
        return False


def unit_of_its_own():
    """The words before a command that take it out of our systemd unit, whose end ends every program in it. [] if we
    are in none, or in a session that logind leaves alone."""
    try:
        units = re.findall(r"[^/\n]+\.(?:service|scope)", UNITS.read_text(encoding="utf-8"))
    except OSError:
        return []  # No Linux.
    if units and units[-1].startswith("session-"):
        login = ["org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager"]
        asked = ["busctl", "--system", "get-property", *login, "KillUserProcesses"]
        with suppress(OSError, subprocess.SubprocessError):
            if subprocess.run(asked, capture_output=True, timeout=START_S).stdout.strip() == b"b false":
                return []
    # Without a manager of this user it ends at once and starts nothing.
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--"] if units else []


def command(home, worker):
    return [renewal.python(), "-I", "-m", "dot_bridge.compute_spare", str(home.resolve()), worker]


def start(home, worker, boot):
    """After a login over the portal, beside it: start the helper if none runs. A running one was asked before."""
    with suppress(Exception):
        with suppress(OSError, ValueError, LookupError, TypeError):
            if without(home).get(worker) == boot:
                return  # The portal of this machine cannot do it.
        with lock(home, "start"):  # Of many logins at the same moment one starts it. The others go on.
            with lock(home):
                pass
            if not wanted(home):
                return
            env = {name: value for name, value in registry.process.copy().items() if name != compute_ask.TICKET}
            if renewal.start_outside([*unit_of_its_own(), *command(home, worker)], env=env, wait=False) is not None:
                time.sleep(START_S)


class Wire:
    """The two ends of a login for `compute_transport.pump`."""

    def __init__(self, sock):
        self.sock, self.lock = sock, threading.Lock()

    def read(self, size):
        try:
            return self.sock.recv(size)
        except OSError:
            return b""  # The client is gone, and that ends the login.

    def put(self, kind, data):
        with self.lock:
            self.sock.sendall(frame(kind, data))

    def write(self, data):
        self.put(DATA, data)

    def flush(self):
        pass

    def say(self, text):
        with suppress(OSError):
            self.put(SAY, text.encode())


class Helper:
    def __init__(self, home, manager):
        self.home, self.manager, self.secret = home, manager, secrets.token_hex(32)
        self.lock, self.wake = threading.Lock(), threading.Event()
        self.used, self.spares, self.later, self.none = {}, {}, {}, {}
        self.busy, self.carried, self.ending = set(), 0, False

    # --- a login asks ---------------------------------------------------------------------------------------------

    def answer(self, sock):
        with sock, suppress(OSError, ValueError, TypeError):
            sock.settimeout(compute_ask.WAIT_S)
            once, verb, host, token, build = unpack(self.secret, read_frame(sock, compute_ask.MOST)[1])
            yes, text, login = False, "", None
            if build != compute_ask.BUILD:
                self.ending = True  # The next login of the other version starts its own helper.
            else:
                with suppress(Exception):  # The login asks again by itself, and says what is wrong.
                    yes, text, login = self.decide(verb, host, token)
            said = pack(self.secret, once, "yes" if yes else "no", text)
            if login:
                self.carry(Wire(sock), said, *login)
            else:
                Wire(sock).put(TALK, said)

    def decide(self, verb, host, token):
        return contextvars.copy_context().run(self._decide, verb, host, token)

    def _decide(self, verb, host, token):
        from .compute_admission import authorize, ticket_entry
        from .compute_session import known_host

        # The ticket of the login, for this decision only.
        registry.inputs.set({**registry.process.copy(), **({compute_ask.TICKET: token} if token else {})})
        manager = self.manager()
        worker, row = authorize(manager, host, purpose=verb, live=False) or (None, None)
        if worker is None:
            return False, "", None
        if verb == "known-host":
            return True, known_host(manager, host), None
        member = row["compute"]
        if (ticket_entry(member, token) or {}).get("kind") not in (None, "session"):
            return False, "", None
        compute_switch.refuse(self.home)
        now = self.identity(manager, row)
        with self.lock:
            self.used[worker] = time.time()
            ws, opened_for = self.spares.pop(worker, (None, None))
        self.wake.set()
        threading.Thread(target=compute_maintenance.ensure_for_leases, args=(manager,), daemon=True).start()
        if ws is None:
            return False, "", None
        if not ws.fresh(QUIET_S) or opened_for != now:
            self.close(ws)
            return False, "", None
        compute_platform.portal_works(manager, worker, member)
        with self.lock:
            self.carried += 1
        return True, "", (ws, manager, worker, "ttl_seconds" in member and not token)

    def carry(self, wire, said, ws, manager, worker, warns):
        from .compute_lifecycle import warn_during_command

        try:
            try:
                wire.put(TALK, said)
            except OSError:  # The login waits no more.
                self.close(ws)
                return
            wire.sock.settimeout(None)
            warnings = warn_during_command(manager, worker, wire.say) if warns else nullcontext()
            with warnings, compute_switch.Watch(self.home, ws) as watch:
                lost = compute_transport.pump(ws, wire, wire)
            wire.put(END, (watch.lost or lost or "").encode())
            # A socket that closes with bytes nobody has read takes back what it has sent.
            wire.sock.shutdown(socket.SHUT_WR)
            wire.sock.settimeout(LOOK_S)
            while wire.sock.recv(compute_ask.CHUNK):
                pass
        finally:
            with self.lock:
                self.carried -= 1

    # --- the connections that wait --------------------------------------------------------------------------------

    @staticmethod
    def identity(manager, row):
        """What a connection was opened for: the login of the account, and the machine. While a machine is set up again
        its record has no portal for some seconds."""
        from .compute_portal import KeptSession

        login, member = None, row["compute"]
        info = member.get("ssh") or {}
        with suppress(Exception):  # Expired: the next connection renews it. Or nobody is signed in.
            login = KeptSession._login(manager.asb)
        return login, *map(info.get, ("origin", "host_key", "boot_id")), member.get("admission_revision", 0)

    @staticmethod
    def close(ws):
        def end():
            ws.close()
            ws.stop()

        threading.Thread(target=end, daemon=True).start()

    def drop(self, keep=()):
        with self.lock:
            gone = [self.spares.pop(worker) for worker in set(self.spares) - set(keep)]
        for ws, _ in gone:
            self.close(ws)

    def look(self):
        """Keep one connection for each machine in use. False: nobody needs the helper any more."""
        now, manager = time.time(), self.manager()
        rows = {}
        if not (self.ending or compute_switch.is_off(self.home)) and wanted(self.home):
            rows = {w: row for w, row in manager.records(errors={}).items() if now - self.used.get(w, 0) < KEEP_S}
            rows = {w: row for w, row in rows.items() if row.get("state") == "running" and not self.old(w, row)}
        self.drop(keep=rows)
        for worker, row in rows.items():
            if worker not in self.busy and now >= self.later.get(worker, 0) and not self.good(manager, worker, row):
                self.busy.add(worker)
                threading.Thread(target=self.prepare, args=(worker,), daemon=True).start()
        return bool(rows or self.carried or self.busy)

    def old(self, worker, row):
        """The portal of this machine said since its last boot that it cannot do it."""
        return worker in self.none and self.none[worker] == (row["compute"].get("ssh") or {}).get("boot_id")

    def good(self, manager, worker, row):
        from .compute_admission import proof_age

        ws, opened_for = self.spares.get(worker, (None, None))
        if ws and ws.fresh(QUIET_S) and opened_for == self.identity(manager, row):
            return proof_age(row["compute"]) < PROVE_S
        self.drop(keep=set(self.spares) - {worker})
        return False

    def prepare(self, worker):
        from .compute_admission import authorize, proof_age, prove
        from .compute_portal import KeptSession
        from .compute_session import portal_token
        from .upstream import request_deadline

        try:
            manager = self.manager()
            with request_deadline(time.monotonic() + SETUP_S):
                _, row = authorize(manager, worker, purpose="proxy")
                if proof_age(row["compute"]) >= PROVE_S:
                    prove(manager, worker, row)
                    row = manager.record(worker)
                if worker in self.spares:
                    return
                opened_for = self.identity(manager, row)
                with compute_keys.directory(self.home, worker) as directory:
                    token = portal_token(directory)
                origin, kept = row["compute"]["ssh"]["origin"], KeptSession(self.home, worker)
                ws = compute_transport.portal_socket(manager.asb, origin, token, kept=kept, ahead=True)
            if ws is None:
                self.none[worker] = row["compute"]["ssh"]["boot_id"]
                return
            if opened_for != self.identity(manager, manager.record(worker)):
                self.close(ws)  # The login was renewed meanwhile, or the machine changed. The next look opens another.
                return
            with self.lock:
                self.spares[worker] = ws, opened_for
        except Exception:  # noqa: BLE001 - the next login finds out by itself
            self.later[worker] = time.time() + AGAIN_S
        finally:
            self.busy.discard(worker)

    # --- the process ----------------------------------------------------------------------------------------------

    def serve(self, server, gone):
        looked = beat = time.time()
        while True:
            sock = None
            try:
                sock, _ = server.accept()
            except TimeoutError:
                pass
            except OSError:
                time.sleep(1)  # That client has gone already, or this process has too many files.
            now = time.time()
            if not 0 <= now - beat < 3 * LOOK_S:
                self.drop()  # This PC slept. Its connections can be dead without a sign.
            beat = now
            if sock:
                threading.Thread(target=self.answer, args=(sock,), daemon=True).start()
            if now - looked >= LOOK_S or self.wake.is_set():
                self.wake.clear()
                looked = now
                if gone():
                    return
                try:
                    more = self.look()
                except Exception:  # noqa: BLE001 - whatever is wrong with one machine, the logins of the others go on
                    more = self.carried or now - max(self.used.values()) < KEEP_S
                if not more:
                    return


def listen(home):
    if os.name == "nt":
        return socket.create_server(("127.0.0.1", 0))
    path = compute_ask.address(str(home))
    with suppress(FileNotFoundError):
        os.unlink(path)
    server = socket.socket(socket.AF_UNIX)
    server.bind(path)
    os.chmod(path, 0o600)
    server.listen(64)
    return server


def run(home, worker):
    from .asb import AsbClient
    from .auth import AuthManager
    from .backend import DotsBackendClient
    from .env_access import Environments

    if not (home / ".dot_bridge/env").is_dir():
        return
    held = lock(home)
    try:
        held.acquire()
    except Timeout:
        return
    try:
        auth = AuthManager(home)
        with listen(home) as server, DotsBackendClient(auth) as backend, AsbClient(auth) as asb:
            helper = Helper(home, lambda: Environments(home, backend, asb))
            server.settimeout(1)
            port = server.getsockname()[1] if os.name == "nt" else 0
            helper.used[worker] = time.time()
            with suppress(OSError, ValueError, LookupError, TypeError):
                helper.none.update(without(home))
            helper.wake.set()
            atomic_write_text(door(home), f"{port} {helper.secret}", private=True)
            helper.serve(server, compute_maintenance.Home(held).gone)
            helper.drop()
            known = helper.manager().records(errors={}) if helper.none else {}
            if none := {worker: boot for worker, boot in helper.none.items() if worker in known}:
                atomic_write_text(door(home), json.dumps({"none": none}))
            else:
                door(home).unlink(missing_ok=True)
    finally:
        held.release()


def main(argv):
    if "--by-windows" in argv:
        renewal.runs_by_windows()
    run(Path(argv[0]), argv[1])


if __name__ == "__main__":
    main(sys.argv[1:])
