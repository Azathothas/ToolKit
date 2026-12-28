# SPDX-License-Identifier: 0BSD
"""What the PC and a lead on a machine must say in the same way: why a turn stopped.

This file runs on the PC and, as a copy, on the machines. Python 3.10 standard library only, on every system.

A reason comes from typed facts only: the state that the runner wrote, the exit code, the boot id, the id of the disk,
and the error code of the gateway. The words of a model or of its client never decide it. They are only shown.
"""

LIMIT = "dot_worker_limit"
POLICY = "cyber_policy"
TOO_LARGE = ("payload_too_large", "media_too_large", "context_window_too_large")


def opens(refusal):
    """When the account opens again, in words. The service does not always say it."""
    when = refusal.get("reset_at") or refusal.get("retry_at") or refusal.get("retry_after")
    return f"open again at {when}" if when else "the service gave no time"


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
    if state == "stopped":
        return "cancelled", "cancelled", "stopped", f"The turn was stopped on request. {kept}"
    if state == "timed_out":
        return "failed", "turn_timeout", "timed_out", f"The turn reached its time limit and was stopped. {kept}"
    if state == "dropped":
        text = "The machine restarted or the worker was stopped before this message started. Nothing ran for it. "
        return "cancelled", "not_submitted", "never_started", f"{text}Send it again: {go_on}."
    if turn.get("terminal") == "completed" and turn.get("exit_code") == 0:
        return "completed", None, None, None
    if code == LIMIT:
        text = f"Credit limit, {opens(refusal)}. The Dot limit of this account ended the turn. {kept}"
        return "failed", LIMIT, "credit_limit", text
    said = turn.get("error") or (turn.get("log_tail") or "").strip().rsplit("\n", 1)[-1]
    detail = f" The client said: {said[:500]}" if said else ""
    if code in TOO_LARGE:
        text = "A tool result, a picture or the conversation is too large for the service. This conversation cannot "
        return "failed", code, "too_large", f"{text}go on with it ({code}).{detail} {new}"
    if code and (not known or code in known):
        text = f"The gateway refused a request of this turn ({code}).{detail} {kept}"
        return "failed", code, "gateway_refused", text
    text = f"The client on the machine ended with exit code {turn.get('exit_code')}.{detail} {kept}"
    return "failed", "worker_failed", "client_failed", text
