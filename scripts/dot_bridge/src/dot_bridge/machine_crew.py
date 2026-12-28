# SPDX-License-Identifier: 0BSD
"""`dot_bridge machine ...` ON a machine of a group: a lead worker starts and follows workers on the other machines.

The PC puts this file beside the worker program (machine_agent.put_tools). Python 3.10 standard library only.

It reaches the others by name with the ssh of the group (group_door), without the PC in between. The list of the group
is the only list of machines. The state is in the worker folders of each machine, which the PC reads and writes too, so
the PC and a lead see the same workers. Each machine keeps its own way to the model and its own token: a lead asks the
program there, and that never hands out a token.

A lead keeps one file of its own, crew.json: what it started, and which end it has already reported. It is a memory for
`wait` and for a machine that comes back empty, never a list of what exists.
"""

import argparse
import contextlib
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
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import machine_agent as agent  # noqa: E402
import machine_rules as rules  # noqa: E402

BOOT = "python3 -I -c 'import sys;b=sys.stdin.buffer;SOURCE=b.read(int(b.readline()));exec(SOURCE)'"
ROOT = TOOLS.parent
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
STILL_RUNS = 75  # As `machine wait` on the PC.
LOOK_S = 45  # So long does one look at a machine wait for news.
AGAIN_S = 5
WAIT_S = 30 * 60
PICKS = 8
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


# --- who and where -----------------------------------------------------------------------------------------------


def me():
    """(own machine, folder of the worker that runs this command or None)."""
    turn = os.environ.get(agent.TURN_ENV, "")
    found = (ROOT / "workers").glob(f"*/turns/[0-9]*-{turn}") if re.fullmatch("[0-9a-f]{32}", turn) else ()
    return agent.group()[0], next((path.parent.parent for path in found), None)


def sender():
    machine, folder = me()
    worker = agent.read_json(folder / "worker.json").get("name") if folder else None
    return dict(machine=machine, worker=worker)


def machines():
    own, names = agent.group()
    if not names:
        text = "This machine is in no group. On the PC: dot_bridge compute group NAME --join TEAM for each lease."
        raise Problem(text, "machine_unknown")
    return names


def one(name):
    if name not in (names := machines()):
        raise Problem(f"No machine {name} in this group. It has: {', '.join(names)}.", "machine_unknown")
    return name


@contextlib.contextmanager
def memory():
    """What this caller started: {"MACHINE/NAME": {id, turn, disk, told}}. A person at the shell has one for all."""
    folder = me()[1] or ROOT / "tools"
    with agent.locked(folder, "crew.lock"):
        path = folder / "crew.json"
        rows = agent.read_json(path)
        before = json.dumps(rows)
        yield rows
        if json.dumps(rows) != before:
            agent.write(path, json.dumps(rows))


# --- one question to one machine ---------------------------------------------------------------------------------


def ask(name, op, /, wait=0, **request):
    """Every operation can run twice without harm, and a start is known by the id of its turn. So a cut is repeated."""
    source = (TOOLS / "machine_agent.py").read_bytes()
    request.update(op=op, owner=ROOT.name.partition("-")[0], wait=wait)
    data = b"%d\n" % len(source) + source + json.dumps(request).encode() + b"\n"
    options = ("BatchMode=yes", "ConnectTimeout=30", "ServerAliveInterval=15", "ServerAliveCountMax=4")
    argv = [shutil.which("ssh") or "ssh", "-T", *(word for option in options for word in ("-o", option)), name, BOOT]
    said = ""
    for again in range(3):
        if again:
            time.sleep(2)
        try:
            done = subprocess.run(argv, input=data, capture_output=True, timeout=wait + 90)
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
                raise refused(name, answer["error"])
        said = rules.printable(done.stderr.decode(errors="replace").strip()[-300:]) or f"ssh exit {done.returncode}"
        if done.returncode not in (0, 255) and not lines:
            break
    text = f"Machine {name} does not answer ({said}). Work that runs there goes on. Try again."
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
        return dict(row, state=turn["state"], code=None, why=why)
    status, _, reason, text = stopped(machine, name, turn, worker)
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


def lost(machine, name, note, disk):
    """A worker that this caller started and that its machine does not know any more. disk None: it is not set up."""
    if note.get("disk"):
        turn = dict(state="lost", new_disk=note["disk"] != disk)
    else:
        turn = dict(state="dropped")  # The machine never confirmed the start, and it does not have it.
    _, _, reason, text = stopped(machine, name, turn, {})
    return dict(kind="worker", machine=machine, name=name, state="failed", code=reason, why=text, last_line="")


# --- commands ----------------------------------------------------------------------------------------------------


def text_of(path):
    try:
        text = sys.stdin.read() if path == "-" else Path(path).expanduser().read_text(encoding="utf-8-sig")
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


def begin(machine, name, request):
    """Remember it first: if this caller dies now, its successor still finds the worker."""
    key, turn = f"{machine}/{name}", secrets.token_hex(16)
    with memory() as rows:
        before = rows.get(key)
        note = dict(before) if before and request.get("called") else dict(id=request.get("worker"))
        rows[key] = dict(note, turn=turn, told=False, at=time.time())
    try:
        reply = ask(machine, "start", wait=20, turn=turn, by=sender(), **request)
    except Problem as exc:
        if not exc.away:
            with memory() as rows:
                if rows.get(key, {}).get("turn") == turn:
                    rows.pop(key)
                    rows.update({key: before} if before else {})
        raise
    seen = reply["worker"]
    with memory() as rows:
        rows[key].update(id=seen["id"], disk=seen.get("disk"))
    state = next((row["state"] for row in seen["turns"] if row["id"] == turn), "queued")
    return dict(
        kind="worker", machine=machine, name=name, state=state, workdir=reply.get("workdir"), files=seen["files"]
    )


def run(args):
    if not NAME.fullmatch(args.worker):
        raise Problem("A worker name has 1 to 64 letters, digits, dots, underscores or hyphens.")
    prompt, own = text_of(args.prompt_file), own_settings()
    if args.model and args.model != own["model"]:
        own = {}  # The effort of another model may not exist there.
    request = dict(worker=secrets.token_hex(16), name=args.worker, prompt=prompt, workdir=args.workdir)
    request.update(model=args.model or own.get("model"), effort=args.effort or own.get("effort"))
    request.update(lead=args.lead, weight=rules.LIGHT if args.light else rules.HEAVY)
    if args.name:
        return begin(one(args.name), args.worker, request), 0
    out = set()
    for _ in range(PICKS):
        choice = pick(args.light, out)
        try:
            done = begin(choice["machine"], args.worker, dict(request, room=choice["used"]))
            return dict(done, placement=choice), 0
        except Problem as exc:
            # Only a refusal of the machine itself leads to another one. After a cut the work can be there.
            if exc.away or not exc.code.startswith("machine_"):
                raise
            if exc.code != "machine_busy":
                out.add(choice["machine"])
    raise Problem("Other starts took every free machine. Try again.", "machine_busy")


def pick(light, out):
    """The idle machine of the group, by the same rule as on the PC."""
    choices, problems = [], []
    for name, seen in each([name for name in machines() if name not in out], lambda name: ask(name, "list")).items():
        if isinstance(seen, Problem):
            problems.append(str(seen))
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
    if args.handover:
        request = dict(prompt=text_of(args.prompt_file), handover=args.worker)
        for name in rules.successors(args.worker):
            try:
                return begin(one(args.name), name, dict(request, worker=secrets.token_hex(16), name=name)), 0
            except Problem as exc:
                if exc.code != "name_in_use":
                    raise
        raise Problem(f"Too many workers are named like {args.worker}. Use run with a new name.", "name_in_use")
    return begin(one(args.name), args.worker, dict(called=args.worker, prompt=text_of(args.prompt_file))), 0


def status(args):
    names = [one(args.name)] if args.name else machines()
    rows, errors, disks = [], {}, {}
    for name, seen in each(names, lambda name: ask(name, "list")).items():
        if isinstance(seen, Problem):
            errors[f"worker/{name}"] = str(seen)
            if seen.reason == "not set up":
                disks[name] = None
        else:
            disks[name] = seen["disk"]
            rows += [row_of(name, worker, seen) for worker in seen["workers"]]
    known = {row["id"] for row in rows}
    with memory() as notes:
        for key, note in notes.items():
            machine, _, name = key.partition("/")
            if machine in disks and not note.get("told") and note.get("id") and note["id"] not in known:
                rows.append(lost(machine, name, note, disks[machine]))
    if args.as_json:
        return dict(work=rows, errors=errors), int(bool(errors))
    return "\n".join([rules.table(rows), *(f"{key}: {why}" for key, why in errors.items())]), int(bool(errors))


def answer(args):
    found = ask(one(args.name), "list", names=[args.worker], answer=True)["workers"]
    if not found:
        raise Problem(f"No worker {args.worker} is on {args.name}. See machine status.", "unknown_id")
    worker = found[-1]
    row, turn = row_of(args.name, worker, {}), current(worker)
    if turn["state"] not in agent.FINAL:
        return dict(row, why=f"It still works. Call: machine wait worker/{args.name}/{args.worker}"), STILL_RUNS
    text = turn.get("answer") or ""
    if turn.get("answer_bytes", 0) > agent.ANSWER_CAP:
        print(f"Only the first {agent.ANSWER_CAP} bytes. The whole file is in {worker['files']}.", file=sys.stderr)
    if args.as_json:
        return dict(row, text=text), 0
    if row["state"] != "completed":
        print(row["why"], file=sys.stderr)
    return text or row["why"], 0


def kill(args):
    reply = ask(one(args.name), "stop", called=args.worker)
    with memory() as rows:
        if note := rows.get(f"{args.name}/{args.worker}"):
            note["told"] = True  # Its lead knows about this end.
    left = f" {reply['processes_left']} programs that it left behind still run." if reply.get("processes_left") else ""
    said = "Stopped. machine send goes on with the same conversation." if reply["stopped"] else "Nothing ran."
    return dict(kind="worker", machine=args.name, name=args.worker, stopped=reply["stopped"], detail=said + left), 0


def seconds(text):
    found = re.fullmatch(r"(\d+(?:\.\d+)?)([smh]?)", text)
    if not found:
        raise Problem("Give a duration such as 90s, 25m or 2h.")
    return float(found[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[found[2]]


def wait(args):
    """The first end of one of several workers, on any machine. Without names: of those that this caller started, and
    each end is told once."""
    end = time.monotonic() + (seconds(args.timeout) if args.timeout else WAIT_S)
    with memory() as rows:
        notes = {key: dict(note) for key, note in rows.items()}
    if args.work:
        try:
            groups = {machine: names for (_, machine), names in rules.selected(args.work, ("worker",)).items()}
        except ValueError as exc:
            raise Problem(str(exc)) from None
        for machine in groups:
            one(machine)
    else:
        groups = {}
        for key, note in notes.items():
            machine, _, name = key.partition("/")
            if not note.get("told"):
                groups.setdefault(machine, set()).add(name)
        if not groups:
            return dict(ended=[], detail="None of your workers runs, and each end was reported."), 0
    found, away, over = queue.Queue(), {}, threading.Event()
    for machine, names in groups.items():
        known = {name: notes.get(f"{machine}/{name}") for name in names}
        given = (machine, known, not args.work, end, found, away, over)
        threading.Thread(target=follow, args=given, daemon=True).start()
    ended, errors = [], []
    while len(errors) < len(groups):
        try:
            item = found.get(timeout=1 if ended else max(0, end - time.monotonic()))
        except queue.Empty:
            break
        (errors if isinstance(item, Problem) else ended).extend([item] if isinstance(item, Problem) else item)
    over.set()
    with memory() as rows:
        for row in ended:
            key = f"{row['machine']}/{row['name']}"
            # A send that came meanwhile has a new turn, and its end was not told.
            if key in rows and rows[key]["turn"] == notes.get(key, {}).get("turn"):
                rows[key]["told"] = True
    problems = [*(str(exc) for exc in errors), *away.values()]
    out = dict(ended=ended, **({"problems": problems} if problems else {}))
    if ended:
        return out, 0
    if len(errors) == len(groups):
        return out, 1
    return dict(out, detail="Nothing has ended yet. Call wait again."), STILL_RUNS


def follow(machine, known, own, end, found, away, over):
    """Look at one machine until one of these workers ends there. A machine that is away is asked again.

    `own`: the caller means the workers that it started, not whoever has these names now.
    """
    watch = {}
    while not over.is_set() and (left := end - time.monotonic()) > 0:
        try:
            seen = ask(machine, "list", wait=min(LOOK_S, int(left)) if watch else 0, names=sorted(known), watch=watch)
        except Problem as exc:
            if exc.reason == "not set up" and (gone := {n: note for n, note in known.items() if note}):
                found.put([lost(machine, name, note, None) for name, note in gone.items()])
                return
            if not exc.away:
                found.put(exc)
                return
            away[machine] = str(exc)
            over.wait(min(AGAIN_S, max(0, left)))
            continue
        away.pop(machine, None)
        rows = {worker["name"]: worker for worker in seen["workers"]}
        ended, watch = [], {}
        for name, note in known.items():
            worker = rows.get(name)
            other = own and worker and note.get("id") not in (None, worker["id"])
            if note and (worker is None or other):
                ended.append(lost(machine, name, note, seen["disk"]))
            elif own and note["turn"] not in [turn["id"] for turn in worker["turns"]]:
                ended.append(lost(machine, name, dict(note, disk=None), None))  # A send that never arrived.
            elif worker is None:
                found.put(Problem(f"No worker {name} is on {machine}. See machine status.", "unknown_id"))
                return
            elif (turn := current(worker))["state"] in agent.FINAL:
                ended.append(row_of(machine, worker, seen))
                fresh = seen["clock"] - (turn.get("ended_at") or 0) < SETTLE_S
                if ended[-1]["code"] == "client_failed" and fresh:
                    watch = None  # The typed refusal can still be on its way.
                    break
            else:
                watch[worker["id"]] = turn["id"]
        if watch is None:
            watch = {}
            over.wait(1)
        elif ended:
            found.put(ended)
            return


def listing(args):
    """The machines of the group: who has room, and who has lost its way to the model."""
    names, rows = machines(), []
    for name, seen in each(names, lambda name: ask(name, "list")).items():
        if isinstance(seen, Problem):
            rows.append(dict(name=name, problem=str(seen)))
            continue
        busy = [worker["name"] for worker in seen["workers"] if current(worker)["state"] not in agent.FINAL]
        facts = {key: seen[key] for key in ("load_1m", "cpus", "memory_used_percent", "free_mb", "tunnel_down_s")}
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
        argv = [sys.executable, "-IB", __file__, "machine", *map(str, given.get("args") or ())]
        done = subprocess.run(argv, input=str(given.get("prompt") or ""), capture_output=True, text=True)
        text = "\n".join(part for part in (done.stdout.strip(), done.stderr.strip()) if part)
        failed = done.returncode not in (0, STILL_RUNS)
        reply(message, result=dict(content=[dict(type="text", text=text)], isError=failed))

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


def parser():
    top = argparse.ArgumentParser(
        prog="dot_bridge machine",
        description="Start and follow workers on the machines of this group, from this machine. The PC sees the same "
        "workers. A lead waits in a loop: call wait again until none of its workers runs.",
    )
    json_flag = argparse.ArgumentParser(add_help=False)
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
        ("answer", "Read the last answer of a worker."),
        ("send", "Go on in the same conversation, also after a limit or a restart."),
        ("kill", "Stop a worker's current work and keep its conversation."),
    ):
        command = add(name, help_text)
        command.add_argument("name", metavar="MACHINE")
        command.add_argument("worker", metavar="WORKER")
        if name == "send":
            command.add_argument("prompt_file", metavar="PROMPT_FILE")
            command.add_argument("--handover", action="store_true", help=rules.HANDOVER_HELP)
    command = add("wait", "Return when any of these workers ends, by default any that you started. Call it in a loop.")
    command.add_argument("work", nargs="*", metavar="worker/MACHINE/NAME")
    command.add_argument("--timeout", metavar="DURATION", help="Default 30m. Exit code 75: nothing has ended yet.")
    return top


def other_program(argv):
    """A dot_bridge that somebody installed on this machine keeps all its other commands."""
    folders = [f for f in os.environ.get("PATH", "").split(os.pathsep) if f and Path(f).resolve() != TOOLS]
    if found := shutil.which("dot_bridge", path=os.pathsep.join(folders)):
        os.execv(found, [found, *argv])
    print("On this machine dot_bridge has only: dot_bridge machine --help", file=sys.stderr)
    return 2


def main(argv):
    if argv[:1] == ["mcp"]:
        serve()
        return 0
    if argv[:1] != ["machine"]:
        return other_program(argv)
    args = parser().parse_args(argv[1:])
    actions = dict(run=run, send=send, status=status, answer=answer, kill=kill, wait=wait, list=listing)
    try:
        result, code = actions[args.action](args)
    except Problem as exc:
        if args.as_json:
            print(json.dumps(dict(code=exc.code, error=str(exc), retryable=exc.away)))
        else:
            print(f"{exc.code}: {exc}", file=sys.stderr)
        return 1
    if args.as_json:
        print(json.dumps(result, indent=2))
    elif isinstance(result, str):
        print(result)
    elif "ended" in result:
        said = [rules.table(result["ended"])] if result["ended"] else [result.get("detail")]
        print("\n".join(filter(None, [*said, *result.get("problems", ())])))
    else:
        print(json.dumps(result, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
