"""An evening on which the service restarted 14 machines 49 times in three hours, as it was measured.

The timer, its visits and renewals, the proof, the admission, the record and the events are the real ones. The service,
the programs on the machines and the clock are stand-ins. fixtures/outage-wave.csv has the times in seconds: contact
lost, the new container, and the first login that a person had again."""

import csv
import heapq
import json
import threading
import time
from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_draft import lease  # noqa: F401
from test_compute_guest_reboot import platform_key

from dot_bridge import (
    compute_admission,
    compute_checkpoint,
    compute_draft,
    compute_guest,
    compute_guest_tailnet,
    compute_lifecycle,
    compute_machine,
    compute_maintenance,
    compute_platform,
    compute_portal,
    compute_record,
    compute_repeat,
    compute_session,
    env_access,
    events,
)
from dot_bridge import compute_keys as keys
from dot_bridge.errors import AsbRpcError, CloudEnvOfflineError

ORIGIN = "https://wave.chatgpt.site"
FIXTURE = Path(__file__).parent / "fixtures/outage-wave.csv"
START = 1_800_000_000
BOOT_S = 60  # A guest boots.
PASS_S = 100  # The checks of an admission.
END = 11_400
GRANT_S = 6 * 3600
PASSED = ("daemon", "complete_tables", "lease_listening", "lease_loopback_only", "lease_socket_owned")


def TOLD(one):
    return "machine.lost", f"m{one.number}"


class Clock:
    """Threads that sleep on a clock of their own. It moves when all of them sleep, so hours pass in seconds."""

    def __init__(self):
        self.now, self.awake, self.order = 0.0, 1, 0
        self.lock, self.sleepers = threading.Lock(), []
        self.real = time.monotonic()

    def time(self):
        return START + self.now

    def monotonic(self):
        return self.real + self.now

    def _next(self):
        """With the lock: everybody sleeps, so the first one wakes."""
        if self.awake == 0 and self.sleepers:
            self.now, _, bell = heapq.heappop(self.sleepers)
            self.awake = 1
            bell.set()

    def sleep(self, seconds):
        bell = threading.Event()
        with self.lock:
            self.order += 1
            heapq.heappush(self.sleepers, (self.now + max(0, seconds), self.order, bell))
            self.awake -= 1
            self._next()
        assert bell.wait(120), "the stand-in clock stands still"

    def begin(self):
        with self.lock:
            self.awake += 1

    def end(self):
        with self.lock:
            self.awake -= 1
            self._next()


class Machine:
    """One machine of the table: when it is there, which container runs, and what is on its disk."""

    def __init__(self, wave, number, drops):
        self.wave, self.number, self.guest = wave, number, bool(number % 2)
        self.worker = f"env-{number:032x}"
        self.away, self.boots, end = [], [0], 0
        for lost, container, _ in drops:
            back = max(container, lost + 30, end + 1)
            # Now and then a container came up without a guest and went away again, up to four times.
            blips = min(4, int((back - lost) // 420))
            step = (back - lost) / (blips + 1)
            marks = [lost, *(lost + step * (k + 1) for k in range(blips))]
            for k, mark in enumerate(marks):
                begin = mark if k == 0 else mark + 75
                stop = marks[k + 1] if k + 1 < len(marks) else back
                self.away.append((begin, stop))
                self.boots.append(stop)
            end = back
        self.drops = [(lost, max(container, lost + 30)) for lost, container, _ in drops]
        self.wipe_at = None  # From this boot on the disk is a new one.
        self.lives, self.served, self.back = {0: 1000}, {0: self.port(0)}, {}
        self.renewed, self.asked = [], []
        self.host = keys.identity(wave.home, f"env-{number + 100:032x}")
        self.box_key = keys.identity(wave.home, f"env-{number + 200:032x}") if self.guest else self.host

    @property
    def boot(self):
        return sum(start <= self.wave.clock.now for start in self.boots) - 1

    @property
    def gone(self):
        now = self.wave.clock.now
        return next(((begin, end) for begin, end in self.away if begin <= now < end), None)

    @property
    def new_disk(self):
        return self.wipe_at is not None and self.wave.clock.now >= self.wipe_at

    def port(self, boot):
        return 20480 + (boot if boot % 3 == 2 else 0)  # Another port now and then.

    def reach(self):
        """What a call to the machine gets while it is away, in the order that was seen."""
        if not self.gone:
            return
        begin, end = self.gone
        since = self.wave.clock.now - begin
        if since < 90:
            method = "codex.v1.EnvironmentService/ExecuteCommand"
            raise AsbRpcError("WebSocket upgrade rejected with status 404", method=method, status_code=404)
        if since < (end - begin) / 2:
            raise CloudEnvOfflineError("environment_offline", status_code=409)
        raise AsbRpcError("The service is unavailable.", rpc_code="UNAVAILABLE", status_code=503)

    def status(self):
        if not self.gone:
            return {"phase": "running", "status": "connected"}
        begin, end = self.gone
        if end - 30 <= self.wave.clock.now:
            raise AsbRpcError("The service is unavailable.", rpc_code="UNAVAILABLE", status_code=503)
        if len([one for one in self.away if one[0] <= begin]) % 3 == 0:
            return {"phase": "stopped", "status": "offline"}
        return {"phase": "running", "status": "connecting"}

    def works(self, seconds):
        """Something that takes time there, and fails if the machine goes away meanwhile."""
        boot = self.boot
        self.reach()
        self.wave.clock.sleep(seconds)
        self.reach()
        if self.boot != boot:
            raise CloudEnvOfflineError("environment_offline", status_code=409)

    def execute(self, argv):
        self.reach()
        done = {"exit_code": 0, "stdout": "", "stderr": ""}
        if argv[0] == "/bin/cat":
            return {**done, "stdout": platform_key(self.boot % 250)}
        pin = keys.fingerprint(self.box_key)
        if compute_session.GUEST_IDENTITY in argv:
            up = self.boot in self.served
            seen = {"boot_id": f"box-{self.boot}", "workspace": "ab" * 16, "host_fingerprint": pin}
            seen.update(dict.fromkeys(PASSED, up), penalty_exempt=[",".join(compute_session.EXEMPT)])
            seen["complete_tables"] = True
            seen.update(port=self.served.get(self.boot, self.port(0)), pid=100 + self.boot, birth=str(self.boot))
            if self.new_disk:
                seen.update(dict.fromkeys(PASSED, False), workspace=None, host_fingerprint=None, port=None, pid=None)
            return {**done, "stdout": json.dumps(seen)}
        if argv[2:3] == [compute_session.START]:
            assert not self.new_disk, "a program of ours started on a new disk"
            self.served[self.boot] = self.port(self.boot)
            started = dict(handle=self.worker, host_key=self.box_key, fingerprint=pin, port=self.served[self.boot])
            return {**done, "stdout": json.dumps({**started, "boot_id": f"box-{self.boot}"})}
        if argv[2:3] == [compute_session.HOST]:
            return {**done, "stdout": "256 " + pin}
        # The observation gathers the same facts whether TLS is due or cached.
        if any(compute_machine.OBSERVE_FACTS in word for word in argv):
            if self.guest and self.boot not in self.lives:
                return {**done, "exit_code": 255, "stderr": "Connection refused"}
            text = json.dumps(self.observation())
            return {**done, "stdout": f"{argv[6]}\n{text}" if self.guest else text}
        if argv[3:4] == [compute_guest.VERIFY]:
            return self.kit(argv, done)
        return done

    def kit(self, argv, done):
        if self.new_disk:
            missing = "FileNotFoundError: guest kit file missing"
            return {**done, "exit_code": compute_guest.KIT_CHANGED_EXIT, "stderr": missing}
        boot = self.boot
        if argv[6] == "up" and boot not in self.lives:
            self.works(BOOT_S)
            self.lives[boot] = 1000 + boot
        if boot not in self.lives:
            why = "ConnectionRefusedError: nothing listens on port 2022"
            return {**done, "exit_code": 1, "stderr": why}
        life = self.lives[boot]
        seen = {"name": f"g{self.number}", "machine_id": f"{self.number:032x}", "host_key": self.host}
        seen.update(life=str(life), pid=life, birth=str(life), port=2022, network="podnet")
        return {**done, "stdout": json.dumps(seen)}

    @staticmethod
    def observation():
        size = dict(cpus=4, memory_bytes=8 << 30, disk_bytes=50 * 10**9, disk_used_bytes=10**9)
        more = dict(disk_free_bytes=49 * 10**9, processes=90, process_limit=30_000, kernel="6.1", portal=True)
        return {**size, **more, "boot": "", "grows": False, "jobs": {}}


class Wave:
    def __init__(self, lease, monkeypatch):  # noqa: F811
        self.m, self.home, self.clock = lease.m, lease.m.home, Clock()
        self.partial, self.stopped, self.refused = (), [], {}
        drops = {}
        with FIXTURE.open() as text:
            for row in csv.DictReader(text):
                times = tuple(int(row[key]) for key in ("lost", "container", "login"))
                drops.setdefault(int(row["machine"]), []).append(times)
        self.machines = {(one := Machine(self, n, found)).worker: one for n, found in drops.items()}
        self.by_env = {f"env-id-{one.number}": one for one in self.machines.values()}
        self.grants = {worker: START + GRANT_S for worker in self.machines}
        self.rows = {}
        self.fake_service(lease, monkeypatch)
        self.fake_store(monkeypatch)
        self.fake_time(monkeypatch)
        for one in self.machines.values():
            self.m._store(one.worker, self.row(lease, one))
        self.visits = compute_maintenance.Visits(lambda: self.m)

    # --- the stand-ins

    def fake_service(self, lease, monkeypatch):  # noqa: F811
        m = self.m
        m.service.status.side_effect = lambda env, **options: self.by_env[env].status()
        m.service.execute.side_effect = lambda env, argv, **options: self.by_env[env].execute(argv)
        lease.backend.list_computers.side_effect = self.computers
        m.asb.unary.side_effect = self.unary
        lease.cfg["name"] = lease.row["compute"]["publication"]["name"] = "dot-bridge compute"

        def call(name, request, **options):
            assert name == "READ_ONBOARDING", f"the timer sent {name}"
            reply = deepcopy(lease.reply)
            reply["config"]["environment_id"] = "env-id-" + request["draft_id"].removeprefix("draft-")
            reply["config"]["draft"]["id"] = request["draft_id"]
            return reply

        lease.service._call.side_effect = call

        def slot(row):
            worker = row["compute"]["generation"]
            held = {"session": worker, "worker": worker}
            return SimpleNamespace(holder=lambda: held, released=lambda *a: False, mutex=nullcontext())

        def of(row):
            return self.machines[row["compute"]["generation"]]

        def certify(manager, worker, row, route, wrong, prepare):
            prepare()
            of(row).works(PASS_S)

        def start_portal(manager, worker, row):
            compute_session.identity(manager, row)
            row["compute"]["ssh"]["origin"] = ORIGIN
            row["compute"].pop("relay_due", None)
            manager._store(worker, row)

        def copy_outputs(manager, worker, row, **options):
            of(row).works(10)
            assert not of(row).new_disk, "a copy of an empty disk"
            return {"verified_at": self.clock.time(), "files": 1}

        for module, name, value in (
            (m, "_reservation", slot),
            (m, "_stop", lambda *a, **k: self.stopped.append(a[0])),
            (compute_admission, "certify", certify),
            (compute_admission, "guest_checks", lambda *a, **k: {f"R{n}": {"ok": True} for n in range(3, 8)}),
            (compute_lifecycle, "grant_deadline", lambda m, row: self.grants[row["compute"]["generation"]]),
            (compute_draft, "lease_manifest", lambda *a: None),
            (compute_guest, "prepare", lambda *a: "f" * 64),
            (compute_guest, "reserve_allocation", lambda *a: None),
            (compute_guest_tailnet, "asked", lambda *a: False),
            (compute_guest_tailnet, "settle", lambda *a: None),
            (compute_guest_tailnet, "enroll", lambda *a: "unconfigured"),
            (compute_checkpoint, "copy_outputs", copy_outputs),
            (compute_maintenance, "alive", lambda home: True),
            (compute_maintenance, "_in_timer", True),
            (compute_session, "origin", lambda *a: ORIGIN),
            (compute_session, "start_portal", start_portal),
            (compute_session, "ssh", Mock(return_value=SimpleNamespace(returncode=0, stdout=b"", stderr=b""))),
            (compute_record.WorkLock, "write", lambda self, **fields: None),
        ):
            monkeypatch.setattr(module, name, value)
        monkeypatch.setattr("dot_bridge.asb.retry_rpc", lambda call, **options: call())
        monkeypatch.delenv(compute_session.TICKET_ENV, raising=False)

    def fake_store(self, monkeypatch):
        """The record keeps its checks and its merge. Only the file is in memory."""
        m, rows = self.m, self.rows

        def save(updated):
            for worker, row in updated.items():
                if row is not rows.get(worker):
                    rows[worker] = deepcopy(dict(row))

        monkeypatch.setattr(m, "_read_lease_map", rows.copy)
        monkeypatch.setattr(m, "_save", save)
        monkeypatch.setattr(m, "record", lambda worker: m._validate_record(worker, deepcopy(rows[worker])))

    def fake_time(self, monkeypatch):
        clock = SimpleNamespace(**{k: getattr(time, k) for k in dir(time) if not k.startswith("_")})
        clock.time, clock.monotonic, clock.sleep = self.clock.time, self.clock.monotonic, self.clock.sleep
        for module in (
            *(compute_admission, compute_draft, compute_guest, compute_lifecycle, compute_machine, compute_maintenance),
            *(compute_platform, compute_portal, compute_record, compute_repeat, compute_session, env_access, events),
        ):
            monkeypatch.setattr(module, "time", clock)
        ours = self.clock

        class Task:
            def __init__(self, *, target, args, **options):
                self.target, self.args, self.done = target, args, False

            def run(self):
                try:
                    self.target(*self.args)
                finally:
                    self.done = True
                    ours.end()

            def start(self):
                ours.begin()
                threading.Thread(target=self.run, daemon=True).start()

            def is_alive(self):
                return not self.done

        real_run = compute_maintenance.Renewal.run

        def start(renewal):
            renewal.task = Task(target=real_run, args=(renewal,))
            renewal.task.start()

        def join(renewal, timeout):
            until = ours.time() + timeout
            while renewal.task.is_alive() and ours.time() < until:
                ours.sleep(0.5)

        monkeypatch.setattr(compute_maintenance, "threading", SimpleNamespace(Thread=Task))
        monkeypatch.setattr(compute_maintenance.Renewal, "start", start)
        monkeypatch.setattr(compute_maintenance.Renewal, "join", join)
        monkeypatch.setattr(compute_maintenance.Renewal, "is_alive", lambda renewal: renewal.task.is_alive())

    def row(self, lease, one):  # noqa: F811
        number, worker, home = one.number, one.worker, self.home
        public = keys.identity(home, worker)
        keys.pin(home, worker, worker, one.host)
        with keys.directory(home, worker) as folder, folder.stage("portal-token", b"b" * 64, False) as staged:
            staged[0]()
        pin = keys.fingerprint(public)
        row = deepcopy(dict(lease.row))
        row.update(environment_id=f"env-id-{number}", draft_id=f"draft-{number}", create_at=START - 3600)
        member = row["compute"]
        member["response"] = {"draft_id": f"draft-{number}", "environment_id": f"env-id-{number}"}
        member["reservation"] = {"session": worker, "worker": worker}
        server = {"port": one.port(0), "pid": 100, "birth": "0", "host_key": one.box_key, "boot_id": "box-0"}
        member.update(
            generation=worker,
            alias=f"m{number}",
            admission="admitted",
            admitted_at=START - 3000,
            grant=self.grants[worker],
            ttl_seconds=86_400,
            route_requested="auto",
            workspace_id="ab" * 16,
            portal_host_key=keys.fingerprint(platform_key(0)),
            routes={"portal": {"ok": True}, "tailnet": {"ok": False}, "tunnel": {"ok": False}},
            checks={f"R{i}": {"ok": True} for i in range(1, 8)},
            checks_completed_at=START - 3000,
            checkpoint_required=True,
            checkpoint={"verified_at": START, "files": 1},
            timer={"last_tick": START},
            machine={**Machine.observation(), "at": START, "answer_s": 1.0},
        )
        member["machine"].pop("portal")
        if one.guest:
            member["checks"]["guest_tailnet"] = {"ok": False, "reason": "skipped_unconfigured"}
            identity = {"name": f"g{number}", "machine_id": f"{number:032x}", "host_key": one.host}
            life = {"life": "1000", "pid": 1000, "birth": "1000", "port": 2022, "boot_id": identity["machine_id"]}
            member.update(
                guest_options={"net": "podnet", "ram_percent": 80, "enrollment_optional": True},
                uml_identity=identity,
                host_ssh={**server, "client_pin": pin},
                host_setup={"ok": True},
                ssh={**life, "host_key": one.host, "origin": ORIGIN, "client_pin": pin},
            )
        else:
            member["ssh"] = {**server, "origin": ORIGIN, "client_pin": pin}
        return row

    def computers(self, **options):
        if any(begin <= self.clock.now < end for begin, end in self.partial):
            return {"items": [], "partial": True}
        return {"items": []}

    def unary(self, method, request, **options):
        assert method.endswith("/ResumeManagedEnvironment"), method
        one = self.by_env[request["environment_id"]]
        now = self.clock.time()
        one.asked.append(self.clock.now)
        assert now < self.grants[one.worker], f"m{one.number}: its grant is over"
        if self.refused.get(one.number, 0) > 0:
            self.refused[one.number] -= 1
            text = "ResumeManagedEnvironment error: environment registry rejected the acquisition request"
            raise AsbRpcError(text, method=method, rpc_code="FAILED_PRECONDITION", status_code=400)
        self.grants[one.worker] = now + GRANT_S
        one.renewed.append(self.clock.now)
        return {}

    # --- the evening

    def good(self, one):
        """Logins work: admitted for the life that runs now."""
        member = self.rows[one.worker]["compute"]
        if one.gone or member.get("admission") != "admitted" or member.get("restart"):
            return False
        if one.guest:
            return member["ssh"]["life"] == str(one.lives.get(one.boot)) and member["ssh"].get("origin") == ORIGIN
        return member["ssh"]["boot_id"] == f"box-{one.boot}" and member["ssh"].get("origin") == ORIGIN

    def run(self, until=END):
        while self.clock.now < until:
            assert self.visits.look()
            for one in self.machines.values():
                if one.boot not in one.back and self.good(one):
                    one.back[one.boot] = self.clock.now
            self.clock.sleep(compute_maintenance.PASS_S)
        for thread in [*self.visits.threads.values(), *self.visits.renewals.values()]:
            while thread.is_alive():
                self.clock.sleep(1)

    def events(self):
        return events.read(self.home, None)

    def member(self, one):
        return self.rows[one.worker]["compute"]


@pytest.fixture
def wave(lease, monkeypatch):  # noqa: F811
    return Wave(lease, monkeypatch)


def test_the_evening_of_the_table(wave, record_property):
    machines = {one.number: one for one in wave.machines.values()}
    assert len(machines) == 14 and sum(len(one.drops) for one in machines.values()) == 49
    wiped, still_away, refused = machines[1], machines[4], machines[5]
    wiped.wipe_at = wiped.drops[2][1]
    wave.grants.update({still_away.worker: START + 10_900, refused.worker: START + 2 * 3600 + 900})
    for one in (still_away, refused):
        wave.rows[one.worker]["compute"]["grant"] = wave.grants[one.worker]
    wave.refused[5] = 1  # The registry refuses one renewal, and takes it two minutes later.
    wave.partial = ((900, 940), (3310, 3350), (6000, 6040))  # The list of computers came in part.
    wave.run()

    assert not wave.stopped, wave.stopped  # Nobody ended or replaced a machine.
    waits = {}
    for one in machines.values():
        ends = [lost for lost, _ in one.drops[1:]] + [END]
        for (_, container), end in zip(one.drops, ends, strict=True):
            if one is wiped and container >= one.wipe_at:
                continue
            boot = one.boots.index(max(b for b in one.boots if b <= container + 1))
            waits[one.number, container] = (one.back[boot] - container if boot in one.back else None, end - container)
    lost = {key: wait for key, (wait, life) in waits.items() if wait is None and life > 720}
    assert not lost, lost
    taken = sorted(wait for wait, _ in waits.values() if wait is not None)
    record_property("back_after_median_s", taken[len(taken) // 2])  # For the report. Threads of one moment have no
    record_property("back_after_most_s", taken[-1])  # fixed order, so a limit in seconds would fail now and then.

    # Renewals come first, also for a machine that is away.
    asked = still_away.asked
    due = 10_900 - 600 - compute_maintenance.VISIT_WORK_S
    assert still_away.gone is None and any(begin <= due < end for begin, end in still_away.away), (due, still_away.away)
    assert len(asked) == 1 and next(end for begin, end in still_away.away if begin <= due < end) > asked[0], asked
    assert len(refused.asked) == 2 and len(refused.renewed) == 1, refused.asked  # One refusal, one more try.
    kinds = Counter(row["kind"] for row in wave.events())
    assert "lease.renewal_failed" not in kinds, kinds

    # Each loss that lasts is told before the machine is back, and not at the next one.
    silent = []
    for one in machines.values():
        said = [row["at"] - START for row in wave.events() if (row["kind"], row["subject"]) == TOLD(one)]
        for lost, container in one.drops:
            if container - lost > 300 and not (one is wiped and lost > one.wipe_at):
                if not any(lost <= at < container for at in said):
                    silent.append((one.number, lost, container))
    assert not silent, silent
    # One event tells the evening, and one the disk.
    assert kinds["service.outage"] == 1 and kinds["machine.new_disk"] == 1 and not kinds["machine.replaced"], kinds
    for one in machines.values():
        member = wave.member(one)
        if one is wiped:
            assert compute_machine.condition(wave.rows[one.worker]) == "new disk"
            assert member["replaced"]["reason"] == "new_disk"
            continue
        assert wave.good(one), (one.number, member.get("restart"), member["admission"], member["timer"])
        assert not member.get("replaced")
        assert member["restarted"]["count"] >= len(one.drops), (one.number, member["restarted"])
    assert all(a["seq"] + 1 == b["seq"] for a, b in pairwise(wave.events()))
