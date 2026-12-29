# SPDX-License-Identifier: 0BSD
"""What the PC and a lead on a machine must do in the same way: say why a turn stopped, show the work, choose a machine.

This file runs on the PC and, as a copy, on the machines. Python 3.10 standard library only, on every system.

A reason comes from typed facts only: the state that the runner wrote, the exit code, the boot id, the id of the disk,
and the error code of the gateway. The words of a model or of its client never decide it. They are only shown.
"""

import time

LIMIT = "dot_worker_limit"
LIMITS = (LIMIT, "gateway_share_limit", "usage_limit_exceeded")
POLICY = "cyber_policy"
# The first words of a worker that `machine run --lead` started.
LEAD = """You lead workers on other machines of your group: {others}.
Each worker has its own machine and its own conversation. It goes on when you end, and your user sees it too.

{command} status                               every worker on every machine, with the reason of each stop
{command} run [MACHINE] NAME ORDER.md --dir '~/folder'     start one. ORDER.md is a file on this machine.
                                               Without MACHINE the idle one takes it. --light: only reads or writes text
{command} wait --timeout 25m                   returns when any worker that you started ends, and says why
{command} answer MACHINE NAME                  its whole last answer
{command} send MACHINE NAME MORE.md            go on in the same conversation, also after a limit or a restart
                                               --handover: a new worker in the same folder, for a LONG conversation
{command} kill MACHINE NAME                    stop it. send goes on later

Wait in a loop: while one of your workers runs, do not end your turn. Call wait again after each worker that ended,
and also when wait says that nothing has ended yet (exit code 75).
Exit code 0: it finished well. 1: it ended badly, read the state and the reason. 75: no end yet.
start_unknown means that a start got no answer: the worker may be running. Look with status. The same command again
finds that start and does nothing twice.
The tool dot_bridge_machines takes the same words, if your shell cannot run the command.

Your order:

"""
KILLS = (-9, -15)  # Only these come from outside. With any other signal the client ended itself.
TOO_LARGE = ("payload_too_large", "media_too_large", "context_window_too_large")


# One heavy worker or job for each 4 processors, or three light workers. A loaded machine is full in any case.
HEAVY, LIGHT = 3, 1
HANDOVER_HELP = (
    "Start a new worker in the same folder instead, with this order, the way to the old answer and the git state. "
    "It costs less when the table shows LONG. The old worker must have ended, and it stays."
)
LIGHT_HELP = (
    "It only reads, writes text or makes small edits. Without MACHINE, a machine gets one heavy worker "
    "or three light ones for each 4 processors before another one is full."
)
BUSY_LOAD = 0.9


# From here on a new worker is worth it. One user saw 669,000 tokens for each request, and a tenth after a handover.
LONG = 250_000


def finds_first(start, order):
    """Whether an order that is given again means this earlier start, or is wanted once more. The one rule for the PC
    and for a lead.

    `doubt` stands from before the start is sent until its caller has read an answer to it. So after a lost answer the
    same order finds the first start, and the next one runs. A start that never reached its machine is no start.
    """
    return bool(start.get("doubt") and start.get("order") == order and not start.get("never"))


def rank(used, light, cpus, load, memory, name):
    """The machine with the smallest rank gets the work. The first part says whether it is over its share there.

    `used`: HEAVY or LIGHT for everything that runs on it. Nothing here refuses work: a full machine is only the last.
    """
    cpus = cpus or 1
    room, each = HEAVY * max(1, cpus // 4), load / cpus if load is not None else float("inf")
    over = used + (LIGHT if light else HEAVY) > room or BUSY_LOAD <= each < float("inf")
    return over, used / room, each, memory if memory is not None else 101, name


def opens(refusal):
    """When the account opens again, in words. The service does not always say it."""
    when = refusal.get("reset_at") or refusal.get("retry_at") or refusal.get("retry_after")
    return f"open again at {when}" if when else "the service gave no time"


def next_step(when, command, code=None):
    if code == "gateway_share_limit" and not when:
        return f"Ask the gateway operator to reopen admissions, then continue the same conversation with {command}."
    wait = f"Wait until {when}" if when else "Wait for capacity"
    return f"{wait}, then continue the same conversation with {command}."


def stop(turn, *, go_on, new, place, refusal=None, known=()):
    """(status, error_code, reason, sentence) of a turn that ended. `completed` has only a status.

    `go_on` and `new` are the commands of the reader: one continues the conversation, one starts another worker.
    `place` says where the files are. `known` holds the gateway's codes that the reader may show.
    """
    refusal = refusal or {}
    code, state = refusal.get("code"), turn.get("state")
    kept = f"Its files are in {place}. {go_on} goes on with the same conversation."
    if code == POLICY:
        said = refusal.get("message") or "The service refused this work by its rules."
        return "failed", POLICY, "refused_by_policy", f"{said} It will not be repeated."
    if state == "lost":
        if turn.get("new_disk"):
            text = f"NEW DISK: the machine came back empty, and the work of this worker is gone. {new}"
            return "failed", "worker_lost", "new_disk", text
        text = f"The files of this worker are gone from the machine. It was replaced or registered anew. {new}"
        return "failed", "worker_lost", "files_gone", text
    if state == "interrupted":
        if turn.get("restarted"):
            return "interrupted", "interrupted", "machine_restarted", f"The machine was restarted. {kept}"
        text = "Something on the machine killed the worker before it finished, for example a lack of memory."
        return "interrupted", "interrupted", "killed_on_machine", f"{text} {kept}"
    if state == "closed":
        text = f"The PC closed this worker. Its files are still in {place}. {new}"
        return "cancelled", "worker_closing", "closed_by_pc", text
    if state == "stopped":
        return "cancelled", "cancelled", "stopped", f"The turn was stopped on request. {kept}"
    if state == "timed_out" and turn.get("lead_expired"):
        return "failed", "turn_timeout", "lead_unreachable", f"The lead did not return before the deadline. {kept}"
    if state == "timed_out":
        return "failed", "turn_timeout", "timed_out", f"The turn reached its time limit and was stopped. {kept}"
    if state == "dropped":
        text = "The machine restarted or the worker was stopped before this message started. Nothing ran for it. "
        return "cancelled", "not_submitted", "never_started", f"{text}Send it again: {go_on}."
    if turn.get("terminal") == "completed" and turn.get("exit_code") == 0:
        return "completed", None, None, None
    if code in LIMITS:
        share = code == "gateway_share_limit"
        label = "Dot limit" if code == LIMIT else "Credit limit"
        cause = "No conversation place was available" if share else f"{label}, {opens(refusal)}"
        action = next_step(refusal.get("retry_at"), go_on, code)
        text = f"{cause} ({code}). Its files are in {place}. {action}"
        return "failed", code, "share_limit" if share else "credit_limit", text
    said = turn.get("error") or (turn.get("log_tail") or "").strip().rsplit("\n", 1)[-1]
    detail = f" The client said: {said[:500].rstrip('.')}." if said else ""
    if code in TOO_LARGE:
        text = "A tool result, a picture or the conversation is too large for the service. This conversation cannot "
        return "failed", code, "too_large", f"{text}go on with it ({code}).{detail} {new}"
    if code and (not known or code in known):
        text = f"The gateway refused a request of this turn ({code}).{detail} {kept}"
        return "failed", code, "gateway_refused", text
    if (turn.get("exit_code") or 0) < 0 and turn["exit_code"] not in KILLS:
        text = f"The client crashed (signal {-turn['exit_code']}).{detail} {kept}"
        return "failed", "worker_failed", "client_crashed", text
    if turn.get("exit_code") in KILLS:
        text = (
            f"Something on the machine killed the client (signal {-turn['exit_code']}), for example a lack of memory."
        )
        return "failed", "worker_failed", "killed_on_machine", f"{text} {kept}"
    text = f"The client on the machine ended with exit code {turn.get('exit_code')}.{detail} {kept}"
    return "failed", "worker_failed", "client_failed", text


# What `machine wait` and `machine answer` say with their exit code, on the PC and for a lead.
STILL_RUNS = 75
VERDICTS = {0: "finished", 1: "ended_badly", STILL_RUNS: "no_end_yet"}
EXIT_HELP = (
    "Exit code 0: it finished well. 1: it ended badly, and the state says how (failed, stopped, limit, lost). "
    "75: no end yet. With --json the field verdict says finished, ended_badly or no_end_yet. "
    "Exit code 1 without a verdict: the command itself failed."
)


def judged(rows):
    """The exit code for work that has ended. A job says itself whether it went well."""
    return int(not all(row.get("ok", row["state"] in ("completed", "ended")) for row in rows))


def away_since(name, since, detail):
    """`since` in seconds. The caller of a wait must know that nobody can see an end there now."""
    clock = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since))
    return f"{name} is away since {clock}. I go on waiting. {detail}".strip()


def printable(text):
    """One line of text for a terminal. It can come from a worker."""
    return "".join(c if c.isprintable() else " " for c in str(text))


def waiting(since):
    clock = time.strftime("%H:%M", time.gmtime(since))
    return dict(waiting_since=since, phase=f"waits for a place since {clock} UTC")


def lead_limit(deadline):
    return time.strftime("If the lead cannot be confirmed, work stops at %Y-%m-%d %H:%M UTC.", time.gmtime(deadline))


def table(rows):
    """The WORK column holds what `machine wait` takes. TOKENS is what each model request of the worker costs now."""
    cells, long = [("WORK", "STATE", "TOKENS", "WHY", "LAST LINE")], False
    for row in rows:
        work, tokens = "/".join(row[key] for key in ("kind", "machine", "name")), row.get("request_tokens")
        long = long or (tokens or 0) >= LONG
        count = "-" if tokens is None else f"{tokens:,}{' LONG' if tokens >= LONG else ''}"
        state = row["phase"] if row.get("waiting_since") else row["state"]
        cells.append(tuple(map(printable, (work, state, count, row["why"], row["last_line"]))))
    widths = [max(len(row[i]) for row in cells) for i in range(4)]
    lines = ["  ".join([*(v.ljust(w) for v, w in zip(row, widths)), row[4]]).rstrip() for row in cells]
    if long:
        lines.append(
            "LONG: each request sends that much again. machine send MACHINE NAME FILE --handover goes on with a new "
            "worker in the same folder, for about a tenth."
        )
    return "\n".join(lines)


def successors(name, number=2):
    """The names that a handover tries: part, part-2, part-3."""
    head, _, tail = name.rpartition("-")
    if head and tail.isdigit() and 1 < int(tail) < 1000:
        name, number = head, int(tail) + 1
    return [f"{name[:58]}-{n}" for n in range(number, number + 50)]


def selected(works, kinds):
    """{(kind, machine): names} of the entries that `machine wait` got, or a ValueError with what is right."""
    groups = {}
    for work in works:
        kind, _, rest = work.partition("/")
        machine, _, name = rest.partition("/")
        if kind not in kinds or not machine or not name or "/" in name:
            forms = " or ".join(f"{kind}/{'LEASE' if kind == 'job' else 'MACHINE'}/NAME" for kind in kinds)
            raise ValueError(f"Choose work from machine status using {forms}.")
        groups.setdefault((kind, machine), set()).add(name)
    return groups
