# SPDX-License-Identifier: 0BSD
"""Answer the handshake of a stdio MCP session before the program is loaded.

Most sessions start their MCP servers and never call them. The listing depends only on the program, its command line
and its settings, so a server that ran before left it on disk. With such a listing this stage answers by itself. The
first message that it cannot answer goes to the real server in the same process, after the messages before it.

SPDX-License-Identifier: 0BSD
"""

import hashlib
import json
import os
import sys
from pathlib import Path

from .registry import process as bridge_env

FOLDER = "mcp-front"
KEPT = 64  # Listings of other folders, options and versions.
_store = None


def _stamp(path):
    try:
        found = os.stat(path)
        return found.st_size, found.st_mtime_ns, found.st_ctime_ns, found.st_mode, found.st_ino
    except OSError:
        return None


def _place(args):
    """The file for exactly this command line, folder, program and environment. None without a state folder."""
    # Other spellings can emit compatibility warnings. Let the normal parser handle them.
    words = list(args)
    home = bridge_env.get("CODEX_HOME")
    if words[:1] == ["--codex-home"] and len(words) >= 2:
        home = words[1]
        del words[:2]
    if words != ["mcp"] and not (len(words) == 3 and words[:2] == ["mcp", "--tool-set"]):
        return None
    if any(bridge_env.get(k) for k in ("MSYSTEM", "DOT_BRIDGE_MSYS_ARGS", "DOT_BRIDGE_WORKSPACE_ROOT")):
        return None
    from .profiles import cg_profiles_config_path

    state = Path(os.path.expandvars(home) if home else Path.home() / ".codex").expanduser().resolve() / ".dot_bridge"
    if not state.is_dir():
        return None
    package = Path(__file__).parent
    with os.scandir(package) as entries:
        program = sorted((e.name, _stamp(e.path)) for e in entries if e.name.endswith((".py", ".json")))
    settings = {k: v for k, v in bridge_env.copy().items() if k.startswith(("DOT_BRIDGE_", "CG_PROFILE", "CODEX_HOME"))}
    config = cg_profiles_config_path()
    facts = [str(package), sys.version, program, args, os.getcwd(), sorted(settings.items())]
    facts += [str(config), _stamp(config), _stamp(state.parent / "config.toml")]
    agents = state / "agents"
    # Existing agent state needs the normal startup sweep of leases and retained inputs.
    if not os.access(state, os.W_OK | os.X_OK):
        return None
    if agents.exists() and (
        not os.access(agents, os.W_OK | os.X_OK) or any(entry.name != "team.lock" for entry in agents.iterdir())
    ):
        return None
    return state / FOLDER / (hashlib.sha256(json.dumps(facts).encode("utf-8", "surrogatepass")).hexdigest() + ".json")


def _question(message):
    """What an answer depends on, or None if only the real server can answer."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or "id" not in message:
        return None
    method, params = message.get("method"), message.get("params")
    if params is not None and not isinstance(params, dict):
        return None
    if method == "initialize":
        caps = (params or {}).get("capabilities")
        if isinstance(caps, dict) and isinstance(caps.get("roots"), dict):
            return None
        return json.dumps([method, (params or {}).get("protocolVersion")])
    return json.dumps([method]) if method == "tools/list" else None


class _Input:
    """The messages that this stage read, and then the rest of the stream."""

    def __init__(self, lines, stream):
        self.lines, self.stream = lines, stream

    def __iter__(self):
        yield from self.lines
        self.lines = []
        yield from self.stream


class _Output:
    """Drops the answers that the client has already. The real server writes one whole message at a time."""

    def __init__(self, answered, stream):
        self.answered, self.stream = answered, stream

    def write(self, line):
        if self.answered:
            message = json.loads(line)
            if "method" not in message and (key := json.dumps(message.get("id"))) in self.answered:
                self.answered.remove(key)
                return len(line)
        return self.stream.write(line)

    def flush(self):
        self.stream.flush()


def _checksum(answers):
    return hashlib.sha256(json.dumps(answers, separators=(",", ":")).encode("ascii")).hexdigest()


def _read_listing(path):
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(saved, dict) and isinstance(answers := saved.get("answers"), dict):
            if saved.get("checksum") == _checksum(answers):
                return answers
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def quick(args):
    """The exit code of a session without a call. None: the caller starts the real server, which goes on from here."""
    global _store
    try:
        _store = _place(args)
        known = _read_listing(_store) if _store else None
    except (OSError, ValueError):
        known = None
    if not known:
        return None
    try:
        os.utime(_store)  # The listings that nobody uses go first.
    except OSError:
        pass
    sys.stdout.reconfigure(newline="\n")
    lines, answered = [], []
    for line in sys.stdin:
        if not line.strip():
            continue
        lines.append(line)
        try:
            message = json.loads(line) if line.strip() else {"method": "notifications/none"}
        except ValueError:
            message = None
        question = _question(message)
        if len(lines) <= 16 and question in known:
            sys.stdout.write(
                json.dumps(
                    dict(jsonrpc="2.0", id=message["id"], result=known[question]),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            )
            sys.stdout.flush()
            answered.append(json.dumps(message["id"]))
        elif not (
            len(lines) <= 16
            and isinstance(message, dict)
            and message.get("jsonrpc") == "2.0"
            and "id" not in message
            and str(message.get("method")).startswith("notifications/")
        ):
            sys.stdin, sys.stdout = _Input(lines, sys.stdin), _Output(answered, sys.stdout)
            return None
    return 0


def remember(message, reply):
    """The real server keeps its answer for the next session with the same command line."""
    question = _question(message)
    if _store is None or question is None or not isinstance(reply, dict) or "result" not in reply:
        return
    from .fileio import atomic_write_text

    try:
        known = _read_listing(_store)
        if known.get(question) == reply["result"]:
            return
        _store.parent.mkdir(exist_ok=True)
        known[question] = reply["result"]
        atomic_write_text(_store, json.dumps({"answers": known, "checksum": _checksum(known)}), private=True)
        listings = sorted(_store.parent.glob("*.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for old in listings[KEPT:]:
            old.unlink(missing_ok=True)
    except OSError:
        pass  # The next session loads the program, as this one did.
