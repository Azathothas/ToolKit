# SPDX-License-Identifier: 0BSD
"""Opaque, server-local file handles scoped to a verified principal and account."""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .media import MAX_FILE_BYTES, MediaError, binary_part, too_large

TTL_SECONDS = 3600
MAX_STORE_BYTES = 128 << 20
MAX_FILES = 256
MAX_UPLOAD_BYTES = MAX_FILE_BYTES + (32 << 10)
_INPUT_PURPOSES = ("user_data", "vision")
_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "audio/wav": "wav",
    "audio/mpeg": "mp3",
    "application/pdf": "pdf",
    "text/plain": "txt",
    "video/mp4": "mp4",
    "video/webm": "webm",
}


def _missing():
    return MediaError("File not found.", code="file_not_found", status_code=404)


def _unauthenticated():
    return MediaError("File access requires authentication.", code="file_auth_required", status_code=401)


@dataclass(frozen=True, slots=True)
class Artifact:
    id: str
    mime: str
    data: bytes = field(repr=False)
    sha256: str
    purpose: str
    created_at: int
    expires_at: int

    @property
    def size(self):
        return len(self.data)

    def metadata(self) -> dict:
        return {
            "object": "file",
            "id": self.id,
            "bytes": self.size,
            "mime_type": self.mime,
            "sha256": self.sha256,
            "filename": f"attachment.{_EXTENSIONS[self.mime]}",
            "purpose": self.purpose,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }


class ArtifactStore:
    """One lock linearizes publication, lookup, expiry and deletion. Never decode under the lock."""

    def __init__(self, *, ttl: int = TTL_SECONDS, clock: Callable[[], float] = time.time):
        if type(ttl) is not int or not 1 <= ttl <= TTL_SECONDS:
            raise ValueError("Invalid file lifetime.")
        self._ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[tuple[str, str], Artifact]] = {}
        self._timer: threading.Timer | None = None
        self._closed = False

    def scope(self, principal: str, account: str) -> FileScope:
        if (
            not isinstance(principal, str)
            or not principal.strip()
            or principal == "loopback-anon"
            or not isinstance(account, str)
            or not account.strip()
        ):
            raise _unauthenticated()
        return FileScope(self, (principal, account))

    def _purge(self):
        now = self._clock()
        self._entries = {k: v for k, v in self._entries.items() if v[1].expires_at > now}
        if not self._entries and self._timer:
            self._timer.cancel()
            self._timer = None
        return now

    def _schedule(self, now):
        if self._timer is None and self._entries:
            delay = min(v[1].expires_at for v in self._entries.values()) - now
            self._timer = threading.Timer(max(0.05, delay), self._expire)
            self._timer.daemon = True
            self._timer.start()

    def _expire(self):
        with self._lock:
            if self._timer is threading.current_thread():
                self._timer = None
                self._schedule(self._purge())

    def close(self):
        with self._lock:
            self._closed = True
            self._entries.clear()
            self._purge()

    def _put(self, owner, part, purpose):
        with self._lock:
            now = self._purge()
            if self._closed:
                raise _missing()
            if (
                len(self._entries) >= MAX_FILES
                or sum(v[1].size for v in self._entries.values()) + part.size > MAX_STORE_BYTES
            ):
                raise MediaError(
                    "File storage full. Delete unused files or retry after expiry.",
                    code="file_store_full",
                    status_code=429,
                )
            key = "file-" + secrets.token_urlsafe(24)
            while key in self._entries:
                key = "file-" + secrets.token_urlsafe(24)
            item = Artifact(key, part.mime, part.data, part.sha256, purpose, int(now), int(now) + self._ttl)
            self._entries[key] = (owner, item)
            self._schedule(now)
            return item

    def account_for(self, principal: str, file_id: str) -> str:
        """Resolve the owning account once without searching member clients."""
        with self._lock:
            self._purge()
            entry = self._entries.get(file_id) if isinstance(file_id, str) else None
            if not entry or entry[0][0] != principal:
                raise _missing()
            return entry[0][1]

    def _lookup(self, owner, file_id, purposes=None, *, delete=False):
        if not isinstance(file_id, str) or not re.fullmatch(r"file-[A-Za-z0-9_-]{32}", file_id):
            raise _missing()
        with self._lock:
            self._purge()
            entry = self._entries.get(file_id)
            if entry is None or entry[0] != owner or (purposes is not None and entry[1].purpose not in purposes):
                raise _missing()
            if delete:
                del self._entries[file_id]
                self._purge()
            return entry[1]


@dataclass(frozen=True, slots=True)
class FileScope:
    _store: ArtifactStore
    _owner: tuple[str, str] = field(repr=False)

    def put(self, data: bytes, mime: str | None = None, *, purpose="user_data") -> Artifact:
        if purpose not in (*_INPUT_PURPOSES, "generated"):
            raise MediaError("Unsupported file purpose.", code="file_purpose")
        part = binary_part(data, mime)
        if purpose == "vision" and part.kind != "image":
            raise MediaError("Vision uploads require an image.", code="file_purpose")
        return self._store._put(self._owner, part, purpose)

    def get(self, file_id: str, *, purpose=None) -> Artifact:
        return self._store._lookup(self._owner, file_id, None if purpose is None else (purpose,))

    def resolve(self, file_id: str) -> Artifact:
        return self._store._lookup(self._owner, file_id, _INPUT_PURPOSES)

    def delete(self, file_id: str) -> dict:
        item = self._store._lookup(self._owner, file_id, delete=True)
        return {"id": item.id, "object": "file", "deleted": True}


def _bad_form():
    return MediaError("Expected multipart form fields file and purpose.", code="invalid_file_upload")


def _form(content_type: str, body: bytes) -> tuple[bytes, str | None, str]:
    # Exactly two bounded binary-safe form parts. No MIME recursion, transfer decoding or filename storage.
    if len(body) > MAX_UPLOAD_BYTES:
        raise too_large("Multipart upload bytes", len(body), MAX_UPLOAD_BYTES, "Compress the file.")
    match = re.fullmatch(
        r"""multipart/form-data[ \t]*;[ \t]*boundary=("[A-Za-z0-9'()+_,./:=?-]{1,70}"|[A-Za-z0-9'._+-]{1,70})""",
        content_type,
        flags=re.I | re.ASCII,
    )
    if not match:
        raise _bad_form()
    boundary = b"--" + match[1].strip('"').encode("ascii")
    if not body.startswith(boundary + b"\r\n"):
        raise _bad_form()
    chunks = body[len(boundary) + 2 :].split(b"\r\n" + boundary, 3)
    if len(chunks) != 3 or chunks[-1] not in (b"--", b"--\r\n") or not chunks[1].startswith(b"\r\n"):
        raise _bad_form()
    fields = {}
    for chunk in (chunks[0], chunks[1][2:]):
        pos = chunk.find(b"\r\n\r\n", 0, 8192)
        if pos < 0:
            raise _bad_form()
        headers = {}
        for line in chunk[:pos].split(b"\r\n"):
            name, sep, val = line.partition(b":")
            name = name.lower()
            if (
                not sep
                or name in headers
                or name not in (b"content-type", b"content-disposition")
                or re.search(rb"[\x00-\x08\x0a-\x1f\x7f]", val)
            ):
                raise _bad_form()
            headers[name] = val.strip()
        disp = headers.get(b"content-disposition", b"")
        label = re.fullmatch(
            rb'(?i:form-data);\s*(?i:name)="(file|purpose)"(?:;\s*(?i:filename)="(?:[^"\\]|\\.)*")?', disp
        )
        if not label or label[1] in fields:
            raise _bad_form()
        fields[label[1]] = (headers.get(b"content-type"), chunk[pos + 4 :])
    mime, data = fields[b"file"]
    purpose = fields[b"purpose"][1]
    if purpose not in (b"user_data", b"vision"):
        raise MediaError("Use user_data or vision for uploads.", code="file_purpose")
    if mime is not None and not mime.isascii():
        raise _bad_form()
    return data, mime.decode() if mime is not None else None, purpose.decode()


def handle_files(scope: FileScope, method: str, path: str, *, content_type="", body=b"") -> tuple[int, str, bytes]:
    """Gateway authenticates, limits the body and binds the account before calling this handler."""
    if not isinstance(scope, FileScope):
        raise _unauthenticated()
    if method == "POST" and path == "/v1/files":
        data, mime, purpose = _form(content_type, body)
        result = scope.put(data, mime, purpose=purpose).metadata()
    else:
        match = re.fullmatch(r"/v1/files/([^/]+)(/content)?", path)
        if not match or body:
            raise _missing()
        if method == "GET":
            item = scope.get(match[1])
            if match[2]:
                return 200, item.mime, item.data
            result = item.metadata()
        elif method == "DELETE" and not match[2]:
            result = scope.delete(match[1])
        else:
            raise _missing()
    return 200, "application/json", json.dumps(result).encode("utf-8")
