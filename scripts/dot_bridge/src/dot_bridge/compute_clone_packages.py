# SPDX-License-Identifier: 0BSD
"""Restore pinned packages on a prepared destination. Verify using the destination's inventory."""

import json
import os
import re
import subprocess

from .compute_clone_guest import login_command, observed


def available_formula_version(name):
    from .compute_clone_guest import query

    try:
        receipt = json.loads(query("brew", "info", "--json=v2", "--formula", name) or "{}")
        (formula,) = receipt.get("formulae", [])
        return formula["versions"]["stable"]
    except (ValueError, KeyError, TypeError):
        return None


def install_command(tool, package, *, lookup=available_formula_version, present=False):
    name, version = package["name"], package["version"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+:~_-]*", version):
        return None
    if tool == "npm":
        if not re.fullmatch(r"(?:@[a-z0-9][a-z0-9_.-]*/)?[a-z0-9][a-z0-9_.-]*", name):
            return None
        return ["npm", "install", "--global", "--", f"{name}@{version}"]
    if tool == "brew":
        if re.fullmatch(r"[a-z0-9][a-z0-9.+_-]*(?:@[0-9][0-9.]*)?", name) and lookup(name) == version:
            return ["brew", "install", "--formula", name]
        return None
    if tool == "apt":
        if not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*(?::[a-z0-9][a-z0-9-]*)?", name):
            return None
        return ["apt-get", "-y", "install", "--", f"{name}={version}"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        return None
    if tool == "pip":
        return ["pip", "install", "--no-input", "--", f"{name}=={version}"]
    if tool == "uv":
        return ["uv", "tool", "install", "--", f"{name}=={version}"]
    if tool == "cargo":
        return ["cargo", "install", "--locked", "--version", f"={version}", "--", name]
    if tool == "snap" and re.fullmatch(r"[1-9][0-9]*", package.get("revision", "")):
        return ["snap", "refresh" if present else "install", "--revision", package["revision"], name]
    # A version printed by brew list does not identify a downloadable formula revision.
    return None


def install(argv):
    try:
        return subprocess.run(
            login_command(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=dict(os.environ, DEBIAN_FRONTEND="noninteractive", PIP_NO_INPUT="1", CARGO_TERM_COLOR="never"),
            timeout=600,
        ).returncode
    except (OSError, subprocess.TimeoutExpired):
        return None


def restore(desired, inspect, run=install):
    before = observed(inspect())
    causes = {}
    for tool, rows in desired.items():
        for row in rows:
            key = tool, row["name"], row["version"]
            if key in before:
                continue
            argv = install_command(tool, row, present=any((t, n) == (tool, row["name"]) for t, n, _ in before))
            if argv is None:
                causes[key] = "no pinned install command"
            else:
                code = run(argv)
                causes[key] = "installed version differs" if code == 0 else "package installation unconfirmed"
    after = observed(inspect())
    equal, missing = [], []
    for key in sorted(observed(desired)):
        tool, name, version = key
        row = dict(manager=tool, name=name, version=version)
        if key in after:
            equal.append(row)
        else:
            missing.append(dict(row, reason=causes.get(key, "installed version differs")))
    return dict(equal=equal, missing=missing)
