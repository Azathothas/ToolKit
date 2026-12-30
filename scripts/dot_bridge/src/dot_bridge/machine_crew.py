# SPDX-License-Identifier: 0BSD
"""`dot_bridge machine ...` ON a machine of a group: a lead worker starts and follows workers on the other machines.

The PC puts this file beside the worker program (machine_agent.put_tools). Python 3.10 standard library only.

It reaches the others by name with the ssh of the group (group_door), without the PC in between. The list of the group
is the only list of machines. The state is in the worker folders of each machine, which the PC reads and writes too, so
the PC and a lead see the same workers. Each machine keeps its own way to the model and its own token: a lead asks the
program there, and that never hands out a token.

A lead keeps one file of its own, crew.json: what it started, and which end it has read. It is a memory for `wait` and
for a machine that comes back empty, never a list of what exists.

Work never runs twice because an answer got lost. A start has the id of its turn before it is sent, and its note stays
in doubt until the machine or its sender has said what became of it:
    starting   the program that sends it lives. Nobody else judges it.
    unknown    it ended without an answer. Only the machine can tell, and it is asked once and for all (`settle`): it has
               the turn, or it shuts the door for it.
    sure       the machine has it.
    never      it did not arrive, and it cannot arrive late.
The same order given again finds the first start as long as its caller has not read what became of it.
"""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import machine_agent as agent  # noqa: E402
import ssh_family  # noqa: E402
import machine_rules as rules  # noqa: E402

BOOT = "python3 -I -c 'import sys;b=sys.stdin.buffer;SOURCE=b.read(int(b.readline()));exec(SOURCE)'"
ROOT = TOOLS.parent
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
STILL_RUNS = rules.STILL_RUNS
LOOK_S = 45  # So long does one look at a machine wait for news.
AGAIN_S = 5
WAIT_S = 30 * 60
PICKS = 8
HOLD_S = 60  # So long does a start wait for another one of the same worker that is under way.
SETTLE_S = 3  # A typed refusal can reach the machine a moment after the client has ended.
STEPS = {
    "not set up": "On the PC: dot_bridge machine add {name} --lease {name} (or machine check {name}).",
    "machine_tunnel_down": "The PC holds that way, and it comes back by itself. On the PC: dot_bridge machine check {name}.",
    "machine_client_missing": "On the PC: dot_bridge machine check {name} --install-client.",
    "machine_not_ready": "On the PC: dot_bridge machine check {name}.",
    "worker_closing": "Take a new name with run.",
}


class Problem(Exception):
    """`away`: nothing is known, the machine did not answer. Else it is a typed refusal of the machine."""

    def __init__(self, text, code="validation_error", away=False, reason=None):
        super().__init__(text)
        self.code, self.away, self.reason = code, away, reason
        self.after_cut = False  # An earlier copy of the same request got no answer, and it can still be at work.


# --- who and where -----------------------------------------------------------------------------------------------


def me():
    """(own machine, folder of the worker that runs this command or None)."""
    turn = os.environ.get(agent.TURN_ENV, "")
    found = (ROOT / "workers").glob(f"*/turns/[0-9]*-{turn}") if re.fullmatch("[0-9a-f]{32}", turn) else ()
    return agent.group()[0], next((path.parent.parent for path in found), None)


def sender():
    machine, folder = me()
    worker = agent.read_json(folder / "worker.json").get("name") if folder else None
    return dict(machine=machine, worker=worker, **({"generation": folder.name} if worker else {}))


def machines():
    own, names = agent.group()
    if not names and led():
        text = "This machine left the group, so nothing from here reaches the other machines. Workers there go on. "
        raise Problem(text + "On the PC: dot_bridge machine status, and compute group NAME --join TEAM.", "left_group")
    if not names:
        text = "This machine is in no group. On the PC: dot_bridge compute group NAME --join TEAM for each lease."
        raise Problem(text, "machine_unknown")
    return names


def led():
    """Whether this caller leads or has led workers. Then an empty group is one that this machine has left."""
    folder = me()[1]
    return bool(folder and agent.read_json(folder / "worker.json").get("lead") or notes_of())


def one(name):
    if name not in (names := machines()):
        raise Problem(f"No machine {name} in this group. It has: {', '.join(names)}.", "machine_unknown")
    return name


@contextlib.contextmanager
def memory():
    """What this caller started: {"MACHINE/NAME": note}. A person at the shell has one for all."""
    folder = me()[1] or ROOT / "tools"
    with agent.locked(folder, "crew.lock"):
        path = folder / "crew.json"
        try:
            rows = json.loads(path.read_text(encoding="utf8"))
            if not isinstance(rows, dict) or not all(isinstance(note, dict) for note in rows.values()):
                raise ValueError
        except FileNotFoundError:
            rows = {}
        except (OSError, ValueError):
            raise Problem(
                f"Cannot read the worker records in {path}. Restore a readable crew.json before retrying.",
                "invalid_registry",
            ) from None
        before = json.dumps(rows)
        yield rows
        if json.dumps(rows) != before:
            agent.write(path, json.dumps(rows))


def notes_of(machine=None, *, untold=False):
    with memory() as rows:
        found = {key: dict(note) for key, note in rows.items()}
    return {
        key: note
        for key, note in found.items()
        if (machine is None or key.partition("/")[0] == machine) and not (untold and note.get("told"))
    }


def change(key, turn, **fields):
    """Only the note of this very turn. A later start of the same worker has a note of its own."""
    with memory() as rows:
        if key in rows and rows[key]["turn"] == turn:
            rows[key].update(fields)


def phase(note):
    if note.get("never"):
        return "never"
    if note.get("sure", True):
        return "sure"
    return "starting" if agent.alive(note.get("sender")) else "unknown"


def client_lives():
    """Whether the client that asked is still there. What it cannot read any more must not count as told."""
    turn, folder = os.environ.get(agent.TURN_ENV, ""), me()[1]
    path = next(folder.glob(f"turns/[0-9]*-{turn}"), None) if folder else None
    child = agent.read_json(path / "state.json").get("child") if path else None
    return child is None or agent.alive(child)


# --- one question to one machine ---------------------------------------------------------------------------------


def ask(name, op, /, wait=0, **request):
    """Every operation can run twice without harm, and a start is known by the id of its turn. So a cut is repeated."""
    source = (TOOLS / "machine_agent.py").read_bytes()
    request.update(op=op, owner=ROOT.name.partition("-")[0], wait=wait)
    data = b"%d\n" % len(source) + source + json.dumps(request).encode() + b"\n"
    if not NAME.fullmatch(name):
        raise Problem("Invalid machine name. Check machine list.", "machine_unknown")
    top = Path.home() / agent.GROUP
    # Group operations use the group's door even when a personal SSH alias has the same name.
    options = (
        "BatchMode=yes",
        "ConnectTimeout=30",
        "ServerAliveInterval=15",
        "ServerAliveCountMax=4",
        f'ProxyCommand=/usr/bin/python3 -IB "$HOME/{agent.GROUP}/group_door.py" dial %n',
        "PreferredAuthentications=publickey",
        "IdentitiesOnly=yes",
        "IdentityAgent=none",
        "StrictHostKeyChecking=yes",
        "GlobalKnownHostsFile=none",
        "UpdateHostKeys=no",
        f"IdentityFile={json.dumps(str(top / 'client').replace('%', '%%'), ensure_ascii=False)}",
        f"UserKnownHostsFile={json.dumps(str(top / 'known_hosts').replace('%', '%%'), ensure_ascii=False)}",
    )
    argv = [
        shutil.which("ssh") or "ssh",
        "-F/dev/null",
        "-T",
        *(word for option in options for word in ("-o", option)),
        "--",
        name,
        BOOT,
    ]
    said = ""
    # Three quick SSH failures take only four seconds. A start can wait through a short outage with the same turn id.
    retry_until = time.monotonic() + 40
    for again in count():
        if again >= 3 and (op != "start" or time.monotonic() + 2 > retry_until):
            break
        if again:
            time.sleep(2)
        try:
            one(name)
        except Problem as exc:
            if again:
                raise Problem(
                    f"{exc} An earlier attempt got no reply. Check machine status on the PC.", exc.code, away=True
                ) from None
            raise
        try:
            done = ssh_family.run(argv, input=data, capture_output=True, timeout=wait + 90)
        except subprocess.TimeoutExpired:
            said = "no answer in time"
            continue
        except OSError as exc:
            raise Problem(f"Cannot start ssh: {exc}", "machine_not_ready") from None
        lines = [line for line in done.stdout.splitlines() if line.startswith(agent.MARK.encode())]
        with contextlib.suppress(ValueError, IndexError):
            answer = json.loads(lines[-1][len(agent.MARK) :])
            if "result" in answer:
                return answer["result"]
            if "error" in answer:
                problem = refused(name, answer["error"])
                problem.after_cut = again > 0
                raise problem
        said = rules.printable(done.stderr.decode(errors="replace").strip()[-300:]) or f"ssh exit {done.returncode}"
        if done.returncode not in (0, 255) and not lines:
            break
    text = f"Machine {name} does not answer ({said}). Work that runs there goes on."
    raise Problem(text, "machine_unreachable", away=True)


def refused(name, error):
    code, reason = str(error.get("code")), error.get("reason")
    step = STEPS.get(reason) or STEPS.get(code) or ""
    text = rules.printable(f"{name}: {error.get('message')} {step.format(name=name)}".strip())
    return Problem(text, code, reason=reason)


def each(names, action):
    """{name: result or Problem} of all machines side by side."""

    def safe(name):
        try:
            return action(name)
        except Problem as exc:
            return exc

    with ThreadPoolExecutor(16) as pool:
        return dict(zip(names, pool.map(safe, names), strict=True))


# --- what a worker does or why it stopped ------------------------------------------------------------------------


def current(worker):
    """The turn that counts: the one that runs or waits, else the last one."""
    return next((turn for turn in worker["turns"] if turn["state"] not in agent.FINAL), worker["turns"][-1])


def row_of(machine, worker, seen):
    turn, name = current(worker), worker["name"]
    row = dict(kind="worker", machine=machine, name=name, id=worker["id"], turn=turn["id"], last_line=last_line(worker))
    if worker.get("request_tokens") is not None:
        row["request_tokens"] = worker["request_tokens"]
    by = worker.get("by") or {}
    row["started_by"] = f"{by.get('worker') or 'a person'} on {by.get('machine')}" if by else "the PC"
    if turn["state"] not in agent.FINAL:
        down = seen.get("tunnel_down_s")
        why = "" if down is None else f"{machine} has no tunnel to the PC for {down:.0f} s. Its model requests wait."
        if down is None and (since := (turn.get("refusal") or {}).get("waiting_since")):
            row.update(rules.waiting(since, turn["refusal"]))
        if deadline := turn.get("lead_deadline"):
            row["lead_deadline"] = deadline
            why = " ".join(filter(None, [why, rules.lead_limit(deadline)]))
        return dict(row, state=turn["state"], code=None, why=why)
    status, code, reason, text = stopped(machine, name, turn, worker)
    if code in rules.LIMITS:
        row.update(error_code=code, **rules.limit_status(turn["refusal"], f"machine send {machine} {name} FILE", code))
    return dict(row, state=status, code=reason, why=text or "The turn finished.")


def stopped(machine, name, turn, worker):
    return rules.stop(
        turn,
        go_on=f"machine send {machine} {name} FILE",
        new="Start another worker with machine run.",
        place=f"{worker.get('workdir')} on {machine}",
        refusal=turn.get("refusal"),
    )


def last_line(worker):
    if (turn := current(worker))["state"] in agent.FINAL and (said := turn.get("begins") or turn.get("answer")):
        return rules.printable(said.strip().partition("\n")[0])[:200]
    with contextlib.suppress(ValueError, AttributeError, TypeError):
        event = json.loads(worker.get("last_event") or "null")
        item = event.get("item") or {}
        text = item.get("text") or item.get("command") or (event.get("error") or {}).get("message")
        if text or event.get("type"):
            return rules.printable(text or event["type"])[:200]
    return rules.printable(worker.get("last_log") or "")[:200]


def gone(machine, name, note, disk, closed=()):
    """A worker of this caller that its machine does not list. disk None: the machine is not even set up."""
    if note.get("never") or not note.get("disk"):
        turn = dict(state="dropped")
    elif note["id"] in closed:
        turn = dict(state="closed")
    else:
        turn = dict(state="lost", new_disk=note["disk"] != disk)
    worker = dict(workdir=note.get("files") or "its folder")
    status, _, reason, text = stopped(machine, name, turn, worker)
    if turn["state"] == "dropped":
        text = f"The start did not arrive, and it cannot arrive late. Nothing ran for it. Send it to {machine} again."
    return plain(machine, name, status, reason, text)


def plain(machine, name, state, code, why):
    return dict(kind="worker", machine=machine, name=name, state=state, code=code, why=why, last_line="")


def left(machine, name):
    who = f"{machine} is not in this group any more" if agent.group()[1] else "This machine left the group"
    text = f"{who}, so nothing from here reaches {machine}. Its worker may still run. "
    return plain(machine, name, "unknown", "left_group", text + f"On the PC: dot_bridge machine status {machine}")


def doubt(machine, name):
    text = f"{machine} gave no answer to the start of {name}. It may be running. "
    return text + f"Look with: dot_bridge machine status {machine}. The same command again starts nothing twice."


def settle(machine, name):
    """The note of this worker after the machine has said whether an unanswered start is there. It says so for good:
    a start that it does not have can never begin late. A Problem that is `away` leaves the doubt."""
    key = f"{machine}/{name}"
    note = notes_of(machine).get(key)
    if note is None or phase(note) != "unknown":
        return note
    who = dict(worker=note["id"]) if note.get("id") else dict(called=name)
    try:
        said = ask(machine, "lookup", turn=note["turn"], **who)
    except Problem as exc:
        if exc.away or not (exc.code == "unknown_id" or exc.reason == "not set up"):
            raise
        said = dict(found=False)
    if said["found"]:
        seen = said["worker"]
        found = dict(id=seen["id"], disk=seen.get("disk"), files=seen["files"], at=time.time(), before=None)
        change(key, note["turn"], sure=True, sender=None, **found)
    else:
        change(key, note["turn"], sure=True, sender=None, never=True, doubt=False)
    return notes_of(machine).get(key)


# --- commands ----------------------------------------------------------------------------------------------------


def text_of(args):
    path = args.prompt_file
    try:
        text = args.given() if path == "-" else Path(path).expanduser().read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise Problem(f"Cannot read the prompt file: {exc}") from None
    if not text.strip():
        raise Problem("The prompt file is empty.")
    return text


def own_settings():
    """A worker without its own model gets the one of its lead."""
    turn, folder = os.environ.get(agent.TURN_ENV, ""), me()[1]
    path = next(folder.glob(f"turns/[0-9]*-{turn}"), None) if folder else None
    asked = agent.read_json(path / "request.json") if path else {}
    return {key: asked.get(key) for key in ("model", "effort")}


def order_of(*parts):
    """The same command gives the same mark."""
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def hold(key):
    """Wait for another start of this worker that is under way."""
    end = time.monotonic() + HOLD_S
    while (note := notes_of().get(key)) and phase(note) == "starting":
        if time.monotonic() > end:
            text = f"Another start of {key} is still under way. Call: dot_bridge machine status {key.partition('/')[0]}"
            raise Problem(text, "start_under_way", away=True)
        time.sleep(0.3)


def earlier(order, machine=None):
    """(machine, name, note) of a start with this order whose caller has not read what became of it."""
    for key, note in notes_of(machine).items():
        if past := (note.get("past") or {}).get(order):  # Another order to this worker came after it.
            return (*key.split("/", 1), past)
        if rules.finds_first(note, order):
            turn = note["turn"]
            hold(key)
            note = notes_of().get(key) or {}
            if note.get("turn") == turn and not note.get("never"):
                return (*key.split("/", 1), note)
    return None


def reserve(machine, name, request, order):
    """(new turn id, the note before it). The note is there before the start is sent."""
    key = f"{machine}/{name}"
    while True:
        hold(key)
        try:
            settle(machine, name)
        except Problem as exc:
            raise Problem(f"{doubt(machine, name)} Nothing new was sent. ({exc})", "start_unknown", away=True) from None
        with memory() as rows:
            before = rows.get(key)
            if before and phase(before) in ("starting", "unknown"):
                continue  # Another start came in between.
            if before and before.get("never"):
                before = before.get("before")  # That one is no start. What was there before it still counts.
            note = dict(before) if before and request.get("called") else dict(id=request.get("worker"))
            past = note.pop("past", {})
            if note.get("doubt"):  # It is there, and its caller has not read that. The same order must still find it.
                past = dict(
                    [*past.items(), (note["order"], dict(turn=note["turn"], id=note["id"], text=note.get("text")))][
                        -20:
                    ]
                )
            for old in ("never", "files", "before"):
                note.pop(old, None)
            # Until the machine has the new start, the earlier one is what runs there, and its end is still to be told.
            note.update(before=before, past=past)
            turn = secrets.token_hex(16)
            note.update(text=rules.printable(request["prompt"])[:80])
            note.update(turn=turn, order=order, doubt=True, told=False, sure=False, at=time.time())
            rows[key] = dict(note, sender=agent.proof(os.getpid()))
            return turn, before


def begin(machine, name, request, order, first=None):
    """Send one start. `first`: the note of an earlier one with the same order, which goes out again under its ids."""
    key = f"{machine}/{name}"
    if first:
        turn, before = first["turn"], notes_of().get(key, {}).get("before")
        request = dict(request, **({} if request.get("called") else dict(worker=first["id"])))
        change(key, turn, sure=False, sender=agent.proof(os.getpid()))
    else:
        turn, before = reserve(machine, name, request, order)
    try:
        # A frozen tunnel can take 30 seconds to detect before the supervisor even starts its replacement.
        reply = ask(machine, "start", wait=60, turn=turn, by=sender(), **request)
    except Problem as exc:
        if exc.away:
            raise Problem(f"{doubt(machine, name)} ({exc})", "start_unknown", away=True) from None
        if first and exc.code in ("unknown_id", "worker_closing"):
            # The worker is closed or gone, so nothing of the order can begin there any more.
            read_start(key, turn, order)
            text = f"{exc} This order was sent to it before and got no answer. It may have run then, and not again."
            raise Problem(text, exc.code) from None
        if first or exc.after_cut:
            # Another copy of this start got no answer. It must not begin after we have said that nothing ran.
            change(key, turn, sure=False, sender=None)
            try:
                arrived = not (settle(machine, name) or {}).get("never")
            except Problem:
                arrived = True
            if arrived:
                raise Problem(f"{doubt(machine, name)} ({exc})", "start_unknown", away=True) from None
            if first and exc.code == "not_submitted":  # The door was shut before, so nothing of it ran.
                return begin(machine, name, request, order)
        with memory() as rows:
            if rows.get(key, {}).get("turn") == turn:
                rows.pop(key)
                rows.update({key: before} if before else {})
        raise
    finally:
        change(key, turn, sender=None)
    seen = reply["worker"]
    found = dict(id=seen["id"], disk=seen.get("disk"), files=seen["files"], at=time.time(), before=None)
    change(key, turn, sure=True, **found)
    state = next((row["state"] for row in seen["turns"] if row["id"] == turn), "queued")
    out = dict(kind="worker", machine=machine, name=name, state=state)
    out.update(workdir=reply.get("workdir"), files=seen["files"])
    if first:
        out["detail"] = "This order was sent before and got no answer. This is that worker. Nothing was started twice."
    if beside := reply.get("beside"):
        out["warning"] = f"{', '.join(beside)} works in the same folder now."
    # The caller has read it: from here on the same order is a new one.
    return out, 0, lambda: read_start(key, turn, order)


def read_start(key, turn, order):
    change(key, turn, doubt=False)
    with memory() as rows:
        if (past := (rows.get(key) or {}).get("past") or {}).get(order, {}).get("turn") == turn:
            del past[order]


def covered(key):
    """Orders without an answer that a later one to the same worker has covered. They have run too, and their caller
    must read that. After it the same words are a new order."""
    past = (notes_of().get(key) or {}).get("past") or {}
    return [row.get("text") or "?" for row in past.values()]


def with_covered(row):
    if ran := covered(f"{row['machine']}/{row['name']}"):
        text = (
            f"Earlier orders to it that got no answer have run too: {'; '.join(ran)}. The same order again runs again."
        )
        return dict(row, also_ran=ran, why=f"{row['why']} {text}")
    return row


def read_end(key, turn):
    """The caller knows this end. A start that never arrived makes way for what it had covered."""
    with memory() as rows:
        if turn and (note := rows.get(key)) and note["turn"] == turn:
            if note.get("never") and note.get("before"):
                rows[key] = note["before"]
            else:
                note.update(told=True, doubt=False, past={})


def run(args):
    if not NAME.fullmatch(args.worker):
        raise Problem("A worker name has 1 to 64 letters, digits, dots, underscores or hyphens.")
    prompt, own = text_of(args), own_settings()
    if args.model and args.model != own["model"]:
        own = {}  # The effort of another model may not exist there.
    request = dict(name=args.worker, prompt=prompt, workdir=args.workdir)
    request.update(model=args.model or own.get("model"), effort=args.effort or own.get("effort"))
    request.update(lead=args.lead, weight=rules.LIGHT if args.light else rules.HEAVY)
    order = order_of("run", *(request[key] for key in sorted(request)))
    if first := earlier(order, one(args.name) if args.name else None):
        return begin(*first[:2], request, order, first[2])
    if args.name:
        return begin(one(args.name), args.worker, dict(request, worker=secrets.token_hex(16)), order)
    out = set()
    for _ in range(PICKS):
        choice = pick(args.worker, args.light, out)
        try:
            new = dict(request, worker=secrets.token_hex(16), room=choice["used"])
            done, code, after = begin(choice["machine"], args.worker, new, order)
            return dict(done, placement=choice), code, after
        except Problem as exc:
            # Only a refusal of the machine itself leads to another one. After a cut the work can be there.
            if exc.away or not exc.code.startswith("machine_"):
                raise
            if exc.code != "machine_busy":
                out.add(choice["machine"])
    raise Problem("Other starts took every free machine. Try again.", "machine_busy")


def pick(worker, light, out):
    """The idle machine of the group, by the same rule as on the PC. Without a machine a name counts for all of them."""
    choices, problems = [], []
    for name, seen in each([name for name in machines() if name not in out], lambda name: ask(name, "list")).items():
        if isinstance(seen, Problem):
            problems.append(str(seen))
        elif any(row["name"] == worker for row in seen["workers"]):
            text = f"{worker} is on {name} already. Send to it, take another name, or say on which machine."
            raise Problem(text, "name_in_use")
        elif seen["tunnel_down_s"] is not None:
            problems.append(f"{name} has no tunnel to the PC.")
        else:
            used, load, memory = (seen[key] for key in ("units", "load_1m", "memory_used_percent"))
            choices.append((rules.rank(used, light, seen["cpus"], load, memory, name), used, seen))
    if not choices:
        raise Problem("No machine of the group can take work now. " + " ".join(problems), "machine_not_ready")
    rank, used, seen = min(choices, key=lambda row: row[0])
    why = f"{rank[-1]}: load {seen['load_1m']:.1f} on {seen['cpus']} CPUs, {used} of the share in use."
    if rank[0]:
        why += " Every machine has its full share. This start is one more."
    return dict(machine=rank[-1], used=used, full=rank[0], why=why)


def send(args):
    machine, prompt = one(args.name), text_of(args)
    order = order_of("handover" if args.handover else "send", args.worker, prompt)
    first = earlier(order, machine)
    if not args.handover:
        return begin(machine, args.worker, dict(called=args.worker, prompt=prompt), order, first and first[2])
    request = dict(prompt=prompt, handover=args.worker)
    if first:
        return begin(machine, first[1], dict(request, name=first[1]), order, first[2])
    for name in rules.successors(args.worker):
        try:
            return begin(machine, name, dict(request, worker=secrets.token_hex(16), name=name), order)
        except Problem as exc:
            if exc.code != "name_in_use":
                raise
    raise Problem(f"Too many workers are named like {args.worker}. Use run with a new name.", "name_in_use")


def status(args):
    names = [one(args.name)] if args.name else machines()
    noted = {
        key: note for key, note in notes_of(untold=True).items() if not args.name or key.startswith(args.name + "/")
    }
    rows, unsure = [], {}

    def clear(key):
        """What became of a start without an answer, before the list is read."""
        try:
            return settle(*key.split("/", 1))
        except Problem:
            return None

    for key, note in noted.items():
        machine, _, name = key.partition("/")
        if machine not in names:
            rows.append(left(machine, name))
        elif phase(note) == "unknown":
            unsure[key] = note
    for key, note in each(list(unsure), clear).items():
        if note is None:
            rows.append(plain(*key.split("/", 1), "unknown", "start_unknown", doubt(*key.split("/", 1))))
    errors, disks, closed, turns = {}, {}, set(), set()
    mine = {
        name: [note["id"] for key, note in noted.items() if key.startswith(name + "/") and note.get("id")]
        for name in names
    }
    for name, seen in each(names, lambda name: ask(name, "list", mine=mine[name])).items():
        if isinstance(seen, Problem):
            errors[f"worker/{name}"] = str(seen)
            if seen.reason == "not set up":
                disks[name] = None
        else:
            disks[name] = seen["disk"]
            closed.update(seen["closed"])
            rows += [row_of(name, worker, seen) for worker in seen["workers"]]
            turns.update(turn["id"] for worker in seen["workers"] for turn in worker["turns"])
    known = {row.get("id") for row in rows}
    for key, note in notes_of(untold=True).items():
        machine, _, name = key.partition("/")
        if key not in noted or machine not in disks or note["turn"] in turns:
            continue
        if phase(note) == "starting":
            rows.append(starting(machine, name, note))
        elif phase(note) == "never" or (phase(note) == "sure" and note["id"] not in known):
            rows.append(gone(machine, name, note, disks[machine], closed))
    if args.as_json:
        return dict(work=rows, errors=errors), int(bool(errors))
    return "\n".join([rules.table(rows), *(f"{key}: {why}" for key, why in errors.items())]), int(bool(errors))


def starting(machine, name, note):
    age = max(0, time.time() - note.get("at", time.time()))
    return plain(machine, name, "starting", None, f"Its start is under way for {age:.0f} s.")


def answer(args):
    found = ask(one(args.name), "list", names=[args.worker], answer=True)["workers"]
    if not found:
        raise Problem(f"No worker {args.worker} is on {args.name}. See machine status.", "unknown_id")
    worker = found[-1]
    row, turn = row_of(args.name, worker, {}), current(worker)
    if turn["state"] not in agent.FINAL:
        row.update(why=f"It still works. Call: machine wait worker/{args.name}/{args.worker}")
        return dict(row, verdict=rules.VERDICTS[STILL_RUNS]), STILL_RUNS
    row, code = with_covered(row), rules.judged([row])
    text = turn.get("answer") or ""
    if turn.get("answer_bytes", 0) > agent.ANSWER_CAP:
        aside(args, f"Only the first {agent.ANSWER_CAP} bytes. The whole file is in {worker['files']}.")
    key = f"{args.name}/{args.worker}"
    noted = notes_of().get(key, {}).get("turn")

    def read():
        if noted in [turn["id"] for turn in worker["turns"]]:
            read_end(key, noted)

    if args.as_json:
        return dict(row, text=text, verdict=rules.VERDICTS[code]), code, read
    if code or row.get("also_ran"):
        aside(args, row["why"])
    return text, code, read


def aside(args, text):
    """For a person beside the answer. It must not mix with it."""
    args.beside.append(text)


def kill(args):
    machine = one(args.name)
    key = f"{machine}/{args.worker}"
    turn = notes_of().get(key, {}).get("turn")
    workers = ask(machine, "list", names=[args.worker])["workers"]
    if not workers:
        raise Problem(f"No worker {args.worker} is on {machine}. See machine status.", "unknown_id")
    worker = workers[-1]
    turns = [row["id"] for row in worker["turns"]]
    reply = ask(machine, "stop", worker=worker["id"], through=turns[-1])
    if turn not in turns:
        turn = None
    left = f" {reply['processes_left']} programs that it left behind still run." if reply.get("processes_left") else ""
    said = "Stopped. machine send goes on with the same conversation." if reply["stopped"] else "Nothing ran."
    out = dict(kind="worker", machine=args.name, name=args.worker, stopped=reply["stopped"], detail=said + left)
    return out, 0, lambda: read_end(key, turn)  # Its lead knows about this end.


def seconds(text):
    found = re.fullmatch(r"(\d+(?:\.\d+)?)([smh]?)", text)
    if not found:
        raise Problem("Give a duration such as 90s, 25m or 2h.")
    return float(found[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[found[2]]


def claim_end(row, own, started, handles):
    """Hold this end through the output flush. Kernel locks also separate MCP threads."""
    key = f"{row['machine']}/{row['name']}"
    folder = me()[1] or ROOT / "tools"
    lock = folder / ("wait-" + hashlib.sha256(key.encode()).hexdigest() + ".lock")
    handle = open(lock, "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.seek(0)
        pid = handle.read(32).strip()
        handle.close()
        who = f" (PID {pid})" if pid.isdecimal() else ""
        return None, f"Another machine wait{who} has the end of worker/{key}. Call machine wait again."
    handles.callback(handle.close)
    receipt = lock.with_suffix(".json")
    prior = agent.read_json(receipt)
    turn = row.get("turn") or row.get("note")
    if own:
        with memory() as notes:
            note = notes.get(key, {})
            if note.get("told") or note.get("turn") != row.get("note"):
                handle.close()
                return None, f"The end of worker/{key} was already reported or superseded. Call machine wait again."
    boot = agent.boot_id()
    if prior.get("boot") == boot and prior.get("turn") == turn and prior.get("at", 0) >= started:
        handle.close()
        return None, f"Another machine wait already reported the end of worker/{key}. Call machine wait again."
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()

    def reported():
        if row.get("code") == "left_group":
            return  # This worker can still finish and be seen again after a join.
        read_end(key, row.get("note"))
        agent.write(receipt, json.dumps(dict(turn=turn, boot=boot, at=time.monotonic_ns())))

    return reported, None


def wait(args):
    """The first end of one of several workers, on any machine. Without names: of those that this caller started. Such
    an end is told until somebody has read it, and then never again."""
    started = time.monotonic_ns()
    end = time.monotonic() + (seconds(args.timeout) if args.timeout else WAIT_S)
    groups = {}
    if args.work:
        try:
            groups = {machine: names for (_, machine), names in rules.selected(args.work, ("worker",)).items()}
        except ValueError as exc:
            raise Problem(str(exc)) from None
        for machine in groups:
            one(machine)
    else:
        for key in notes_of(untold=True):
            machine, _, name = key.partition("/")
            groups.setdefault(machine, set()).add(name)
        if not groups:
            return dict(ended=[], detail="None of your workers runs, and each end was reported."), 0
    found, away, over = queue.Queue(), {}, threading.Event()
    for machine, names in groups.items():
        given = (machine, names, not args.work, end, found, away, over)
        threading.Thread(target=follow, args=given, daemon=True).start()
    ended, problems, done = [], [], 0
    until = end
    while done < len(groups) and time.monotonic() < until:
        try:
            rows, problem = found.get(timeout=max(0, min(1, until - time.monotonic())))
        except queue.Empty:
            if not client_lives():
                raise Problem("The client that asked is gone. Nothing was told.", "client_gone") from None
            continue
        done += 1
        ended += rows
        problems += [problem] if problem else []
        if ended:
            until = min(until, time.monotonic() + 1)
    over.set()
    handles = contextlib.ExitStack()
    claims, busy, selected = [], [], []
    for row in ended:
        report, pending = claim_end(row, not args.work, started, handles)
        if report:
            claims.append(report)
            selected.append(row)
        if pending:
            busy.append(pending)
    ended = selected
    out = dict(ended=[with_covered({k: v for k, v in row.items() if k != "note"}) for row in ended])
    known = {f"{row['machine']}/{row['name']}" for row in ended}
    unsure = [
        doubt(*key.split("/", 1))
        for key, note in notes_of(untold=True).items()
        if key not in known
        and key.partition("/")[2] in groups.get(key.partition("/")[0], ())
        and phase(note) == "unknown"
    ]
    if ended:
        problems.extend(busy)
    if problems or away or unsure:
        out["problems"] = [*problems, *(rules.away_since(name, *row) for name, row in away.items()), *unsure]
    if away:
        out["away"] = {name: dict(since=since, detail=detail) for name, (since, detail) in away.items()}

    def told():
        with handles:
            for report in claims:
                report()

    if ended:
        code = rules.judged(ended)
        return dict(out, verdict=rules.VERDICTS[code]), code, told
    handles.close()
    if busy:
        out.update(verdict=rules.VERDICTS[STILL_RUNS], detail=" ".join(busy))
        return out, STILL_RUNS
    if done == len(groups):
        return out, int(bool(problems))
    out.update(verdict=rules.VERDICTS[STILL_RUNS], detail="Nothing has ended yet. Call wait again.")
    return out, STILL_RUNS


def follow(machine, names, own, end, found, away, over):
    """Look at one machine until one of these workers ends there. A machine that is away is asked again.

    `own`: the caller means the workers that it started, not whoever has these names now. Puts (rows, problem) once.
    """
    watch = {}
    while not over.is_set() and (rest := end - time.monotonic()) > 0:
        if own and machine not in agent.group()[1]:
            notes = notes_of(machine)
            known = {name: notes.get(f"{machine}/{name}", {}).get("turn") for name in sorted(names)}
            rows = [dict(left(machine, name), note=turn) for name, turn in known.items()]
            found.put((rows, None))
            return
        try:
            for name in names:
                settle(machine, name)
            notes = {key.partition("/")[2]: row for key, row in notes_of(machine).items()}
            mine = [notes[name]["id"] for name in names if name in notes and notes[name].get("id")]
            seen = ask(
                machine,
                "list",
                wait=min(LOOK_S, int(rest)) if watch else 0,
                names=sorted(names),
                watch=watch,
                mine=mine,
            )
        except Problem as exc:
            if exc.reason == "not set up":
                seen = dict(workers=[], disk=None, closed=[], clock=0)
            elif exc.away:
                away[machine] = (away.get(machine, (time.time(),))[0], str(exc))
                over.wait(min(AGAIN_S, max(0, rest)))
                continue
            else:
                found.put(([], str(exc)))
                return
        away.pop(machine, None)
        notes = {key.partition("/")[2]: row for key, row in notes_of(machine).items()}
        workers = {worker["name"]: worker for worker in seen["workers"]}
        ended, watch, again = [], {}, False
        for name in sorted(names):
            row, problem = judge(machine, name, notes.get(name), workers.get(name), seen, own)
            if problem:
                found.put(([], problem))
                return
            if row == "again":
                again = True
            elif isinstance(row, tuple):
                watch.update([row])
            elif row:
                ended.append(row)
        if ended:
            found.put((ended, None))
            return
        if again:
            watch = {}
            over.wait(1)
        elif not watch:  # Its start was refused meanwhile, and the command that sent it says why.
            found.put(([], None))
            return


def judge(machine, name, note, worker, seen, own):
    """(row of an end | (worker, turn) to watch | "again": look once more soon | None, problem) of one worker."""
    state = phase(note) if note else None
    if state in ("starting", "unknown"):
        return "again", None
    turns = [turn["id"] for turn in worker["turns"]] if worker else []
    mark = dict(note=note["turn"]) if note else {}
    if note is None and worker is None:
        return None, None if own else f"No worker {name} is on {machine}. See machine status."
    if note and (state == "never" and own or worker is None or own and note["id"] != worker["id"]):
        # The list can be older than the note: a start that was confirmed a moment ago.
        if state == "sure" and 0 <= time.time() - note.get("at", 0) < SETTLE_S:
            return "again", None
        return dict(gone(machine, name, note, seen["disk"], seen["closed"]), **mark), None
    if own and note["turn"] not in turns:
        if len(turns) < agent.LISTED_TURNS and 0 <= time.time() - note.get("at", 0) < SETTLE_S:
            return "again", None
        if len(turns) < agent.LISTED_TURNS:
            return dict(gone(machine, name, dict(note, never=True), None), **mark), None
    if (turn := current(worker))["state"] not in agent.FINAL:
        return (worker["id"], turn["id"]), None
    row = row_of(machine, worker, seen)
    if row["code"] == "client_failed" and 0 <= seen["clock"] - (turn.get("ended_at") or 0) < SETTLE_S:
        return "again", None  # The typed refusal can still be on its way.
    # An explicit selector follows the name even when another worker now owns it.
    # Only the original generation can acknowledge this caller's start.
    return dict(row, **(mark if note and note.get("id") == worker["id"] else {})), None


def listing(args):
    """The machines of the group: who has room, and who has lost its way to the model."""
    names, rows = machines(), []
    for name, seen in each(names, lambda name: ask(name, "list")).items():
        if isinstance(seen, Problem):
            rows.append(dict(name=name, problem=str(seen)))
            continue
        busy = [worker["name"] for worker in seen["workers"] if current(worker)["state"] not in agent.FINAL]
        facts = {key: seen[key] for key in ("load_1m", "cpus", "memory_used_percent", "free_mb", "tunnel_down_s")}
        status = {}
        for worker in seen["workers"]:
            if current(worker).get("refusal"):
                view = row_of(name, worker, seen)
                status[worker["name"]] = {
                    k: view[k]
                    for k in (
                        "waiting_since",
                        "phase",
                        "limit_code",
                        "waiting_for_credits",
                        "error_code",
                        "retry_at",
                        "retry_in_s",
                        "reset_at",
                        "reset_in_s",
                        "suggested_action",
                    )
                    if k in view
                }
        if status:
            facts["worker_status"] = status
        rows.append(dict(name=name, workers=busy, **facts))
    code = int(any("problem" in row for row in rows))
    if args.as_json:
        return dict(machines=rows), code
    lines = []
    for row in rows:
        if "problem" in row:
            lines.append(f"{row['name']}: {row['problem']}")
            continue
        used = row["memory_used_percent"]
        tunnel = (
            "tunnel up" if row["tunnel_down_s"] is None else f"NO TUNNEL to the PC for {row['tunnel_down_s']:.0f} s"
        )
        lines.append(
            f"{row['name']}: {len(row['workers'])} workers, load {row['load_1m']:.1f} on {row['cpus']} CPUs, memory "
            f"{'unknown' if used is None else f'{used:.0f} %'}, {row['free_mb'] >> 10} GB free, {tunnel}"
        )
        for worker, status in row.get("worker_status", {}).items():
            if status.get("phase"):
                lines.append(f"  {worker} {status['phase']}")
    return "\n".join(lines), code


# --- the same as one tool of the client --------------------------------------------------------------------------

TOOL = dict(
    name="machine",
    description="Lead workers on the other machines of your group. args are the words of `dot_bridge machine`: "
    "status | list | run [MACHINE] NAME - [--dir FOLDER] [--light] | wait [--timeout 25m] | answer MACHINE NAME | "
    "send MACHINE NAME - [--handover] | kill MACHINE NAME. For run and send give the order as text in prompt. "
    "While your workers run, call wait in a loop and do not end your turn.",
    inputSchema=dict(
        type="object",
        properties=dict(args=dict(type="array", items=dict(type="string")), prompt=dict(type="string")),
        required=["args"],
        additionalProperties=False,
    ),
)


def serve():
    """MCP over standard input and output: one line for each message."""
    lock = threading.Lock()

    def reply(message, **body):
        with lock:
            sys.stdout.write(json.dumps(dict(jsonrpc="2.0", id=message["id"], **body)) + "\n")
            sys.stdout.flush()

    def call(message):
        given = (message.get("params") or {}).get("arguments") or {}
        try:
            words, prompt = map(str, given.get("args") or ()), str(given.get("prompt") or "")
            text, beside, _, after, failed = execute(words, lambda: prompt)
        except Exception as exc:  # The client waits for an answer in every case.
            text, beside, after, failed = f"{type(exc).__name__}: {exc}", [], lambda: None, True
        text = "\n".join(part for part in (text, *beside) if part)
        with contextlib.suppress(OSError, ValueError):  # The client is gone: then nothing was told.
            reply(message, result=dict(content=[dict(type="text", text=text)], isError=failed))
            if client_lives():
                after()

    for line in sys.stdin:
        try:
            message = json.loads(line)
            method, known = message.get("method"), "id" in message
        except (ValueError, AttributeError):
            continue
        if not known:
            continue
        if method == "initialize":
            version = (message.get("params") or {}).get("protocolVersion") or "2025-06-18"
            info = dict(name="dot_bridge_machines", version="1")
            reply(message, result=dict(protocolVersion=version, capabilities=dict(tools={}), serverInfo=info))
        elif method == "ping":
            reply(message, result={})
        elif method == "tools/list":
            reply(message, result=dict(tools=[TOOL]))
        elif method == "tools/call":
            threading.Thread(target=call, args=(message,), daemon=True).start()
        else:
            reply(message, error=dict(code=-32601, message=f"Unknown method {method}"))


# --- the command line --------------------------------------------------------------------------------------------


class Said(Exception):
    """The help text. The tool of the client must not find it between its messages."""


class Words(argparse.ArgumentParser):
    def error(self, message):
        raise Problem(f"{message}\n{self.format_usage().strip()}", "usage")

    def print_help(self, file=None):
        raise Said(self.format_help())


def parser():
    top = Words(
        prog="dot_bridge machine",
        description="Start and follow workers on the machines of this group, from this machine. The PC sees the same "
        "workers. A lead waits in a loop: call wait again until none of its workers runs.",
    )
    json_flag = Words(add_help=False)
    json_flag.add_argument("--json", dest="as_json", action="store_true")
    sub = top.add_subparsers(dest="action", required=True)

    def add(name, help_text):
        return sub.add_parser(name, parents=[json_flag], help=help_text, description=help_text)

    add("list", "Machines of the group with workers, load, memory, disk and tunnel.")
    add("status", "Every worker with its state and the reason of its stop.").add_argument(
        "name", metavar="MACHINE", nargs="?"
    )
    command = add("run", "Start a detached worker with a prompt file of this machine. - reads standard input.")
    command.add_argument("name", metavar="MACHINE", nargs="?", help="Default: the idle machine of the group.")
    command.add_argument("worker", metavar="WORKER")
    command.add_argument("prompt_file", metavar="PROMPT_FILE")
    command.add_argument("--workdir", "--dir", help="Working directory on that machine.")
    command.add_argument("--model", help="Default: the model of the lead.")
    command.add_argument("--effort")
    command.add_argument("--lead", action="store_true", help="The new worker leads others itself.")
    command.add_argument("--light", action="store_true", help=rules.LIGHT_HELP)
    for name, help_text in (
        ("answer", f"Read the last answer of a worker. {rules.EXIT_HELP}"),
        ("send", "Go on in the same conversation, also after a limit or a restart."),
        ("kill", "Stop a worker's current work and keep its conversation."),
    ):
        command = add(name, help_text)
        command.add_argument("name", metavar="MACHINE")
        command.add_argument("worker", metavar="WORKER")
        if name == "send":
            command.add_argument("prompt_file", metavar="PROMPT_FILE")
            command.add_argument("--handover", action="store_true", help=rules.HANDOVER_HELP)
    command = add(
        "wait",
        f"Return when any of these workers ends, by default any that you started. Call it in a loop. {rules.EXIT_HELP}",
    )
    command.add_argument("work", nargs="*", metavar="worker/MACHINE/NAME")
    command.add_argument("--timeout", metavar="DURATION", help="Default 30m. Exit code 75: nothing has ended yet.")
    return top


ACTIONS = dict(run=run, send=send, status=status, answer=answer, kill=kill, wait=wait, list=listing)


def installed():
    """Another dot_bridge in PATH. A link to this very program is not another one: it would start itself for ever."""
    for folder in filter(None, os.environ.get("PATH", "").split(os.pathsep)):
        found = shutil.which("dot_bridge", path=folder)
        if found and Path(found).resolve() != TOOLS / "dot_bridge":
            return found
    return None


def ours(argv):
    """A dot_bridge that somebody installed on this machine keeps every command that is not for the group of it."""
    if argv[:1] != ["machine"]:
        return False
    known = argv[1:2] == [] or argv[1] in ACTIONS or argv[1].startswith("-")
    # A lead whose machine left the group must hear that from us. Another program knows nothing of its workers.
    return installed() is None or bool(known and (agent.group()[1] or led()))


def other_program(argv):
    if found := installed():
        os.execv(found, [found, *argv])
    print("On this machine dot_bridge has only: dot_bridge machine --help", file=sys.stderr)
    return 2


def execute(argv, given):
    """(text, lines beside it, exit code, what to do once somebody has read the text, whether the command itself
    failed)."""
    beside, as_json = [], False
    try:
        args = parser().parse_args(list(argv))
        args.given, args.beside, as_json = given, beside, args.as_json
        result, code, *after = ACTIONS[args.action](args)
    except Said as exc:
        return str(exc).rstrip(), beside, 0, lambda: None, False
    except Problem as exc:
        text = json.dumps(dict(code=exc.code, error=str(exc), retryable=exc.away)) if as_json else ""
        return text, [] if as_json else [f"{exc.code}: {exc}"], 2 if exc.code == "usage" else 1, lambda: None, True
    if as_json or not (isinstance(result, str) or "ended" in result):
        text = json.dumps(result, indent=2)
    elif isinstance(result, str):
        text = result
    else:
        said = [rules.table(result["ended"])] if result["ended"] else [result.get("detail")]
        text = "\n".join(filter(None, [*said, *result.get("problems", ())]))
    return text, beside, code, after[0] if after else lambda: None, False


def main(argv):
    if argv[:1] == ["mcp"]:
        serve()
        return 0
    if not ours(argv):
        return other_program(argv)
    text, beside, code, after, _ = execute(argv[1:], sys.stdin.read)
    try:
        for line in beside:
            print(line, file=sys.stderr)
        if text:
            print(text)
        sys.stdout.flush()
    except OSError:  # Nobody reads it. What was not read was not told.
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        return 1
    if client_lives():
        after()
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
