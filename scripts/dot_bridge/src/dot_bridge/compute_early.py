# SPDX-License-Identifier: 0BSD
"""Let the admission process finish after the CLI has returned the first usable route."""

import base64
from contextlib import suppress
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from .errors import BridgeError
from .windows_console import NO_WINDOW


def detached(manager, args, script):
    options = {k: v for k, v in vars(args).items() if k != "progress" and not callable(v)}
    request = dict(
        home=str(manager.home.resolve()),
        options=options,
        credential=getattr(manager, "tailscale_credential_file", None),
        script=base64.b64encode(script).decode() if script else None,
    )
    payload = json.dumps(request, default=os.fspath)
    argv = [sys.executable, "-I", "-m", "dot_bridge.compute_early"]
    streams = dict(
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8"
    )
    if os.name != "nt":
        child = subprocess.Popen(argv, start_new_session=True, **streams)
    else:
        flags = NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            child = subprocess.Popen(argv, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **streams)
        except PermissionError:  # The enclosing job disallows breakaway.
            child = subprocess.Popen(argv, creationflags=flags, **streams)
    with child.stdout, child.stdin:
        child.stdin.write(payload)
        child.stdin.close()
        for line in child.stdout:
            message = json.loads(line)
            if "result" in message:
                return message["result"], message["code"]
            args.progress(message["progress"])
    raise BridgeError(
        f"The admission process ended before reporting its result (exit {child.wait()}). Check compute list before starting another lease.",
        code="admission_incomplete",
    )


def main():
    from threading import RLock
    from .compute_up import start
    from .work_placement import manager_for

    request = json.load(sys.stdin)
    args = SimpleNamespace(**request["options"])
    if args.setup_file:
        args.setup_file = Path(args.setup_file)
    # Only framed messages reach the caller. SSH and other child processes inherit ordinary closed-input streams.
    channel = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8")
    with open(os.devnull, "w") as sink:
        os.dup2(sink.fileno(), sys.stdout.fileno())
    lock = RLock()

    def send(**message):
        with lock:
            if channel.closed:
                return
            try:
                print(json.dumps(message), file=channel, flush=True)
            except (OSError, ValueError):
                # Closing the buffered writer retries the failed flush. Admission still has to finish.
                with suppress(OSError):
                    channel.close()

    def ready(report):
        with lock:
            send(result=report, code=0)
            channel.close()

    args.on_usable = ready
    args.progress = lambda text: send(progress=text)
    args.as_json = True
    try:
        with manager_for(Path(request["home"]), args) as manager:
            if request.get("credential"):
                manager.tailscale_credential_file = request["credential"]
            script = base64.b64decode(request["script"]) if request["script"] else None
            report, code = start(manager, args, script)
        send(result=report, code=code)
    except Exception as exc:
        send(
            result=dict(
                state="refused",
                reason=getattr(exc, "code", "admission_incomplete"),
                detail=f"Admission stopped ({type(exc).__name__}). Check compute list before starting another lease.",
            ),
            code=1,
        )
    finally:
        channel.close()


if __name__ == "__main__":
    main()
