# SPDX-License-Identifier: 0BSD
"""Normalize client media once, before hashing, rendering or sending a turn."""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import http.client
import ipaddress
import re
import socket
import ssl
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

from . import faults
from .errors import ValidationError

if TYPE_CHECKING:
    from .artifacts import FileScope

MAX_FILE_BYTES = 8 << 20
MAX_TOTAL_BYTES = 32 << 20
DEFAULT_HISTORY_BYTES = 64 << 20
MAX_PARTS = 32
MAX_CONVERTED_PARTS = 40
MAX_PIXELS = 16_000_000
MAX_TOTAL_PIXELS = 64_000_000
MAX_AUDIO_SECONDS = 120
MAX_DIMENSION = 8192
MIME_KINDS = {
    "image/png": "image",
    "image/jpeg": "image",
    "image/webp": "image",
    "image/gif": "image",
    "audio/wav": "audio",
    "audio/mpeg": "audio",
    "application/pdf": "document",
    "text/plain": "document",
    "video/mp4": "video",
    "video/webm": "video",
}
_ALIASES = {"audio/x-wav": "audio/wav", "audio/mp3": "audio/mpeg", "image/jpg": "image/jpeg"}


class MediaError(ValidationError):
    def __init__(self, message="Invalid media input.", *, code="invalid_media", status_code=400):
        super().__init__(message, code=code)
        self.status_code = status_code

    def at(self, location):
        # Concurrent callers may share the decoder verdict, but have different input positions.
        error = copy.copy(self)
        error.args = (f"{location}: {self}",)
        return error


def too_large(budget, value, limit, fix=None) -> MediaError:
    fix = fix or "Split the input across requests."
    return MediaError(f"{budget}: {value} (limit {limit}). {fix}", code="media_too_large", status_code=413)


def check_limit(budget, value, limit, fix=None):
    if value > limit:
        raise too_large(budget, value, limit, fix)


def _file_size(size):
    check_limit("Media file bytes", size, MAX_FILE_BYTES, "Compress the file.")


def _unsupported() -> MediaError:
    return MediaError(
        "Unsupported media. Use explicit managed storage or a client tool for opaque files.",
        code="unsupported_media",
    )


def decode_base64(value: str) -> bytes:
    if not isinstance(value, str) or not value or len(value) % 4:
        raise MediaError("Expected canonical base64.")
    _file_size(len(value) // 4 * 3 - int(value.endswith("=")) - int(value.endswith("==")))
    try:
        data = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise MediaError("Expected canonical base64.") from None
    _file_size(len(data))
    if base64.b64encode(data).decode("ascii") != value:
        raise MediaError("Expected canonical base64.")
    return data


@dataclass(frozen=True, slots=True)
class MediaPart:
    kind: str
    role: str
    call_id: str | None
    detail: str | None
    mime: str
    data: bytes = field(repr=False)
    text: str = field(default="", repr=False)
    pixels: int = 0
    audio_seconds: float = 0
    rendered_page: bool = False
    sha256: str = field(init=False)

    def __post_init__(self):
        object.__setattr__(self, "sha256", hashlib.sha256(self.data).hexdigest())

    @property
    def size(self) -> int:
        return len(self.data)

    def data_url(self) -> str:
        return f"data:{self.mime};base64,{base64.b64encode(self.data).decode('ascii')}"

    def canonical(self) -> dict:
        return {
            "kind": self.kind,
            "role": self.role,
            "call_id": self.call_id,
            "detail": self.detail,
            "mime": self.mime,
            "size": self.size,
            "sha256": self.sha256,
        }

    def to_input(self) -> dict:
        if self.kind == "text":
            return {"type": "input_text", "text": self.text}
        if self.kind == "image":
            return {"type": "input_image", "image_url": self.data_url(), "detail": self.detail or "auto"}
        if self.kind == "audio":
            fmt = "wav" if self.mime == "audio/wav" else "mp3"
            return {"type": "input_audio", "input_audio": {"format": fmt, "data": base64.b64encode(self.data).decode()}}
        return {"type": "input_file", "file_data": self.data_url()}


def _utf8(value: str) -> bytes:
    if not isinstance(value, str):
        raise MediaError()
    try:
        return value.encode()
    except UnicodeError:
        raise MediaError("Expected UTF-8 text.") from None


def text_part(text: str, *, role="user", call_id=None) -> MediaPart:
    return MediaPart("text", role, call_id, None, "text/plain", _utf8(text), text)


def _mime(value: str) -> str:
    if not isinstance(value, str) or len(value) > 128:
        raise MediaError()
    value = value.lower().strip()
    if re.fullmatch(r'text/plain[ \t]*;[ \t]*charset=(?:utf-8|"utf-8")', value):
        return "text/plain"
    value = _ALIASES.get(value, value)
    if value not in MIME_KINDS:
        raise _unsupported()
    return value


def _sniff(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF"):
        if data[8:12] == b"WEBP":
            return "image/webp"
        if data[8:12] == b"WAVE":
            return "audio/wav"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xe3", b"\xff\xfa", b"\xff\xf2", b"\xff\xe2")):
        return "audio/mpeg"
    if data[4:8] == b"ftyp":
        return "video/mp4"
    if data.startswith(b"\x1aE\xdf\xa3") and b"webm" in data[:256]:
        return "video/webm"
    raise _unsupported()


def _inspect(data, mime, role, call_id, detail, *, convert, defer_small_images=False):
    from .documents import SMALL_IMAGE_BYTES, inspect_media

    if not isinstance(data, bytes) or not data:
        raise MediaError("Expected nonempty media bytes.")
    _file_size(len(data))
    mime = _mime(mime) if mime is not None else _sniff(data)
    kind = MIME_KINDS[mime]
    if detail is not None and (kind != "image" or detail not in ("low", "high", "auto", "original")):
        raise MediaError("Invalid image detail.")
    if mime == "text/plain":
        try:
            if b"\0" in data or data.startswith(b"%PDF-"):
                raise MediaError("Invalid text document.")
            data.decode("utf-8")
        except UnicodeError:
            raise MediaError("Expected UTF-8 document.") from None
        info = {}
    elif defer_small_images and kind == "image" and len(data) <= SMALL_IMAGE_BYTES:
        info = {}  # The request parser fills the pixel count before returning the snapshot.
    else:
        if mime != _sniff(data):
            raise MediaError("Media type and signature disagree.")
        info = inspect_media(data, mime, convert=convert)
    part = MediaPart(
        kind,
        role,
        call_id,
        (detail or "auto") if kind == "image" else None,
        mime,
        data,
        pixels=info.get("pixels", 0),
        audio_seconds=info.get("seconds", 0),
    )
    return part, info


def binary_part(data: bytes, mime: str | None = None, *, role="user", call_id=None, detail=None) -> MediaPart:
    return _inspect(data, mime, role, call_id, detail, convert=False)[0]


@dataclass
class _Usage:
    count: int = 0
    size: int = 0
    pixels: int = 0
    seconds: float = 0

    def add(self, part: MediaPart, *, derived=False):
        if part.kind == "text" and not derived:
            return
        self.count += part.kind != "text"
        self.size += part.size
        self.seconds += part.audio_seconds
        _file_size(part.size)
        stage = "Converted" if derived else "Source"
        check_limit(f"{stage} media count", self.count, MAX_CONVERTED_PARTS if derived else MAX_PARTS)
        check_limit(f"{stage} total bytes", self.size, MAX_TOTAL_BYTES)
        self.add_pixels(part.pixels, stage)
        check_limit(f"{stage} audio duration (seconds)", self.seconds, MAX_AUDIO_SECONDS)

    def add_pixels(self, pixels, stage):
        self.pixels += pixels
        check_limit(f"{stage} total pixels", self.pixels, MAX_TOTAL_PIXELS)


@dataclass
class MediaBudget:
    """Track source and converted sizes for one input."""

    source: _Usage = field(default_factory=_Usage)
    output: _Usage = field(default_factory=_Usage)

    request_message: int | None = None

    def charge_history(self, previous: int, limit: int) -> int:
        size = previous + self.output.size
        check_limit("Expanded history bytes", size, limit, "Shorten the attachment history or reduce the files.")
        return size


def validate_parts(parts: Iterable[MediaPart], *, converted=False) -> None:
    usage = _Usage()
    originals = 0
    for part in parts:
        if part.kind == "text":
            continue
        if converted and not part.rendered_page:
            originals += 1
            check_limit("Source media count", originals, MAX_PARTS)
        usage.add(part, derived=converted)


def newest_media(parts: list[MediaPart]) -> list[MediaPart]:
    """What one message can carry. A note takes the place of each older attachment that does not fit."""
    kept, full = [], False
    for part in reversed(parts):
        if part.kind != "text" and not full:
            try:
                validate_parts([*(p for p in kept if p.kind != "text"), part], converted=True)
            except MediaError as exc:
                if exc.code != "media_too_large":
                    raise
                full = True
        if part.kind != "text" and full:
            part = text_part("[An older attachment was here. It does not fit into one message to the worker.]")
        kept.append(part)
    return kept[::-1]


# No default opener, proxy environment, cookies, netrc, authorization or redirected headers.
_FETCH_SECONDS = 10
_FETCH_SLOTS = threading.BoundedSemaphore(4)


def _public_address(host: str) -> str:
    records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    for record in records:
        ip = ipaddress.ip_address(record[4][0])
        if (
            not ip.is_global
            or ip.is_multicast
            or ip.is_reserved
            or (ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip.is_site_local))
        ):
            raise MediaError("A public HTTPS address is required.")
    if not records:
        raise MediaError()
    return records[0][4][0]


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, deadline):
        self._generation = faults.check_connection()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        faults.download_context(context, self._generation)
        context.load_default_certs()
        super().__init__(host, context=context)
        self.deadline = deadline
        self._cutoff = None
        self._watch = None

    def _remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise MediaError("HTTPS media fetch timed out.")
        return remaining

    @staticmethod
    def _interrupt(sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def finish(self):
        if self._cutoff:
            self._cutoff.cancel()
        self.close()
        if self._watch:
            self._watch.__exit__(None, None, None)

    def connect(self):
        self._remaining()
        address = _public_address(self.host)
        # Use only the numeric address checked above, retain the DNS name for SNI and verification.
        with socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET) as sock:
            sock.settimeout(self._remaining())
            sock.connect((address, 443))
            sock.settimeout(self._remaining())
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        # Enforce the wall deadline even on a server trickling response headers.
        self._cutoff = threading.Timer(self._remaining(), self._interrupt, args=(self.sock,))
        self._cutoff.daemon = True
        self._cutoff.start()
        watch = faults.watch_socket(self.sock, self._generation)
        watch.__enter__()
        self._watch = watch


def _download(url: str, deadline: float) -> tuple[bytes, str]:
    for _ in range(4):
        if len(url) > 8192 or "\\" in url or "%" in urlsplit(url).netloc or any(ord(c) <= 32 for c in url):
            raise MediaError()
        target = urlsplit(url)
        if (
            target.scheme != "https"
            or not target.hostname
            or target.username is not None
            or target.port not in (None, 443)
        ):
            raise MediaError("Only public HTTPS without credentials is supported.")
        conn = _PinnedHTTPS(target.hostname, deadline)
        try:
            path = (target.path or "/") + ("?" + target.query if target.query else "")
            conn.request("GET", path, headers={"Accept-Encoding": "identity"})
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                    url = urljoin(url, response.getheader("Location"))
                    continue
                if response.status != 200 or response.getheader("Content-Encoding", "identity") != "identity":
                    raise MediaError("HTTPS media fetch failed.")
                if response.length is not None:
                    _file_size(response.length)
                mime = _mime(response.getheader("Content-Type", ""))
                data = bytearray()
                while len(data) <= MAX_FILE_BYTES:
                    if time.monotonic() >= deadline:
                        raise MediaError("HTTPS media fetch timed out.")
                    chunk = response.read1(min(65536, MAX_FILE_BYTES + 1 - len(data)))
                    if not chunk:
                        if response.length:
                            raise MediaError()
                        return bytes(data), mime
                    data.extend(chunk)
                raise too_large("Media file bytes", f"at least {len(data)}", MAX_FILE_BYTES, "Compress the file.")
        finally:
            conn.finish()
    raise MediaError("Too many HTTPS redirects.")


def _fetch(url: str) -> tuple[bytes, str]:
    # DNS resolution and slow headers can outlive a socket timeout. Bound wall time and concurrency too.
    if not _FETCH_SLOTS.acquire(blocking=False):
        raise MediaError("HTTPS media fetch busy.", code="media_busy", status_code=429)
    result = []
    deadline = time.monotonic() + _FETCH_SECONDS

    def run():
        try:
            result.append(_download(url, deadline))
        except MediaError as exc:
            result.append(exc.with_traceback(None))
        except Exception:
            pass  # Networking failures can contain signed URLs.
        finally:
            _FETCH_SLOTS.release()

    thread = threading.Thread(target=run, daemon=True)
    try:
        thread.start()
    except RuntimeError:
        _FETCH_SLOTS.release()
        raise MediaError("HTTPS media fetch busy.", code="media_busy", status_code=429) from None
    thread.join(_FETCH_SECONDS)
    if not result:
        raise MediaError("HTTPS media fetch failed or timed out.")
    if isinstance(result[0], MediaError):
        raise result[0]
    return result[0]


_MEDIA_TYPES = {
    "image": "image",
    "image_url": "image",
    "input_image": "image",
    "inputImage": "image",
    "input_audio": "audio",
    "audio": "audio",
    "input_video": "video",
    "video": "video",
    "video_url": "video",
    "input_file": None,
    "file": None,
    "resource": None,
    "document": "document",
}
_SOURCES = (
    "image_url",
    "imageUrl",
    "video_url",
    "url",
    "file_url",
    "file_id",
    "file_data",
    "data",
    "blob",
    "text",
    "input_audio",
    "resource",
    "source",
    "file",
)
_PATH_KEYS = ("path", "file_path", "local_path", "localImage", "filePath")


def _one_source(block: dict) -> tuple[str, Any]:
    found = [key for key in _SOURCES if key in block and block[key] is not None]
    if len(found) != 1 or any(key in block for key in _PATH_KEYS):
        raise MediaError("Expected one inline media source or bridge file ID. Server paths are forbidden.")
    return found[0], block[found[0]]


def _payload(block: dict, files: FileScope | None, allow_https: bool):
    """Unwrap known containers only. An MCP resource URI is a label and is never fetched."""
    key, value = _one_source(block)
    if block.get("type") == "resource" and key != "resource":
        raise MediaError("Expected an embedded resource.")
    detail = block.get("detail")
    mimes = []

    def read_mime(obj):
        for name in ("mimeType", "mime_type", "media_type", "mime"):
            if obj.get(name) is not None:
                mimes.append(_mime(obj[name]))

    read_mime(block)
    if key in ("file", "resource", "source", "input_audio") or (
        key in ("image_url", "video_url") and isinstance(value, dict)
    ):
        if not isinstance(value, dict):
            raise MediaError()
        read_mime(value)
        if "detail" in value:
            if detail is not None and detail != value["detail"]:
                raise MediaError()
            detail = value["detail"]
        container = key
        key, inner = _one_source(value)
        if container == "source":
            expected = {"base64": "data", "url": "url", "file": "file_id", "text": "data"}
            typ = value.get("type")
            if not isinstance(typ, str) or expected.get(typ) != key:
                raise MediaError()
            if typ == "text":
                key = "text"
        if container == "resource" and key not in ("blob", "text"):
            raise MediaError("Expected an embedded resource.")
        if container == "input_audio":
            fmt = value.get("format")
            if key != "data" or fmt not in ("mp3", "wav"):
                raise _unsupported()
            mimes.append(_mime(f"audio/{fmt}"))
        value = inner
    if not isinstance(value, str):
        raise MediaError()
    if key == "file_id":
        if files is None:
            raise MediaError("Scoped file access is unavailable.", code="file_not_found", status_code=404)
        artifact = files.resolve(value)
        data = artifact.data
        mimes.append(artifact.mime)
    elif key == "text":
        if block.get("type") not in ("document", "resource"):
            raise MediaError()
        data = _utf8(value)
        mimes.append("text/plain")
    elif key in ("data", "blob", "file_data") and not value.startswith("data:"):
        data = decode_base64(value)
    elif key in ("image_url", "imageUrl", "video_url", "url", "file_url", "file_data"):
        if value.startswith("data:"):
            if value.find(",", 0, 145) < 0:
                raise MediaError("Expected a base64 data URL.")
            header, sep, encoded = value.partition(",")
            if not sep or not header.endswith(";base64"):
                raise MediaError("Expected a base64 data URL.")
            mimes.append(_mime(header[5:-7]))
            data = decode_base64(encoded)
        elif allow_https and value.startswith("https://") and key != "file_data":
            data, mime = _fetch(value)
            mimes.append(mime)
        else:
            raise MediaError(
                "Supply an inline data URL or bridge file ID. Remote and local paths are disabled.",
                code="media_url_refused",
            )
    else:
        raise MediaError()
    if len(set(mimes)) > 1:
        raise MediaError("Conflicting media types.")
    return data, mimes[0] if mimes else None, detail


def normalize_parts(
    content,
    *,
    role="user",
    call_id=None,
    budget: MediaBudget | None = None,
    files: FileScope | None = None,
    allow_https=False,
) -> list[MediaPart]:
    from .documents import converted_parts

    budget = budget or MediaBudget()
    result = []
    blocks = content if isinstance(content, (list, tuple)) else [content]
    media = sum(isinstance(b, dict) and isinstance(b.get("type"), str) and b["type"] in _MEDIA_TYPES for b in blocks)
    # Refuse too many before the first one takes a decoder.
    check_limit("Source media count", budget.source.count + media, MAX_PARTS)
    for block in blocks:
        if isinstance(block, str):
            result.append(text_part(block, role=role, call_id=call_id))
            continue
        if not isinstance(block, dict) or not isinstance(typ := block.get("type"), str):
            raise MediaError()
        if typ in ("text", "input_text", "output_text"):
            if _one_source(block)[0] != "text":
                raise MediaError()
            result.append(text_part(block["text"], role=role, call_id=call_id))
            continue
        if typ not in _MEDIA_TYPES:
            raise _unsupported()
        try:
            data, mime, detail = _payload(block, files, allow_https)
            check_limit("Source total bytes", len(data) + budget.source.size, MAX_TOTAL_BYTES)
            mime = mime if mime is not None else _sniff(data)
            if _MEDIA_TYPES[typ] and MIME_KINDS[mime] != _MEDIA_TYPES[typ]:
                raise MediaError("Media type and block disagree.")
            part, info = _inspect(
                data, mime, role, call_id, detail, convert=True, defer_small_images=budget.request_message is not None
            )
        except MediaError as exc:
            if budget.request_message is not None and _MEDIA_TYPES[typ] == "image":
                location = f"Message {budget.request_message}, attachment {budget.source.count + 1}"
                raise exc.at(location) from None
            raise
        budget.source.add(part)
        for output in converted_parts(part, info):
            budget.output.add(output, derived=True)
            result.append(output)
    return result
