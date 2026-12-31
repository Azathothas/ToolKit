# SPDX-License-Identifier: 0BSD
"""Look at the start lines of running `dot_bridge serve` gateways with the parser of this version.

A gateway runs on after an update, also when its start line has an option that the new version refuses. Without this
look nobody knows it before the gateway ends, perhaps weeks later. Nothing is started, stopped or changed. A managed
gateway is not in question: `gateway start` makes its line anew from the saved settings.
"""

import argparse
import json
import re
from pathlib import Path

from .fileio import read_shared

NAMES = ("dot_bridge", "dot-bridge")


def processes():
    """(process ID, words, its CODEX_HOME) for possible foreground servers of this user. No words: the system does not show them."""
    import psutil

    me = psutil.Process().username()
    for proc in psutil.process_iter():
        try:
            words = proc.cmdline()
        except (psutil.Error, OSError):
            words = None
        if words and "serve" not in words:
            continue
        try:
            if proc.username() != me:
                continue
        except (psutil.Error, OSError):
            continue
        home = None
        if words:
            try:
                home = (proc.as_dict(["environ"])["environ"] or {}).get("CODEX_HOME")
            except (psutil.Error, OSError):
                pass
        yield proc.pid, words, home


def serve_words(words):
    """The arguments of this command line for `dot_bridge`, or None when it runs no gateway in the foreground."""
    from .cli import _make_global_parent

    if not words or "serve" not in words:
        return None
    # Launchers call each other, so the name can stand there more than once: launcher, module, public path.
    starts = [i for i, word in enumerate(words[: words.index("serve")]) if Path(word).stem.lower() in NAMES]
    if not starts:
        return None
    rest = words[starts[-1] + 1 :]
    parser = _make_global_parent(suppress_defaults=True)
    parser.allow_abbrev = False
    parser.exit_on_error = False
    parser.add_argument("remaining", nargs=argparse.REMAINDER)
    try:
        parsed, _ = parser.parse_known_args(rest)
    except (argparse.ArgumentError, SystemExit):
        return None
    return rest if parsed.remaining[:1] == ["serve"] else None


def _advice(issue):
    """The right form of a refused option, without any value of the user."""
    expected = issue.get("expected")
    if isinstance(expected, dict) and expected.get("choices"):
        return "Use one of " + ", ".join(map(str, expected["choices"])) + "."
    if isinstance(expected, dict) and expected.get("type"):
        return f"It needs a value of the type {expected['type']}."
    return "Leave it out. See dot_bridge serve --help."


def _options():
    """Every option that `serve` of this version knows."""
    from .cli import _build_parser

    parser = _build_parser(json_errors=True)
    known = set(parser._option_string_actions)
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            known.update(action.choices["serve"]._option_string_actions)
    return known


def refused(words):
    """The option of a start line that this version refuses: option, value when it is a plain label, what to use.

    The parser stops at the first one. It takes the names of earlier releases (new_names.py)."""
    from .cli import _build_parser
    from .errors import ValidationError

    try:
        _build_parser(json_errors=True).parse_args(list(words))
        return []
    except SystemExit:
        return []
    except ValidationError as exc:
        issue = exc.details
    option, value = issue.get("argument"), issue.get("rejected_value")
    if option == "unknown option":
        known = _options()
        named = (w.partition("=")[0] for w in words if w.startswith("--"))
        option = next((name for name in named if name not in known), "an unknown option")
        option, value = option if re.fullmatch(r"--[a-z][a-z-]{1,40}", option) else "an unknown option", None
    elif not str(option).startswith("--"):
        option, value = "an argument", None
    return [dict(option=option, value=None if value == "[redacted]" else value, use=_advice(issue))]


def _value(words, option):
    found = None
    for word, after in zip(words, [*words[1:], None], strict=True):
        if word == option:
            found = after
        elif word.startswith(option + "="):
            found = word.partition("=")[2]
    return found


def check(homes=()):
    """Doctor checks start lines and the versions still listening in the requested homes."""
    from . import __version__
    from .status import gateway_lease_active

    homes = list(map(Path, homes))
    rows = start_lines(homes)
    managed = {}
    for home in homes:
        root = home / ".dot_bridge"
        managed[str(home)] = {}
        try:
            if (root / "managed.json").is_file() and gateway_lease_active(root):
                record = json.loads(read_shared(root / "managed.json"))
                managed[str(home)] = dict(
                    port=record["port"], pid=record["pid"], running_version=record["code_version"]
                )
        except (OSError, ValueError, TypeError, KeyError):
            continue
    foreground = foreground_versions(homes, managed, __version__)
    return rows + older_gateways(managed, foreground, __version__)


def older_gateways(managed, foreground, version):
    """Use only recorded identities. Restart through the supervisor without exposing start arguments."""
    from .updater import command_line

    found = []
    for row in [*foreground, *(dict(row, home=home) for home, row in managed.items())]:
        running, port, pid = row.get("running_version"), row.get("port"), row.get("pid")
        if not isinstance(running, str) or not running or running.partition("+")[0] == version:
            continue
        if type(port) is not int or not 0 < port < 65536 or type(pid) is not int or pid <= 0:
            continue
        home = row["home"]
        restart = command_line(["dot_bridge", "--codex-home", home, "gateway", "restart", "--graceful", "--port", port])
        found.append(
            dict(
                state="different version",
                home=home,
                port=port,
                pid=pid,
                running_version=running,
                target_version=version,
                restart=restart,
            )
        )
    return found


def start_lines(homes=()):
    """The running gateways that would not start again with this version, and those that could not be checked."""
    from .http_server import DEFAULT_BIND_PORT
    from .profiles import default_codex_home

    seen, hidden, rows = set(), set(), {}
    for pid, words, home in processes():
        if words is None or not words:
            hidden.add(pid)
            continue
        line = serve_words(words)
        if line is None:
            continue
        seen.add(pid)
        port = _value(line, "--port") or str(DEFAULT_BIND_PORT)
        port = int(port) if re.fullmatch(r"\d{1,5}", port) else None
        profile = _value(line, "--profile")
        where = f"profile {profile}" if profile else _value(line, "--codex-home") or home or str(default_codex_home())
        if options := refused(line):
            # A launcher and the interpreter below it have the same line. The highest number is the interpreter mostly.
            rows[where, port] = dict(state="would be refused", port=port, home=where, pid=pid, options=options)
    for home in homes:
        for path in sorted((Path(home) / ".dot_bridge").glob("serve-*.json")):
            port = path.stem.removeprefix("serve-")
            try:
                pid = json.loads(read_shared(path))["pid"]
            except (OSError, ValueError, KeyError, TypeError):
                pid = None
            if not port.isdigit() or pid in seen or (pid is not None and pid not in hidden):
                continue
            from .gateway import _listener_pid

            # A killed server leaves its record, so something must listen there.
            listener = _listener_pid(int(port))
            if listener and listener not in seen and (pid is None or pid == listener):
                rows[str(home), int(port)] = dict(state="not checked", port=int(port), home=str(home), pid=listener)
    return list(rows.values())


def foreground_versions(homes, managed, version):
    """Describe the foreground gateways of these profiles, including compatible start lines."""
    import psutil

    found = []
    for home in homes:
        for path in sorted((home / ".dot_bridge").glob("serve-*.json")):
            try:
                port = int(path.stem.removeprefix("serve-"))
                if managed[str(home)].get("port") == port:
                    continue
                record = json.loads(read_shared(path))
                pid = record["pid"]
                if type(pid) is not int or pid <= 0:
                    continue
                connections = psutil.Process(pid).net_connections(kind="tcp")
                if not any(c.status == psutil.CONN_LISTEN and c.laddr.port == port for c in connections):
                    continue
                found.append(
                    dict(
                        home=str(home),
                        port=port,
                        pid=pid,
                        running_version=record.get("version"),
                        update_action="keep_running",
                        target_version=version,
                    )
                )
            except (OSError, ValueError, KeyError, TypeError, psutil.Error):
                continue  # A server can exit between recording its port and checking its listener.
    return found


def advice(rows):
    """One line for each gateway. It holds the refused option only, never the rest of the start line."""
    lines = []
    for row in rows:
        what = f"The gateway on port {row['port']} ({row['home']}, process {row['pid']})"
        if row["state"] == "different version":
            version = row["running_version"].partition("+")[0]
            lines.append(f"{what} still runs {version}. To load {row['target_version']}, run {row['restart']}")
            continue
        if row["state"] == "not checked":
            lines.append(
                f"{what} is not checked: its start line cannot be read. Compare it with dot_bridge serve --help."
            )
            continue
        for item in row["options"]:
            shown = f"{item['option']} {item['value']}" if item["value"] else item["option"]
            lines.append(
                f"{what} runs, but this version refuses its start line: {shown}. {item['use']} "
                "Correct the script or service that starts it before its next start."
            )
    return lines
