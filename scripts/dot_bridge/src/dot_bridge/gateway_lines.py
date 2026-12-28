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
    """(process ID, words, its CODEX_HOME) for each program of this user. No words: the system does not show them."""
    import psutil

    me = psutil.Process().username()
    for proc in psutil.process_iter():
        try:
            if proc.username() != me:
                continue
        except (psutil.Error, OSError):
            continue
        try:
            words = proc.cmdline()
        except (psutil.Error, OSError):
            words = None
        home = None
        if words and "serve" in words:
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
    """Each option of a start line that this version refuses: option, value when it is a plain label, what to use."""
    from .cli import _build_parser
    from .errors import ValidationError
    from .new_names import TOOL_SETS

    words, found = list(words), []
    for _ in range(8):
        try:
            _build_parser(json_errors=True).parse_args(words)
            break
        except SystemExit:
            break
        except ValidationError as exc:
            issue = exc.details
            option, value = issue.get("argument"), issue.get("rejected_value")
            if option == "--mcp-tool-set" and value in TOOL_SETS:
                new = TOOL_SETS[value]
                found.append(
                    dict(option=option, value=value, use=f"Use --mcp-tool-set {new}, or leave the option out.")
                )
                # Look for the next one behind it.
                words = [
                    new
                    if word == value and before == option
                    else f"{option}={new}"
                    if word == f"{option}={value}"
                    else word
                    for before, word in zip(["", *words], words, strict=False)
                ]
                continue
            if option == "unknown option":
                known = _options()
                named = (w.partition("=")[0] for w in words if w.startswith("--"))
                option = next((name for name in named if name not in known), "an unknown option")
                option, value = option if re.fullmatch(r"--[a-z][a-z-]{1,40}", option) else "an unknown option", None
            elif not str(option).startswith("--"):
                option, value = "an argument", None
            if value == "[redacted]":
                value = None
            found.append(dict(option=option, value=value, use=_advice(issue)))
            break  # The parser stops at the first one that has no known successor.
    return found


def _value(words, option):
    found = None
    for word, after in zip(words, [*words[1:], None], strict=True):
        if word == option:
            found = after
        elif word.startswith(option + "="):
            found = word.partition("=")[2]
    return found


def check(homes=()):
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


def advice(rows):
    """One line for each gateway. It holds the refused option only, never the rest of the start line."""
    lines = []
    for row in rows:
        what = f"The gateway on port {row['port']} ({row['home']}, process {row['pid']})"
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
