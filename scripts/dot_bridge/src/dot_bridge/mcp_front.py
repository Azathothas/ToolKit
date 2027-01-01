# SPDX-License-Identifier: 0BSD
"""Answer the handshake of a stdio MCP session before the program is loaded.

On a cache miss the ordinary server prepares the listing and serves the entire session.
Later sessions reuse it until a request needs the runtime.

SPDX-License-Identifier: 0BSD
"""

import hashlib
import json
import os
import sys
from pathlib import Path

from .mcp_message import drop_output, refusal
from .registry import process as bridge_env

FOLDER = "mcp-front"
KEPT = 64  # Listings of other folders, options and versions.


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
        if words[1].startswith("-"):
            return None
        home = words[1].strip() or home
        del words[:2]
    if words != ["mcp"] and not (
        len(words) == 3 and words[:2] == ["mcp", "--tool-set"] and words[2] in ("workers", "full", "compute")
    ):
        return None
    if any(bridge_env.get(k) for k in ("MSYSTEM", "DOT_BRIDGE_MSYS_ARGS", "DOT_BRIDGE_WORKSPACE_ROOT")):
        return None
    from .profile_locations import _expand_path, cg_profiles_config_path, default_codex_home

    state = (_expand_path(home) if home and home.strip() else default_codex_home()) / ".dot_bridge"
    if not state.parent.is_dir() or (state.exists() and not state.is_dir()):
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
    if not os.access(state if state.exists() else state.parent, os.W_OK | os.X_OK):
        return None
    if agents.exists() and (
        not os.access(agents, os.W_OK | os.X_OK) or any(entry.name != "team.lock" for entry in agents.iterdir())
    ):
        return None
    return state / FOLDER / (hashlib.sha256(json.dumps(facts).encode("utf-8", "surrogatepass")).hexdigest() + ".json")


def _question(message):
    """What an answer depends on, or None if only the real server can answer."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or "id" not in message or refusal(message):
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

    def fileno(self):
        return self.stream.fileno()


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


def _serve(args, listing=None):
    """Start the stdio dispatcher for the exact default-option forms accepted by _place."""
    from filelock import Timeout
    from . import lock_holder, rpc_log, wire
    from .analytics import client_context
    from .errors import BridgeError, classify_upstream
    from .mcp_stdio import McpDispatcher, run_stdio_server
    from .profiles import resolve_profile

    home = args[1] if args[:1] == ["--codex-home"] else None
    tool_set = args[-1] if args[-2:-1] == ["--tool-set"] else "workers"
    restore = None
    try:
        with client_context("dot_bridge"):
            profile = resolve_profile(codex_home=home, strict_profile_mode=True)
            restore = rpc_log.configure(None, rpc_log.log_path(profile.codex_home))
            wire.bind_home(profile.codex_home)
            root = Path.cwd()
            dispatcher = McpDispatcher(profile, tool_set=tool_set, allowed_file_root=root, result_root=root)
            if listing is not None:
                _prepare_listing(listing, dispatcher)
            return run_stdio_server(dispatcher)
    except (BridgeError, Timeout) as exc:
        error = lock_holder.error(exc) if isinstance(exc, Timeout) else classify_upstream(exc)
        print(f"dot_bridge: {error}", file=sys.stderr, flush=True)
        return 1
    except Exception as exc:
        import subprocess
        from .compute_errors import said

        kind = "" if isinstance(exc, subprocess.SubprocessError) else "unexpected error: "
        print(f"dot_bridge: {kind}{said(exc)}", file=sys.stderr, flush=True)
        return 2
    finally:
        if restore:
            restore()


def _prepare_listing(path, dispatcher):
    """Cache only server-defined requests, before client identity or roots can affect the dispatcher."""
    from .mcp_stdio import SUPPORTED_PROTOCOL_VERSIONS

    messages = [
        {"jsonrpc": "2.0", "method": "initialize", "params": {"protocolVersion": version}}
        for version in (None, *SUPPORTED_PROTOCOL_VERSIONS)
    ]
    messages.append({"jsonrpc": "2.0", "method": "tools/list"})
    answers = {}
    for msg in messages:
        msg["id"] = 0
        reply = dispatcher.handle_message(msg)
        if not reply or "result" not in reply:
            return
        answers[_question(msg)] = reply["result"]
    try:
        _save(path, answers)
    except OSError:
        pass  # The session can run normally without a cache.


def _save(path, known):
    from .fileio import atomic_write_text
    from .profile_paths import make_directory

    # A session whose selected home was removed must not recreate the home.
    make_directory(path.parent.parent, mode=0o700, exist_ok=True)
    atomic_write_text(path, json.dumps({"answers": known, "checksum": _checksum(known)}), private=True)
    cached = (
        p
        for p in path.parent.glob("*.json")
        if len(p.stem) == 64 and all(c in "0123456789abcdef" for c in p.stem) and not p.is_symlink() and p.is_file()
    )
    listings = sorted(cached, key=lambda p: p.stat().st_mtime_ns, reverse=True)
    for old in listings[KEPT:]:
        old.unlink(missing_ok=True)


def quick(args):
    """Run recognized stdio sessions. Return None for command lines that need the general parser."""
    try:
        listing = _place(args)
        known = _read_listing(listing) if listing else None
    except (OSError, ValueError):
        return None
    if listing is None:
        return None
    if not known:
        return _serve(args, listing)
    try:
        os.utime(listing)  # The listings that nobody uses go first.
    except OSError:
        pass
    try:
        closed = _cached_handshake(known)
    except KeyboardInterrupt:
        reason, code = "interrupted", 130
    except (OSError, ValueError) as exc:
        reason, code = type(exc).__name__, 1
    else:
        if closed is None:
            return _serve(args)
        reason, code = closed
    try:
        print(f"MCP server closed: {reason}.", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        drop_output(sys.stderr)
    return code


def _cached_handshake(known):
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
        if len(lines) <= 16 and question is not None and question in known:
            line = (
                json.dumps(
                    dict(jsonrpc="2.0", id=message["id"], result=known[question]),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            )
            try:
                written = sys.stdout.write(line)
                if isinstance(written, int) and written != len(line):
                    raise OSError("Incomplete MCP response write.")
                sys.stdout.flush()
            except (OSError, ValueError) as exc:
                drop_output(sys.stdout)
                return f"standard output failed ({type(exc).__name__})", 1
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
    return "standard input reached EOF", 0
