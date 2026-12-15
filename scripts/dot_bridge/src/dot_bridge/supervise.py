"""Checkpointed supervisor. Calls interrupted before save may run again (at least once).

SPDX-License-Identifier: 0BSD
"""

import hashlib
from collections.abc import Callable
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Event
from typing import Any

from .registry import process as bridge_env
from .supervise_protocol import decide, evidence, lead_prompt, worker_prompt


def _default_model() -> str | None:
    return (bridge_env.get("DOT_BRIDGE_MODEL") or "").strip() or None


def _default_effort(env_var: str) -> str:
    return (bridge_env.get(env_var) or bridge_env.get("DOT_BRIDGE_SUPERVISE_EFFORT") or "medium").strip().lower()


def _default_turn_opts() -> dict[str, Any]:
    return {"ephemeral": True}


def _tokens(reply):
    usage = reply.get("usage") or {}
    if not isinstance(usage, dict):
        return {}
    return {
        k: int(v)
        for k in ("input_tokens", "output_tokens", "total_tokens")
        if type(v := usage.get(k)) in (int, float) and 0 <= v < float("inf")
    }


def _account(s, reply, rows=()):
    totals = s["usage"]
    counts = _tokens(reply)
    for part in [counts] if counts or not rows else map(_tokens, rows):
        for key, value in (part or {"missing": 1}).items():
            totals[key] = totals.get(key, 0) + value


def _result(row):
    if row.get("status") == "completed":
        try:
            return evidence(row.get("text") or "")
        except (ValueError, TypeError):
            return dict(ok=False, summary="Invalid worker evidence", tests="Unknown")
    return dict(ok=False, summary="Worker turn failed", tests="Unknown")


def _validate(s, tasks):
    if any(t["project_id"] not in s["project_ids"] for t in tasks):
        raise ValueError("Unassigned project")


def execute(sessions: Any, s: dict, save: Callable[[], None], cancel_event: Event | None) -> None:
    def cancelled():
        return cancel_event is not None and cancel_event.is_set()

    def fanout(batch):
        if cancelled():
            raise CancelledError
        return sessions.fanout(
            batch,
            workspace_base=Path(s["root"]),
            workspace="write",
            max_workers=4,
            default_model=_default_model(),
            default_effort=_default_effort("DOT_BRIDGE_WORKER_EFFORT"),
            cancel_event=cancel_event,
        )

    def work():
        pending = s["pending"]
        _validate(s, pending)
        lanes = {}
        for task in pending:
            lanes.setdefault(task["project_id"], []).append([task])
        queues = lanes.values()
        active = {}
        error = None

        def submit(queue):
            batch = queue.pop(0)
            turn_opts = _default_turn_opts()
            requests = [dict(project_id=t["project_id"], prompt=worker_prompt(s, t), **turn_opts) for t in batch]
            active[pool.submit(fanout, requests)] = batch, queue

        with ThreadPoolExecutor(max_workers=4) as pool:
            for queue in queues:
                submit(queue)
            while active:
                future = next(as_completed(active))
                batch, queue = active.pop(future)
                try:
                    reply = future.result()
                except Exception as exc:
                    # Drain other active lanes and checkpoint their completed calls.
                    error = error or exc
                    continue
                indexed = {r.get("project_id"): r for r in (reply.get("results") or []) if isinstance(r, dict)}
                rows = [indexed.get(t["project_id"], {}) for t in batch]
                _account(s, reply, rows)
                stopped = (
                    cancelled()
                    or reply.get("status") == "cancelled"
                    or any(r.get("status") == "cancelled" for r in rows)
                )
                if stopped:
                    error = error or CancelledError()
                for t, row in zip(batch, rows, strict=False):
                    if row.get("status") not in ("completed", "failed"):
                        error = error or RuntimeError(
                            f"Missing terminal worker result for {t['project_id']}. Resume required."
                        )
                        continue
                    s["results"].append(dict(**t, round=s["round"], **_result(row)))
                    pending.remove(t)
                save()
                if queue and error is None and not cancelled():
                    submit(queue)
        if cancelled():
            raise CancelledError
        if error is not None:
            raise error
        s["phase"] = "review"
        save()

    while s["phase"] != "done":
        if cancelled():
            raise CancelledError
        if s["phase"] == "work":
            work()
            continue
        if s["phase"] not in ("plan", "review"):
            raise ValueError("Invalid supervisor phase")
        lead = "svlead-" + hashlib.sha256(s["job_id"].encode()).hexdigest()[:16]
        reply = sessions.run(
            lead,
            lead_prompt(s),
            model=_default_model(),
            effort=_default_effort("DOT_BRIDGE_LEAD_EFFORT"),
            workspace="off",
            workspace_base=None,
            **_default_turn_opts(),
            cancel_event=cancel_event,
        )
        _account(s, reply)
        try:
            if cancelled() or reply.get("status") == "cancelled":
                raise CancelledError
            if reply.get("status") != "completed" or not isinstance(reply.get("text"), str):
                raise ValueError("Lead turn failed")
            tasks, report = decide(s, reply["text"])
            _validate(s, tasks)
            if s["phase"] == "plan":
                if not tasks:
                    raise ValueError("Empty supervisor plan")
            else:
                if tasks and s["round"] >= 2:
                    tasks = []
                    report += "\nRetry limit exhausted after two retry rounds."
                elif tasks:
                    s["round"] += 1
                s["report"] = report
            s["pending"] = tasks
            s["phase"] = "work" if tasks else "done"
        finally:
            # Invalid lead output retains its usage and the resumable phase.
            save()
