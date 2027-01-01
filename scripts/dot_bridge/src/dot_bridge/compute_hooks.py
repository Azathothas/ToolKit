# SPDX-License-Identifier: 0BSD
"""PC commands configured for lease creation and replacement."""

import json
import os
import secrets
import shutil
import subprocess
import threading
import time
from contextlib import suppress
from pathlib import Path

from .catalog import read_home_config
from .compute_record import clock_text
from .compute_session import alias_of
from .errors import ValidationError
from .windows_console import BACKGROUND


def warnings(member):
    return [record["warning"] for record in member.get("pc_hooks", {}).values() if record.get("warning")]


def time_limit(config):
    """How long a program of the user may run, in seconds. Only he sets one: `program_timeout` beside the program."""
    from .compute_job import seconds_of

    if (text := config.get("program_timeout")) is None:
        return None
    if not isinstance(text, str):
        raise ValidationError("Write program_timeout in config.toml as a duration such as 90s, 30m or 2h.")
    return seconds_of(text)


def attend(argv, data, seconds, told=None):
    """Run it to its end, or to the limit of the user. `told(minutes)` is called once a minute. Returns the exit code."""
    with subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **BACKGROUND
    ) as process:
        begun = time.monotonic()
        while True:
            left = None if seconds is None else begun + seconds - time.monotonic()
            try:
                process.communicate(data, timeout=60 if left is None else max(0, min(60, left)))
                return process.returncode
            except subprocess.TimeoutExpired:
                if left is not None and left <= 60:
                    process.kill()
                    raise
                data = None  # It is on its way already.
                if told:
                    told(round((time.monotonic() - begun) / 60))
            except BaseException:
                process.kill()
                raise


def run(manager, event, new, old=None, *, wait=True, say=None):
    """Once for each lease. `wait=False`: the lease timer does not wait for the program, and its renewals go on."""
    from .compute_fleet_look import change

    try:
        config = (read_home_config(manager.home).get("dot_bridge") or {}).get("compute") or {}
        if event not in config:
            return None
        argv = config[event]
        token, begun = secrets.token_hex(16), time.time()
        pending = (
            f"{event} has been running since {clock_text(begun)}. Its result is not recorded yet. If it does not run "
            "any more, check the configured program on this PC."
        )

        def claim(member):
            member.setdefault("pc_hooks", {}).setdefault(event, dict(id=token, warning=pending, started=begun))

        member = change(manager, new, claim)["compute"]
        record = member["pc_hooks"][event]
        if record["id"] != token:
            return record.get("warning")
        payload = dict(
            name=alias_of(member) or (member.get("uml_identity") or {}).get("name") or new,
            old_handle=old,
            new_handle=new,
            profile=str(manager.home.resolve()),
            group=(member.get("group") or {}).get("name"),
            ways=[key for key, route in member.get("routes", {}).items() if route.get("ok")],
        )

        def finish(warning):
            def edit(member):
                record = dict(id=token, warning=warning, started=begun, seconds=round(time.time() - begun, 1))
                member["pc_hooks"][event] = record

            change(manager, new, edit)
            return warning

        def work():
            return finish(launch(config, event, argv, payload, say))

        if wait:
            return work()
        threading.Thread(target=quietly, args=(work,), daemon=True, name="user-program").start()
    except Exception as exc:
        return f"The result of {event} could not be recorded ({type(exc).__name__}). Check the lease status."


def quietly(work):
    with suppress(Exception):  # The note of the start stays in the record and says that no result is known.
        work()


def launch(config, event, argv, payload, say):
    """What went wrong with the program, or None."""
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(arg, str) and "\0" not in arg for arg in argv)
        or not argv[0]
    ):
        return f"Configure {event} as a program and arguments in config.toml."
    if os.name == "nt" and Path(shutil.which(argv[0]) or argv[0]).suffix.lower() in (".bat", ".cmd"):
        return f"{event} needs a program that runs without a shell. Check config.toml."
    told = say and (lambda minutes: say(f"the program of {event} has been running for {minutes} min"))
    try:
        code = attend(argv, (json.dumps(payload) + "\n").encode(), time_limit(config), told)
    except subprocess.TimeoutExpired:
        return f"{event} was ended after {config['program_timeout']}, as program_timeout in config.toml says."
    except ValidationError as exc:
        return str(exc)
    except (OSError, ValueError) as exc:
        return f"{event} could not start ({type(exc).__name__}). Check the program in config.toml."
    return f"{event} ended with exit {code}. Check the configured program on this PC." if code else None
