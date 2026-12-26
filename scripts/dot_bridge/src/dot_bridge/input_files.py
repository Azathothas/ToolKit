# SPDX-License-Identifier: 0BSD
"""Input files for worker_spawn / worker_send (paths or inline UTF-8 objects).

Path inputs are read locally. Inline objects carry their own content and never access the host.

Reads are confined to the server's result root (the MCP server's working directory or `mcp --result-root`):

* local absolute paths inside a configured root become root-relative attachment keys;
  keys use exact case and forward slashes;
  `..`, empty components, `.git`, reserved and Windows-invalid names are refused (result_files rules);
* no component may be a symlink, junction or other reparse point, and the file must be a regular file;
* at most MAX_INPUT_FILES files, MAX_INPUT_FILE_BYTES each and MAX_INPUT_TOTAL_BYTES in all.

Delivery depends on the worker:

* a managed container gets verified bytes at `/workspace/<relative path>` via an archive or individual
  transfers. On the first turn the container does not exist yet, so the prompt tells the
  worker to wait for `/workspace/.dot-bridge-inputs` (written last, listing the files) before reading them;
* other workers receive inline UTF-8 and validated ordered media. No URI is fetched.
"""

from __future__ import annotations

import base64
import codecs
import hashlib
import os
import stat
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import agent_spec as spec
from .media import MediaBudget, MediaPart
from .result_files import ResultFileError, _is_link, check_relative, checked_root, pinned_parent

READY_MARKER = ".dot-bridge-inputs"
MANAGED_ROOT = "/workspace"


class InputFileError(ResultFileError):
    code = "input_file_refused"


class RestoredAttachment(dict):
    """Embedded retry data with provenance from the local retention journal."""

    def __init__(self, attachment, *, path, source_root):
        super().__init__(attachment, path=path)
        self.source_root = source_root


@dataclass(frozen=True)
class InputFile:
    path: str  # normalised relative path, "/" separated
    data: bytes = field(repr=False)
    mime: str | None = None
    detail: str | None = None
    kind: str | None = None
    source_root: str | None = None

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


def _input_path(raw):
    try:
        parts = check_relative(raw)
    except ResultFileError as exc:
        raise InputFileError(str(exc)) from exc
    if raw != "/".join(parts):
        raise InputFileError("Use forward slashes and the exact relative attachment path.")
    return parts


def check_spellings(names, previous=()):
    """A shared directory or file name has one spelling in a recipient's input namespace."""

    def prefixes(name):
        parts = name.split("/")
        return ("/".join(parts[:i]) for i in range(1, len(parts) + 1))

    known = {prefix.casefold(): prefix for name in previous for prefix in prefixes(name)}
    for name in names:
        for prefix in prefixes(name):
            if known.setdefault(prefix.casefold(), prefix) != prefix:
                raise InputFileError("Attachment path capitalization differs. Use the exact admitted spelling.")


def read_inputs(
    root: Path | tuple[Path, ...] | None, paths: Any, *, field: str = "files", common=(), previous=()
) -> list[InputFile]:
    """Read and check every input file before anything is sent. All or nothing."""
    if paths is None:
        return []
    if not isinstance(paths, list):
        raise InputFileError("files must be a list of paths or {path, content} objects.")
    if len(common) + len(paths) + len(previous) > spec.MAX_INPUT_FILES:
        raise InputFileError(f"{field} exceeds {spec.MAX_INPUT_FILES} items per call. Split the list across calls.")
    try:
        folders = root if isinstance(root, tuple) else ((root,) if root else ())
        roots = tuple(checked_root(Path(p).expanduser().absolute()) for p in folders)
        identities = {folder: folder.lstat() for folder in roots}
    except (OSError, RuntimeError, ResultFileError) as exc:
        raise InputFileError("The input root is unavailable. Check root_index and the client's roots.") from exc
    # Common paths share the destination namespace, other members only share the byte budget.
    out = list(common)
    seen = {item.path.casefold(): (f"files[{i}]", item.path) for i, item in enumerate(common)}
    total = sum(len(item.data) for item in (*common, *previous))
    for index, raw in enumerate(paths):
        location = f"{field}[{index}]"
        mime = detail = kind = source_root = None
        supplied = raw.get("path") if isinstance(raw, dict) else raw
        if isinstance(supplied, str) and "\\" in supplied:
            alias = supplied.replace("\\", "/").casefold()
            if alias in seen:
                origin, path = seen[alias]
                raise InputFileError(
                    f"{location} and {origin} have a duplicate destination {path!r}. Use distinct paths."
                )
        if isinstance(raw, dict) and "content" not in raw:
            parts, data, mime, detail, kind = _embedded(raw, len(out), location)
            if isinstance(raw, RestoredAttachment):
                source_root = raw.source_root
        elif isinstance(raw, dict):
            if raw.keys() != {"path", "content"} or not isinstance(raw["content"], str):
                raise InputFileError("Inline files need exactly path and UTF-8 text content.")
            try:
                parts = check_relative(raw["path"]) if field == "outputs" else _input_path(raw["path"])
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
            if isinstance(raw, str) and (candidate := Path(raw)).is_absolute():
                if ".." in candidate.parts:
                    raise InputFileError("Parent traversal is refused in input paths.")
                for folder in roots:
                    if candidate.is_relative_to(folder):
                        base = folder
                        raw = candidate.relative_to(folder).as_posix()
                        break
                else:
                    raise InputFileError("Absolute input is outside the configured result roots.")
            parts = _input_path(raw)
            data = _read_local(base, parts, identities[base])
            source_root = str(base)
        name = "/".join(parts)
        key = name.casefold()
        if parts[0].casefold() == READY_MARKER:
            raise InputFileError(f"{field}[{index}] uses a reserved name. Retry with another path.")
        for other, (origin, path) in seen.items():
            if key == other or key.startswith(other + "/") or other.startswith(key + "/"):
                conflict = "duplicate destination" if key == other else "file and folder conflict"
                raise InputFileError(
                    f"{location} {name[:80]!r} and {origin} {path[:80]!r} "
                    f"have a {conflict}. Retry worker_spawn or worker_send with distinct paths."
                )
        seen[key] = (location, name)
        if len(data) > spec.MAX_INPUT_FILE_BYTES:
            raise InputFileError(
                f"{field}[{index}] exceeds {spec.MAX_INPUT_FILE_BYTES} bytes per file. Retry with a smaller file."
            )
        total += len(data)
        if total > spec.MAX_INPUT_TOTAL_BYTES:
            raise InputFileError(f"The files exceed {spec.MAX_INPUT_TOTAL_BYTES} bytes. Split them across calls.")
        out.append(InputFile(name, data, mime, detail, kind, source_root))
    if field != "outputs":
        check_spellings(item.path for item in out)
    return out


def _read_local(base: Path, parts: list[str], identity: os.stat_result) -> bytes:
    name = "/".join(parts)
    leaf = parts[-1]
    try:
        with pinned_parent(base, parts[:-1], identity) as parent:
            directory = base
            for part in parts:
                with os.scandir(directory) as entries:
                    if not any(entry.name == part for entry in entries):
                        raise InputFileError(f"{name!r} does not match an exact path under the result root.")
                directory = directory / part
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


def _embedded(raw, index, location):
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
    parts = _input_path(raw.get("path", f"attachment-{index + 1}"))
    try:
        # An empty file has a canonical empty encoding. Keep media validation strict.
        value = source.get(field)
        data = b"" if field in ("data_base64", "blob") and value == "" else decode_base64(value)
    except MediaError as exc:
        location += (".resource." if kind == "resource" else ".") + field
        reason = (
            str(exc)
            if exc.code == "media_too_large"
            else "requires canonical base64. Retry with padded base64 and no whitespace."
        )
        raise MediaError(f"{location} {reason}", code=exc.code, status_code=exc.status_code) from exc
    return parts, data, mime, detail, kind


def read_assignments(roots, tasks, common):
    """Count private files once per call. Only destinations in the same worker can collide."""
    previous = []
    private = {}
    for index, task in enumerate(tasks):
        if own := task.get("files"):
            field = f"assignments[{index}].files"
            combined = read_inputs(roots, own, field=field, common=common, previous=previous)
            private[task["name"]] = combined
            own_files = combined[len(common) :]
            previous.extend(own_files)
            task["files"] = [item.summary() for item in own_files]
    return private


def member_files(files, name):
    return getattr(files, "by_member", {}).get(name, getattr(files, "common", files))


def prepare_batch(common, private, managed, outputs, *, common_only=True):
    """Prepare shared inputs once, then extend each recipient's copy of the budget."""
    if outputs:
        destinations = [{"path": p, "content": ""} for p in outputs]
        outputs = [item.path for item in read_inputs(None, destinations, field="outputs")]
    shared = _prepare_parts(common, managed)
    if not private:
        return shared.plan(common, managed, outputs)

    batch = Transfers(common, outputs=outputs if managed else ())
    batch.text_outputs = () if managed else tuple(outputs)
    batch.common = shared.plan(common, managed, outputs) if common_only else None
    batch.by_member = {}
    for name, items in private.items():
        own = items[len(common) :]
        prepared = _prepare_parts(own, managed, shared, offset=len(common))
        batch.by_member[name] = prepared.plan(items, managed, outputs)
        batch.extend(own)
    return batch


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
    "Retry worker_spawn or worker_send with base64 text in {path, content}. "
    "For raw bytes, call worker_spawn with environment=managed."
)


def prepare_inputs(files, managed, outputs=()):
    return prepare_batch(files, {}, managed, outputs)


@dataclass
class _Prepared:
    budget: MediaBudget
    total: int
    ordered: list[MediaPart]
    images: list[InputFile]
    delivery: bool

    def plan(self, files, managed, outputs):
        plan = Transfers(files, outputs=outputs if managed else (), parts=self.ordered if self.delivery else ())
        plan.text_outputs = () if managed else tuple(outputs)
        plan.images = self.images
        return plan


def _prepare_parts(files, managed, shared=None, *, offset=0):
    from .media import MediaError, normalize_parts, text_part

    # Both source and converted counters are mutable. MediaPart and InputFile are frozen.
    budget = deepcopy(shared.budget) if shared else MediaBudget()
    total = shared.total if shared else 0
    ordered = shared.ordered.copy() if shared else []
    images = shared.images.copy() if shared else []
    delivery = shared.delivery if shared else False
    for index, item in enumerate(files, start=offset):
        mime = (item.mime or "").partition(";")[0].strip().lower()
        # Preserve arbitrary managed files byte for byte. Check declared text before
        # media validation and direct inputs before sniffing them as opaque media.
        if mime.startswith("text/") or (not managed and not item.mime):
            for encoding, markers in _TEXT_BOMS:
                if item.data.startswith(markers):
                    raise InputFileError(
                        f"files[{index}] {item.path!r} starts with a {encoding} byte order mark. "
                        "Retry worker_spawn or worker_send with UTF-8 text."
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
        if any(p.kind == "image" for p in parts):
            images.append(item)
        ordered.extend([text_part(f"Input file: {item.path}"), *parts])
    if total > spec.MAX_INLINE_TOTAL_BYTES:
        raise InputFileError(
            f"Direct text totals {total} UTF-8 bytes. "
            f"Path and inline text share a limit of {spec.MAX_INLINE_TOTAL_BYTES} bytes. "
            "Retry with less text or spawn a managed worker."
        )
    return _Prepared(budget, total, ordered, images, delivery)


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
        from .input_staging import TOTAL_S

        note += (
            f" Before reading inputs, wait up to {TOTAL_S + 30}s for {MANAGED_ROOT}/{READY_MARKER}. "
            f"Use a command timeout of {TOTAL_S + 40}s or repeat shorter waits until then. "
            f"Run: for i in $(seq {int(TOTAL_S + 31) // 2}); do test -s {MANAGED_ROOT}/{READY_MARKER} "
            "&& break; sleep 2; done. If absent or marked FAILED, report it and stop."
        )
    return note


def marker_text(files: list[InputFile], failed: str | None = None) -> bytes:
    if failed:
        return f"FAILED {failed}\n".encode()
    return "".join(f"{f.sha256}  {f.path}\n" for f in files).encode()


def describe(files: list[InputFile], delivery: str) -> dict[str, Any]:
    return {"delivery": delivery, "count": len(files), "bytes": sum(len(f.data) for f in files)}
