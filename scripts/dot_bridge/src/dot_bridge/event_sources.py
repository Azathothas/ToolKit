# SPDX-License-Identifier: 0BSD
"""Reduce committed local observations to typed changes. No probes."""

from .compute_record import quiet_deadline
from .events import publish


def lease_changes(worker, old, new, now):
    from .compute_machine import MEMORY_WARN_PERCENT, percent
    from .compute_session import LISTENER_ENDED, alias_of, has_new_disk, is_surely_empty

    subject = alias_of(new) or worker
    saved = old.get("event_state")
    state = saved.copy() if isinstance(saved, dict) else {}
    changes = []

    def add(kind, value=None):
        changes.append((kind, subject, value))

    from .compute_fitness import verdict
    import time

    from . import compute_tls

    way = new.get("guest_route", {}).get("way")
    if way and way != old.get("guest_route", {}).get("way"):
        if text := compute_tls.warning(new, subject):
            add("machine.route_fallback", text)
        elif compute_tls.warning(old, subject):
            add("machine.route_restored", f"The guest is using {way} again.")

    if new.get("failed_checks") and new["failed_checks"] != old.get("failed_checks"):
        add("lease.checks_failed", {"handle": worker, "checks": new["failed_checks"]})
    if new.get("replacement_old"):
        state.pop("unfit", None)  # Another machine took its place. Nothing says that this one is fit again.
    elif unfit := verdict(new, time.time()):
        if not state.get("unfit"):
            state["unfit"] = True
            add("machine.unfit", dict(unfit["causes"], handle=worker))
    elif state.pop("unfit", None):
        add("machine.fit", {"handle": worker})

    if quiet_deadline(new) > now:
        if new["quiet_until"] != state.get("quiet_until"):
            state["quiet_until"] = new["quiet_until"]
            add("lease.quiet", int(new["quiet_until"]))
    elif state.pop("quiet_until", None):
        add("lease.quiet_ended")

    def sample(key, alarm, kind, value=None):
        # A single contrary sample only arms the transition. Another store of the same
        # observation never enters here. Two good looks rearm a resource warning.
        pending = key + "_pending"
        if bool(state.get(key)) == alarm:
            state.pop(pending, None)
        elif state.pop(pending, False):
            if alarm:
                state[key] = True
                add(kind, value)
            else:
                state.pop(key, None)
                if key == "lost":
                    add("machine.back")
        else:
            state[pending] = True

    def restarts(member):
        pending = member.get("restart") or {}
        return (member.get("restarted") or {}).get("count", 0) + bool(
            pending and pending.get("reason") != LISTENER_ENDED and pending.get("changed") != ["platform_key"]
        )

    if restarts(new) > restarts(old):
        add("machine.restarted", restarts(new))
    if new.get("replaced") and not old.get("replaced"):
        if has_new_disk(new):
            add("machine.new_disk" if is_surely_empty(new) else "machine.disk_unknown")
        else:
            add("machine.replaced")
    grant = new.get("grant")
    renewal = new.get("renewal") or {}
    if renewal != old.get("renewal") and (
        "failure_type" in renewal or {"verified_grant", "observed_grant"} <= renewal.keys()
    ):
        failed = "failure_type" in renewal or renewal["verified_grant"] <= renewal["observed_grant"]
        if failed and not renewal.get("passing") and not state.get("renewal_failed"):
            add("lease.renewal_failed")
            state["renewal_failed"] = True
        elif not failed:
            state.pop("renewal_failed", None)
    failure = (new.get("timer") or {}).get("failed") or {}
    new_failure = failure != (old.get("timer") or {}).get("failed")
    failed = failure.get("step") == "renewal" and not failure.get("passing")
    if new_failure and failed and not state.get("renewal_failed"):
        add("lease.renewal_failed")
        state["renewal_failed"] = True
    if grant and old.get("grant") and grant > old["grant"]:
        add("lease.renewed")
        state.pop("renewal_failed", None)
    # An early warning from a previous release or before the first look has no counts.
    ending = "ending_measured" if new.get("unsaved") else "ending"
    if grant and 0 < grant - now <= 1800 and state.get(ending) != grant:
        from .compute_lifecycle import needs_warning
        from .compute_warning import measurement

        if needs_warning({"compute": new}, grant):
            state["ending"] = state[ending] = grant
            seen = measurement(new, time.time())
            add("lease.ending", dict(seen or {}, handle=worker))
    facts = new.get("machine") or {}
    before = old.get("machine") or {}
    ticks = [(member.get("timer") or {}).get("last_tick") for member in (old, new)]
    if failure.get("contact_lost") and new_failure:
        sample("lost", True, "machine.lost")
    elif new.get("stopped_since") and ticks[1] != ticks[0]:  # The visit ends well: the service itself says "stopped".
        sample("lost", True, "machine.lost")
    elif new.get("first_look_missed_at") and new["first_look_missed_at"] != old.get("first_look_missed_at"):
        sample("lost", True, "machine.lost")
    elif facts.get("missed") and facts["missed"] != before.get("missed"):
        sample("lost", True, "machine.lost")
    elif facts.get("at") and facts["at"] != before.get("at"):
        sample("lost", False, "machine.lost")
        # A job that ended since the last look, also one that began after it. Nobody needs news of a stop of their own.
        # Remember terminal run IDs across a missed directory read or a rename on reuse.
        # Seed from the preceding observation when upgrading a lease already in progress.
        finished = dict.fromkeys(state.get("finished_jobs", []))
        for key, (_, status) in (before.get("jobs") or {}).items():
            if status != "running":
                finished[key] = None
        for key, (name, status) in (facts.get("jobs") or {}).items():
            if status == "running":
                continue
            if key not in finished and status != "stopped":
                kind = "job.lost" if status == "lost" else "job.finished"
                changes.append((kind, f"{subject}/{name}", None if status == "lost" else status))
            finished.pop(key, None)
            finished[key] = None
        if finished:
            state["finished_jobs"] = list(finished)[-128:]
        used, free = facts.get("disk_used_bytes"), facts.get("disk_free_bytes")
        if used is not None and free is not None and used + free > 0:
            disk = percent(used, used + free, up=1)
            sample("disk", disk > 90, "disk.high", disk)
        if facts.get("memory_used_bytes") is not None and facts.get("memory_bytes"):
            memory = percent(facts["memory_used_bytes"], facts["memory_bytes"], up=1)
            sample("memory", memory >= MEMORY_WARN_PERCENT, "memory.high", memory)
    if state:
        new["event_state"] = state
    else:
        new.pop("event_state", None)
    return changes


def worker_outcome(home, name, status, turn):
    kind = {
        "completed": "worker.finished",
        "needs_input": "worker.question",
        "partial_failure": "worker.failed",
        "interrupted": "worker.failed",
        "failed": "worker.failed",
    }.get(status)
    if kind:
        publish(home, kind, name, turn)
