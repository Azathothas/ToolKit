# SPDX-License-Identifier: 0BSD
"""worker_* for workers that live on a registered Linux machine (environment=machine).

The machine holds the truth: the files of a worker say what ran and how it ended. This module keeps one small record
for each worker on the PC, with the random id of every turn. The id is saved before anything is sent, so a lost reply
is looked up or repeated under the same id and never starts work twice.

`call` stands in front of AgentTeam.call and takes only the workers that it knows. Everything else passes unchanged.
"""

import hashlib
import json
import os
import secrets
import threading
import time
from concurrent.futures import CancelledError
from contextlib import contextmanager, suppress
from contextvars import copy_context
from datetime import UTC, datetime


from .profile_locks import FileLock
from .profile_paths import make_directory
from .compute_errors import said
from . import agent_spec, dot_limits, machine_rules, machines
from .analytics import _ensure_private_dir
from .errors import BridgeError, ValidationError, redact_text
from .fileio import atomic_write_text, read_shared
from .machine_link import ANSWER_CAP, outcome_path, read_json, refused_turn_marker

# How long one call waits for the machine before it answers "still working on it".
REPLY_S = 25
# How long a background submission repeats itself under the same id.
SUBMIT_S = 180
POLL_S = 25
LIST_S = 5
KEEP_S = 10
CLOSE_S = 45
LEARN_S = 20
# A machine decides what it reports, this PC how much of it becomes a record here.
LEARN_MAX = 200
WAIT_STEP_S = 5
REPEATED = "This message was sent before and got no answer. It is there. Nothing was started twice."
MAX_OPEN_TURNS = 8
KEPT_TURNS = 200
CLOSED_S = 7 * 86400
OPEN = {"preparing", "sending", "queued", "running"}
SPAWN_FIELDS = {
    "name",
    "prompt",
    "environment",
    "machine",
    "workdir",
    "model",
    "effort",
    "timeout_s",
    "request_key",
    "backend",
    "force",
    "ephemeral",
    "allow_writes",
    "network",
    "workspace",
    "service_tier",
    "context_window",
    "expected_generation_id",
}
SEND_FIELDS = {"name", "message", "interrupt", "request_key", "timeout_s", "force", "expected_generation_id"}
RESULT_FIELDS = {
    "name",
    "expected_generation_id",
    "expected_completion_id",
    "turn",
    "member_turn",
    "offset",
    "limit",
    "last_completed",
    "last_successful",
    "ack",
    "all",
    "allow_partial",
    "verbose",
    "save_to",
    "overwrite",
    "root_index",
}


def _stamp(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat() if seconds else None


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _root(home):
    return home / ".dot_bridge" / "machines" / "workers"


def _read(path, *, strict=False):
    try:
        row = json.loads(read_shared(path))
        if isinstance(row, dict) and row.get("version") == 1:
            return row
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        pass
    if strict:
        raise BridgeError(
            f"Cannot read this machine worker record. Preserve {path} and check its format and permissions.",
            code="invalid_registry",
        )
    return None


def _rows(home):
    root = _root(home)
    rows = [row for path in root.glob("*.json") if (row := _read(path))] if root.is_dir() else []
    return sorted((row for row in rows if not row.get("closed_at")), key=lambda row: row["created_at"])


def _active(row):
    return [turn for turn in row["turns"] if turn["state"] in OPEN]


def _open_ids(row):
    """The turns whose end this PC still waits for. The machine answers for these and leaves out every other one."""
    return [turn["id"] for turn in _active(row)]


def _in_order(row):
    """The turns as the machine took them. A lead and this PC can both send, and the numbers here only count what was
    heard of.

    The machine gives no place to a message that it does not have. The newest one of this PC comes last until its
    fate is known and read, so that an older answer never passes for the newest. Then it stands where it was sent.
    """
    turns = sorted(row["turns"], key=lambda turn: turn["turn"])
    newest = next((turn for turn in reversed(turns) if not turn.get("by")), None)
    place, reached = {}, 0
    for turn in turns:
        reached = max(reached, turn.get("seq") or 0)
        place[turn["id"]] = turn.get("seq") or reached

    def rank(turn):
        waits = turn["state"] in OPEN and not turn.get("confirmed")
        return waits or (turn is newest and _unread_loss(turn)), place[turn["id"]], turn["turn"]

    return sorted(turns, key=rank)


def _never(turn):
    """Whether this message never reached its machine, and cannot reach it any more."""
    return turn["state"] == "done" and turn.get("submission") == "not_submitted"


def _unread_loss(turn):
    return _never(turn) and not turn.get("collected_at") and not turn.get("told_at")


def _finds_first(turn, order):
    return machine_rules.finds_first(dict(turn, never=_never(turn)), order)


def _done(row):
    return [turn for turn in row["turns"] if turn["state"] == "done"]


def running_on(home, machine):
    return [row["name"] for row in _rows(home) if row["machine"] == machine and _active(row)]


def worker_status(home, machine, state):
    """Last known limits and live waits beside the active names in machine list."""
    result = {}
    waiting = state.get("waiting", {}).get(machine, {})
    for row in _rows(home):
        if row["machine"] != machine or not (turns := _in_order(row)):
            continue
        name = row["name"]
        turn = next((t for t in turns if t["state"] in OPEN), turns[-1])
        if turn["state"] in OPEN and (since := waiting.get(turn["id"])):
            result[name] = machine_rules.waiting(
                since, state.get("waiting_limits", {}).get(machine, {}).get(turn["id"])
            )
        elif turn.get("error_code") in machine_rules.LIMITS:
            result[name] = dict(
                error_code=turn["error_code"],
                **machine_rules.limit_status(turn, f"machine send {machine} {name} FILE", turn["error_code"]),
            )
    return result


def units_on(home, machine, *, ask=False):
    """How much works there, in the units of machine_rules. The machine also counts what a lead started."""
    rows = [row for row in _rows(home) if row["machine"] == machine and _active(row)]
    mine = sum(row.get("weight") or machine_rules.HEAVY for row in rows)
    return max(mine, machines.call(home, machine, "list", timeout=LEARN_S)["units"]) if ask else mine


def _refuse(args, allowed, tool):
    if extra := sorted(key for key, value in args.items() if key not in allowed and value not in (None, False, [])):
        raise ValidationError(
            f"A machine worker does not take {', '.join(extra)} in {tool}. Its files stay in its workdir on the "
            "machine. Name them in the text, and copy files with scp."
        )


class MachineWorkers:
    def __init__(self, team):
        self.team = team
        self.home = team.root.parent.parent
        self.root = _root(self.home)
        self.jobs = {}
        self.polls = {}
        self.lock = threading.Lock()
        self.handed = set()
        self.activity = {}
        # machine -> the last failed look, and when the next one may start
        self.problems = {}
        self.pauses = {}
        self.keeper, self.next_keep, self.no_supervisor = None, 0.0, None
        self.learned = {}

    @classmethod
    def of(cls, team):
        found = getattr(team, "machine_workers", None)
        if found is None:
            found = team.machine_workers = cls(team)
        return found

    # --- records

    def _path(self, name):
        return self.root / (hashlib.sha256(name.encode()).hexdigest() + ".json")

    def _custody(self):
        # Another HTTP principal of a shared gateway must not see these workers.
        return ["http", self.team.http_principal] if self.team.http else ["local"]

    def rows(self):
        return [row for row in _rows(self.home) if row["custody"] == self._custody()]

    def find(self, name):
        row = _read(self._path(name), strict=True) if self.root.is_dir() else None
        return row if row and not row.get("closed_at") and row["custody"] == self._custody() else None

    @contextmanager
    def edit(self, name, generation=None):
        """The current record under its file lock. Saved at the end unless it was deleted."""
        machines.folder(self.home)
        make_directory(self.root, mode=0o700, exist_ok=True)
        path = self._path(name)
        with FileLock(str(path) + ".lock", timeout=15):
            box = {"row": _read(path, strict=True)}
            if generation and (not box["row"] or box["row"]["id"] != generation):
                raise BridgeError(agent_spec.error_text("generation_mismatch"), code="generation_mismatch")
            finished = {t["id"] for t in _done(box["row"])} if box["row"] else set()
            before = json.dumps(box["row"])
            yield box
            if box["row"] is None:
                path.unlink(missing_ok=True)
            elif (text := json.dumps(box["row"])) != before:
                atomic_write_text(path, text, private=True)
                from .event_sources import worker_outcome

                for turn in _done(box["row"]):
                    if turn["id"] not in finished:
                        worker_outcome(self.home, name, turn["status"], turn["turn"])

    def _answer_path(self, turn):
        return self.root / f"{turn['id']}.md"

    def _current(self, args):
        row = self.find(args["name"])
        if row is None:
            raise BridgeError(f"Unknown worker {args['name']!r}. Check worker_list.", code="unknown_id")
        if args.get("expected_generation_id", row["id"]) != row["id"]:
            raise BridgeError(agent_spec.error_text("generation_mismatch"), code="generation_mismatch")
        return row

    # --- start of work

    def _settings(self, args):
        """Model, effort and payer follow the rules of every other worker."""
        from .hosts import checked_model
        from .model_health import selected_default

        from . import credit_order

        gateway = machines.require_gateway(self.home)
        orders = credit_order.parse(gateway.get("credits"), gateway.get("credits_for"), True)
        if not (
            orders
            or gateway.get("pooled")
            or gateway.get("dot_pool")
            or gateway.get("codex_models")
            or dot_limits.forced()
        ):
            dot_limits.admit(self.home)
        model = args.get("model") or selected_default(self.home, agent_spec.DEFAULT_MODEL)
        effort = args.get("effort") or self.team.default_effort
        model, effort = checked_model(
            self.home, model, effort, explicit=bool(args.get("effort")), gateway_port=gateway["port"]
        )
        billing = "codex" if model in (gateway.get("codex_models") or ()) else "dot"
        if model in (gateway.get("mixed_credit_models") or ()):
            billing = "dot_or_codex"
        if order := orders.get(model, orders.get("")):
            billing = "dot_or_codex" if len(order) > 1 else order[0][0]
        return dict(model=model, effort=effort, preferred="model" not in args, billing=billing)

    def _check_spawn(self, args):
        _refuse(args, SPAWN_FIELDS, "worker_spawn")
        if not args.get("machine"):
            known = ", ".join(sorted(machines.load(self.home)))
            if not known:
                raise ValidationError("No machines are registered. Ask the operator to register one.")
            raise ValidationError(
                f"environment=machine needs machine. Registered: {known}. Set machine in worker_spawn."
            )
        if not args.get("name") or not args.get("prompt"):
            raise ValidationError("A machine worker needs its own name and prompt. Call worker_spawn once for each.")
        if args.get("backend", "dots") != "dots":
            raise ValidationError("The gateway selects the credit type for machine workers. Omit backend.")
        if args.get("workspace", "off") != "off" or args.get("service_tier", "default") not in ("default", "auto"):
            raise ValidationError("Omit workspace and service_tier for a machine worker.")
        if args.get("context_window", "default") != "default":
            raise ValidationError("A machine worker uses the model's own window. Omit context_window.")
        if args.get("allow_writes") is False or args.get("network") is False:
            raise ValidationError(
                "A machine worker has the rights and the network of the machine's user. "
                "Omit allow_writes and network, or use environment=managed for a restricted worker."
            )
        workdir = args.get("workdir")
        if workdir and not workdir.startswith(("/", "~/")):
            raise ValidationError("workdir must be an absolute path on the machine, or start with ~/.")

    def spawn(self, args, ctx, *, wait_for_submission=False, lead=False, light=False, handover=None, order=None):
        self._check_spawn(args)
        name = args["name"]
        machines.machine(self.home, args["machine"])
        machines.wake_unreachable(self.home, args["machine"])
        key = _digest(args["request_key"]) if args.get("request_key") else None
        print_ = _digest({k: v for k, v in args.items() if k not in ("request_key", "force", "expected_generation_id")})
        kept = ("request_key", "force", "expected_generation_id", "machine")
        order = order or _digest([{k: v for k, v in args.items() if k not in kept}, lead, light])
        _ensure_private_dir(self.team.root)
        with self.team.lock:
            taken = self.team._path(name).exists() or self.team._batch_of(name) is not None
        if taken:
            raise BridgeError(agent_spec.error_text("name_in_use"), code="name_in_use")
        known, first = self.find(name), None
        if known and any(_finds_first(turn, order) for turn in known["turns"]):
            self._resolve([known])
        settings = None if known else self._settings(args)
        with self.edit(name) as box:
            old = box["row"]
            # The machine may have been away when this one was closed. Then it still holds the name there.
            replaces = old["id"] if old and old.get("closed_at") and old.get("machine") == args["machine"] else None
            if old and old.get("custody") != self._custody():
                if not old.get("closed_at"):
                    raise BridgeError(agent_spec.error_text("name_in_use"), code="name_in_use")
                old = None
            if old and key and key in old["keys"]:
                if old.get("closed_at"):
                    raise BridgeError(agent_spec.error_text("request_key_retired"), code="request_key_retired")
                if old["keys"][key] != print_:
                    raise BridgeError(agent_spec.error_text("request_key_conflict"), code="request_key_conflict")
                return dict(self.view(old), replayed=True)
            if old and not old.get("closed_at") and old["turns"] and all(map(_never, old["turns"])):
                old = None  # Nothing of it ever reached a machine, so its name is free.
            if old and not old.get("closed_at") and not key:
                first = next((turn for turn in old["turns"] if _finds_first(turn, order)), None)
            if old and not old.get("closed_at") and not first:
                raise BridgeError(
                    f"Name in use since {_stamp(old['created_at'])} on machine {old['machine']}.", code="name_in_use"
                )
            if not first:
                row = dict(
                    version=1,
                    name=name,
                    id=secrets.token_hex(16),
                    custody=self._custody(),
                    owner=self.team.session,
                    owner_host=self.team.host,
                    machine=args["machine"],
                    workdir=args.get("workdir"),
                    timeout_s=args.get("timeout_s"),
                    created_at=time.time(),
                    turns=[],
                    keys={key: print_} if key else {},
                    replaces=replaces,
                    lead=lead,
                    weight=machine_rules.LIGHT if light else machine_rules.HEAVY,
                    handover=handover,
                    **(settings or self._settings(args)),
                )
                turn = self._add_turn(row, args["prompt"], None, args.get("timeout_s"), order)
                box["row"] = row
        if first:
            return self._again(old, first, ctx)
        self._submit(row, turn, args["prompt"], False)
        return self._reply(row, turn, ctx, first=True, wait_for_submission=wait_for_submission)

    def hand_over(self, row, text, ctx):
        """Go on with a new worker in the same folder. It costs a fraction of a long conversation."""
        if _active(row):
            raise ValidationError(f"{row['name']} still works in that folder. Wait for it, or kill it first.")
        args = dict(environment="machine", machine=row["machine"], workdir=row["workdir"], prompt=text)
        args.update(model=row["model"], effort=row["effort"], timeout_s=row.get("timeout_s"))
        order = _digest(["handover", row["id"], text])
        for known in self.rows():
            if known["machine"] == row["machine"] and any(_finds_first(turn, order) for turn in known["turns"]):
                self._resolve([known])
                known = self.find(known["name"]) or known
                if first := next((turn for turn in known["turns"] if _finds_first(turn, order)), None):
                    return dict(self._again(known, first, ctx), took_over=row["name"])
        light = row.get("weight") == machine_rules.LIGHT
        given = dict(
            wait_for_submission=True, lead=row.get("lead") is True, light=light, handover=row["id"], order=order
        )
        for name in machine_rules.successors(row["name"]):
            try:
                return dict(self.spawn(dict(args, name=name), ctx, **given), took_over=row["name"])
            except BridgeError as exc:
                if exc.code != "name_in_use":
                    raise
        raise BridgeError(f"Too many workers are named like {row['name']}.", code="name_in_use")

    def _add_turn(self, row, text, key, timeout_s, order):
        import psutil

        me = psutil.Process()
        turn = dict(
            turn=row["turns"][-1]["turn"] + 1 if row["turns"] else 1,
            id=secrets.token_hex(16),
            state="preparing",
            status="running",
            prompt=text[:160],
            key=key,
            submitted_at=time.time(),
            timeout_s=timeout_s,
            order=order,
            doubt=True,
            # A later process can tell an abandoned submission from one that is under way.
            sender=[me.pid, me.create_time()],
        )
        row["turns"].append(turn)
        return turn

    def _submit(self, row, turn, text, interrupt):
        force = dot_limits.fleet_force(self.home) if dot_limits.forced() else None
        thread = threading.Thread(
            target=copy_context().run, args=(self._send_turn, row, turn, text, interrupt, force), daemon=True
        )
        self.jobs[turn["id"]] = thread
        thread.start()

    def _update(self, row, turn, **fields):
        """False if the worker was closed meanwhile."""
        with self.edit(row["name"], row["id"]) as box:
            found = [item for item in box["row"]["turns"] if item["id"] == turn["id"]]
            for item in found:
                item.update(fields)
        self.team._changes.wake()
        return bool(found)

    def _send_turn(self, row, turn, text, interrupt, force):
        sent = False
        try:
            end = time.monotonic() + SUBMIT_S
            self._repeat(end, lambda: machines.prepare(self.home, row["machine"]), self._cut_for_now(row["machine"]))
            if not self._update(row, turn, state="sending"):
                return
            request = dict(
                worker=row["id"],
                turn=turn["id"],
                name=row.get("there") or row["name"],
                replaces=row.get("replaces"),
                lead=row.get("lead") is True,
                weight=row.get("weight"),
                handover=None if any(item.get("confirmed") for item in row["turns"]) else row.get("handover"),
                follows=any(item.get("confirmed") for item in row["turns"]),
                workdir=row["workdir"],
                prompt=text,
                interrupt=interrupt,
                open=_open_ids(row),
                timeout=turn["timeout_s"],
                force=force,
                **{key: row[key] for key in ("model", "effort", "preferred")},
            )
            sent = True
            reply = self._repeat(end, lambda: machines.call(self.home, row["machine"], "start", request))
            self._merge(row["name"], row["id"], reply["worker"], reply.get("workdir"))
            if reply["beside"]:
                self._update(row, turn, beside=reply["beside"])
        except Exception as exc:
            if not isinstance(exc, BridgeError):
                exc = BridgeError(f"The submission failed: {type(exc).__name__}: {said(exc)}", code="worker_failed")
            if sent and exc.code in ("machine_unreachable", "worker_failed", "invalid_response"):
                # The machine may have it. The next look at this worker settles it by the id of the turn.
                self.problems[row["machine"]] = exc
                self._abandon(row, turn)
            else:
                self._unsent(row, turn, exc)
        finally:
            self.team._changes.wake()

    def _abandon(self, row, turn):
        try:
            self._update(row, turn, sender=None)
        except BridgeError:
            pass  # The worker was closed meanwhile.

    def _repeat(self, end, action, also=lambda exc: False):
        """Repeat what cannot do harm twice while the machine does not answer."""
        while True:
            try:
                return action()
            except BridgeError as exc:
                again = (exc.code == "machine_unreachable" and exc.details.get("retryable", True)) or also(exc)
                if not again or time.monotonic() + 5 > end or self.team._shutdown.is_set():
                    raise
                self.team._shutdown.wait(3)

    def _cut_for_now(self, name):
        """A cut tunnel comes back by itself, and every preparation wakes it. One that never worked does not."""
        return lambda exc: exc.code == "machine_tunnel_down" and machines.tunnel_returns(self.home, name, exc.details)

    def _unsent(self, row, turn, exc, reason=None):
        """A typed refusal before the start. Nothing ran for this turn."""
        details = {k: v for k, v in exc.details.items() if isinstance(v, (str, int, float, bool, list))}
        try:
            self._update(
                row,
                turn,
                state="done",
                status="failed",
                error_code=exc.code,
                reason=reason,
                error=str(exc)[:2000],
                submission="not_submitted",
                details=details,
                ended_at=time.time(),
            )
        except BridgeError:
            pass  # The worker was closed meanwhile.

    def _reply(self, row, turn, ctx, *, first=False, wait_for_submission=False):
        """Answer when the machine has the turn, or after a while with the submission still under way."""
        thread = self.jobs[turn["id"]]
        if wait_for_submission:
            thread.join()  # A one-shot CLI has no background sender after it exits.
        end = time.monotonic() + REPLY_S
        while thread.is_alive() and time.monotonic() < end and not ctx.cancel_event.is_set():
            thread.join(0.2)
        with self.edit(row["name"], row["id"]) as box:
            row = box["row"]
            now = next(item for item in row["turns"] if item["id"] == turn["id"])
            if now.get("error_code") == "cyber_policy":
                return self.page(row, now)
            if refused := now.get("submission") == "not_submitted":
                # The caller learns it here, so no failed turn and no used name stays behind.
                row["turns"].remove(now)
                row["keys"].pop(now.get("key"), None)
                if first:
                    box["row"] = None
        if refused:
            details = dict(now["details"], retry_safe=True, request_key_reusable=True)
            raise BridgeError(now["error"], code=now["error_code"], details=details)
        return self._receipt(row, now, ctx)

    def _receipt(self, row, turn, ctx, **more):
        """What the caller learns about its message. Once it has read that the message is there, the doubt is over."""
        there = turn.get("confirmed")
        view = dict(self.view(row), submission="confirmed" if there else "pending", **more)
        if not there and not self._sender_lives(turn):
            view["detail"] = (
                "The machine gave no answer. The message may be there and may be running. "
                f"dot_bridge machine status {row['machine']} settles it. The same message again starts nothing twice."
            )
        view["next_call"] = dict(tool="worker_wait", arguments=dict(names=[row["name"]]))

        def read():
            with suppress(BridgeError):  # The worker was closed meanwhile.
                self._update(row, turn, doubt=False)

        if there:
            self._when_read(ctx, read)
        return view

    def _again(self, row, turn, ctx):
        """The same order after a lost answer. It is there or on its way, so it must not run twice."""
        return self._receipt(row, turn, ctx, replayed=True, detail=REPEATED)

    @staticmethod
    def _when_read(ctx, action):
        """Do it once the transport or the command line has written the answer out."""
        from .agents import _delivery, on_delivery

        if _delivery.get() is None:
            action()
        else:
            on_delivery(lambda success: action() if success and not ctx.cancel_event.is_set() else None)

    def send(self, args, ctx, *, wait_for_submission=False):
        if args.get("steer"):
            raise ValidationError("A machine worker cannot be steered. Send a follow-up, or set interrupt=true.")
        _refuse(args, SEND_FIELDS, "worker_send")
        row = self._current(args)
        machines.wake_unreachable(self.home, row["machine"])
        key = _digest(args["request_key"]) if args.get("request_key") else None
        print_ = _digest([args["message"], bool(args.get("interrupt")), args.get("timeout_s")])
        if not (key and key in row["keys"]):
            self._resolve([row])
            self._settings(dict(model=row["model"], effort=row["effort"]))
        if not key and (row := self.find(row["name"]) or row):
            if first := next((turn for turn in reversed(row["turns"]) if _finds_first(turn, print_)), None):
                return self._again(row, first, ctx)
        with self.edit(row["name"], row["id"]) as box:
            row = box["row"]
            if key and key in row["keys"]:
                if row["keys"][key] != print_:
                    raise BridgeError(agent_spec.error_text("request_key_conflict"), code="request_key_conflict")
                return dict(self.view(row), replayed=True)
            pending = [turn for turn in _active(row) if turn["state"] in ("preparing", "sending")]
            if pending or len(_active(row)) >= MAX_OPEN_TURNS:
                exc = BridgeError(
                    "The previous message is not confirmed by the machine yet. Call worker_wait first."
                    if pending
                    else f"{MAX_OPEN_TURNS} messages wait already. Call worker_wait first.",
                    code="busy",
                    details=dict(next_call=dict(tool="worker_wait", arguments=dict(names=[row["name"]]))),
                )
                exc.retry_after = 5
                raise exc
            if key:
                row["keys"][key] = print_
            turn = self._add_turn(row, args["message"], key, args.get("timeout_s", row["timeout_s"]), print_)
            for old in _done(row)[:-KEPT_TURNS]:
                if old.get("collected_at"):
                    self._answer_path(old).unlink(missing_ok=True)
                    row["turns"].remove(old)
        self._submit(row, turn, args["message"], args.get("interrupt") is True)
        return self._reply(row, turn, ctx, wait_for_submission=wait_for_submission)

    # --- what a lead on another machine did

    def learn(self, machine):
        """Take in the workers that a lead started on this machine, and the turns that it sent to ours.

        The machine holds the truth, and this PC keeps a record of it. From then on every command here knows them.
        """
        machines.folder(self.home)
        make_directory(self.root, mode=0o700, exist_ok=True)
        listed = machines.call(self.home, machine, "list", timeout=LEARN_S)["workers"]
        # Two PC commands can learn the same worker under different local aliases. Choose and
        # reserve those aliases together, after SSH has returned and before merging turn data.
        with self.team.lock:
            known = {row["id"]: row for path in self.root.glob("*.json") if (row := _read(path))}
            room = LEARN_MAX - sum(row["machine"] == machine and bool(row.get("by")) for row in known.values())
            for seen in listed:
                if seen["id"] not in known and seen["named"] and seen["by"] and room > 0:
                    if row := self._take_in(machine, seen):
                        known[row["id"]] = row
                        room -= 1
        for seen in listed:
            row = known.get(seen["id"])
            if row and row["machine"] == machine and not row.get("closed_at") and row["custody"] == self._custody():
                self._take_turns(row, seen["turns"])
        self.learned[machine] = time.monotonic()

    def _catch_up(self, row):
        """Before "the last answer" is given: a lead can have sent a later message. Only over a tunnel that is up."""
        machine = row["machine"]
        state = read_json(machines.folder(self.home) / "supervisor.json").get("tunnels", {}).get(machine, {})
        if state.get("state") == "up" and time.monotonic() - self.learned.get(machine, -LIST_S) >= LIST_S:
            with suppress(BridgeError):
                self.learn(machine)
        return self.find(row["name"]) or row

    def _take_in(self, machine, seen):
        """A name counts for one machine there and for the whole profile here, so it can be taken already."""
        from .sessions import PROJECT_ID_RE

        wanted = seen["name"] if PROJECT_ID_RE.match(seen["name"]) else "worker"
        for name in (wanted, f"{wanted[:30]}.{machine[:33]}", f"{wanted[:50]}.{seen['id'][:8]}"):
            if self.team._path(name).exists() or self.team._batch_of(name) is not None:
                continue
            with self.edit(name) as box:
                if box["row"] and not box["row"].get("closed_at"):
                    continue
                box["row"] = dict(
                    version=1,
                    name=name,
                    there=seen["name"],
                    id=seen["id"],
                    custody=self._custody(),
                    owner=None,  # worker_adopt makes it the caller's own.
                    owner_host=machine,
                    machine=machine,
                    workdir=seen["workdir"],
                    timeout_s=None,
                    created_at=seen["at"] or time.time(),
                    turns=[],
                    keys={},
                    lead=seen["lead"],
                    by=seen["by"],
                    model=seen["model"],
                    effort=seen["effort"],
                    preferred=False,
                )
                return box["row"]
        return None

    def _take_turns(self, row, turns):
        """Only the ids. The next look brings state and answer, as for a turn of this PC."""
        try:
            with self.edit(row["name"], row["id"]) as box:
                row = box["row"]
                have = {turn["id"]: turn for turn in row["turns"]}
                for turn in turns:
                    if turn["id"] in have:
                        have[turn["id"]]["seq"] = turn["seq"]
                    if turn["by"] and turn["id"] not in have and len(row["turns"]) < 2 * KEPT_TURNS:
                        number = row["turns"][-1]["turn"] + 1 if row["turns"] else 1
                        new = dict(turn=number, id=turn["id"], state="queued", status="queued", prompt="", key=None)
                        new.update(submitted_at=turn["started_at"] or time.time(), timeout_s=None, sender=None)
                        row["turns"].append(dict(new, confirmed=True, by=turn["by"], seq=turn["seq"]))
                        row["observed_at"] = None
        except BridgeError as exc:
            if exc.code != "generation_mismatch":
                raise

    def named(self, machine, name):
        """The worker with this name on this machine, as its lead or as this PC calls it."""
        rows = [row for row in self.rows() if row["machine"] == machine and name in (row["name"], row.get("there"))]
        return rows[0] if rows else self._current(dict(name=name))

    def ended(self, names, ctx):
        """(views of the workers with an end that nobody has read or been told, whether others still work)."""
        rows = self._fresh([row for row in self.rows() if row["machine"] in names])
        out, marks = [], []
        for row in rows:
            fresh = [turn for turn in _done(row) if not turn.get("collected_at") and not turn.get("told_at")]
            if fresh and not _active(row):
                marks.append((row, {turn["id"] for turn in fresh}))
                view, last = self.view(row), _in_order(row)[-1]
                if ran := [
                    turn["prompt"] for turn in fresh if turn.get("doubt") and turn is not last and turn.get("seq")
                ]:
                    text = "Earlier messages to it that got no answer have run too"
                    view.update(also_ran=ran, warning_also_ran=f"{text}: {'; '.join(text[:80] for text in ran)}.")
                out.append(view)

        def told():
            for row, turns in marks:
                with suppress(BridgeError), self.edit(row["name"], row["id"]) as box:
                    for turn in box["row"]["turns"]:
                        if turn["id"] in turns:
                            turn.update(told_at=time.time(), doubt=False)

        self._when_read(ctx, told)
        return out, any(_active(row) for row in rows)

    # --- what the machine says

    def _merge(self, name, generation, seen, workdir=None, asked=()):
        """Take over the state of every turn. A final state never changes again.

        `asked` holds the turns that the machine had confirmed before this look began. Only such a turn can be lost: a
        slow answer can be older than a turn that started meanwhile.
        """
        try:
            with self.edit(name, generation) as box:
                row = box["row"]
                known = {turn["id"]: turn for turn in seen["turns"]}
                row.update(observed_at=time.time(), files=seen.get("files", row.get("files")))
                row["last_line"] = self._last_line(seen) or row.get("last_line")
                # A folder that is gone tells of another disk only against the disk that this worker began on.
                new_disk = bool(row.get("disk") and seen.get("disk") and row["disk"] != seen["disk"])
                if seen["exists"]:
                    row["disk"] = seen.get("disk")
                if "request_tokens" in seen:
                    row["request_tokens"] = seen["request_tokens"]
                if workdir:
                    row["workdir"] = workdir
                for turn in _active(row):
                    now = known.get(turn["id"])
                    if now is None:
                        if turn["id"] in asked:
                            self._stop(row, turn, dict(state="lost", new_disk=new_disk))
                        continue
                    if now["later"]:
                        continue  # It ended, but its answer did not fit into this reply. The next look brings it.
                    row["workdir"] = now.get("workdir", row["workdir"])
                    turn.update(confirmed=True, sender=None, started_at=now.get("started_at"), seq=now["seq"])
                    if deadline := now.get("lead_deadline"):
                        turn["lead_deadline"] = deadline
                    if now["state"] in ("queued", "running"):
                        turn.update(state=now["state"], status=now["state"])
                    else:
                        self._final(row, turn, now)
        except BridgeError as exc:
            if exc.code != "generation_mismatch":
                raise

    @staticmethod
    def _last_line(seen):
        """The newest event in one line, else the last line of the client's own log."""
        from .watch_codex import render

        try:
            text = render(json.loads(seen["last_event"] or "null") or {})
        except Exception:  # Any shape can come from there.
            text = None
        return redact_text(text or seen.get("last_log") or "")[:300]

    def _stop(self, row, turn, now, refusal=None):
        """Give a turn its end, with the typed reason and one sentence for it."""
        status, code, reason, text = machine_rules.stop(
            now,
            go_on="worker_send",
            new="Call worker_close, then worker_spawn.",
            place=f"{row['workdir']} on {row['machine']}",
            refusal=refusal,
            known=agent_spec.ERROR_CODES.keys() | set(machine_rules.TOO_LARGE) | {"conversation_conflict"},
        )
        turn["reason"] = reason
        self._finish(turn, status, code, redact_text(text) if text else None, now.get("ended_at"))

    @staticmethod
    def _finish(turn, status, code, error, ended=None):
        turn.update(state="done", status=status, error_code=code, error=error, ended_at=ended or time.time())

    def _final(self, row, turn, now):
        answer = now.get("answer")
        if answer:
            atomic_write_text(self._answer_path(turn), answer, private=True)
        turn.update(usage=now.get("usage"), exit_code=now.get("exit_code"), answer_bytes=now.get("answer_bytes", 0))
        note = self._note(row, turn)
        seen = read_json(note)
        if seen.get("code") != "cyber_policy":
            markers, key = refused_turn_marker(note)
            try:
                markers.check(key)
            except BridgeError as exc:
                self._finish(turn, "failed", exc.code, str(exc), now.get("ended_at"))
                return
        if seen.get("code") == dot_limits.WORKER and not seen.get("retry_at"):
            health = dot_limits.health(self.home)
            retry = health.get("retry_after") or health.get("reset_at")
            seen = dict(seen, reset_at=health.get("reset_at"), retry_at=retry)
        self._stop(row, turn, now, seen)
        if turn["error_code"] in machine_rules.LIMITS:
            turn.update({"retry_at": None, **machine_rules.limit_times(seen)})
        if turn["error_code"] != "cyber_policy":
            note.unlink(missing_ok=True)

    def _note(self, row, turn):
        return outcome_path(machines.folder(self.home), row["machine"], turn["id"])

    def _resolve(self, rows):
        """Settle submissions whose sender is gone. The machine answers by the id of the turn."""
        for row in rows:
            for turn in _active(row):
                if turn["state"] not in ("preparing", "sending") or self._sender_lives(turn):
                    continue
                if turn["state"] == "preparing":
                    self._lose(row, turn, "its session ended before that")
                    continue
                asked = dict(worker=row["id"], turn=turn["id"], open=_open_ids(row))
                reply = machines.call(self.home, row["machine"], "lookup", asked)
                if reply["found"]:
                    self._merge(row["name"], row["id"], reply["worker"])
                else:
                    self._lose(row, turn, f"{row['machine']} never got it, and it cannot arrive late")

    def _lose(self, row, turn, why):
        """Its caller has gone without a word about this message. So it stays to be seen, with the way to repeat it."""
        text = f"This message was NOT SENT: {why}. Nothing ran for it. Send it again with worker_send, or with "
        text += f"dot_bridge machine send {row['machine']} {row['name']} FILE."
        self._unsent(row, turn, BridgeError(text, code="not_submitted"), "not_sent")

    def _sender_lives(self, turn):
        if (thread := self.jobs.get(turn["id"])) is not None:
            return thread.is_alive()
        if not turn.get("sender") or turn["sender"][0] == os.getpid():
            return False
        import psutil

        try:
            return abs(psutil.Process(turn["sender"][0]).create_time() - turn["sender"][1]) < 1
        except psutil.Error:
            return False

    def _look(self, machine, names, wait, events):
        """One SSH call for all workers of a machine. It can take longer than the caller waits: the next call reads
        what it stored."""
        try:
            rows = [row for name in names if (row := self.find(name)) and _active(row)]
            self._resolve(rows)
            rows = [row for name in names if (row := self.find(name)) and _active(row)]
            rows = [row for row in rows if any(t["state"] in ("queued", "running") for t in row["turns"])]
            if rows:
                wanted = [
                    dict(id=row["id"], open=_open_ids(row), events=events, cursor=row.get("events")) for row in rows
                ]
                reply = machines.call(self.home, machine, "poll", dict(workers=wanted, wait=wait), timeout=wait + 90)
                for row, seen in zip(rows, reply["workers"], strict=True):
                    self._events(row, seen.pop("events", None))
                    asked = [turn["id"] for turn in row["turns"] if turn["state"] in ("queued", "running")]
                    self._merge(row["name"], row["id"], seen, asked=asked)
                    self._note_tunnel(row, reply["tunnel"])
            self.problems.pop(machine, None)
            self.pauses.pop(machine, None)
        except Exception as exc:
            if not isinstance(exc, BridgeError):
                exc = BridgeError(
                    f"The look at {machine} failed: {type(exc).__name__}: {said(exc)}", code="worker_failed"
                )
            self.problems[machine] = exc
            pause = min(30, 2 * self.pauses.get(machine, (0, 1))[1])
            self.pauses[machine] = (time.monotonic() + pause, pause)
        finally:
            with self.lock:
                self.polls.pop(machine, None)
            self.team._changes.wake()

    def _note_tunnel(self, row, up):
        if row.get("tunnel", True) != up:
            try:
                with self.edit(row["name"], row["id"]) as box:
                    box["row"]["tunnel"] = up
            except BridgeError:
                pass

    def _events(self, row, news):
        from .activity import LiveActivity
        from .watch_codex import render

        if not news:
            return
        stream = self.activity.setdefault(row["id"], LiveActivity(self.team._changes))
        for line in news["data"].split("\n"):
            try:
                text = render(json.loads(line))
            except Exception:  # Any shape can come from there, and one odd event must not hide the others.
                continue
            stream.add(row["name"], "output" if text and text.startswith("agent_message") else "tool", text)
        try:
            with self.edit(row["name"], row["id"]) as box:
                box["row"]["events"] = dict(turn=news["turn"], offset=news["offset"])
        except BridgeError:
            pass

    def refresh(self, rows, wait, events=False):
        """Start one look for each machine that has none under way."""
        if any(_active(row) for row in rows):
            self._keep()
        groups = {}
        for row in rows:
            if _active(row):
                groups.setdefault(row["machine"], []).append(row["name"])
        started = []
        with self.lock:
            for machine, names in groups.items():
                if machine not in self.polls and time.monotonic() >= self.pauses.get(machine, (0, 0))[0]:
                    thread = threading.Thread(target=self._look, args=(machine, names, wait, events), daemon=True)
                    self.polls[machine] = thread
                    started.append(thread)
        for thread in started:
            thread.start()
        return started

    def _keep(self):
        """Bring a dead supervisor back while a caller only waits. Without it no worker reaches its model."""
        with self.lock:
            if time.monotonic() < self.next_keep or (self.keeper and self.keeper.is_alive()):
                return
            self.next_keep = time.monotonic() + KEEP_S

            def work():
                try:
                    machines.ensure_supervisor(self.home)
                    self.no_supervisor = None
                except Exception as exc:
                    self.no_supervisor = said(exc) if isinstance(exc, BridgeError) else type(exc).__name__

            self.keeper = threading.Thread(target=work, daemon=True)
            self.keeper.start()

    # --- views

    def view(self, row):
        turns = _in_order(row)
        last = turns[-1] if turns else dict(turn=0, status="completed", state="done")
        now = next((turn for turn in turns if turn["state"] in OPEN), last)
        unread = [turn["turn"] for turn in _done(row) if not turn.get("collected_at")]
        phase = {"preparing": "preparing the machine", "sending": "submitting", "queued": "queued"}.get(now["state"])
        if now["state"] == "running":
            phase = "working" if row.get("tunnel", True) else "waiting for the tunnel to the PC"
        out = dict(
            name=row["name"],
            generation_id=row["id"],
            status=now["status"],
            phase=phase or "idle",
            turn=now["turn"],
            environment="machine",
            machine=row["machine"],
            workdir=row["workdir"],
            billing=row.get("billing", "dot"),
            model=row["model"],
            effort=row["effort"],
            mine=row["owner"] == self.team.session,
            owner_host=row["owner_host"],
            age_s=max(0, int(time.time() - row["created_at"])),
            unread=len(unread),
        )
        if now["state"] in OPEN and (deadline := now.get("lead_deadline")):
            out["lead_deadline"] = deadline
        if lost := [turn for turn in turns if _unread_loss(turn) and turn is not now]:
            out["not_sent"] = [turn["turn"] for turn in lost]
            out["warning_not_sent"] = lost[-1]["error"]
        if now.get("beside"):
            out["warning"] = f"{', '.join(now['beside'])} worked in the same folder when this turn started."
        if row.get("last_line"):
            out["last_line"] = row["last_line"]
        if by := row.get("by"):
            out["started_by"] = f"{by.get('worker') or 'a person'} on {by['machine']}"
        if row.get("there") and row["there"] != row["name"]:
            out["name_on_machine"] = row["there"]
        # The client reports at the end of a turn, and its numbers cover the whole conversation up to then.
        used = [turn["usage"] for turn in turns if isinstance(turn.get("usage"), dict)]
        if used:
            out["usage_total"] = used[-1]
        if row.get("request_tokens") is not None:
            out["request_tokens"] = row["request_tokens"]
            if row["request_tokens"] >= machine_rules.LONG:
                out["advice"] = (
                    "Each request sends this whole conversation again. For more work start a new worker in the same "
                    f"folder: dot_bridge machine send {row['machine']} {row['name']} FILE --handover."
                )
        if waiting := [turn["turn"] for turn in _active(row) if turn is not now]:
            out["queued_turns"] = waiting
        if _active(row):
            out["seen_s"] = max(0, int(time.time() - row["observed_at"])) if row.get("observed_at") else None
            if exc := self.problems.get(row["machine"]):
                out.update(error_code=exc.code, error=str(exc))
            elif self.no_supervisor:
                text = f"The tunnels do not run: {self.no_supervisor} Run dot_bridge machine check {row['machine']}."
                out.update(error_code="machine_tunnel_down", error=text)
            elif now["state"] == "running" and row.get("tunnel", True):
                state = read_json(machines.folder(self.home) / "supervisor.json")
                if since := state.get("waiting", {}).get(row["machine"], {}).get(now["id"]):
                    out.update(
                        machine_rules.waiting(
                            since, state.get("waiting_limits", {}).get(row["machine"], {}).get(now["id"])
                        )
                    )
            if turn_start := now.get("started_at"):
                out["elapsed_s"] = max(0, int(time.time() - turn_start))
        elif now.get("error_code"):
            out.update(error_code=now["error_code"], reason=now.get("reason"), error=now["error"])
            if "retry_at" in now:
                out.update(**machine_rules.limit_status(now, "worker_send", now["error_code"]))
        if unread:
            out["next_call"] = dict(tool="worker_result", arguments=dict(name=row["name"], turn=unread[0]))
        return out

    def page(self, row, turn, offset=0, limit=None, include=True):
        text = ""
        if turn.get("answer_bytes"):
            try:
                text = self._answer_path(turn).read_text(encoding="utf8")
            except OSError:
                text = ""
        text = text or turn.get("error") or ""
        self.team._validate_page(text, offset, limit)
        end = min(len(text), offset + min(self.team.max_chars, limit or self.team.max_chars))
        page = dict(
            text=text[offset:end],
            name=row["name"],
            generation_id=row["id"],
            completion_id=f"{row['id']}:{turn['turn']}",
            turn=turn["turn"],
            status=turn["status"],
            environment="machine",
            machine=row["machine"],
            workdir=row["workdir"],
            record=row.get("files"),
            billing=row.get("billing", "dot"),
            requested=f"{row['model']}/{row['effort']}",
            has_answer_text=bool(turn.get("answer_bytes")),
            total_chars=len(text),
            total_bytes=len(text.encode()),
            eof=end == len(text),
            next_offset=end if end < len(text) else None,
            error_code=turn.get("error_code"),
            error=turn.get("error"),
            completed_at=_stamp(turn.get("ended_at")),
        )
        if turn.get("started_at") and turn.get("ended_at"):
            page["duration_ms"] = int((turn["ended_at"] - turn["started_at"]) * 1000)
        for key in ("exit_code", "submission", "reason"):
            if turn.get(key) is not None:
                page[key] = turn[key]
        if turn.get("usage"):
            page["usage_total"] = turn["usage"]
        if turn.get("answer_bytes", 0) > min(ANSWER_CAP, len(text.encode())):
            page["answer_cut"] = f"The answer has {turn['answer_bytes']} bytes. The whole file is on the machine."
        if turn.get("error_code") == "cyber_policy":
            page.update(outcome="refused", retry_safe=False, retryable=False)
        elif "retry_at" in turn:
            page.update(**machine_rules.limit_status(turn, "worker_send", turn["error_code"]))
        elif turn.get("error"):
            lost = turn["error_code"] == "worker_lost" or turn.get("reason") == "too_large"
            page["suggested_action"] = (
                "Call worker_close, then worker_spawn." if lost else "Continue the same conversation with worker_send."
            )
        if not include:
            page.pop("next_offset")
            shown = page.pop("text")[: agent_spec.WAIT_PREVIEW_CHARS]
            page.update(text_omitted=True, first_line=shown.splitlines()[0] if shown else "")
        return page

    def _collect(self, picked, ctx):
        """Mark answers as delivered once the transport has written them."""
        from .agents import _delivery, on_delivery

        keys = {(row["name"], row["id"], turn["id"]) for row, turn in picked}
        self.handed |= keys

        def settle(success):
            self.handed -= keys
            if not success or ctx.cancel_event.is_set():
                return
            for name, generation, turn in keys:
                try:
                    with self.edit(name, generation) as box:
                        for item in box["row"]["turns"]:
                            if item["id"] == turn:
                                item.setdefault("collected_at", time.time())
                                item["doubt"] = False
                except BridgeError:
                    pass

        if _delivery.get() is None:
            settle(True)
        else:
            on_delivery(settle)

    def wait(self, args, ctx):
        team, names = self.team, args.get("names")
        asked = args.get("timeout", team.max_wait)
        team.check_wait_timeout(asked)
        start = getattr(ctx, "received_at", None)
        end = (start if isinstance(start, float) else time.monotonic()) + asked
        watch = bool(args.get("activity") or "cursor" in args)
        if names and "expected_generation_id" in args:
            for name in names:
                if self.find(name):
                    self._current(dict(args, name=name))
        others = [name for name in names if not self.find(name)] if names else None
        # Without names the caller waits for its own workers of both kinds.
        beside = others if names else [row for row in team._rows() if row["owner"] == team.session]
        base, ready, shown = None, [], {}
        while True:
            if ctx.cancel_event.is_set():
                raise CancelledError
            sequence = team._changes.sequence
            rows = [row for name in names if (row := self.find(name))] if names else self._mine()
            left = max(0, end - time.monotonic())
            self.refresh(rows, min(POLL_S, left), events=watch)
            unread = [
                (row, turn)
                for row in rows
                for turn in _done(row)
                if not turn.get("collected_at") and (row["name"], row["id"], turn["id"]) not in self.handed
            ]
            working = any(_active(row) for row in rows)
            if beside:
                part = dict(args, timeout=min(1, left), **({"names": others} if names else {}))
                base = self._beside(part, ctx, base)
                ready += base.pop("ready")
                working = working or bool(base["pending"])
            updates = self._updates(rows, args) if watch else []
            done = bool(unread or ready) and not (args.get("all") and working)
            if done or updates or not working or time.monotonic() >= end:
                break
            self._progress(rows, shown, ctx)
            team._changes.wait(sequence, min(0.5, left))
        budget, picked = team.max_chars, []
        for row, turn in unread:
            if budget <= 0:
                break
            page = self.page(row, turn, limit=budget, include=args.get("include_text", True))
            budget -= len(page.get("text", ""))
            picked.append((row, turn))
            ready.append(page)
        self._collect(picked, ctx)
        given = {row["name"] for row, _ in picked}
        out = base or dict(unknown=[], closed=[], pending=[], agents=[])
        out["ready"] = ready
        out["pending"] = [
            *out["pending"],
            *(
                dict(name=row["name"], turn=turn["turn"], helpers=[row["name"]])
                for row in rows
                for turn in _active(row)
            ),
        ]
        out["agents"] = [*out["agents"], *(self.view(row) for row in rows if row["name"] not in given)]
        out["next_wait_hint_seconds"] = 2 if out["pending"] or len(unread) > len(picked) else 0
        if watch:
            out["activity"] = sorted([*out.get("activity", ()), *updates], key=lambda event: event["cursor"])
            newest = [event["cursor"] for event in out["activity"]]
            out["next_cursor"] = max([*newest, out.get("next_cursor") or args.get("cursor") or 0])
        return out

    def _mine(self):
        return [row for row in self.rows() if row["owner"] == self.team.session]

    def _beside(self, args, ctx, base):
        """The other workers of the same wait. Their registry can be busy for a moment."""
        try:
            return self.team.call("wait", args, ctx)
        except BridgeError as exc:
            if exc.code != "busy":
                raise
            return dict(base or dict(unknown=[], closed=[], pending=[dict(name="other workers")], agents=[]), ready=[])

    def _updates(self, rows, args):
        found = []
        for row in rows:
            if stream := self.activity.get(row["id"]):
                for event in stream.read(args.get("cursor"), None, include_gaps=True):
                    stream.commit(event)
                    if not args.get("include_text", True) and event["kind"] not in ("gap", "status"):
                        event = {key: value for key, value in event.items() if key != "message"}
                    found.append(event)
        return found

    def _progress(self, rows, shown, ctx):
        for row in rows:
            view = self.view(row)
            if shown.get(row["name"]) != view["phase"]:
                shown[row["name"]] = view["phase"]
                ctx.emit_progress(1, None, f"{row['name']} on {row['machine']}: {view['phase']}")

    def _fresh(self, rows):
        """Look at open workers again if the last look is old, but never hold up the caller for long."""
        old = [row for row in rows if not 0 <= time.time() - (row.get("observed_at") or 0) <= 5]
        end = time.monotonic() + LIST_S
        # A long look that a wait has under way stores every change at once, so there is nothing to wait for.
        for thread in self.refresh(old, 0):
            thread.join(max(0, end - time.monotonic()))
        return [now for row in rows if (now := self.find(row["name"]))]

    def result(self, args, ctx):
        _refuse(args, RESULT_FIELDS, "worker_result")
        row = self._current(args)
        numbers = [args[key] for key in ("turn", "member_turn") if key in args]
        if len(set(numbers)) > 1:
            raise ValidationError("turn and member_turn are the same number for a machine worker. Use one.")
        if not numbers and "expected_completion_id" not in args:
            row = self._catch_up(row)
        if _active(row):
            row = next(iter(self._fresh([row])), row)
        turns = {turn["turn"]: turn for turn in row["turns"]}
        done = [turn for turn in _in_order(row) if turn["state"] == "done"]
        if args.get("last_successful"):
            done = [turn for turn in done if turn["status"] == "completed"]
        if "expected_completion_id" in args:
            generation, _, number = args["expected_completion_id"].partition(":")
            if generation != row["id"] or not number.isdigit() or (numbers and numbers[0] != int(number)):
                raise BridgeError(agent_spec.error_text("completion_mismatch"), code="completion_mismatch")
            numbers = [int(number)]
        if numbers:
            turn = turns.get(numbers[0])
        elif args.get("last_completed") or args.get("last_successful"):
            turn = done[-1] if done else None
        else:
            turn = _in_order(row)[-1] if row["turns"] else None
        if turn is None:
            raise ValidationError(
                f"No such turn. Available: {sorted(turns)}.", details=dict(available_turns=sorted(turns))
            )
        if turn["state"] != "done":
            call = dict(tool="worker_wait", arguments=dict(names=[row["name"]]))
            return dict(self.view(row), turn=turn["turn"], status=turn["status"], text="", next_call=call)
        if args.get("save_to"):
            return self._save(row, turn, args, ctx)
        page = self.page(row, turn, args.get("offset", 0), args.get("limit"))
        self._collect([(row, turn)], ctx)
        if args.get("ack"):
            page["acknowledged"] = True
        return page

    def _save(self, row, turn, args, ctx):
        from .result_files import ResultWriter

        if turn["status"] != "completed" and not args.get("allow_partial"):
            raise ValidationError(turn["error"], code=turn["error_code"])
        wanted = {key: args[key] for key in ("save_to", "overwrite", "root_index") if key in args}
        roots = self.team._result_destinations(wanted, ctx)
        if not roots:
            raise BridgeError(agent_spec.ERROR_CODES["file_output_disabled"], code="file_output_disabled")
        page = self.page(row, turn)
        if page.get("answer_cut") and not args.get("allow_partial"):
            raise ValidationError(page["answer_cut"] + " Set allow_partial=true to save the cached portion.")
        whole = self._answer_path(turn).read_text(encoding="utf8") if turn.get("answer_bytes") else page["text"]
        page.pop("text")
        written = ResultWriter(roots[0]).write_many([(args["save_to"], whole)], overwrite=args.get("overwrite") is True)
        self._collect([(row, turn)], ctx)
        page.update(
            result_root=str(roots[0]),
            written=written,
            text_omitted=True,
            save_scope="partial_answer" if page.get("answer_cut") else "full_answer",
            eof=True,
        )
        page.pop("next_offset")
        return page

    def listing(self, args):
        rows = self.rows()
        if name := args.get("name"):
            rows = [row for row in rows if row["name"] == name]
        for key in ("generation_id", "expected_generation_id"):
            if key in args:
                rows = [row for row in rows if row["id"] == args[key]]
        if args.get("mine"):
            rows = [row for row in rows if row["owner"] == self.team.session]
        out = []
        for row in self._fresh(rows):
            view = self.view(row)
            if name:
                view["turns"] = [
                    {key: turn.get(key) for key in ("turn", "status", "error_code")} for turn in row["turns"][-20:]
                ]
            out.append(view)
        return out

    def adopt(self, args, ctx):
        row = self._current(args)
        with self.edit(row["name"], row["id"]) as box:
            box["row"].update(owner=self.team.session, owner_host=self.team.host)
            row = box["row"]
        return self.view(row)

    def close(self, args, ctx):
        _refuse(args, {"name", "expected_generation_id", "discard_unread"}, "worker_close")
        row = _read(self._path(args["name"]))
        if row and row.get("closed_at") and row["custody"] == self._custody():
            return dict(row["receipt"], already_closed=True)
        row = self._current(args)
        unread = [turn["turn"] for turn in _done(row) if not turn.get("collected_at")]
        if unread and not args.get("discard_unread"):
            return dict(
                self.view(row),
                status="unread_results",
                name_free=False,
                retry_advice="Read these turns with worker_wait or worker_result, or set discard_unread=true. "
                "Then repeat worker_close.",
            )
        receipt = dict(stopped=False)
        try:
            request = dict(worker=row["id"], close=True)
            reply = machines.call(self.home, row["machine"], "stop", request, timeout=CLOSE_S)
            receipt.update(stopped=reply["stopped"])
            if reply["processes_left"]:
                receipt["processes_left"] = reply["processes_left"]
                receipt["note"] = "Programs that the worker left behind still run on the machine."
        except BridgeError as exc:
            # A machine that the user has removed has no token any more: whatever is left there cannot go on.
            if exc.code == "machine_unknown":
                receipt["note"] = "The machine is not registered here, so nothing there was stopped."
            elif _active(row):
                raise
            else:
                receipt["note"] = "The machine did not answer. No turn was running, but programs can be left there."
        receipt = dict(
            name=row["name"],
            generation_id=row["id"],
            status="closed",
            name_free=True,
            remote_archive="not_needed",
            environment="machine",
            machine=row["machine"],
            workdir=row["workdir"],
            kept=f"All files stay on {row['machine']}.",
            **receipt,
        )
        with self.edit(row["name"], row["id"]) as box:
            for turn in box["row"]["turns"]:
                self._answer_path(turn).unlink(missing_ok=True)
                self._note(row, turn).unlink(missing_ok=True)
            keep = {
                key: box["row"][key] for key in ("version", "name", "id", "custody", "created_at", "keys", "machine")
            }
            box["row"] = dict(keep, turns=[], closed_at=time.time(), receipt=receipt)
        self.activity.pop(row["id"], None)
        self.team._changes.wake()
        self._sweep()
        return receipt

    def _sweep(self):
        for path in self.root.glob("*.json"):
            row = _read(path)
            if row and row.get("closed_at") and time.time() - row["closed_at"] > CLOSED_S:
                path.unlink(missing_ok=True)


def call(team, action, args, ctx, *, commands=True):
    """The one entrance for worker_* calls. Unknown workers go to AgentTeam exactly as they came.

    `commands` says whether this server lets the caller run commands on machines, like compute_exec.
    """
    mine = MachineWorkers.of(team)
    if action == "spawn":
        if args.get("environment") == "machine":
            if not commands:
                raise BridgeError(
                    "This server does not start work on machines for HTTP clients. "
                    "Restart it with --enable-destructive-tools, or use the local MCP server.",
                    code="destructive_tool_disabled",
                )
            args = dict(args)
            with dot_limits.request(force=args.pop("force", False) is True):
                return mine.spawn(args, ctx)
        if "machine" in args or "workdir" in args:
            raise ValidationError("machine and workdir belong to environment=machine. Add it, or omit them.")
        for name in [args.get("name"), *(task.get("name") for task in args.get("assignments") or ())]:
            if name and mine.find(name):
                raise BridgeError(agent_spec.error_text("name_in_use"), code="name_in_use")
        return team.call(action, args, ctx)
    if action == "capabilities":
        result = team.call(action, args, ctx)
        if known := sorted(machines.load(mine.home)):
            result["machines"] = dict(names=known, use=agent_spec.MACHINE_RULE)
            if notices := machines.outages(mine.home):
                result["machines"]["unreachable"] = notices
        return result
    if not mine.root.is_dir():
        return team.call(action, args, ctx)
    if action in ("send", "result", "close", "adopt"):
        name = args["name"]
        if mine.find(name) or (action == "close" and _closed(mine, team, name)):
            if action == "send":
                args = dict(args)
                with dot_limits.request(force=args.pop("force", False) is True):
                    return mine.send(args, ctx)
            return getattr(mine, action)(args, ctx)
        return team.call(action, args, ctx)
    if action == "list":
        rows = mine.listing(args)
        if rows and (notices := machines.outages(mine.home)):
            for row in rows:
                if row["machine"] in notices:
                    row["machine_notice"] = notices[row["machine"]]
        if args.get("name") and rows:
            hint = 2 if any(row["status"] in ("running", "queued") for row in rows) else 0
            return dict(agents=rows, next_wait_hint_seconds=hint, **team.version_info())
        out = team.call(action, args, ctx)
        out["agents"] = [*out["agents"], *rows]
        if any(row["status"] in ("running", "queued") for row in rows):
            out["next_wait_hint_seconds"] = 2
        return out
    names = args.get("names")
    if any(mine.find(name) for name in names) if names else mine._mine():
        return mine.wait(args, ctx)
    return team.call(action, args, ctx)


def _closed(mine, team, name):
    row = _read(mine._path(name))
    return bool(row and row.get("closed_at") and row["custody"] == mine._custody() and not team._path(name).exists())


def _cli_step(view):
    if view.get("error_code") in machine_rules.LIMITS:
        action = machine_rules.next_step(
            view.get("retry_at"), f"machine send {view['machine']} {view['name']} FILE", view["error_code"]
        )
        old = view.get("suggested_action")
        if old:
            for key in ("error", "text"):
                if view.get(key) and (key != "text" or not view.get("has_answer_text")):
                    view[key] = view[key].replace(old, action)
        view["suggested_action"] = action
    return view


def cli_wait(home, timeout, away):
    """(views of the workers that ended, whether others still work), at the first end on any machine.

    Whether this PC or a lead started the worker: each end is told until somebody has read it.
    """
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    from .agents import AgentTeam

    ctx = SimpleNamespace(cancel_event=threading.Event())
    end = time.monotonic() + timeout
    team = AgentTeam(home, lambda: None, max_chars=ANSWER_CAP)
    workers = MachineWorkers.of(team)

    def learn(name):
        away.expect(("worker", name))
        try:
            workers.learn(name)
            away.note(("worker", name), None)
        except BridgeError as exc:  # What is known here still counts, and the next round asks again.
            away.note(("worker", name), str(exc))

    try:
        while True:
            names = sorted(machines.load(home))
            with ThreadPoolExecutor(16) as pool:
                list(pool.map(learn, names))
            found, working = workers.ended(names, ctx)
            left = min(WAIT_STEP_S, end - time.monotonic())
            if found or not working or left <= 0:
                return [_cli_step(view) for view in found], working
            time.sleep(left)
    finally:
        team.close()


def cli_command(home, args):
    from types import SimpleNamespace

    from .agents import AgentTeam
    from .sessions import validate_project_id

    machines.machine(home, args.name)
    team = AgentTeam(home, lambda: None, max_chars=ANSWER_CAP)
    workers = MachineWorkers.of(team)
    ctx = SimpleNamespace(cancel_event=threading.Event())
    action = args.machine_action
    try:
        if action != "run":
            try:
                workers.learn(args.name)
            except BridgeError as exc:
                args.away = str(exc)  # The records of the last look still count. The table says that they are old.
        if action == "status":
            rows = [row for row in workers.rows() if row["machine"] == args.name]
            return [_cli_step(workers.view(row)) for row in workers._fresh(rows)]
        params = dict(name=validate_project_id(args.worker))
        if action in ("run", "send"):
            try:
                prompt = args.prompt_file.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError) as exc:
                raise ValidationError(f"Cannot read prompt file: {exc}") from None
            if not prompt.strip():
                raise ValidationError("The prompt file is empty.")
        if action == "run":
            params.update(environment="machine", machine=args.name, prompt=prompt)
            params.update({key: getattr(args, key) for key in ("workdir", "model", "effort") if getattr(args, key)})
            return workers.spawn(params, ctx, wait_for_submission=True, lead=args.lead, light=args.light)
        row = workers.named(args.name, params["name"])
        if row["machine"] != args.name:
            raise ValidationError(f"Worker {args.worker} belongs to another machine.")
        params.update(name=row["name"], expected_generation_id=row["id"])
        if action == "send" and args.handover:
            return workers.hand_over(next(iter(workers._fresh([row])), row), prompt, ctx)
        if action == "send":
            return workers.send(dict(params, message=prompt), ctx, wait_for_submission=True)
        if action == "answer":
            return _cli_step(workers.result(params, ctx))
        if any(turn["state"] in ("preparing", "sending") for turn in _active(row)):
            raise ValidationError("A submission is still pending. Check status before stopping it.")
        # The machine can only stop what it has. A message that never arrived does not name anything there.
        had = [turn for turn in _in_order(row) if not _never(turn)]
        if not had:
            return dict(stopped=False, processes_left=0)
        return machines.call(home, args.name, "stop", dict(worker=row["id"], through=had[-1]["id"]), timeout=CLOSE_S)
    finally:
        team.close()
