# SPDX-License-Identifier: 0BSD
"""Interrupt after staging and check that cancellation ends all four candidates."""

import sys
from unittest.mock import patch

from clone_drill import clone, run
from live_clone_copy import ssh


def drill(source, name):
    from dot_bridge import compute_clone_services

    options = ["--name", name] if name else []
    before = ssh(source, "hostname")
    with patch.object(compute_clone_services, "prove", side_effect=KeyboardInterrupt):
        stopped, code = clone(source, *options, "--yes")
    if code != 130 or stopped["stage"] != "copy" or "copy" not in stopped:
        raise ValueError("Did not stop after the copy.")
    result, code = clone(source, *options, "--cancel")
    if (
        code
        or result["state"] != "cancelled"
        or len(result["candidates"]) != 4
        or not all(c.get("ended") for c in result["candidates"])
    ):
        raise ValueError("Four releases were not confirmed.")
    repeated, code = clone(source, *options, "--cancel")
    if code or repeated["state"] != "cancelled" or ssh(source, "hostname") != before:
        raise ValueError("Repeated cancellation changed the source.")


if __name__ == "__main__":
    sys.exit(run(drill))
