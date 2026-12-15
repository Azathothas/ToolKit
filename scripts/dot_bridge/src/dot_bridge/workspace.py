# SPDX-License-Identifier: 0BSD
# dot_bridge/workspace.py
import heapq
import os
import stat
import tempfile
from pathlib import Path

from .fileio import atomic_replace
from .registry import process as bridge_env
from .workspace_path import checked_path

__all__ = ["workspace_tools"]

_MAX_BYTES = 256 * 1024
_MAX_ENTRIES = 256
_MAX_MATCHES = 50
_MAX_SNIPPET = 200


def _spec(name, description, *required):
    properties = {key: {"type": "string"} for key in required}
    if name == "workspace_list":
        properties["path"] = {"type": "string", "default": "."}
        properties["after"] = {"type": "string"}
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
    }


def _entries(root: Path, folder: Path, after: str):
    prefix = folder.relative_to(root)
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.name <= after:
                continue
            try:
                entry.name.encode("utf-8")
                checked_path(
                    root,
                    (prefix / entry.name).as_posix(),
                    directory=entry.is_dir(follow_symlinks=False),
                )
            except Exception:
                continue
            yield entry.name


def _read(root: Path, path: str) -> tuple[Path, str]:
    target = checked_path(root, path)
    with target.open("rb") as stream:
        data = stream.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError("File exceeds 256 KiB")
    return target, data.decode("utf-8")


def _search(text: str, query: str) -> dict:
    if not query:
        raise ValueError("query must not be empty")
    matches = []
    for number, line in enumerate(text.splitlines(), start=1):
        index = line.find(query)
        if index < 0:
            continue
        if len(matches) == _MAX_MATCHES:
            return {"matches": matches, "truncated": True}
        context = max(0, (_MAX_SNIPPET - len(query)) // 2)
        start = max(0, min(index - context, len(line) - _MAX_SNIPPET))
        matches.append({"line": number, "snippet": line[start : start + _MAX_SNIPPET]})
    return {"matches": matches, "truncated": False}


def _write(target: Path, text: str):
    if len(text) > _MAX_BYTES:
        raise ValueError("Text exceeds 256 KiB")
    data = text.encode("utf-8")
    if len(data) > _MAX_BYTES:
        raise ValueError("Text exceeds 256 KiB")

    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        mode = None

    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".workspace-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        if mode is not None:
            os.chmod(tmp, mode)
        atomic_replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def workspace_tools(root: Path, writable: bool):
    if type(writable) is not bool:
        raise TypeError("writable must be a boolean")
    root = checked_path(root, ".", directory=True)
    exec_enabled = writable and bridge_env.get("DOT_BRIDGE_PODMAN") == "1"

    specs = [
        _spec(
            "workspace_list",
            f"List up to {_MAX_ENTRIES} names in a workspace directory. "
            "The optional string after limits results to names lexicographically "
            "greater than its value, which need not be an existing name.",
        ),
        _spec(
            "workspace_read",
            "Read a UTF-8 workspace file up to 256 KiB.",
            "path",
        ),
        _spec(
            "workspace_search",
            "Find a nonempty literal in lines of one UTF-8 file up to 256 KiB. "
            f"Return up to {_MAX_MATCHES} matching lines with 1-based line numbers "
            f"and snippets of up to {_MAX_SNIPPET} characters.",
            "path",
            "query",
        ),
    ]
    if writable:
        specs.append(
            _spec(
                "workspace_write",
                "Create or atomically replace a UTF-8 file up to 256 KiB.",
                "path",
                "text",
            )
        )
        specs.append(
            _spec(
                "workspace_replace",
                "Atomically replace a nonempty literal that occurs exactly once in a UTF-8 file up to 256 KiB.",
                "path",
                "old",
                "new",
            )
        )
    if exec_enabled:
        specs.append(
            _spec(
                "workspace_exec",
                "Run a command in the Podman workspace.",
                "command",
            )
        )

    def handler(name: str, args: dict) -> dict:
        if not isinstance(args, dict) or not all(isinstance(value, str) for value in args.values()):
            raise TypeError("Expected an object with string arguments")

        if name == "workspace_list" and args.keys() <= {"path", "after"}:
            folder = checked_path(root, args.get("path", "."), directory=True)
            entries = _entries(root, folder, args.get("after", ""))
            return {"entries": heapq.nsmallest(_MAX_ENTRIES, entries)}

        if name == "workspace_read" and args.keys() == {"path"}:
            _, text = _read(root, args["path"])
            return {"text": text}

        if name == "workspace_search" and args.keys() == {"path", "query"}:
            _, text = _read(root, args["path"])
            return _search(text, args["query"])

        if writable and name == "workspace_write" and args.keys() == {"path", "text"}:
            target = checked_path(root, args["path"], create=True)
            _write(target, args["text"])
            return {"ok": True}

        if writable and name == "workspace_replace" and args.keys() == {"path", "old", "new"}:
            old = args["old"]
            if not old:
                raise ValueError("old must not be empty")
            target, text = _read(root, args["path"])
            index = text.find(old)
            if index < 0 or text.find(old, index + 1) >= 0:
                raise ValueError("old must match exactly once")
            _write(target, text[:index] + args["new"] + text[index + len(old) :])
            return {"ok": True}

        if exec_enabled and name == "workspace_exec" and args.keys() == {"command"}:
            from .workspace_exec import execute

            return execute(root, args["command"])

        raise ValueError("Unknown tool or invalid arguments")

    return specs, handler
