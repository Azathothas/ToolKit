# SPDX-License-Identifier: 0BSD
"""Machine-owned paths omitted by file transfers."""

import re


# Fixed machine files and the temporary names used by setup, transfer and installation.
MACHINE_NAMES = {
    ".dot_bridge",
    ".dot-bridge",
    ".dtn",
    ".dtn-k",
    ".dtn-tailbridge",
    "compute-guest-in",
    ".dot-bridge-lease",
    ".dot-bridge-inputs",
    ".dot-bridge-setup",
    ".dot-bridge-setup.json",
    ".dot-bridge-cloud-worker",
    ".dot-bridge-active",
    ".dot-bridge-proxy.sh",
    ".dot-bridge-store",
    ".dot-bridge-update.lock",
    ".dot-bridge-rollback",
}
MACHINE_TEMP = re.compile(
    r"\.dot-bridge-(?:[a-f0-9]{32}|(?:copy|link|kit|speed|remote|adopt|aside|install|retire|discard)-.+)"
    r"|dot-bridge-(?:copy|save|cw)-.+"
)
STATE_DIRS = {
    "dot_bridge",
    "dot-bridge",
    "dot-bridge-cloud-worker",
    "dot-bridge-group",
    "dot-bridge-enrollments",
    "dot-bridge-shares",
}


def pid_or_port(name):
    name = name.casefold()
    return name in {"pid", "port"} or name.endswith((".pid", ".port"))


def machine_state(path):
    parts = tuple(part.casefold() for part in path.parts)
    for i, part in enumerate(parts):
        if parts[: i + 1] == (path.anchor.casefold(), "workspace", "lease", "in", "authorized_keys"):
            return True
        if part in MACHINE_NAMES or MACHINE_TEMP.fullmatch(part) or part.startswith("ssh_host_"):
            return True
        if part == "dot-bridge-cloud-worker" and i and parts[i - 1] == "opt":
            return True
        if (
            part in STATE_DIRS
            and i
            and (
                parts[i - 1] in {".cache", ".config"}
                or parts[max(i - 2, 0) : i] in ((".local", "state"), (".local", "share"))
            )
        ):
            return True
        if i and parts[i - 1] == ".ssh" and part in {"dot-bridge-group.conf", "authorized_keys", "authorized_keys2"}:
            return True
        if i and parts[i - 1] == "relay" and part.startswith("pair-") and part.endswith(".json"):
            return True
    return False
