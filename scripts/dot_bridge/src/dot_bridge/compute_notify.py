# SPDX-License-Identifier: 0BSD
"""Dispatch the profile's configured program on changes to its local health."""

import json
import subprocess
import time
import threading
import tomllib
from contextlib import suppress

from .fileio import atomic_write_bytes, read_shared_bytes
from .windows_console import BACKGROUND
from .profile_locks import FileLock


class Deliveries:
    """One program after the other on a thread of its own. Nothing waits for it at the end of the timer, because only
    the user limits the time of his program."""

    def __init__(self):
        self.thread = None

    def submit(self, work, *args):
        self.thread = threading.Thread(target=work, args=args, daemon=True, name="lease-notification")
        self.thread.start()
        return self

    def done(self):
        return not self.thread.is_alive()

    def shutdown(self):
        if self.thread:
            self.thread.join()


def path(home, name):
    return home / ".dot_bridge/env" / name


def save(file, value):
    atomic_write_bytes(file, json.dumps(value).encode(), private=True, require_private=True)


def failure(home):
    for filename in ("fault-scan-error.json", "fault-program-error.json"):
        try:
            problem = json.loads(read_shared_bytes(path(home, filename)))
            try:
                found = tomllib.loads(read_shared_bytes(home / "config.toml").decode("utf-8-sig"))
            except (UnicodeError, tomllib.TOMLDecodeError):
                return problem
            if found.get("dot_bridge", {}).get("compute", {}).get("on_fault") is None:
                return None
            return problem
        except FileNotFoundError:
            continue
    return None


def settings(home):
    try:
        found = tomllib.loads(read_shared_bytes(home / "config.toml").decode("utf-8-sig"))
    except FileNotFoundError:
        return {}
    return found.get("dot_bridge", {}).get("compute", {})


def payload(home, event):
    from .compute_history import clean

    safe = {k: clean(v, home, False) if isinstance(v, str) else v for k, v in event.items()}
    if event.get("repair_argv"):
        # A redacted profile argument would point a repair at the wrong profile.
        safe.update(repair_argv=None, repair_changes=False)
    return safe


def deliver(home, argv, event):
    problem = None
    try:
        from .compute_hooks import time_limit
        from .ssh_family import run

        limit = time_limit(config := settings(home))
        result = run(
            argv,
            use_keeper=False,
            input=(json.dumps(payload(home, event)) + "\n").encode(),
            timeout=limit,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **BACKGROUND,
        )
        if result.returncode:
            problem = f"The notification program exited with status {result.returncode}."
    except subprocess.TimeoutExpired:
        problem = f"The notification program was ended after {config['program_timeout']}, as program_timeout in config.toml says."
    except (ValueError, OSError) as exc:
        problem = f"The notification program could not start ({type(exc).__name__})."
    target = path(home, "fault-program-error.json")
    with journal_lock(home):
        if problem:
            save(target, problem)
        else:
            target.unlink(missing_ok=True)


def journal(home):
    try:
        return json.loads(read_shared_bytes(path(home, "fault-transitions.json")))
    except FileNotFoundError:
        return {"active": {}, "pending": []}


def journal_lock(home):
    return FileLock(str(path(home, "fault-transitions.lock")), is_singleton=True)


def config_stamp(home):
    try:
        info = (home / "config.toml").stat()
    except FileNotFoundError:
        return ()
    return info.st_mtime_ns, info.st_size, info.st_ino


def drain(home, argv, stamp):
    # A predecessor may still be delivering its final message during handover.
    with FileLock(str(path(home, "fault-delivery.lock"))):
        while True:
            with journal_lock(home):
                data = journal(home)
                if not data["pending"] or config_stamp(home) != stamp:
                    return
                event = data["pending"].pop(0)
                data["running"] = time.time()
                # Claim before invoking an external program: a restart cannot repeat its side effects.
                save(path(home, "fault-transitions.json"), data)
            try:
                deliver(home, argv, event)
            finally:
                with journal_lock(home):
                    data = journal(home)
                    data.pop("running", None)
                    save(path(home, "fault-transitions.json"), data)


def observe(home, argv, visits, stamp):
    from .compute_health import look, publication
    from .slot_holders import profile_name

    with journal_lock(home):
        report = look(home, places={home: profile_name(home)}, local=False)
        if update := publication():
            report["faults"].append(update)
        data = journal(home)
        before = data["active"]
        after = {
            json.dumps([f["lease"], f["code"]]): payload(home, f)
            for f in report["faults"]
            if f["code"] != "notification_failed"
        }
        if report["unread"]:
            after = {**before, **after}
        events = [dict(after[k], state="begun") for k in after if k not in before]
        events += [dict(before[k], state="ended") for k in before if k not in after]
        if events:
            data.update(active=after)
            data["pending"].extend(events)
            save(path(home, "fault-transitions.json"), data)
        pending = bool(data["pending"])
    if pending and (getattr(visits, "delivery", None) is None or visits.delivery.done()):
        if not hasattr(visits, "deliveries"):
            visits.deliveries = Deliveries()
        visits.delivery = visits.deliveries.submit(drain, home, argv, stamp)


def scan(home, visits, stamp):
    try:
        argv = settings(home).get("on_fault")
        if argv is None:
            path(home, "fault-scan-error.json").unlink(missing_ok=True)
            path(home, "fault-program-error.json").unlink(missing_ok=True)
            visits.no_hook = stamp
            return
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(w, str) and "\0" not in w for w in argv)
            or not argv[0]
        ):
            raise ValueError("on_fault needs an executable and its arguments")
        observe(home, argv, visits, stamp)
        path(home, "fault-scan-error.json").unlink(missing_ok=True)
        # Earlier scans wrote their own fixed diagnostic in the delivery file.
        target = path(home, "fault-program-error.json")
        if target.exists():
            with journal_lock(home), suppress(FileNotFoundError):
                prior = json.loads(read_shared_bytes(target))
                if isinstance(prior, str) and prior.startswith("Could not process fault notifications ("):
                    target.unlink()
    except Exception as exc:  # A damaged record must not end lease maintenance.
        with suppress(OSError):
            save(path(home, "fault-scan-error.json"), f"Could not process fault notifications ({type(exc).__name__}).")


def poll(home, visits):
    thread = getattr(visits, "notification_scan", None)
    if thread and thread.is_alive():
        return thread
    now = time.monotonic()
    if now < getattr(visits, "next_notification", 0):
        return None
    visits.next_notification = now + 60
    try:
        stamp = config_stamp(home)
    except OSError:
        return None
    if getattr(visits, "no_hook", None) == stamp:
        return None
    visits.notification_scan = threading.Thread(target=scan, args=(home, visits, stamp), name="lease-notifications")
    visits.notification_scan.start()
    return visits.notification_scan
