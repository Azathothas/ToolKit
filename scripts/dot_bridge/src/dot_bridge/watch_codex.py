# SPDX-License-Identifier: 0BSD
"""Follow codex exec JSONL without dumping tool payloads, session keys or command output."""

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from .errors import ValidationError, redact_text


def _short(value: object, limit: int = 180) -> str:
    if not isinstance(value, str):
        return ""
    # Drop terminal control sequences and join split words before matching credentials.
    value = re.sub(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", value)
    text = redact_text("".join(ch for ch in value if ch.isprintable() or ch.isspace()))
    text = " ".join(text.split())
    text = redact_text(text)
    # Scan each dotted run once. A bounded search catches opaque pieces even before clipping.
    text = re.sub(r"[\w.-]+", lambda m: "<redacted>" if re.search(r"[a-zA-Z0-9_-]{32}", m[0]) else m[0], text)
    return text if len(text) <= limit else text[: limit - 1] + "~"


def _number(value: object) -> str:
    return str(value) if type(value) is int else "?"


def _worker_counts(item: dict) -> str:
    """Use counts only. Worker names, paths and result bodies stay private."""
    result = item.get("result")
    if not isinstance(result, dict):
        return ""
    data = result.get("structuredContent") or result.get("structured_content")
    if not isinstance(data, dict):
        return ""
    agents = data.get("agents")
    if item.get("tool") == "worker_list" and isinstance(agents, list):
        counts = []
        for state in ("queued", "running", "completed", "failed", "stopping"):
            n = sum(isinstance(row, dict) and row.get("status") == state for row in agents)
            if n:
                counts.append(f"{state}={n}")
        return " ".join([f"workers={len(agents)}", *counts])
    if item.get("tool") == "worker_wait":
        return " ".join(f"{key}={len(data[key])}" for key in ("ready", "pending") if isinstance(data.get(key), list))
    usage = data.get("usage")
    if item.get("tool") == "worker_result" and isinstance(usage, dict):
        return "worker_tokens=" + _number(usage.get("total_tokens"))
    return ""


def render(event: dict) -> str | None:
    kind = event.get("type")
    if kind == "turn.completed":
        usage = event.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        counts = [usage.get(key) for key in ("input_tokens", "cached_input_tokens", "output_tokens")]
        net = ""
        if all(type(n) is int and n >= 0 for n in counts) and counts[0] >= counts[1]:
            net = f" excluding_cached_input={counts[0] - counts[1] + counts[2]}"
        return (
            f"DONE input={_number(usage.get('input_tokens'))} cached={_number(usage.get('cached_input_tokens'))} "
            f"output={_number(usage.get('output_tokens'))}{net}"
        )
    if kind in ("turn.failed", "error"):
        error = event.get("error")
        return "ERROR " + _short(error.get("message") if isinstance(error, dict) else event.get("message") or error)
    item = event.get("item")
    if not isinstance(item, dict):
        return None
    what = item.get("type")
    if kind == "item.started" and what == "command_execution":
        # Shell quoting and aliases can hide credentials in arbitrary arguments.
        command = item.get("command")
        label = re.match(r"\s*([a-zA-Z][\w.-]*)(?:\s|$)", command) if isinstance(command, str) else None
        return "$ " + (_short(label[1]) if label else "command")
    if kind != "item.completed":
        return None
    if what in ("agent_message", "reasoning"):
        return f"{what} {_short(item.get('text'), 300)}"
    if what == "command_execution":
        return "exit " + _number(item.get("exit_code"))
    if what == "file_change" and isinstance(item.get("changes"), list):
        files = []
        for change in item["changes"]:
            if isinstance(change, dict) and isinstance(change.get("path"), str):
                name = change["path"].replace("\\", "/").rsplit("/", 1)[-1]
                files.append(f"{_short(change.get('kind'))} {name}")
        return "files " + _short(", ".join(files))
    if what == "todo_list" and isinstance(item.get("items"), list):
        items = item["items"]
        done = sum(isinstance(t, dict) and t.get("completed") is True for t in items)
        return f"plan {done}/{len(items)}"
    if what == "mcp_tool_call":
        return f"MCP {_short(item.get('tool'))} {_short(item.get('status'))} {_worker_counts(item)}".rstrip()
    if what == "web_search":
        return "web search"
    return None


@dataclass
class Stream:
    path: Path
    offset: int = 0
    pending: bytes = b""
    identity: tuple[int, int] | None = None

    def read(self, once: bool):
        try:
            with self.path.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                identity = stat.st_dev, stat.st_ino
                if self.identity != identity or stat.st_size < self.offset:
                    self.offset, self.pending = 0, b""
                self.identity = identity
                stream.seek(self.offset)
                while raw := stream.readline():
                    self.offset = stream.tell()
                    line = self.pending + raw
                    self.pending = b""
                    if not once and not line.endswith(b"\n"):
                        self.pending = line
                        break
                    try:
                        event = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(event, dict) and (message := render(event)):
                        yield message
        except FileNotFoundError:
            if once:
                raise ValidationError(f"Codex log file not found: {self.path}. Check the names of the files.") from None
        except OSError:
            raise ValidationError(f"Cannot read Codex log file: {self.path}.") from None


def watch(files: list[Path], *, once: bool, as_json: bool) -> None:
    streams = [Stream(path.expanduser()) for path in files]
    try:
        while True:
            for index, stream in enumerate(streams, 1):
                label = f"{index}:{_short(stream.path.name, 60)}"
                for line in stream.read(once):
                    print(json.dumps({"source": label, "event": line}) if as_json else f"[{label}] {line}", flush=True)
            if once:
                return
            time.sleep(0.5)
    except KeyboardInterrupt:
        return
