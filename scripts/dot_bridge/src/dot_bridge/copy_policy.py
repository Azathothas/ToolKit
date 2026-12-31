# SPDX-License-Identifier: 0BSD
"""Machine-owned paths omitted by file transfers."""

import functools
from pathlib import Path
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


def machine_name(name, parents):
    if (
        name in MACHINE_NAMES
        or name.startswith("ssh_host_")
        or (name.startswith((".dot-bridge-", "dot-bridge-")) and MACHINE_TEMP.fullmatch(name))
    ):
        return True
    if not parents:
        return False
    parent = parents[-1]
    if name in STATE_DIRS and (
        parent in {".config", ".cache"} or parents[-2:] in ((".local", "state"), (".local", "share"))
    ):
        return True
    if parent == ".ssh" and name in {"dot-bridge-group.conf", "authorized_keys", "authorized_keys2"}:
        return True
    if name == "authorized_keys" and len(parents) == 4 and parents[1:] == ("workspace", "lease", "in"):
        return bool(Path(parents[0]).anchor)
    return (parent == "opt" and name == "dot-bridge-cloud-worker") or (
        parent == "relay" and name.startswith("pair-") and name.endswith(".json")
    )


@functools.lru_cache(maxsize=256)
def machine_parent(parts):
    # All siblings share the same lexical classification. Never cache filesystem metadata.
    folded = tuple(part.casefold() for part in parts)
    return folded, any(machine_name(part, folded[:i]) for i, part in enumerate(folded))


def machine_state(path):
    if not path.parts:
        return False
    parents, protected = machine_parent(path.parts[:-1])
    return protected or machine_name(path.name.casefold(), parents)
