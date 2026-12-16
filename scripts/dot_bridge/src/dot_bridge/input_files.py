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
* other workers receive inline UTF-8 and validated ordered media. No URI is fetched.
"""

from __future__ import annotations

import base64
import codecs
import hashlib
import os
import stat
from dataclasses import dataclass, field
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
    data: bytes = field(repr=False)
    mime: str | None = None
    detail: str | None = None
    kind: str | None = None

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
        return {
            "path": self.path,
            "bytes": len(self.data),
            "sha256": self.sha256,
            **{k: v for k, v in (("mime", self.mime), ("detail", self.detail), ("kind", self.kind)) if v is not None},
        }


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


def read_inputs(root: Path | tuple[Path, ...] | None, paths: Any, *, field: str = "files") -> list[InputFile]:
    """Read and check every input file before anything is sent. All or nothing."""
    if paths is None:
        return []
    if not isinstance(paths, list) or not paths:
        raise InputFileError("files must be a non-empty list of paths or {path, content} objects.")
    if len(paths) > spec.MAX_INPUT_FILES:
        raise InputFileError(f"{field} exceeds {spec.MAX_INPUT_FILES} items. Split the list across calls.")
    try:
        folders = root if isinstance(root, tuple) else ((root,) if root else ())
        roots = tuple(checked_root(Path(p).expanduser().absolute()) for p in folders)
        identities = {folder: folder.lstat() for folder in roots}
    except (OSError, RuntimeError, ResultFileError) as exc:
        raise InputFileError("The input root is unavailable. Check root_index and the client's roots.") from exc
    out: list[InputFile] = []
    seen: dict[str, int] = {}
    total = 0
    for index, raw in enumerate(paths):
        mime = detail = kind = None
        if isinstance(raw, dict) and "content" not in raw:
            parts, data, mime, detail, kind = _embedded(raw, index)
        elif isinstance(raw, dict):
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
        if parts[0].casefold() == READY_MARKER:
            raise InputFileError(f"{field}[{index}] uses a reserved name. Retry with another path.")
        for other, previous in seen.items():
            if key == other or key.startswith(other + "/") or other.startswith(key + "/"):
                conflict = "duplicate destination" if key == other else "file and folder conflict"
                raise InputFileError(
                    f"{field}[{index}] {name[:80]!r} and {field}[{previous}] {out[previous].path[:80]!r} "
                    f"have a {conflict}. Retry agent_spawn or agent_send with distinct paths."
                )
        seen[key] = index
        if len(data) > spec.MAX_INPUT_FILE_BYTES:
            raise InputFileError(
                f"{field}[{index}] exceeds {spec.MAX_INPUT_FILE_BYTES} bytes per file. Retry with a smaller file."
            )
        total += len(data)
        if total > spec.MAX_INPUT_TOTAL_BYTES:
            raise InputFileError(f"The files exceed {spec.MAX_INPUT_TOTAL_BYTES} bytes. Split them across calls.")
        out.append(InputFile(name, data, mime, detail, kind))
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
            if not stat.S_ISREG(expected.st_mode) or getattr(expected, "st_nlink", None) != 1:
                raise InputFileError(f"{name!r} must be a single-link regular file.")
            if node.resolve(strict=True) != node:
                raise InputFileError(f"Unexpected path resolution for {name!r}.")
            fd = parent.open_file(leaf)
            with os.fdopen(fd, "rb") as stream:
                parent.verify_file(leaf, fd, expected, single_link=True)
                data = stream.read(spec.MAX_INPUT_FILE_BYTES + 1)
                parent.verify_file(leaf, fd, expected, single_link=True)
                return data
    except InputFileError:
        raise
    except ResultFileError as exc:
        raise InputFileError(str(exc)) from exc
    except FileNotFoundError as exc:
        raise InputFileError(f"{name!r} does not exist under the result root.") from exc
    except (OSError, RuntimeError) as exc:
        raise InputFileError(f"Cannot safely read {name!r}.") from exc


def _embedded(raw, index):
    from .media import MediaError, decode_base64

    kind = raw.get("type")
    detail = raw.get("detail")
    if kind in ("image", "audio"):
        if raw.keys() - {"path", "type", "data", "mimeType", "detail"} or not raw.get("mimeType"):
            raise InputFileError("Expected embedded data and mimeType.")
        source = raw
        field = "data"
    elif kind == "resource":
        source = raw.get("resource")
        if (
            raw.keys() - {"path", "type", "resource", "detail"}
            or not isinstance(source, dict)
            or source.keys() - {"uri", "blob", "mimeType"}
        ):
            raise InputFileError("Only embedded resource blobs are accepted.")
        field = "blob"
    elif "type" not in raw and not raw.keys() - {"path", "data_base64", "mimeType", "detail"} and "path" in raw:
        source = raw
        field = "data_base64"
    else:
        raise InputFileError("Expected path and content or inline binary data.")
    mime = source.get("mimeType")
    if mime is not None and (not isinstance(mime, str) or not mime.strip()):
        raise InputFileError("Invalid MIME type.")
    if detail is not None and detail not in ("auto", "low", "high", "original"):
        raise InputFileError("Invalid image detail.")
    try:
        parts = check_relative(raw.get("path", f"attachment-{index + 1}"))
    except ResultFileError as exc:
        raise InputFileError(str(exc)) from exc
    try:
        # An empty file has a canonical empty encoding. Keep media validation strict.
        value = source.get(field)
        data = b"" if field in ("data_base64", "blob") and value == "" else decode_base64(value)
    except MediaError as exc:
        location = f"files[{index}]." + ("resource." if kind == "resource" else "") + field
        reason = (
            "exceeds the decoded file limit. Retry with a smaller file."
            if exc.code == "media_too_large"
            else "requires canonical base64. Retry with padded base64 and no whitespace."
        )
        raise MediaError(f"{location} {reason}", code=exc.code, status_code=exc.status_code) from exc
    return parts, data, mime, detail, kind


class Transfers(list):
    """Turn-local plan, including pending follow-ups. Never serialize bytes in agent rows."""

    def __init__(self, files=(), *, outputs=(), parts=()):
        super().__init__(files)
        self.outputs = tuple(outputs)
        self.parts = tuple(parts)


# UTF-32 LE shares its first two bytes with UTF-16 LE.
_TEXT_BOMS = (
    ("UTF-32", (codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)),
    ("UTF-16", (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)),
)
_BINARY_OPTIONS = (
    "Retry agent_spawn or agent_send with base64 text in {path, content}. "
    "For raw bytes, call agent_spawn with environment=managed."
)


def prepare_inputs(files, managed, outputs=()):
    from .media import MediaBudget, MediaError, normalize_parts, text_part

    if outputs:
        if not managed:
            raise InputFileError("outputs requires environment=managed.")
        # Same path, collision and marker policy as for staging.
        destinations = [{"path": p, "content": ""} for p in outputs]
        outputs = [item.path for item in read_inputs(None, destinations, field="outputs")]
    budget = MediaBudget()
    total = 0
    ordered = []
    delivery = False
    for index, item in enumerate(files):
        mime = (item.mime or "").partition(";")[0].strip().lower()
        # Preserve arbitrary managed files byte for byte. Check declared text before
        # media validation and direct inputs before sniffing them as opaque media.
        if mime.startswith("text/") or (not managed and not item.mime):
            for encoding, markers in _TEXT_BOMS:
                if item.data.startswith(markers):
                    raise InputFileError(
                        f"files[{index}] {item.path!r} starts with a {encoding} byte order mark. "
                        "Retry agent_spawn or agent_send with UTF-8 text."
                    )
        if (
            (mime == "application/octet-stream" or (not item.data and mime.startswith("text/")))
            and managed
            and not item.detail
            and item.kind not in ("image", "audio")
        ):
            continue
        if item.mime is None and item.detail is None and item.text() is not None and not item.data.startswith(b"%PDF-"):
            if not managed:
                total += len(item.data)
                ordered.append(text_part(inline_block([item])))
            continue
        block = {
            "type": item.kind if item.kind in ("audio", "image") else "input_file",
            "data": base64.b64encode(item.data).decode("ascii"),
        }
        if item.mime is not None:
            block["mimeType"] = item.mime
        if item.detail is not None:
            block["detail"] = item.detail
        try:
            parts = normalize_parts(block, budget=budget)
        except MediaError as exc:
            if exc.code == "unsupported_media" and not item.detail:
                if managed and not item.mime:
                    continue
                if not managed and (not item.mime or mime == "application/octet-stream"):
                    message = (
                        f"Direct workers cannot read files[{index}] {item.path!r}. "
                        "They require UTF-8 text or a supported binary format. "
                    )
                    if item.mime:
                        raise MediaError(message + _BINARY_OPTIONS, code=exc.code) from exc
                    raise InputFileError(message + _BINARY_OPTIONS) from exc
            raise
        if managed:
            continue
        if mime == "text/plain":
            total += len(item.data)
            ordered.append(text_part(inline_block([item])))
            continue
        if any(p.kind == "audio" for p in parts):
            raise MediaError(
                f"Direct workers cannot receive audio in files[{index}]. " + _BINARY_OPTIONS,
                code="unsupported_media",
            )
        delivery = True
        ordered.extend([text_part(f"Input file: {item.path}"), *parts])
    if total > spec.MAX_INLINE_TOTAL_BYTES:
        raise InputFileError(
            f"Direct text totals {total} UTF-8 bytes. "
            f"Path and inline text share a limit of {spec.MAX_INLINE_TOTAL_BYTES} bytes. "
            "Retry with less text or spawn a managed worker."
        )
    return Transfers(files, outputs=outputs, parts=ordered if delivery else ())


def check_inline(files):
    prepare_inputs(files, False)


def with_inputs(prompt, files):
    from .media import text_part

    if not files:
        return prompt
    if parts := getattr(files, "parts", ()):
        return [text_part(prompt), *parts]
    return prompt + "\n\n" + inline_block(files)


def inline_block(files: list[InputFile]) -> str:
    """The prompt section that carries text files to a worker without a container."""
    if not files:
        return ""
    parts = [
        f"Input files from the client follow, each between its FILE and END FILE lines. {spec.NO_FINAL_NEWLINE_NOTE}"
    ]
    for f in files:
        body = f.text() or ""
        end = "=== END FILE ==="
        if body and not body.endswith("\n"):
            # The LF only separates the content from the marker: the marker says it is not part of the file.
            body += "\n"
            end = f"=== END FILE {spec.NO_FINAL_NEWLINE} ==="
        parts.append(f"=== FILE: {f.path} ===\n{body}{end}")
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
