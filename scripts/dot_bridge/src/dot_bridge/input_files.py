# SPDX-License-Identifier: 0BSD
"""Input files for agent_spawn / agent_send (paths or inline UTF-8 objects).

Path inputs are read locally. Inline objects carry their own content and never access the host.

Reads are confined to the server's result root (the MCP server's working directory or `mcp --result-root`):

* each path is relative to the root (an absolute path is accepted only when it resolves inside the root);
  `..`, empty components, `.git`, reserved and Windows-invalid names are refused (result_files rules);
* no component may be a symlink, junction or other reparse point, and the file must be a regular file;
* at most MAX_INPUT_FILES files, MAX_INPUT_FILE_BYTES each and MAX_INPUT_TOTAL_BYTES in all.

Delivery depends on the worker:

* a managed container gets each file written to `/workspace/<relative path>` through EnvironmentService
  WriteFile (binary is fine). On the first turn the container does not exist yet, so the prompt tells the
  worker to wait for `/workspace/.dot-bridge-inputs` (written last, listing the files) before reading them;
* every other worker (a fork without a container, or backend=codex) is text-only: UTF-8 text files are
  inlined into the prompt up to MAX_INLINE_TOTAL_BYTES in all; a binary file is refused with
  `input_file_refused` (inlining it would be lossy and expensive).
"""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import agent_spec as spec
from .result_files import ResultFileError, _is_link, check_relative, checked_root, pinned_parent

READY_MARKER = ".dot-bridge-inputs"
MANAGED_ROOT = "/workspace"


class InputFileError(ResultFileError):
    code = "input_file_refused"


@dataclass(frozen=True)
class InputFile:
    path: str  # normalised relative path, "/" separated
    data: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    def text(self) -> str | None:
        """The UTF-8 text, or None for binary content (a NUL byte or invalid UTF-8)."""
        if b"\x00" in self.data:
            return None
        try:
            return self.data.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def summary(self) -> dict[str, Any]:
        return {"path": self.path, "bytes": len(self.data), "sha256": self.sha256}


def _relative(root: Path, raw: Any) -> list[str]:
    if not isinstance(raw, str) or not raw.strip():
        raise InputFileError("Each input file must be a non-empty path.")
    candidate = Path(raw)
    if candidate.is_absolute():
        # An absolute path is accepted only inside the root (lexically: links are checked below).
        try:
            rel = os.path.relpath(os.path.normpath(str(candidate)), str(root))
        except ValueError as exc:  # another drive on Windows
            raise InputFileError(f"{raw[:80]!r} is outside the result root.") from exc
        if rel == os.curdir or rel.startswith(os.pardir):
            raise InputFileError(f"{raw[:80]!r} is outside the result root.")
        raw = rel
    try:
        return check_relative(raw)
    except ResultFileError as exc:
        raise InputFileError(str(exc)) from exc


def read_inputs(root: Path | tuple[Path, ...] | None, paths: Any) -> list[InputFile]:
    """Read and check every input file before anything is sent. All or nothing."""
    if paths is None:
        return []
    if not isinstance(paths, list) or not paths:
        raise InputFileError("files must be a non-empty list of paths or {path, content} objects.")
    if len(paths) > spec.MAX_INPUT_FILES:
        raise InputFileError(f"At most {spec.MAX_INPUT_FILES} input files per call.")
    try:
        folders = root if isinstance(root, tuple) else ((root,) if root else ())
        roots = tuple(checked_root(Path(p).expanduser().absolute()) for p in folders)
        identities = {folder: folder.lstat() for folder in roots}
    except (OSError, RuntimeError, ResultFileError) as exc:
        raise InputFileError("The result root does not exist.") from exc
    out: list[InputFile] = []
    seen: set[str] = set()
    total = 0
    for raw in paths:
        if isinstance(raw, dict):
            if raw.keys() != {"path", "content"} or not isinstance(raw["content"], str):
                raise InputFileError("Inline files need exactly path and UTF-8 text content.")
            try:
                parts = check_relative(raw["path"])
                data = raw["content"].encode("utf-8")
            except ResultFileError as exc:
                raise InputFileError(str(exc)) from exc
            except UnicodeEncodeError as exc:
                raise InputFileError("Invalid UTF-8 content.") from exc
            if b"\0" in data:
                raise InputFileError("Inline content must be text without NUL bytes.")
        else:
            if not roots:
                raise InputFileError("Input paths are disabled on this server (no result root). Send {path, content}.")
            base = roots[0]
            if isinstance(raw, str) and Path(raw).is_absolute():
                candidate = Path(raw)
                if ".." in candidate.parts:
                    raise InputFileError("Parent traversal is refused. Use a path relative to the result root.")
                base = next((folder for folder in roots if candidate.is_relative_to(folder)), base)
            parts = _relative(base, raw)
            data = _read_local(base, parts, identities[base])
        name = "/".join(parts)
        key = name.casefold()
        if parts[0].casefold() == READY_MARKER or key in seen:
            raise InputFileError(f"{name!r} is reserved or listed twice.")
        if any(key.startswith(other + "/") or other.startswith(key + "/") for other in seen):
            raise InputFileError("An input path names both a file and a folder.")
        seen.add(key)
        if len(data) > spec.MAX_INPUT_FILE_BYTES:
            raise InputFileError(f"{name!r} exceeds the cap of {spec.MAX_INPUT_FILE_BYTES} bytes per file.")
        total += len(data)
        if total > spec.MAX_INPUT_TOTAL_BYTES:
            raise InputFileError(f"The input files exceed {spec.MAX_INPUT_TOTAL_BYTES} bytes in all.")
        out.append(InputFile(name, data))
    return out


def _read_local(base: Path, parts: list[str], identity: os.stat_result) -> bytes:
    name = "/".join(parts)
    leaf = parts[-1]
    try:
        with pinned_parent(base, parts[:-1], identity) as parent:
            node = parent.path / leaf
            expected = node.lstat()
            if _is_link(expected):
                raise InputFileError(f"Links are refused: {name!r}.")
            if not stat.S_ISREG(expected.st_mode):
                raise InputFileError(f"{name!r} is not a regular file.")
            if node.resolve(strict=True) != node:
                raise InputFileError(f"Unexpected path resolution for {name!r}.")
            fd = parent.open_file(leaf)
            with os.fdopen(fd, "rb") as stream:
                parent.verify_file(leaf, fd, expected)
                data = stream.read(spec.MAX_INPUT_FILE_BYTES + 1)
                parent.verify_file(leaf, fd, expected)
                return data
    except InputFileError:
        raise
    except ResultFileError as exc:
        raise InputFileError(str(exc)) from exc
    except FileNotFoundError as exc:
        raise InputFileError(f"{name!r} does not exist under the result root.") from exc
    except (OSError, RuntimeError) as exc:
        raise InputFileError(f"Cannot safely read {name!r}.") from exc


def check_inline(files: list[InputFile]) -> None:
    """Workers without a container take text only, within the inline cap."""
    total = 0
    for f in files:
        if f.text() is None:
            raise InputFileError(
                f"{f.path!r} is binary. A worker without a container gets files inlined as text; use "
                "environment=managed for binary input, or leave the file out."
            )
        total += len(f.data)
    if total > spec.MAX_INLINE_TOTAL_BYTES:
        raise InputFileError(
            f"The input files total {total} bytes; a worker without a container takes at most "
            f"{spec.MAX_INLINE_TOTAL_BYTES} bytes inlined. Use environment=managed for larger input."
        )


def inline_block(files: list[InputFile]) -> str:
    """The prompt section that carries text files to a worker without a container."""
    if not files:
        return ""
    parts = ["Input files from the client follow, each between its FILE and END FILE lines."]
    for f in files:
        body = f.text() or ""
        if body and not body.endswith("\n"):
            body += "\n"
        parts.append(f"=== FILE: {f.path} ===\n{body}=== END FILE ===")
    return "\n\n".join(parts)


def managed_note(files: list[InputFile], *, first_turn: bool) -> str:
    """The prompt note for a managed worker: where its input files are (and, on the first turn, to wait
    for them: the container is created by the turn, so the files land a moment after it starts)."""
    if not files:
        return ""
    names = ", ".join(f"{MANAGED_ROOT}/{f.path}" for f in files[:40])
    note = f"Input files from the client: {names}."
    if first_turn:
        note += (
            f" They are being copied into the container now: before you read any of them, wait until "
            f"{MANAGED_ROOT}/{READY_MARKER} exists (for example: for i in $(seq 120); do test -f "
            f"{MANAGED_ROOT}/{READY_MARKER} && break; sleep 2; done). If that file says FAILED, report it and "
            "stop."
        )
    return note


def marker_text(files: list[InputFile], failed: str | None = None) -> bytes:
    if failed:
        return f"FAILED {failed}\n".encode()
    return "".join(f"{f.sha256}  {f.path}\n" for f in files).encode()


def describe(files: list[InputFile], delivery: str) -> dict[str, Any]:
    return {"delivery": delivery, "count": len(files), "bytes": sum(len(f.data) for f in files)}
