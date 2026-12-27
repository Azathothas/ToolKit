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
    check_limit,
    decode_base64,
    text_part,
    too_large,
)

MAX_PAGES = MAX_CONVERTED_PARTS
MAX_PAGE_SIDE = 2048
MAX_TEXT_BYTES = 1 << 20
MAX_VIDEO_FRAMES = 1800
MAX_SAMPLES = 8
MAX_VIDEO_PIXELS = 1_000_000_000
MAX_VIDEO_SECONDS = 60
_MEMORY = 768 << 20
_TIMEOUT = 15
_SLOTS = threading.BoundedSemaphore(2)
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


def _image(data, mime):
    from PIL import Image

    formats = {"image/png": "PNG", "image/jpeg": "JPEG", "image/gif": "GIF", "image/webp": "WEBP"}
    allowed = [formats[mime]]
    with Image.open(io.BytesIO(data), formats=allowed) as img:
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


def inspect_media(data: bytes, mime: str, *, convert: bool, cache_scope=None) -> dict:
    scope = image_cache_scope.get() if cache_scope is None else cache_scope
    asked = (scope, mime, convert, hashlib.sha256(data).digest()) if scope is not None else None
    picture = asked if mime.startswith("image/") else None
    with _DECODER_LOCK:
        if known := _KNOWN_IMAGES.get(picture):
            _KNOWN_IMAGES.move_to_end(picture)
            return dict(known)
        pages = _KNOWN_PAGES.get(asked)
        pending = _PENDING.get(asked)
        if pages is not None:
            _KNOWN_PAGES.move_to_end(asked)
        elif asked is not None and pending is None:
            _PENDING[asked] = Future()
    if pages is not None:
        return json.loads(pages)
    if pending is not None:
        return json.loads(pending.result())
    try:
        info, payload = _run_decoder(data, mime, convert)
        with _DECODER_LOCK:
            if picture:
                _KNOWN_IMAGES[picture] = dict(info)
                while len(_KNOWN_IMAGES) > MAX_KNOWN_IMAGES:
                    _KNOWN_IMAGES.popitem(last=False)
            elif asked and len(payload) <= MAX_KNOWN_PAGE_BYTES:
                _KNOWN_PAGES[asked] = payload
                while (
                    len(_KNOWN_PAGES) > MAX_KNOWN_PAGES or sum(map(len, _KNOWN_PAGES.values())) > MAX_KNOWN_PAGE_BYTES
                ):
                    _KNOWN_PAGES.popitem(last=False)
            if asked is not None:
                _PENDING.pop(asked).set_result(payload)
        return info
    except BaseException as exc:
        if asked is not None:
            with _DECODER_LOCK:
                _PENDING.pop(asked).set_exception(exc)
        raise


def _run_decoder(data, mime, convert):
    from .registry import process as bridge_env

    ticket = object()
    if not _SLOTS.acquire(timeout=min(_TIMEOUT, DECODER_QUEUE_S)):
        error = MediaError("Media decoder busy.", code="media_busy", status_code=429)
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
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        if child.returncode == 3:
            if child.stdout:
                raise MediaError(json.loads(child.stdout), code="media_too_large", status_code=413)
            raise too_large("Decoder memory bytes", "allocation failed", _MEMORY, "Reduce the input resolution.")
        if child.returncode == 2:
            raise MediaError("Invalid or unsupported media encoding. Use static images or a client conversion tool.")
        if child.returncode == 0:
            return json.loads(child.stdout), child.stdout
    except subprocess.TimeoutExpired:
        raise MediaError("Media decoder timed out.", code="media_timeout", status_code=413) from None
    except (OSError, ValueError):
        pass
    finally:
        with _DECODER_LOCK:
            _DECODERS.pop(ticket, None)
        _SLOTS.release()
    raise MediaError(
        "Media decoder unavailable. Convert locally or use a client tool.", code="media_unavailable", status_code=503
    )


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
