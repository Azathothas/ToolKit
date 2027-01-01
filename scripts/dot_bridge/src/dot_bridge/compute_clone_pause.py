# SPDX-License-Identifier: 0BSD
"""Run on the source. The control connection owns the pause until handover or EOF."""

from contextlib import contextmanager
import json
import signal
import subprocess
import sys


def control(*args):
    try:
        result = subprocess.run(
            ["systemctl", "--no-ask-password", "--no-pager", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None
    return result.stdout.strip() if not result.returncode else None


@contextmanager
def pause(run=control):
    undo = []
    skipped = ["unmanaged processes and other login sessions"]
    failed = []
    try:
        for scope in ((), ("--user",)):
            prefix = "user " if scope else "system "

            def call(*args):
                return run(*scope, *args)

            # Stop triggers first. A service started by the last tick is then visible.
            for kind in ("timer", "service"):
                lines = call("list-units", "--plain", "--no-legend", "--state=active", "--type=" + kind)
                if lines is None:
                    skipped.append(prefix + kind + " inventory unavailable")
                    continue
                for line in lines.splitlines():
                    unit = line.split()[0]
                    label = prefix + unit
                    if kind == "timer":
                        action, inverse = "stop", "start"
                    else:
                        # Keep the login, router and system infrastructure alive.
                        if unit.startswith(("ssh", "dbus", "systemd-", "user@", "tailscale", "podnet", "dot-bridge")):
                            skipped.append(label)
                            continue
                        if not scope and unit not in ("cron.service", "crond.service", "atd.service"):
                            path = call("show", "-p", "FragmentPath", "--value", "--", unit)
                            if not path or not path.startswith(("/etc/", "/opt/", "/usr/local/")):
                                skipped.append(label)
                                continue
                        if call("show", "-p", "FreezerState", "--value", "--", unit) != "running":
                            skipped.append(label)
                            continue
                        action, inverse = "freeze", "thaw"
                    if call(action, "--", unit) is None:
                        skipped.append(label)
                    else:
                        undo.append((scope, inverse, unit, label))
        yield dict(paused=[entry[-1] for entry in undo], unpaused=skipped, restore_failed=failed)
    finally:
        for scope, action, unit, label in reversed(undo):
            if run(*scope, action, "--", unit) is None:
                failed.append(label)


def main():
    def disconnect(*_):
        raise SystemExit

    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, disconnect)
    with pause() as report:
        print(json.dumps(report), flush=True)
        for line in sys.stdin.buffer:
            if line == b"check\n":
                print("held", flush=True)
    print(json.dumps(report["restore_failed"]), flush=True)


if __name__ == "__main__":
    main()
