# SPDX-License-Identifier: 0BSD
"""Wave 3 media, decoder boundaries and authenticated files. Offline fixtures only."""

import base64
import hashlib
import io
import json
import socket
import struct
import subprocess
import wave
import zlib
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from PIL import Image, ImageDraw

from dot_bridge import artifacts, documents, media
from dot_bridge.artifacts import ArtifactStore, handle_files
from dot_bridge.media import MediaBudget, MediaError, binary_part, normalize_parts, validate_parts


def encoded(data):
    return base64.b64encode(data).decode()


def picture(fmt="PNG", **kwargs):
    buf = io.BytesIO()
    im = Image.new("RGB", (96, 48), "cyan")
    ImageDraw.Draw(im).text((8, 8), "LIME 482", fill="black")
    im.save(buf, fmt, **kwargs)
    return buf.getvalue()


def sound_and_video():
    """The library for sound and video. A Windows without a desktop lacks system files that it needs."""
    return pytest.importorskip("av", reason="this system cannot load the media library", exc_type=ImportError)


def wav_data():
    sound_and_video()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as writer:
        writer.setparams((1, 2, 16000, 0, "NONE", "NONE"))
        writer.writeframes(bytes(32000))
    return buf.getvalue()


def pdf_text():
    # Minimal single page with an actual text layer.
    commands = b"BT /F1 20 Tf 20 40 Td (LIME 482) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 220 110] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(commands) + commands + b"\nendstream",
    ]
    pdf = b"%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    start = len(pdf)
    pdf += b"xref\n0 6\n0000000000 65535 f \n"
    for pos in offsets:
        pdf += b"%010d 00000 n \n" % pos
    return pdf + b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%" % start + b"%EOF\n"


@pytest.mark.parametrize(
    "fmt,mime", [("PNG", "image/png"), ("GIF", "image/gif"), ("WEBP", "image/webp"), ("JPEG", "image/jpeg")]
)
def test_image_metadata_and_round_trip(fmt, mime):
    raw = picture(fmt)
    part = binary_part(raw, detail="high")
    assert part.mime == mime and part.pixels == 96 * 48
    assert part.sha256 == hashlib.sha256(raw).hexdigest() and part.size == len(raw)
    assert encoded(raw) not in repr(part) + json.dumps(part.canonical())
    assert normalize_parts(part.to_input()) == [part]


def test_protocol_order_and_tool_call():
    data = encoded(picture())
    url = "data:image/png;base64," + data
    parts = normalize_parts(
        [
            "before",
            {"type": "image_url", "image_url": {"url": url, "detail": "low"}},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}},
            {"type": "resource", "resource": {"uri": "file:///ignored", "blob": data, "mimeType": "image/png"}},
            {"type": "image", "data": data, "mimeType": "image/png"},
            {"type": "file", "file": {"file_data": "data:text/plain;base64," + encoded(b"after")}},
            {"type": "document", "source": {"type": "text", "data": "end", "media_type": "text/plain"}},
        ],
        role="tool",
        call_id="call_1",
    )
    assert [p.text for p in parts] == ["before", "", "", "", "", "after", "end"]
    assert all(p.role == "tool" and p.call_id == "call_1" for p in parts)
    assert parts[1].detail == "low"
    assert parts[1].canonical() != parts[2].canonical()
    assert parts[2] == parts[3] == parts[4]
    assert "before" not in repr(parts)


@pytest.mark.parametrize(
    "invalid", ["", "A===", "-___", "AB==", "AQ==\n", "AQ==AAAA", "AA=", "AQ====", "\U0001f605", None]
)
def test_strict_base64(invalid):
    with pytest.raises(MediaError):
        media.decode_base64(invalid)


@pytest.mark.parametrize(
    "block",
    [
        {"type": "input_image", "image_url": "file:///private"},
        {"type": "localImage", "path": "C:/private"},
        {"type": "input_file", "file_url": "C:/private"},
        {"type": "resource", "resource": {"uri": "https://private"}},
        {"type": "input_image", "file_id": "private", "image_url": "https://private"},
        {"type": "image", "data": "AA==", "mimeType": "image/svg+xml"},
        {"type": "image", "text": "private"},
        {"type": "text", "text": "hidden", "image_url": "private"},
        {"type": "file", "file": {"file_data": "AA==", "path": "private"}},
        {"type": "input_file", "file_data": "data:text/plain;base64,AA=="},
        {"type": "input_file", "file_data": "data:text/plain;base64,/w=="},
        {"type": "image", "data": encoded(picture()), "detail": "private"},
        {"type": "image", "data": encoded(picture()), "mimeType": "image/jpeg"},
        {"type": "audio", "data": encoded(picture())},
        {"type": "input_image", "image_url": "data:image/png," + encoded(picture())},
        {"type": "image", "source": {"type": "base64", "media_type": "image/gif", "data": encoded(picture())}},
        {"type": "input_audio", "input_audio": {"format": "ogg", "data": "AA=="}},
    ],
)
def test_refuse_untrusted_sources(block):
    with pytest.raises(MediaError) as err:
        normalize_parts(block)
    assert "private" not in str(err.value)


def test_aggregate_across_requests_and_converted_parts(monkeypatch):
    budget = MediaBudget()
    block = {"type": "input_file", "file_data": "data:text/plain;base64,YQ=="}
    assert len(normalize_parts(["unmodified"] * 100, budget=budget)) == 100
    normalize_parts([block] * 32, budget=budget)
    with pytest.raises(MediaError) as err:
        normalize_parts(block, budget=budget)
    assert err.value.status_code == 413
    raw = b"a" * media.MAX_FILE_BYTES
    doc = binary_part(raw, "text/plain")
    validate_parts([doc] * 4)
    with pytest.raises(MediaError):
        validate_parts([doc] * 5)
    with pytest.raises(MediaError):
        media.decode_base64(encoded(raw + b"a"))
    with pytest.raises(MediaError):
        binary_part(raw + b"a", "text/plain")
    monkeypatch.setattr(media, "MAX_TOTAL_BYTES", len(picture("PDF")))
    monkeypatch.setattr(documents, "converted_parts", lambda *_: [media.text_part("x" * 10000)])
    with pytest.raises(MediaError):
        normalize_parts({"type": "input_file", "file_data": encoded(picture("PDF"))})


def test_static_only_decode_limits_and_truncation(monkeypatch):
    raw = picture()
    animated = picture("GIF", save_all=True, append_images=[Image.new("RGB", (96, 48), "red")])
    for data in (animated, raw[:40], picture("JPEG")[:200], b"RIFF0000WEBPbad", b"%PDF-missing pages", b"ID3garbage"):
        with pytest.raises(MediaError):
            binary_part(data)
    for width, height in [(8193, 1), (5000, 5000), (100000, 100000)]:
        ihdr = b"IHDR" + struct.pack(">II", width, height) + raw[24:29]
        bomb = raw[:12] + ihdr + struct.pack(">I", zlib.crc32(ihdr)) + raw[33:]
        with pytest.raises(MediaError):
            binary_part(bomb)
    monkeypatch.setattr(media, "MAX_TOTAL_PIXELS", 96 * 48)
    with pytest.raises(MediaError):
        validate_parts([binary_part(raw)] * 2)


def test_isolated_pdf_both_layers():
    parts = normalize_parts(
        {
            "type": "document",
            "source": {"type": "base64", "media_type": "application/pdf", "data": encoded(pdf_text())},
        },
        role="tool",
        call_id="x",
    )
    assert [p.kind for p in parts] == ["text", "image"]
    assert "LIME 482" in parts[0].text and "page 1/1" in parts[0].text
    assert parts[1].call_id == "x" and parts[1].role == "tool" and parts[1].detail == "high"
    assert binary_part(parts[1].data).pixels == 440 * 220
    page = Image.new("RGB", (8, 8), "red")
    scanned = binary_part(picture("PDF", save_all=True, append_images=[page]))
    rows = documents.expand(scanned)
    assert len(rows) == 4 and rows[1].pixels == 96 * 48 * 4 and rows[3].pixels == 8 * 8 * 4
    assert "LIME" not in rows[0].text
    with pytest.raises(MediaError) as exc:
        binary_part(picture("PDF", save_all=True, append_images=[page] * documents.MAX_PAGES))
    assert exc.value.status_code == 413


def test_decoder_failure_and_deadline(monkeypatch):
    def hang(cmd, **kwargs):
        assert "-I" in cmd and kwargs["timeout"] == 15 and kwargs["stderr"] == subprocess.DEVNULL
        assert "secret" not in kwargs["env"].values()
        raise subprocess.TimeoutExpired(cmd, 15)

    monkeypatch.setenv("MEDIA_TEST_SECRET", "secret")
    monkeypatch.setattr(subprocess, "run", hang)
    with pytest.raises(MediaError) as err:
        binary_part(picture("PDF"))
    assert err.value.code == "media_timeout"
    assert "in 15 s" in str(err.value) and "Send it smaller" in str(err.value)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 4))
    with pytest.raises(MediaError) as err:
        binary_part(picture("PDF"))
    assert err.value.code == "media_unavailable"


def test_audio_decode():
    raw = wav_data()
    part = binary_part(raw)
    assert part.audio_seconds == 1
    assert normalize_parts(part.to_input()) == [part]
    with pytest.raises(MediaError):
        binary_part(raw[:-500])


def test_sampled_video_preserves_audio():
    av = sound_and_video()
    buf = io.BytesIO()
    with av.open(buf, "w", format="mp4") as container:
        stream = container.add_stream("mpeg4", rate=12)
        stream.codec_context.width = 64
        stream.codec_context.height = 48
        stream.codec_context.pix_fmt = "yuv420p"
        sound = container.add_stream("aac", rate=16000)
        sound.codec_context.layout = "mono"
        for i in range(12):
            video = av.VideoFrame(64, 48, "yuv420p")
            for plane in video.planes:
                plane.update(bytes([i * 10]) * plane.buffer_size)
            container.mux(stream.encode(video))
        container.mux(stream.encode(None))
        audio = av.AudioFrame(format="s16", layout="mono", samples=16000)
        audio.sample_rate = 16000
        audio.planes[0].update(bytes(32000))
        container.mux(sound.encode(audio))
        container.mux(sound.encode(None))
    parts = normalize_parts({"type": "video", "data": encoded(buf.getvalue())})
    assert "sampled" in parts[0].text and "mono" in parts[0].text
    assert 1 < sum(p.kind == "image" for p in parts) <= 8
    assert parts[-1].kind == "audio" and binary_part(parts[-1].data).mime == "audio/wav"


@pytest.fixture
def store():
    server = ArtifactStore()
    try:
        yield server
    finally:
        server.close()


def upload(scope, raw=None, mime="image/png", purpose="user_data"):
    request = httpx.Request(
        "POST",
        "https://example.invalid/v1/files",
        data={"purpose": purpose},
        files={"file": ("private-client-name.png", raw or picture(), mime)},
    )
    return handle_files(scope, "POST", "/v1/files", content_type=request.headers["content-type"], body=request.read())


def test_files_http_lifecycle_and_custody(store):
    scope = store.scope("p1", "a1")
    status, mime, body = upload(scope, purpose="vision")
    assert (status, mime) == (200, "application/json")
    assert b"private-client-name" not in body and encoded(picture()).encode() not in body
    info = json.loads(body)
    key = info["id"]
    path = f"/v1/files/{key}"
    assert info["purpose"] == "vision" and info["bytes"] == len(picture())
    assert info["sha256"] == hashlib.sha256(picture()).hexdigest()
    assert info["expires_at"] - info["created_at"] == 3600
    assert handle_files(scope, "GET", path)[2] == body
    assert handle_files(scope, "GET", path + "/content") == (200, "image/png", picture())
    assert normalize_parts({"type": "input_image", "file_id": key}, files=scope)[0].data == picture()
    for other in (store.scope("p2", "a1"), store.scope("p1", "a2")):
        for method, route in (("GET", path), ("GET", path + "/content"), ("DELETE", path)):
            with pytest.raises(MediaError) as err:
                handle_files(other, method, route)
            assert err.value.status_code == 404
        with pytest.raises(MediaError):
            normalize_parts({"type": "input_file", "file_id": key}, files=other)
    with pytest.raises(MediaError):
        scope.get(key, purpose="user_data")
    assert json.loads(handle_files(scope, "DELETE", path)[2])["deleted"]
    with pytest.raises(MediaError):
        scope.get(key)
    with pytest.raises(MediaError):
        scope.delete(key)


def test_auth_and_expiry():
    now = [100]
    store = ArtifactStore(ttl=5, clock=lambda: now[0])
    try:
        for p, a in [("", "a"), ("loopback-anon", "a"), ("p", "")]:
            with pytest.raises(MediaError) as err:
                store.scope(p, a)
            assert err.value.status_code == 401
        with pytest.raises(MediaError):
            handle_files(None, "GET", "/v1/files/private")
        scope = store.scope("p", "a")
        key = scope.put(b"body", "text/plain").id
        now[0] += 5
        for bad in (key, "file-unrelated", "../../private", []):
            with pytest.raises(MediaError) as err:
                scope.get(bad)
            assert err.value.code == "file_not_found"
        assert not store._entries
    finally:
        store.close()


def test_no_hidden_file_replay_and_capacity(store, monkeypatch):
    scope = store.scope("person", "account")
    generated = scope.put(picture(), purpose="generated")
    assert scope.get(generated.id, purpose="generated") == generated
    with pytest.raises(MediaError):
        scope.resolve(generated.id)
    monkeypatch.setattr(artifacts, "MAX_FILES", 1)
    with pytest.raises(MediaError) as err:
        scope.put(b"small", "text/plain")
    assert err.value.code == "file_store_full"

    def remove(_):
        try:
            return scope.delete(generated.id)["deleted"]
        except MediaError:
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(remove, range(8))) == 1
    monkeypatch.setattr(artifacts, "MAX_STORE_BYTES", 2)
    with pytest.raises(MediaError):
        scope.put(b"abc", "text/plain")
    item = scope.put(b"ok", "text/plain")
    store.close()
    with pytest.raises(MediaError):
        scope.get(item.id)


def test_invalid_form(store):
    scope = store.scope("p", "a")
    for data, mime, purpose in [
        (picture(), "image/jpeg", "vision"),
        (b"raw", "application/octet-stream", "user_data"),
        (b"raw", "text/plain", "vision"),
        (picture(), "image/png", "generated"),
    ]:
        with pytest.raises(MediaError) as err:
            upload(scope, data, mime, purpose)
        assert "private-client-name" not in str(err.value)
    for body in [
        b"bad",
        b"--x\r\n" + (b'Content-Disposition: form-data; name="file"\r\n\r\nstuff\r\n--x\r\n' * 2),
        b"--x\r\n" + b"a" * 8200 + b"\r\n--x\r\nbad\r\n--x--",
    ]:
        with pytest.raises(MediaError):
            handle_files(scope, "POST", "/v1/files", content_type="multipart/form-data; boundary=x", body=body)


def test_url_opt_in_and_credentials(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected DNS resolution")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    for url, enabled in [
        ("https://example.org/?sig=private", False),
        ("http://example.org", True),
        ("https://" + "user:pass" + "@example.org/", True),
        ("https://example.org:8080/", True),
    ]:
        with pytest.raises(MediaError) as err:
            normalize_parts({"type": "image_url", "image_url": url}, allow_https=enabled)
        assert "private" not in str(err.value)


@pytest.mark.parametrize(
    "private",
    [
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "::1",
        "fe80::1",
        "::ffff:127.0.0.1",
        "224.0.0.1",
        "100.64.1.1",
        "2002:7f00:1::",
    ],
)
def test_redirect_rechecks_and_pins_numeric_address(monkeypatch, private):
    lookups = []
    connects = []
    requests = []

    def resolve(host, *args, **kwargs):
        lookups.append(host)
        ip = "8.8.8.8" if len(lookups) == 1 else private
        return [(0, 0, 0, "", (ip, 443))]

    class Socket:
        def __init__(self, *args):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def settimeout(self, value):
            assert 0 < value <= 10

        def connect(self, target):
            connects.append(target)

        def sendall(self, data):
            requests.append(data)

        def close(self):
            pass

    class Response(Socket):
        status = 302

        def getheader(self, name):
            assert name == "Location"
            return "https://redirect.example/test?sig=private"

    def tls(self, sock, *, server_hostname):
        assert server_hostname == "public.example"
        return sock

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8000")
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "socket", Socket)
    monkeypatch.setattr(media.ssl.SSLContext, "wrap_socket", tls)
    monkeypatch.setattr(media._PinnedHTTPS, "getresponse", lambda self: Response())
    with pytest.raises(MediaError) as err:
        normalize_parts({"type": "image_url", "image_url": "https://public.example/a"}, allow_https=True)
    assert "private" not in str(err.value)
    assert lookups == ["public.example", "redirect.example"]
    assert connects == [("8.8.8.8", 443)]
    assert len(requests) == 1 and b"Authorization" not in requests[0] and b"Cookie" not in requests[0]


def test_remote_body_bounded(monkeypatch):
    class Response:
        status = 200
        length = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def getheader(self, key, default=""):
            return "image/png" if key == "Content-Type" else default

        def read1(self, count):
            return b"a" * count

    monkeypatch.setattr(media._PinnedHTTPS, "request", lambda *a, **kw: None)
    monkeypatch.setattr(media._PinnedHTTPS, "getresponse", lambda self: Response())
    with pytest.raises(MediaError) as err:
        normalize_parts({"type": "input_image", "image_url": "https://test.example/a"}, allow_https=True)
    assert err.value.status_code == 413


def test_allowed_https_uses_bytes_and_rechecks_type(monkeypatch):
    class Response:
        status = 200
        length = None
        mime = "image/png"

        def __enter__(self):
            self.data = io.BytesIO(picture())
            return self

        def __exit__(self, *args):
            self.data.close()

        def getheader(self, key, default=""):
            return self.mime if key == "Content-Type" else default

        def read1(self, count):
            return self.data.read(count)

    monkeypatch.setattr(media._PinnedHTTPS, "request", lambda *a, **kw: None)
    monkeypatch.setattr(media._PinnedHTTPS, "getresponse", lambda self: Response())
    block = {"type": "input_image", "image_url": "https://test.example/a?sig=private"}
    (part,) = normalize_parts(block, allow_https=True)
    assert part.data == picture() and "private" not in repr(part)
    Response.mime = "image/gif"
    with pytest.raises(MediaError) as err:
        normalize_parts(block, allow_https=True)
    assert "private" not in str(err.value)


def test_no_active_decoder_when_media_limit_exhausted(monkeypatch):
    budget = MediaBudget()
    budget.source.count = media.MAX_PARTS
    monkeypatch.setattr(documents, "inspect_media", lambda *a, **kw: pytest.fail("unexpected decode"))
    with pytest.raises(MediaError) as err:
        normalize_parts({"type": "image", "data": encoded(picture())}, budget=budget)
    assert err.value.status_code == 413


def test_upload_input_text_and_multipart_order(store):
    scope = store.scope("p", "a")
    boundary = b"form-boundary"
    body = (
        b'--form-boundary\r\nContent-Disposition: form-data; name="file"; filename="../../private.txt"\r\n'
        b'Content-Type: text/plain; charset="utf-8"\r\n\r\nplain text\r\n'
        b'--form-boundary\r\nContent-Disposition: form-data; name="purpose"\r\n\r\nuser_data\r\n'
        b"--form-boundary--"
    )
    _, _, response = handle_files(
        scope, "POST", "/v1/files", body=body, content_type=f'multipart/form-data; boundary="{boundary.decode()}"'
    )
    assert b"private" not in response
    file_id = json.loads(response)["id"]
    assert normalize_parts({"type": "input_file", "file_id": file_id}, files=scope)[0].text == "plain text"
    for invalid in [
        body.replace(b'name="purpose"', b'name="file"'),
        body.replace(b"plain text", b"bad\0"),
        body.replace(b"Content-Type:", b"Content-Type: text/plain\r\nContent-Type:"),
    ]:
        with pytest.raises(MediaError):
            handle_files(
                scope, "POST", "/v1/files", body=invalid, content_type="multipart/form-data; boundary=form-boundary"
            )
