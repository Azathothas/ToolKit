# SPDX-License-Identifier: 0BSD
"""Validate and snapshot a version-one machine file before allocation."""

import argparse
import base64
import hashlib
import json
import os
import stat
from contextlib import contextmanager
import re
import tomllib
from difflib import get_close_matches
from pathlib import Path
from types import SimpleNamespace

from .errors import ValidationError, redact_text
from .registry import registered_path
from .settings_text import Toml, parse_toml

TABLES = {
    "system": {"packages": list, "limits": dict},
    "git": {"name": str, "email": str},
    "repo": dict.fromkeys(("url", "path", "ref", "hooks", "setup", "proof", "timeout"), str),
    "file": dict.fromkeys(("from", "to", "mode", "base64"), str),
    "step": dict.fromkeys(("name", "run", "proof", "cwd", "timeout"), str),
    "note": {"purpose": str, "rules": str},
}
REQUIRED = {"repo": ("url", "path"), "file": ("to",), "step": ("name", "run")}
REMOTE = re.compile(r"^(?:https?://|ssh://|git://|file:///|/|[\w.-]+@[\w.-]+:)")
PACKAGE = re.compile(r"(?!.*-$)[a-z0-9][a-z0-9+.-]*(?::[a-z0-9][a-z0-9-]*)?")


def sensitive(text):
    # Email and identifiers can be legitimate spec fields. Credential redactions cannot.
    return re.search(r"<redacted(?:>|-(?!email>|id>|env>))", redact_text(text)) or "PRIVATE KEY-----" in text


def safe(text, path=None):
    if sensitive(text):
        location = ""
        if path is not None:
            line = next((i for i, value in enumerate(text.splitlines(), 1) if sensitive(value)), 1)
            location = f" in {redact_text(str(path))}, line {line}"
        raise ValidationError(f"Credential-like text found{location}. Remove it before using the machine file.")


def strings(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)
    elif isinstance(value, str):
        yield value


def named(home, name):
    return registered_path(home, "D/specs/{name}.toml", name=name)


def machine_actions():
    from .cli import _build_parser
    from .compute_fleet import OPTIONS

    def commands(parser):
        return next(a.choices for a in parser._actions if isinstance(a, argparse._SubParsersAction))

    up = commands(commands(_build_parser())["compute"])["up"]
    fields = {dest.replace("_", "-"): up._option_string_actions["--" + dest.replace("_", "-")] for dest in OPTIONS}
    if "no-fallback" in fields:
        fields["fallback"] = fields.pop("no-fallback")
    fields["configuration"] = up._option_string_actions["--compute-configuration"]
    return fields


def machine_values(machine, actions):
    values = {actions[k].dest: v for k, v in machine.items()}
    if machine.get("keep") == "until-off":
        values["keep"] = True
    if "fallback" in machine and actions["fallback"].dest == "no_fallback":
        values["no_fallback"] = not machine["fallback"]
    return values


@contextmanager
def regular(path):
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("Expected a regular file")
        yield stream


def load(home, source, *, external_files=None):
    path = named(home, str(source)) if re.fullmatch(r"[\w-]+", str(source)) else Path(source).expanduser()
    try:
        path = path.resolve()
        if sensitive(str(path)):
            raise ValidationError("The machine file path contains credential-like text. Rename it before use.")
        with regular(path) as stream:
            raw = stream.read()
        text = raw.decode("utf-8-sig")
        safe(text, path)
        data = parse_toml(text)
        layout = Toml(text)
    except (UnicodeError, OSError, tomllib.TOMLDecodeError, RecursionError) as exc:
        raise ValidationError(
            f"Cannot read machine TOML (line {getattr(exc, 'lineno', '?')}). Check its path and syntax."
        ) from None
    for value in strings(data):
        if sensitive(value):
            # Locate escaped literals only on the refusal path.
            for token in layout.tokens:
                if token[0].startswith(("'", '"')) and sensitive(tomllib.loads("v=" + token[0])["v"]):
                    line = text.count("\n", 0, token.start()) + 1
                    raise ValidationError(f"Credential-like text in {redact_text(str(path))}, line {line}. Remove it.")
            safe(value, path)
        if "\0" in value:
            raise ValidationError("Remove NUL characters from the machine file.")

    def fail(keys, detail):
        span = next((start for key, start, _, _ in layout.statements if key[: len(keys)] == keys), 0)
        pos = layout.tokens[span].start() if layout.tokens else 0
        line = text.count("\n", 0, pos) + 1
        raise ValidationError(f"Machine file line {line}, {'.'.join(keys)} - {detail}.")

    def known(table, keys, choices):
        for key in table.keys() - choices.keys():
            near = get_close_matches(key, list(choices), n=1, cutoff=0)[0]
            fail((*keys, key), f"unknown key. Check {near!r}")

    for key in ("secret", "replace"):
        if key in data:
            fail((key,), "comes with a later version")
    known(data, (), dict(TABLES, version=None, machine=None))
    if type(data.get("version")) is not int or data["version"] != 1:
        fail(("version",), "set version = 1")
    machine = data.get("machine", {})
    if not isinstance(machine, dict):
        fail(("machine",), "use a table")
    if machine:
        from .cloud_worker_env import require_compute_config
        from .compute_group import asked as asked_group
        from .compute_admission import seconds, validate_options
        from .compute_checkpoint import paths
        from .compute_lifecycle import keep_request

        actions = machine_actions()
        known(machine, ("machine",), actions)
        for key, value in machine.items():
            action = actions[key]
            required = (
                bool
                if action.nargs == 0
                else list
                if isinstance(action, argparse._AppendAction)
                else action.type or str
            )
            if type(value) is not required or action.choices and value not in action.choices:
                fail(("machine", key), "check the type and allowed values in compute up --help")
            if required is list and any(type(item) is not str for item in value):
                fail(("machine", key), "use a list of strings")
        values = machine_values(machine, actions)
        validate_options(SimpleNamespace(**(dict(plain=False, config_name=None) | values)), None)
        if "group" in machine:
            asked_group(home, machine["group"])
        if "configuration" in machine:
            require_compute_config(machine["configuration"])
        if machine.get("net") == "passt" and machine.get("direct-tailnet"):
            fail(("machine", "direct-tailnet"), "use podnet for direct tailnet")
        if "ttl" in machine:
            seconds(machine["ttl"])
        if "keep" in machine:
            keep_request(None if values["keep"] is True else values["keep"])
        if "output" in machine:
            paths(machine["output"])
    files = []
    for key, schema in TABLES.items():
        if key not in data:
            continue
        rows = data[key] if key in REQUIRED else [data[key]]
        if type(rows) is not list:
            fail((key,), "use an array of tables")
        identities = set()
        for row in rows:
            if type(row) is not dict:
                fail((key,), "use a table")
            known(row, (key,), schema)
            for field in REQUIRED.get(key, ()):
                if field not in row:
                    fail((key,), f"supply {field}")
            for field, value in row.items():
                if (
                    type(value) is not schema[field]
                    or isinstance(value, str)
                    and not value.strip()
                    and field != "base64"
                ):
                    fail((key, field), "check the value type and supply a nonblank value")
            if key in REQUIRED:
                identity = row[{"step": "name", "file": "to", "repo": "path"}[key]]
                if identity in identities:
                    fail((key,), "use distinct names or destinations")
                identities.add(identity)
            if key == "system":
                if any(not isinstance(p, str) or not PACKAGE.fullmatch(p) for p in row.get("packages", [])):
                    fail((key, "packages"), "use Debian package names")
                limits = row.get("limits", {})
                known(limits, (key, "limits"), {"nofile": int})
                if any(type(n) is not int or n < 1 for n in limits.values()):
                    fail((key, "limits"), "supply positive integers")
            if key == "repo":
                if not REMOTE.match(row["url"]):
                    fail((key, "url"), "use a Git remote URL or absolute checkout source")
                if "ref" in row and (row["ref"].startswith("-") or not re.fullmatch(r"[\w./-]+", row["ref"])):
                    fail((key, "ref"), "supply a branch name")
            if key in ("step", "repo") and "timeout" in row:
                from .compute_job import seconds_of

                seconds_of(row["timeout"])
            if key == "file":
                if "mode" in row and not re.fullmatch(r"0?[0-7]{3}", row["mode"]):
                    fail((key, "mode"), "use an octal mode such as 0644")
                if ("from" in row) == ("base64" in row):
                    fail((key,), "supply exactly one source, from or base64")
                if "base64" in row:
                    source_file = path
                    try:
                        content = base64.b64decode(row["base64"], validate=True)
                    except ValueError:
                        fail((key, "base64"), "supply the saved input as base64")
                else:
                    try:
                        source_file = path.parent / row["from"]
                        if external_files is not None:
                            resolved = source_file.resolve()
                            if not resolved.is_relative_to(path.parent):
                                external_files.append(redact_text(str(resolved)))
                        with regular(source_file) as stream:
                            content = stream.read()
                    except OSError:
                        fail((key, "from"), "supply a readable file relative to this machine file")
                safe(content.decode("utf8", "replace"), source_file)
                if b"\0" in content:
                    for encoding in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
                        try:
                            decoded = content.decode(encoding)
                        except UnicodeDecodeError:
                            continue
                        safe(decoded, source_file)
                files.append(base64.b64encode(content).decode("ascii"))
    digest = hashlib.sha256(raw)
    for content in files:
        digest.update(hashlib.sha256(content.encode()).digest())
    return dict(source=str(path), sha256=digest.hexdigest(), spec=data, files=files)


def recorded_options(member):
    saved = member.get("machine_spec", {})
    options = {**saved.get("spec", {}).get("machine", {}), **saved.get("overrides", {})}
    if options.get("keep") is True:
        options["keep"] = "until-off"
    # A credential-file path describes the sending PC.
    options.pop("tailscale-credential-file", None)
    if "guest_options" in member:
        guest = member["guest_options"]
        options.update(
            {k.replace("_", "-"): v for k, v in guest.items() if k in ("net", "size", "ram_percent") and v is not None}
        )
        if guest.get("persistent"):
            options["persistent-tailnet"] = True
    elif member.get("class") == "dot_draft":
        options["plain"] = True
    if ttl := member.get("ttl_seconds"):
        options["ttl"] = f"{ttl}s"
    if route := member.get("route_requested"):
        options["route"] = route
    if outputs := member.get("outputs"):
        options["output"] = outputs
    if group := (member.get("group") or {}).get("name"):
        options["group"] = group
    if "direct_tailnet" in member:
        options["direct-tailnet"] = True
    if (keep := member.get("keep")) and not keep.get("off"):
        if keep.get("until") is None:
            options["keep"] = "until-off"
        elif keep.get("set_at") is not None:
            options["keep"] = f"{max(1, round(keep['until'] - keep['set_at']))}s"
    if cfg := (member.get("publication") or {}).get("name"):
        options["configuration"] = cfg
        options.pop("add-configuration", None)
    return options


def differs(saved):
    try:
        path = Path(saved["source"])
        with regular(path) as stream:
            digest = hashlib.file_digest(stream, "sha256")
        for row in saved["spec"].get("file", []):
            if "base64" in row:
                digest.update(hashlib.sha256(row["base64"].encode()).digest())
                continue
            with regular(path.parent / row["from"]) as stream:
                included = hashlib.sha256()
                # Full chunks are multiples of three so only the final chunk has padding.
                while chunk := stream.read(3 * 65536):
                    included.update(base64.b64encode(chunk))
            digest.update(included.digest())
        return digest.hexdigest() != saved["sha256"]
    except (OSError, ValueError):
        return True


def command(manager, args):
    if args.spec_action == "from":
        from .compute_spec_export import export

        return export(manager, args.handle)
    if args.spec_action == "list":
        names = sorted(p.stem for p in named(manager.home, "_").parent.glob("*.toml") if p.is_file())
        return names if args.as_json else "\n".join(names), 0
    if args.spec_action == "check":
        external = []
        saved = load(manager.home, args.source, external_files=external)
        result = dict(source=saved["source"], sha256=saved["sha256"], valid=True)
        message = f"Valid machine file {saved['source']} ({saved['sha256']})"
        if external:
            result["external_files"] = external
            message += "\n" + "\n".join("External input: " + name for name in external)
        return result if args.as_json else message, 0
    from .compute_session import resolve_handle

    row = manager.record(resolve_handle(manager, args.handle)) or {}
    saved = row.get("compute", {}).get("machine_spec")
    if not saved:
        raise ValidationError("This lease has no machine file. Supply one with compute apply --spec FILE.")
    if getattr(args, "file", False):
        import tomli_w

        spec = saved["spec"].copy()
        if "file" in spec:
            spec["file"] = [
                {k: v for k, v in row.items() if k != "from"} | {"base64": content}
                for row, content in zip(spec["file"], saved["files"], strict=True)
            ]
        return tomli_w.dumps(spec), 0
    result = {key: value for key, value in saved.items() if key != "files"}
    if created := row["compute"].get("machine_spec_created"):
        result["created_from"] = {key: value for key, value in created.items() if key != "files"}
    result["differs"] = differs(saved)
    return result if args.as_json else json.dumps(result, indent=2), 0
