# SPDX-License-Identifier: 0BSD
"""Single-use decoder process. Only bytes cross stdin, never paths, filenames or URLs."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import subprocess
import sys
import threading
import time
import wave
from collections import OrderedDict
from concurrent.futures import Future
from contextvars import ContextVar
from fractions import Fraction
from pathlib import Path

if __name__ == "__main__":
    # A checkout may be newer than the installed wheel. Use this exact package under -I.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dot_bridge.windows_console import NO_WINDOW
from dot_bridge.media import (
    MAX_AUDIO_SECONDS,
    MAX_CONVERTED_PARTS,
    MAX_DIMENSION,
    MAX_FILE_BYTES,
    MAX_PIXELS,
    MAX_TOTAL_BYTES,
    MAX_TOTAL_PIXELS,
    MediaError,
    MediaPart,
    _sniff,
    check_limit,
    decode_base64,
    text_part,
    too_large,
)

# Leave room for framing inside the existing decoder input limit.
SMALL_IMAGE_BYTES = 128 << 10
SMALL_IMAGE_PIXELS = 1_000_000
BATCH_IMAGES = 64
BATCH_BYTES = 2 << 20
_IMAGE_MIMES = ("image/png", "image/jpeg", "image/gif", "image/webp")

MAX_PAGES = MAX_CONVERTED_PARTS
MAX_PAGE_SIDE = 2048
MAX_TEXT_BYTES = 1 << 20
MAX_VIDEO_FRAMES = 1800
MAX_SAMPLES = 8
MAX_VIDEO_PIXELS = 1_000_000_000
MAX_VIDEO_SECONDS = 60
_MEMORY = 768 << 20
_TIMEOUT = 15


def decoder_count():
    """One decoder for each processor, 2 to 8, or the number of the operator. Two long PDFs once held up everybody."""
    if __name__ == "__main__":
        return 1
    from dot_bridge.registry import process as bridge_env

    raw = (bridge_env.get("DOT_BRIDGE_MEDIA_DECODERS") or "").strip()
    if raw.isascii() and raw.isdigit() and int(raw):
        return min(32, int(raw))
    return min(8, max(2, os.process_cpu_count() or 2))


DECODERS = decoder_count()
_SLOTS = threading.BoundedSemaphore(DECODERS)
_DECODERS = {}
_DECODER_LOCK = threading.Lock()
_PENDING: dict[tuple, Future] = {}
# Several workers send pictures at the same moment, and each one takes a decoder for well under a second.
DECODER_QUEUE_S = 10
# A client sends its whole history each time. The verdict on a picture stays the same, so it needs one decoder run.
image_cache_scope = ContextVar("image_cache_scope", default=None)
_KNOWN_IMAGES: OrderedDict[tuple[object, str, bool, bytes], dict] = OrderedDict()
MAX_KNOWN_IMAGES = 2048
# Bound both the rendered bytes and the overhead of small results.
_KNOWN_PAGES: OrderedDict[tuple[object, str, bool, bytes], bytes] = OrderedDict()
MAX_KNOWN_PAGES = 2048
MAX_KNOWN_PAGE_BYTES = 64 << 20


def decoder_status():
    with _DECODER_LOCK:
        return dict(
            active=len(_DECODERS),
            decoders=DECODERS,
            oldest_age_s=max((time.monotonic() - at for at in _DECODERS.values()), default=0),
            timeout_s=_TIMEOUT,
        )


def _limit_memory():
    if os.name != "nt":
        import resource

        _, hard = resource.getrlimit(resource.RLIMIT_AS)
        limit = _MEMORY if hard == resource.RLIM_INFINITY else min(_MEMORY, hard)
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        return

    import ctypes as c
    from ctypes import wintypes as w

    class Basic(c.Structure):
        _fields_ = [
            ("process_time", c.c_int64),
            ("job_time", c.c_int64),
            ("flags", w.DWORD),
            ("min_ws", c.c_size_t),
            ("max_ws", c.c_size_t),
            ("active", w.DWORD),
            ("affinity", c.c_size_t),
            ("priority", w.DWORD),
            ("scheduling", w.DWORD),
        ]

    class Extended(c.Structure):
        _fields_ = [
            ("basic", Basic),
            ("io", c.c_uint64 * 6),
            ("process_memory", c.c_size_t),
            ("job_memory", c.c_size_t),
            ("peak_process", c.c_size_t),
            ("peak_job", c.c_size_t),
        ]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = w.HANDLE
    job = w.HANDLE(kernel.CreateJobObjectW(None, None))
    limits = Extended()
    limits.basic.flags = 0x100 | 0x8  # process memory and active process limits
    limits.basic.active = 1
    limits.process_memory = _MEMORY
    if not (
        job
        and kernel.SetInformationJobObject(job, 9, c.byref(limits), c.sizeof(limits))
        and kernel.AssignProcessToJobObject(job, w.HANDLE(-1))
    ):
        raise OSError("Cannot limit decoder.")
    # The OS releases this job handle at child exit.


def _pixels(width, height):
    if min(width, height) < 1:
        raise MediaError()
    check_limit("Longest side (pixels)", max(width, height), MAX_DIMENSION, "Resize the image or video.")
    check_limit("Pixels per image or frame", width * height, MAX_PIXELS, "Resize the image or video.")
    return width * height


def _image(data, mime, *, small_only=False):
    from PIL import Image

    if _sniff(data) != mime:
        raise MediaError("Media type and signature disagree.")
    formats = {"image/png": "PNG", "image/jpeg": "JPEG", "image/gif": "GIF", "image/webp": "WEBP"}
    allowed = [formats[mime]]
    with Image.open(io.BytesIO(data), formats=allowed) as img:
        if small_only and img.width * img.height > SMALL_IMAGE_PIXELS:
            return None  # Give a large raster its own child and deadline.
        pixels = _pixels(*img.size)
        if getattr(img, "is_animated", False) or getattr(img, "n_frames", 1) != 1:
            raise MediaError("Use static images.")
        img.verify()
    with Image.open(io.BytesIO(data), formats=allowed) as img:
        img.load()
    return {"pixels": pixels}


class _Output:
    def __init__(self, convert):
        self.convert = convert
        self.rows = []
        self.size = self.pixels = self.text = 0
        self.seconds = 0

    def add(self, mime, data, *, pixels=0, seconds=0):
        self.pixels += pixels
        self.size += len(data)
        self.seconds += seconds
        if mime == "text/plain":
            self.text += len(data)
        if not data:
            raise MediaError()
        check_limit("Decoded part bytes", len(data), MAX_FILE_BYTES, "Reduce the source resolution.")
        check_limit("Decoded total bytes", self.size, MAX_TOTAL_BYTES)
        check_limit("Rendered pixels", self.pixels, MAX_TOTAL_PIXELS)
        check_limit("Extracted text bytes", self.text, MAX_TEXT_BYTES)
        check_limit("Audio duration (seconds)", float(self.seconds), MAX_AUDIO_SECONDS, "Trim the audio.")
        if self.convert:
            self.rows.append([mime, base64.b64encode(data).decode("ascii"), pixels, seconds])

    def image(self, img):
        pixels = _pixels(*img.size)
        with io.BytesIO() as out:
            img.convert("RGB").save(out, "PNG")
            self.add("image/png", out.getvalue(), pixels=pixels)

    def result(self):
        return {"pixels": self.pixels, "seconds": float(self.seconds), "rows": self.rows}


def _pdf(data, out):
    import pypdfium2 as pdf

    if b"%%EOF" not in data[-1024:]:
        raise MediaError()
    with pdf.PdfDocument(data) as doc:
        count = len(doc)
        if count < 1:
            raise MediaError()
        check_limit("PDF pages", count, MAX_PAGES, f"Split the PDF into parts of at most {MAX_PAGES} pages.")
        for index in range(count):
            page = doc[index]
            width, height = page.get_size()
            if not all(math.isfinite(n) and n > 0 for n in (width, height)):
                raise MediaError()
            check_limit("PDF page side (points)", max(width, height), 14400, "Reduce the page size.")
            # Divide the existing pixel budget across long decks, allowing for rounding each edge up.
            area = MAX_TOTAL_PIXELS // count - (2 * MAX_PAGE_SIDE + 1)
            scale = min(2.0, MAX_PAGE_SIDE / max(width, height), math.sqrt(area / (width * height)))
            _pixels(math.ceil(width * scale), math.ceil(height * scale))
            textpage = page.get_textpage()
            check_limit("PDF page characters", textpage.count_chars(), MAX_TEXT_BYTES, "Split the page.")
            text = textpage.get_text_range()
            textpage.close()
            out.add("text/plain", f"[PDF page {index + 1}/{count}, rendered PNG and extracted text]\n{text}".encode())
            bitmap = page.render(scale=scale, draw_annots=True)
            out.image(bitmap.to_pil())
            bitmap.close()
            page.close()


def _check_audio(frame):
    if not 8000 <= frame.sample_rate <= 192000:
        raise too_large("Sample rate (Hz)", frame.sample_rate, "8000-192000", "Resample the audio.")
    check_limit("Audio channels", len(frame.layout.channels), 8, "Downmix to stereo.")
    if frame.samples <= 0:
        raise MediaError()
    return Fraction(frame.samples, frame.sample_rate)


def _av(data, mime, out):
    import av

    formats = {"audio/wav": "wav", "audio/mpeg": "mp3", "video/mp4": "mov", "video/webm": "matroska"}
    # Force a demuxer, ban external protocol handlers and never give libav a filesystem path.
    options = {"protocol_whitelist": "none", "enable_drefs": "0", "use_absolute_path": "0", "err_detect": "explode"}
    with av.open(io.BytesIO(data), format=formats[mime], options=options) as container:
        video = container.streams.video
        audio = container.streams.audio
        is_video = mime.startswith("video/")
        if len(video) != int(is_video) or len(audio) > 1 or (not is_video and not audio):
            raise MediaError()
        if len(container.streams) != len(audio) + len(video):
            raise MediaError()
        for stream in container.streams:
            stream.thread_count = 1
            stream.codec_context.options = {"max_pixels": str(MAX_PIXELS), "err_detect": "explode"}
        if not is_video:
            if mime == "audio/wav":
                with wave.open(io.BytesIO(data), "rb") as wav:
                    check_limit(
                        "Audio duration (seconds)",
                        wav.getnframes() / wav.getframerate(),
                        MAX_AUDIO_SECONDS,
                        "Trim the audio.",
                    )
                    expected = wav.getnframes()
            samples = 0
            for frame in container.decode(audio=0):
                samples += frame.samples
                out.seconds += _check_audio(frame)
                check_limit("Audio duration (seconds)", float(out.seconds), MAX_AUDIO_SECONDS, "Trim the audio.")
            if not samples or (mime == "audio/wav" and expected != samples):
                raise MediaError()
            return
        duration = container.duration / av.time_base if container.duration else 0
        if duration <= 0:
            raise MediaError()
        check_limit("Video duration (seconds)", duration, MAX_VIDEO_SECONDS, "Trim the video.")
        if video[0].name not in ("h264", "hevc", "vp8", "vp9", "av1", "mpeg4"):
            raise MediaError()
        _pixels(video[0].width, video[0].height)
        out.add(
            "text/plain",
            b"[Video converted to sampled PNG frames in time order. "
            + (b"Audio converted to mono 16 kHz PCM WAV.]" if audio else b"No audio stream.]"),
        )
        resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
        frames = decoded = selected = 0
        seconds = 0
        start = None
        with io.BytesIO() as buf:
            with wave.open(buf, "wb") as wav:
                wav.setparams((1, 2, 16000, 0, "NONE", "NONE"))
                for frame in container.decode():
                    if isinstance(frame, av.AudioFrame):
                        seconds += _check_audio(frame)
                        check_limit(
                            "Video audio duration (seconds)", float(seconds), MAX_VIDEO_SECONDS, "Trim the video."
                        )
                        _pcm(resampler, wav, frame)
                        continue
                    frames += 1
                    decoded += _pixels(frame.width, frame.height)
                    check_limit("Video frame count", frames, MAX_VIDEO_FRAMES, "Reduce the frame rate.")
                    check_limit("Decoded video pixels", decoded, MAX_VIDEO_PIXELS, "Reduce the video resolution.")
                    if frame.time is None:
                        raise MediaError()
                    if start is None:
                        start = frame.time
                    elapsed = frame.time - start
                    if elapsed < 0:
                        raise MediaError()
                    check_limit("Video duration (seconds)", elapsed, MAX_VIDEO_SECONDS, "Trim the video.")
                    if selected < MAX_SAMPLES and elapsed >= selected * duration / MAX_SAMPLES:
                        selected += 1
                        out.add("text/plain", f"[Sample at {elapsed:.3f}s]".encode())
                        out.image(frame.to_image())
                if not selected or (audio and not seconds):
                    raise MediaError()
                if audio:
                    _pcm(resampler, wav, None)
            if audio:
                out.add("audio/wav", buf.getvalue(), seconds=float(seconds))


def _pcm(resampler, wav, frame):
    for chunk in resampler.resample(frame):
        wav.writeframesraw(bytes(chunk.planes[0])[: chunk.samples * 2])


def _decode(data, mime, convert):
    if mime.startswith("image/"):
        return _image(data, mime)
    out = _Output(convert)
    if mime == "application/pdf":
        _pdf(data, out)
    else:
        _av(data, mime, out)
    return out.result()


def _image_batch(data):
    stream = io.BytesIO(data)
    count = size = 0
    while header := stream.read(5):
        length = int.from_bytes(header[1:], "big")
        size += length
        if len(header) != 5 or not 0 < length <= SMALL_IMAGE_BYTES or size > BATCH_BYTES or count >= BATCH_IMAGES:
            raise MediaError()
        mime = _IMAGE_MIMES[header[0]]
        raw = stream.read(length)
        if len(raw) != length:
            raise MediaError()
        # A flushed marker locates a crash or deadline inside a native codec.
        print("start", flush=True)
        try:
            info = _image(raw, mime, small_only=True)
            row = [0, info]
        except ImportError:
            row = [4, None]
        except MemoryError:
            row = [3, None]
        except MediaError as exc:
            row = [3, str(exc)] if exc.status_code == 413 else [2, None]
        except Exception:
            row = [2, None]
        print(json.dumps(row), flush=True)
        count += 1


def _worker():
    try:
        _limit_memory()
    except Exception:
        return 4
    try:
        data = sys.stdin.buffer.read(MAX_FILE_BYTES + 1)
        if not data:
            return 2
        check_limit("Media file bytes", len(data), MAX_FILE_BYTES, "Compress the file.")
        if sys.argv[1] == "batch":
            _image_batch(data)
            return 0
        result = _decode(data, sys.argv[1], sys.argv[2] == "1")
        sys.stdout.buffer.write(json.dumps(result).encode("ascii"))
        return 0
    except ImportError:
        return 4
    except MemoryError:
        return 3
    except MediaError as exc:
        if exc.status_code != 413:
            return 2
        sys.stdout.buffer.write(json.dumps(str(exc)).encode("ascii"))
        return 3
    except Exception:
        return 2


def _claim(key):
    """Return a future containing immutable JSON and whether this caller must fill it."""
    with _DECODER_LOCK:
        if key in _KNOWN_IMAGES:
            _KNOWN_IMAGES.move_to_end(key)
            payload = json.dumps(_KNOWN_IMAGES[key]).encode()
        elif key in _KNOWN_PAGES:
            _KNOWN_PAGES.move_to_end(key)
            payload = _KNOWN_PAGES[key]
        elif key in _PENDING:
            return _PENDING[key], False
        else:
            future = Future()
            _PENDING[key] = future
            return future, True
    future = Future()
    future.set_result(payload)
    return future, False


def _finish(key, future, result):
    with _DECODER_LOCK:
        del _PENDING[key]
        if isinstance(result, BaseException):
            future.set_exception(result)
            return
        info, payload = result
        if key[1].startswith("image/"):
            _KNOWN_IMAGES[key] = dict(info)
            while len(_KNOWN_IMAGES) > MAX_KNOWN_IMAGES:
                _KNOWN_IMAGES.popitem(last=False)
        elif len(payload) <= MAX_KNOWN_PAGE_BYTES:
            _KNOWN_PAGES[key] = payload
            while len(_KNOWN_PAGES) > MAX_KNOWN_PAGES or sum(map(len, _KNOWN_PAGES.values())) > MAX_KNOWN_PAGE_BYTES:
                _KNOWN_PAGES.popitem(last=False)
        future.set_result(payload)


def inspect_media(data: bytes, mime: str, *, convert: bool, cache_scope=None) -> dict:
    scope = image_cache_scope.get() if cache_scope is None else cache_scope
    if scope is None:
        return _run_decoder(data, mime, convert)[0]
    key = (scope, mime, convert, hashlib.sha256(data).digest())
    future, owner = _claim(key)
    if owner:
        try:
            result = _run_decoder(data, mime, convert)
        except BaseException as exc:
            _finish(key, future, exc)
            raise
        _finish(key, future, result)
        return result[0]
    return json.loads(future.result())


def inspect_small_images(parts, scope):
    owned = {}
    futures = []
    try:
        for part in parts:
            key = (scope, part.mime, True, bytes.fromhex(part.sha256))
            future, owner = _claim(key)
            futures.append(future)
            if owner:
                owned[key] = (future, part)
        if len(owned) > 1:
            wire = bytearray()
            for _, part in owned.values():
                wire.append(_IMAGE_MIMES.index(part.mime))
                wire.extend(part.size.to_bytes(4, "big"))
                wire.extend(part.data)
            rows, _ = _run_decoder(wire, "batch", False, batch_count=len(owned))
        else:
            rows = [(0, None)] * len(owned)
        # Finish our own claims before waiting on anyone else, including overlapping batches.
        for (key, (future, part)), (status, info) in zip(owned.items(), rows, strict=True):
            try:
                if isinstance(info, MediaError):
                    raise info
                if status:
                    raise _decoder_error(status, info)
                result = _run_decoder(part.data, part.mime, True) if info is None else (info, json.dumps(info).encode())
            except MediaError as exc:
                result = exc
            _finish(key, future, result)
    except BaseException as exc:
        for key, (future, _) in owned.items():
            if not future.done():
                _finish(key, future, exc)
        raise
    return futures


def _decoder_error(status, message=None):
    if status == 3:
        if message:
            return MediaError(message, code="media_too_large", status_code=413)
        return too_large("Decoder memory bytes", "allocation failed", _MEMORY, "Reduce the input resolution.")
    if status == 2:
        return MediaError("Invalid or unsupported media encoding. Use static images or a client conversion tool.")
    return MediaError(
        "Media decoder unavailable. Convert locally or use a client tool.", code="media_unavailable", status_code=503
    )


def _batch_reply(output, count, failure):
    # Discard any partially written line. Only complete verdicts can enter the cache.
    lines = [line.rstrip(b"\r") for line in (output or b"").split(b"\n")[:-1]]
    rows = []
    while len(lines) >= 2 and lines[0] == b"start":
        status, info = json.loads(lines[1])
        if status not in (0, 2, 3, 4) or (
            status == 0
            and info is not None
            and not (
                isinstance(info, dict)
                and info.keys() == {"pixels"}
                and type(info["pixels"]) is int
                and 0 < info["pixels"] <= SMALL_IMAGE_PIXELS
            )
        ):
            raise ValueError("Invalid image verdict")
        rows.append((status, info))
        lines = lines[2:]
    if failure is None:
        if len(rows) != count or lines:
            raise ValueError("Incomplete image verdicts")
    else:
        if not rows and not lines:
            raise failure
        if lines == [b"start"]:
            rows.append((1, failure))
        elif lines:
            raise failure
        # Any unstarted pictures get their ordinary single-image inspection.
        rows.extend([(0, None)] * (count - len(rows)))
    if len(rows) != count:
        raise ValueError("Unexpected image verdict count")
    return rows, b""


def _run_decoder(data, mime, convert, *, batch_count=0):
    from .registry import process as bridge_env

    ticket = object()
    wait = min(_TIMEOUT, DECODER_QUEUE_S)
    if not _SLOTS.acquire(timeout=wait):
        error = MediaError(
            f"All {DECODERS} attachment decoders were busy for {wait:g} s. Retry shortly.",
            code="media_busy",
            status_code=429,
        )
        error.details = decoder_status()
        raise error
    try:
        with _DECODER_LOCK:
            _DECODERS[ticket] = time.monotonic()
        from .recovery import track

        with track(None, "document_converter"):
            child = subprocess.run(
                [sys.executable, "-I", "-B", str(Path(__file__).resolve()), mime, "1" if convert else "0"],
                input=data,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=_TIMEOUT,
                check=False,
                env={key: bridge_env[key] for key in ("SYSTEMROOT", "WINDIR") if key in bridge_env},
                creationflags=NO_WINDOW,
            )
        if batch_count:
            failure = _decoder_error(child.returncode) if child.returncode else None
            return _batch_reply(child.stdout, batch_count, failure)
        if child.returncode in (2, 3):
            raise _decoder_error(child.returncode, json.loads(child.stdout) if child.stdout else None)
        if child.returncode == 0:
            return json.loads(child.stdout), child.stdout
    except subprocess.TimeoutExpired as exc:
        failure = MediaError(
            f"The decoder did not finish this attachment in {_TIMEOUT} s. Send it smaller: reduce its resolution or "
            "length, or split the document. If the gateway host is overloaded, the same request can work later.",
            code="media_timeout",
            status_code=413,
        )
        if batch_count:
            return _batch_reply(exc.stdout, batch_count, failure)
        raise failure from None
    except (OSError, ValueError):
        pass
    finally:
        with _DECODER_LOCK:
            _DECODERS.pop(ticket, None)
        _SLOTS.release()
    raise _decoder_error(4)


def converted_parts(part: MediaPart, info: dict) -> list[MediaPart]:
    context = {"role": part.role, "call_id": part.call_id}
    if part.mime == "text/plain" and part.kind == "document":
        return [text_part(part.data.decode("utf-8"), **context)]
    if part.kind not in ("video", "document"):
        return [part]
    result = []
    for mime, encoded, pixels, seconds in info["rows"]:
        data = decode_base64(encoded)
        if mime == "text/plain":
            result.append(text_part(data.decode(), **context))
        elif mime == "image/png":
            page = part.mime == "application/pdf"
            result.append(
                MediaPart("image", part.role, part.call_id, "high", mime, data, pixels=pixels, rendered_page=page)
            )
        elif mime == "audio/wav":
            result.append(MediaPart("audio", part.role, part.call_id, None, mime, data, audio_seconds=float(seconds)))
        else:
            raise MediaError()
    if not result:
        raise MediaError()
    return result


def expand(part: MediaPart) -> list[MediaPart]:
    info = {}
    if part.kind in ("video", "document") and part.mime != "text/plain":
        info = inspect_media(part.data, part.mime, convert=True)
    return converted_parts(part, info)


if __name__ == "__main__":
    sys.exit(_worker())
