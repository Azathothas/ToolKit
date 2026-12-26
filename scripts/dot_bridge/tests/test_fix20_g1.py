# SPDX-License-Identifier: 0BSD
"""Offline regressions for direct file inputs and extracted worker answers."""

import base64
import hashlib
from unittest.mock import Mock

import pytest
from PIL import Image
from test_fix_f import tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_w3_a import wav_data

from dot_bridge import agent_spec
from dot_bridge.errors import BridgeError
from dot_bridge.input_files import InputFileError, prepare_inputs, read_inputs
from dot_bridge.result_files import ResultFileError, TurnArtifacts, client_files, extract_files, file_blocks

# Round 8, M8. The exact payload from work/image/probe.png, including its terminating LF.
PROBE = (
    "iVBORw0KGgoAAAANSUhEUgAAAPAAAAB4CAMAAAD7aI8VAAAADFBMVEX/AAAAAP////8AAABhY2ZyAAABUklEQVR4AWMYKMA4QGDU"
    "w6MeHvXwqIdHPTzq4VEPj3p41MOjHh718KiHRz086uFRD496eNTDI9vDTAMERj086uFRD496mEIPM5MMEB5mJhKMenjUw6MeHvXw"
    "qIdHPTzq4VEPj0wPEwuweZhYwAwHox4e9fCoh0c9POrhUQ+PenjUw6MehnmYGQ6YKACjHh718KiHRz086uFRD496eNTDox6GeZgZ"
    "DpiIBMx4ARMcjHp41MOjHh718KiHRz086uFRD49MDzPDAROVATMcjHp41MOjHh718KiHRz086uFRD496eNTDox4e9fCoh0c9POrh"
    "UQ+PenjUwwPrYWYiARMcjHp41MOjHh718KiHRz086uFRD49MD9MDjHp41MOjHh71MN0B4wCBUQ+PenjUw6MeHvXwqIdHPTzq4VEP"
    "j3p41MOjHh718KiHRz086uFRDw95DwMA5V56qcCBUdkAAAAASUVORK5CYII=\n"
)
GOOD = "=== FILE: first.txt ===\nsafe\n=== END FILE ===\n"


def result(dispatcher, answer, **kwargs):
    d, bundle = dispatcher
    bundle.asb.script = respond(answer)
    tool(d, "spawn", name="writer", prompt="go")
    wait_ready(d, ["writer"])
    return tool(d, "result", name="writer", extract_files=True, **kwargs)["structuredContent"]


def test_round8_png_fence(dispatcher, tmp_path):
    answer = f'Left: Red | Right: Blue | Number: 73\n\n```base64 filename="probe.png"\n{PROBE}```'
    out = result(dispatcher, answer, dest="work/image", expected_files=["probe.png"])
    (receipt,) = out["written"]
    path = tmp_path / "work/image/probe.png"
    data = path.read_bytes()
    assert len(data) == receipt["bytes"] == 419
    PROBE_PINNED_SHA256 = "35c2361f5f7ed3a16ce6bcf3b8d4e800db12385897efabe00656a3b87d0f9ef1"
    assert hashlib.sha256(data).hexdigest() == receipt["sha256"] == PROBE_PINNED_SHA256
    span = receipt["source_span"]
    assert answer[span["start"] : span["end"]] == PROBE
    with Image.open(path) as image:
        assert image.format == "PNG" and image.size == (240, 120)
        rgb = image.convert("RGB")
        assert rgb.getpixel((0, 0)) == (255, 0, 0)
        assert rgb.getpixel((239, 0)) == (0, 0, 255)


@pytest.mark.parametrize("label", ["path=a.bin", "file = 'a.bin'", 'filename="a.bin"'])
def test_fence_remote_bytes_and_text(label):
    text = f"~~~Base64 {label}\r\nAP8B\r\nAg==\r\n~~~\n```text path=base64.txt\nAP8=\n```"
    binary, plain = file_blocks(text)
    assert binary.content == b"\x00\xff\x01\x02"
    assert text[binary.start : binary.end] == "AP8B\r\nAg==\r\n"
    assert plain.content == "AP8=\n"
    first, second = client_files(extract_files(text))
    assert first["encoding"] == "base64" and first["content"] == "AP8BAg=="
    assert "encoding" not in second and second["content"] == plain.content


def test_invalid_fence_base64():
    with pytest.raises(ResultFileError, match="Invalid base64"):
        extract_files("```base64 path=note.txt\nnot base64!\n```")


@pytest.mark.parametrize(
    "tail",
    [
        f"=== FILE: probe.png ===\n{PROBE}=== END FILE ===",
        "=== FILE: probe.png (base64) ===\nYWJj\n=== END FILE ===",
        "```base64 filename=probe.png\nYWJj\n```",
        "```text file=probe.png\nplain\n```",
    ],
)
def test_mismatch_atomic(dispatcher, tmp_path, tail):
    target = tmp_path / "probe.png"
    target.write_bytes(b"old")
    out = result(dispatcher, GOOD + tail, save_to="answer", overwrite=True, allow_partial=True)
    assert out.get("code") == "file_type_mismatch"
    assert out["error_code"] in agent_spec.ERROR_CODES
    assert all(s in out["error"] for s in ("writer", "probe.png", "PNG", "(base64)", "worker_send"))
    assert target.read_bytes() == b"old"
    assert not (tmp_path / "first.txt").exists() and not (tmp_path / "answer").exists()


@pytest.mark.parametrize(
    ("suffix", "header"),
    [
        ("PNG", b"\x89PNG\r\n\x1a\n"),
        ("jpg", b"\xff\xd8\xff"),
        ("jpeg", b"\xff\xd8\xff"),
        ("gif", b"GIF87a"),
        ("gif", b"GIF89a"),
        ("webp", b"RIFF....WEBP"),
        ("bmp", b"BM"),
        ("ico", b"\0\0\1\0"),
        ("pdf", b"%PDF-"),
        ("zip", b"PK\x03\x04"),
        ("zip", b"PK\x05\x06"),
        ("gz", b"\x1f\x8b"),
        ("7z", b"7z\xbc\xaf\x27\x1c"),
        ("wasm", b"\0asm"),
        ("tiff", b"II*\0"),
        ("tif", b"MM\0*"),
        ("xz", b"\xfd7zXZ\0"),
        ("bz2", b"BZh"),
        ("rar", b"Rar!\x1a\x07\x01\0"),
        ("docx", b"PK\x03\x04"),
        ("wav", b"RIFF....WAVE"),
        ("mp3", b"ID3"),
        ("mp4", b"\0\0\0\x18ftyp"),
        ("webm", b"\x1aE\xdf\xa3"),
        ("ogg", b"OggS"),
        ("flac", b"fLaC"),
    ],
)
def test_extension_signatures(suffix, header):
    path = f"dir/x.{suffix}"

    def block(data):
        return f"=== FILE: {path} (base64) ===\n{base64.b64encode(data).decode()}\n=== END FILE ==="

    assert extract_files(block(header)) == [(path, header)]
    with pytest.raises(ResultFileError) as error:
        extract_files(block(b"RIFF....NOPE"))
    assert error.value.code == "file_type_mismatch"


def test_plain_extensions_and_explicit_encoding():
    assert extract_files("```path=note.txt\nAP8=\n```") == [("note.txt", "AP8=\n")]
    assert extract_files("```base64 path=note.txt\nAP8=\n```") == [("note.txt", b"\0\xff")]
    assert extract_files("=== FILE: note.md ===\n%PDF-\n=== END FILE ===") == [("note.md", "%PDF-\n")]


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
@pytest.mark.parametrize("source", ["data_base64", "text/plain", "resource", "local"])
def test_bom_refusal_before_upload(tmp_path, encoding, source):
    data = "\ufeffcaf\u00e9 \U0001f9ea".encode(encoding)
    encoded = base64.b64encode(data).decode()
    if source == "local":
        item = "note.txt"
        (tmp_path / item).write_bytes(data)
    elif source == "resource":
        item = {"type": "resource", "resource": {"blob": encoded, "mimeType": "text/plain"}}
    else:
        item = {"path": "note.txt", "data_base64": encoded}
        if source == "text/plain":
            item["mimeType"] = source
    files = read_inputs(tmp_path, [item])
    with pytest.raises(InputFileError) as error:
        prepare_inputs(files, False)
    assert all(
        s in str(error.value) for s in ("files[0]", encoding[:6].upper(), "UTF-8", "worker_spawn", "worker_send")
    )
    if source in ("data_base64", "local"):
        assert prepare_inputs(files, True)[0].data == data
    else:
        with pytest.raises(InputFileError, match="UTF-8"):
            prepare_inputs(files, True)


def test_non_utf8_input_guidance(tmp_path):
    (tmp_path / "latin1.txt").write_bytes(b"caf\xe9")
    with pytest.raises(InputFileError) as error:
        prepare_inputs(read_inputs(tmp_path, ["latin1.txt"]), False)
    message = str(error.value)
    assert "UTF-8" in message and message.index("base64") < message.index("environment=managed")


@pytest.mark.parametrize("mime", [None, "application/octet-stream"])
def test_binary_input_alternatives(mime):
    item = {"path": "x.bin", "data_base64": "AP8="}
    if mime:
        item["mimeType"] = mime
    files = read_inputs(None, [item])
    with pytest.raises(BridgeError) as error:
        prepare_inputs(files, False)
    assert error.value.code == ("unsupported_media" if mime else "input_file_refused")
    assert all(s in str(error.value) for s in ("base64", "content", "environment=managed", "worker_spawn", "files[0]"))
    assert prepare_inputs(files, True)[0].data == b"\0\xff"


def test_audio_input_alternatives():
    item = {"type": "audio", "mimeType": "audio/wav", "data": base64.b64encode(wav_data()).decode()}
    with pytest.raises(BridgeError) as error:
        prepare_inputs(read_inputs(None, [item]), False)
    assert error.value.code == "unsupported_media"
    assert all(s in str(error.value) for s in ("audio", "files[0]", "environment=managed", "base64", "content"))


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("tail", ["=== FILE: broken.txt ===\nopen", "```path=broken.txt\nopen"])
def test_incomplete_manifest(dispatcher, tmp_path, partial, tail):
    out = result(dispatcher, GOOD + tail, expected_files=["first.txt"], allow_partial=partial)
    assert out["files_incomplete"] == ["broken.txt"]
    if partial:
        assert (tmp_path / "first.txt").read_bytes() == b"safe\n"
    else:
        assert out["written"] == [] and not (tmp_path / "first.txt").exists()
        assert out["repair_call"]["tool"] == "worker_send"


@pytest.mark.parametrize("marker", ["=== END FILE ===", "=== END FILE: sample.txt ===", "=== FILE typo ==="])
def test_ambiguous_marker_help(marker):
    with pytest.raises(ResultFileError, match=r"worker_send.*\(base64\)"):
        extract_files(f"=== FILE: docs.md ===\nExample\n{marker}\n=== END FILE ===")


def test_literal_file_examples():
    doc = "Usage example\n```text\n=== FILE: sample.txt ===\nhello\n=== END FILE ===\n```\n"
    with pytest.raises(ResultFileError, match=r"Missing END FILE.*worker_send.*docs.md \(base64\)"):
        extract_files(f"=== FILE: docs.md ===\n{doc}=== END FILE ===")
    assert extract_files(f"````markdown path=docs.md\n{doc}````") == [("docs.md", doc)]
    encoded = base64.b64encode(doc.encode()).decode()
    assert extract_files(f"=== FILE: docs.md (base64) ===\n{encoded}\n=== END FILE ===") == [("docs.md", doc.encode())]


@pytest.mark.parametrize("save", ["work/odd/bytes.bin", "WORK\\odd", "work/odd/bytes.bin/sub"])
def test_save_collision(dispatcher, tmp_path, save):
    body = "=== FILE: bytes.bin (base64) ===\nDQoA/w0K\n=== END FILE ==="
    out = result(dispatcher, body, dest="work/odd", save_to=save, expected_files=["bytes.bin"], limit=1)
    assert all(s in out["error"] for s in ("save_to", "extract_files", "bytes.bin", "writer", "worker_result"))
    assert not (tmp_path / "work").exists()


def test_duplicate_expected(dispatcher, tmp_path):
    out = result(dispatcher, GOOD, expected_files=["first.txt", "FIRST.txt"])
    assert all(s in out["error"] for s in ("expected_files[0]", "expected_files[1]", "worker_result"))
    assert not (tmp_path / "first.txt").exists()


def test_duplicate_source(dispatcher, tmp_path):
    out = result(dispatcher, GOOD + GOOD.replace("first", "FIRST"))
    assert all(s in out["error"] for s in ("extract_files", "writer", "first.txt", "FIRST.txt", "worker_send"))
    assert "expected_files" not in out["error"]
    assert not (tmp_path / "first.txt").exists()


def test_duplicate_assignments(dispatcher, tmp_path):
    d, bundle = dispatcher
    bundle.asb.script = respond(GOOD)
    tool(d, "spawn", name="pair", assignments=[dict(name=n, prompt="go") for n in ("left", "right")])
    wait_ready(d, ["pair"], all=True)
    out = tool(d, "result", name="pair", extract_files=True)["structuredContent"]
    assert all(s in out["error"] for s in ("extract_files", "left", "right", "worker_result"))
    assert not (tmp_path / "first.txt").exists()


@pytest.mark.parametrize("field", ["files", "outputs"])
def test_input_folder_conflict(field):
    with pytest.raises(InputFileError) as error:
        read_inputs(None, [dict(path=p, content="") for p in ["pkg", "Pkg/note"]], field=field)
    assert all(s in str(error.value) for s in (f"{field}[0]", f"{field}[1]", "Pkg/note", "pkg", "worker_spawn"))


@pytest.mark.parametrize("duplicate", ["expected_files", "export_artifacts"])
def test_artifact_conflict_source(duplicate):
    store, writer = Mock(), Mock()
    items = [{"path": "out/note", "assignment": "worker"}]
    expected = ["note", "NOTE"]
    if duplicate == "export_artifacts":
        items.append({"path": "NOTE", "assignment": "worker"})
        expected = None
    with pytest.raises(ResultFileError) as error:
        TurnArtifacts.export(
            store, {"artifacts": items}, writer, None, False, strip_prefix="out", expected_files=expected
        )
    assert all(s in str(error.value) for s in (duplicate, "note", "NOTE", "worker_result"))
    writer.write_many.assert_not_called()
