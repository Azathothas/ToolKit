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


def host_command(manager, row, argv, **options):
    member = row.get("compute") or {}
    if "guest_options" not in member and member.get("replacement_id") and not member.get("replacement_receipt"):
        argv = ["sh", "-c", RECOVER, "sh", *argv]
    return manager.service.execute(row["environment_id"], argv, **options)
