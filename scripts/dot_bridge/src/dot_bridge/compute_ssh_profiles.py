# SPDX-License-Identifier: 0BSD
"""Explicit SSH hosts for the leases of this PC, bound to handles even when a name moves."""

import re
from collections import Counter

from .compute_session import SUFFIX, alias_of, guest_ssh_name, handle_of, include_line, ssh_config, valid_alias
from .errors import ValidationError
from filelock import Timeout

from .fileio import SettingsFile, atomic_write_bytes

BEGIN = b"# BEGIN dot_bridge compute ssh-config --all-profiles"
END = b"# END dot_bridge compute ssh-config --all-profiles"


def config_for(home, args):
    from .env_access import Environments
    from .profiles import discover_profiles

    homes = {}
    for profile in discover_profiles(args.cg_config):
        homes.setdefault(profile.codex_home.resolve(), profile.name)
    homes.setdefault(home.resolve(), "current")
    leases = []
    for place, profile in sorted(homes.items()):
        for handle, row in sorted(Environments(place, None, None).records().items()):
            member = row.get("compute") or {}
            if row.get("state") != "running" or member.get("class") != "dot_draft":
                continue
            worker = handle_of(handle)
            alias = alias_of(member)
            name = alias if valid_alias(alias) else guest_ssh_name(member) or worker
            leases.append((place, profile, worker, name))

    counts = Counter(name for *_, name in leases)
    used = set(counts)
    blocks, hosts = [], []
    for place, profile, worker, name in leases:
        if counts[name] > 1:
            label = re.sub("[^a-z0-9]+", "-", profile.lower()).strip("-") or "profile"
            stem = f"{name[:37]}-{label[:18]}"
            name = stem
            index = 1
            while name in used:
                index += 1
                name = f"{stem}-{index}"
            used.add(name)
        if '"' in str(place) or not str(place).isprintable():
            raise ValidationError("Cannot quote this profile path in SSH configuration. Check the profile folder name.")
        blocks.append(ssh_config(place, args.route, host=name, worker=worker, bind=True))
        hosts.append(dict(host=name + SUFFIX, profile=profile, handle=worker))
    # End the last conditional stanza so that following global options still apply to every host.
    return "\n".join([BEGIN.decode(), *blocks, "Host *", END.decode(), ""]), hosts


def existing(path):
    if path.is_symlink():
        raise ValidationError("The SSH file is a link. Pass its target to --output.")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def update(path, config):
    before = existing(path)
    lines = (before or b"").splitlines(keepends=True)
    markers = [(i, line.rstrip(b"\r\n")) for i, line in enumerate(lines) if line.rstrip(b"\r\n") in (BEGIN, END)]
    if markers and [mark for _, mark in markers] != [BEGIN, END]:
        raise ValidationError("The SSH file has unmatched or repeated dot_bridge markers. Restore one complete block.")
    start, stop = (markers[0][0], markers[1][0] + 1) if markers else (0, 0)
    lines[start:stop] = [config.encode("utf-8")]

    def unchanged():
        if existing(path) != before:
            raise ValidationError("The SSH file changed during the update. Check it and repeat the command.")

    atomic_write_bytes(path, b"".join(lines), require_private=True, before_replace=unchanged)


def combined(home, args):
    from .compute_session import check_config_route

    check_config_route(home, args.route)
    if args.name is not None:
        raise ValidationError("NAME selects one lease. Omit NAME to use --all-profiles.")
    try:
        if args.output is None:
            config, hosts = config_for(home, args)
            return dict(hosts=hosts, config=config) if args.as_json else config.rstrip("\n")
        with SettingsFile(args.output).writer():
            config, hosts = config_for(home, args)
            update(args.output, config)
    except Timeout as exc:
        raise ValidationError("Another command is writing the SSH file. Repeat the command when it finishes.") from exc
    except OSError as exc:
        raise ValidationError(
            "Could not read the profiles or write the private SSH file. Check file permissions."
        ) from exc
    include = include_line(args.output.resolve())
    if args.as_json:
        return dict(file=str(args.output.resolve()), hosts=hosts, route=args.route, include=include)
    return "\n".join([f"{len(hosts)} hosts.", *(f"{row['host']}  {row['profile']}" for row in hosts), include])
