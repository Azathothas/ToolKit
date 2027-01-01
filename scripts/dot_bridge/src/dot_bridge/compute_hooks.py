# SPDX-License-Identifier: 0BSD
"""PC commands configured for lease creation and replacement."""

import json
import os
import secrets
import shutil
import subprocess
from pathlib import Path

from .catalog import read_home_config
from .compute_session import alias_of
from .windows_console import BACKGROUND


def warnings(member):
    return [record["warning"] for record in member.get("pc_hooks", {}).values() if record.get("warning")]


def run(manager, event, new, old=None):
    from .compute_fleet_look import change

    try:
        config = (read_home_config(manager.home).get("dot_bridge") or {}).get("compute") or {}
        if event not in config:
            return None
        argv = config[event]
        token = secrets.token_hex(16)
        pending = f"The result of {event} is unconfirmed. Check the configured program on this PC."

        def claim(member):
            member.setdefault("pc_hooks", {}).setdefault(event, dict(id=token, warning=pending))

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
        warning = None
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(arg, str) and "\0" not in arg for arg in argv)
            or not argv[0]
        ):
            warning = f"Configure {event} as a program and arguments in config.toml."
        elif os.name == "nt" and Path(shutil.which(argv[0]) or argv[0]).suffix.lower() in (".bat", ".cmd"):
            warning = f"{event} needs a program that runs without a shell. Check config.toml."
        else:
            try:
                result = subprocess.run(
                    argv,
                    input=(json.dumps(payload) + "\n").encode(),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=60,
                    **BACKGROUND,
                )
                if result.returncode:
                    warning = f"{event} ended with exit {result.returncode}. Check the configured program on this PC."
            except subprocess.TimeoutExpired:
                warning = f"{event} timed out after 60 seconds. Check the configured program on this PC."
            except (OSError, ValueError) as exc:
                warning = f"{event} could not start ({type(exc).__name__}). Check the program in config.toml."

        def finish(member):
            member["pc_hooks"][event] = dict(id=token, warning=warning)

        change(manager, new, finish)
        return warning
    except Exception as exc:
        return f"The result of {event} could not be recorded ({type(exc).__name__}). Check the lease status."
