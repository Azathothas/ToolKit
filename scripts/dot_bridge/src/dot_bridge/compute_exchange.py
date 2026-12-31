# SPDX-License-Identifier: 0BSD
"""A direct host's service channel skips login. Recover in the same call on a reserved winner."""

RECOVER = """
state="$HOME/.local/state/dot-bridge-cloud-worker/exchange"
if [ -f "$state/pending.json" ]; then
    /usr/bin/python3 -IB "$state/recover.py" recover </dev/null >/dev/null || {
        echo 'Workspace recovery failed. Inspect the incoming directory.' >&2
        exit 1
    }
fi
exec "$@"
"""


def probe_argv():
    """Check what a new shell will execute on this disk, including noninteractive SSH."""
    from .guest_kit.trust import EXCHANGE

    probe = """
from pathlib import Path
import sys
hook = bytes.fromhex(sys.argv[1])
try:
    ready = all(Path(path).read_bytes().startswith(hook) for path in sys.argv[2:])
except OSError:
    ready = False
print("ready" if ready else "missing")
"""
    return [
        "/usr/bin/python3",
        "-IB",
        "-c",
        probe,
        EXCHANGE.hex(),
        "/etc/profile.d/01-dot-bridge-exchange.sh",
        "/etc/bash.bashrc",
    ]


def require_recovery(manager, row):
    if "guest_options" in row["compute"]:
        from .compute_fleet_look import on_machine
        from .errors import BridgeError

        result = on_machine(manager, row, probe_argv(), 20)
        if result.get("exit_code") != 0 or (result.get("stdout") or "").strip() != "ready":
            raise BridgeError(
                "The guest did not confirm login-time exchange recovery. Use a guest started with the current kit.",
                code="exchange_recovery_unverified",
            )


def host_command(manager, row, argv, **options):
    member = row.get("compute") or {}
    if "guest_options" not in member and member.get("replacement_id") and not member.get("replacement_receipt"):
        argv = ["sh", "-c", RECOVER, "sh", *argv]
    return manager.service.execute(row["environment_id"], argv, **options)
