# SPDX-License-Identifier: 0BSD
import hashlib
import json
import os
import time
from types import SimpleNamespace

import pytest
from test_fix20_g2b import call
from test_fix_f import finish_batch, server, tool
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_w3_a import pdf_text

from dot_bridge import retained_inputs
from dot_bridge.result_files import ResultFileError


def copy_block(source):
    return f"=== FILE: copy.bin (base64) ===\n@input {source}\n=== END FILE ==="


def saved_row(d, name="one"):
    with d.team.lock:
        return json.loads(d.team._path(name).read_bytes())


def verified_copy(d, tmp_path, turn, dest, data, name="one"):
    result = call(d, "result", name=name, turn=turn, extract_files=True, dest=dest, ack=True)
    assert result["written"] and (tmp_path / dest / "copy.bin").read_bytes() == data


def refused_copy(d, tmp_path, turn, dest, name="one"):
    result = tool(d, "result", name=name, turn=turn, extract_files=True, dest=dest)
    assert result["isError"] and result["structuredContent"]["error_code"] == "result_file_refused"
    assert not (tmp_path / dest).exists()
    return result["structuredContent"]


def test_pdf_is_retained_for_same_member(dispatcher, tmp_path):
    d, bundle = dispatcher
    data = pdf_text() + b"%\xff\n"
    (tmp_path / "private.pdf").write_bytes(data)
    bundle.asb.script = respond(copy_block("private.pdf"))
    call(d, "spawn", name="one", prompt="copy", files=["private.pdf"])
    finish_batch(d, "one")
    verified_copy(d, tmp_path, 1, "first", data)
    call(d, "send", name="one", message="copy again")
    finish_batch(d, "one", 2)
    assert "extract_files" in call(d, "result", name="one", turn=2)["delivery_modes"]
    verified_copy(d, tmp_path, 2, "later", data)
    verified_copy(d, tmp_path, 1, "history", data)


@pytest.mark.parametrize("limit", ["bytes", "files"])
def test_caps_evict_whole_oldest_turn(dispatcher, tmp_path, monkeypatch, limit):
    d, bundle = dispatcher
    assert (retained_inputs.MAX_STORE_BYTES, retained_inputs.MAX_FILES) == (128 << 20, 256)
    monkeypatch.setattr(
        retained_inputs, "MAX_STORE_BYTES" if limit == "bytes" else "MAX_FILES", 7 if limit == "bytes" else 3
    )
    bundle.asb.script = respond(copy_block("a"))
    call(d, "spawn", name="one", prompt="copy", files=[dict(path="a", content="aa"), dict(path="b", content="bb")])
    finish_batch(d, "one")
    originals = set(d.team.root.glob("*.blob"))
    assert len(originals) == 2
    for turn, body in ((2, "ccc"), (3, "d")):
        call(d, "send", name="one", message="copy", files=[dict(path="a", content=body)])
        finish_batch(d, "one", turn)
        physical = list(d.team.root.glob("*.blob"))
        assert (len(physical), sum(p.stat().st_size for p in physical)) == ((3, 7) if turn == 2 else (2, 4))
    assert all(not p.exists() for p in originals)
    assert set(saved_row(d)["input_text"]) == {"2", "3"}
    refused_copy(d, tmp_path, 1, "evicted")
    verified_copy(d, tmp_path, 2, "second", b"ccc")
    verified_copy(d, tmp_path, 3, "third", b"d")
    assert call(d, "close", name="one", discard_unread=True)["name_free"]
    assert not list(d.team.root.glob("*.blob"))


@pytest.mark.parametrize(
    "path",
    ["C:/Data/File.txt", "C:File.txt", "../File.txt", "Data\\File.txt", "data/File.txt", "Data/file.txt"],
)
def test_local_admission_requires_exact_spelling(dispatcher, tmp_path, path):
    d, _ = dispatcher
    folder = tmp_path / "Data"
    folder.mkdir()
    file = folder / "File.txt"
    file.write_bytes(b"abc")
    result = tool(d, "spawn", name="one", prompt="copy", files=[path])
    assert result["isError"] and result["structuredContent"]["error_code"] == "input_file_refused"
    assert not d.team._path("one").exists() and not list(d.team.root.glob("*.blob"))


@pytest.mark.parametrize(
    "path", ["C:/File.txt", "C:File.txt", "../File.txt", "Data\\File.txt", "Data/file.txt", "data/other.txt"]
)
def test_inline_send_rejects_alias_before_turn_reservation(dispatcher, path):
    d, bundle = dispatcher
    bundle.asb.script = respond("ok")
    call(d, "spawn", name="one", prompt="work", files=[dict(path="Data/File.txt", content="x")])
    finish_batch(d, "one")
    result = tool(d, "send", name="one", message="more", files=[dict(path=path, content="y")])
    assert result["isError"] and result["structuredContent"]["error_code"] == "input_file_refused"
    assert saved_row(d)["turn"] == 1 and len(list(d.team.root.glob("*.blob"))) == 1


@pytest.mark.parametrize(
    "reference", ["C:/Data/File.txt", "C:File.txt", "../Data/File.txt", "Data\\File.txt", "data/File.txt"]
)
def test_only_exact_reference_can_copy_on_admitted_turn(dispatcher, tmp_path, reference):
    d, bundle = dispatcher
    bundle.asb.script = respond(copy_block(reference))
    call(d, "spawn", name="one", prompt="copy", files=[dict(path="Data/File.txt", content="saved")])
    finish_batch(d, "one")
    refused_copy(d, tmp_path, 1, "wrong-spelling")


def test_interrupted_attachment_write_does_not_leave_extra_bytes(dispatcher, tmp_path, monkeypatch):
    d, bundle = dispatcher
    bundle.asb.script = respond(copy_block("a"))
    call(d, "spawn", name="one", prompt="copy", files=[dict(path="a", content="original")])
    finish_batch(d, "one")
    persist = d.team.artifacts.persist

    def fail_after_write(*args):
        persist(*args)
        raise ResultFileError("Simulated storage failure.")

    with monkeypatch.context() as patch:
        patch.setattr(d.team.artifacts, "persist", fail_after_write)
        failed = tool(d, "send", name="one", message="copy", files=[dict(path="a", content="new")])
    assert failed["isError"] and saved_row(d)["turn"] == 1
    assert [p.read_bytes() for p in d.team.root.glob("*.blob")] == [b"original"]
    verified_copy(d, tmp_path, 1, "original", b"original")
    call(d, "send", name="one", message="copy", files=[dict(path="a", content="new")])
    finish_batch(d, "one", 2)
    verified_copy(d, tmp_path, 2, "retried", b"new")


def test_owner_and_member_isolation_and_shared_close(dispatcher, tmp_path):
    d, bundle = dispatcher
    bundle.asb.script = respond(copy_block("private.txt"))
    call(
        d,
        "spawn",
        name="team",
        files=[dict(path="shared", content="common")],
        assignments=[
            dict(name="left", prompt="copy", files=[dict(path="private.txt", content="private")]),
            dict(name="right", prompt="copy"),
        ],
    )
    finish_batch(d, "team")
    verified_copy(d, tmp_path, 1, "owner", b"private", name="left")
    refused_copy(d, tmp_path, 1, "sibling", name="right")
    peer = server(tmp_path, bundle, result_root=tmp_path)
    try:
        assert "owning session" in refused_copy(peer, tmp_path, 1, "peer", name="left")["error"]
        peer.team.recovery_identity = "different-principal"
        assert tool(peer, "result", name="team", turn=1, extract_files=True, dest="principal")["isError"]
        assert not (tmp_path / "principal").exists()
    finally:
        peer.close()
    assert sorted(p.read_bytes() for p in d.team.root.glob("*.blob")) == [b"common", b"private"]
    assert call(d, "close", name="left", discard_unread=True)["name_free"]
    assert [p.read_bytes() for p in d.team.root.glob("*.blob")] == [b"common"]
    assert set(saved_row(d, "team")["input_text"]["1"]) == {"right"}
    assert call(d, "close", name="team", discard_unread=True)["name_free"]
    assert not list(d.team.root.glob("*.blob"))


@pytest.mark.parametrize("detach", [False, True])
def test_expiry_deletes_bytes_and_references_while_idle(dispatcher, tmp_path, monkeypatch, detach):
    d, bundle = dispatcher
    assert retained_inputs.TTL_SECONDS == 3600
    bundle.asb.script = respond(copy_block("sample"))
    call(d, "spawn", name="one", prompt="copy", files=[dict(path="sample", content="live")])
    finish_batch(d, "one")
    verified_copy(d, tmp_path, 1, "before", b"live")
    (blob,) = d.team.root.glob("*.blob")
    root = d.team.artifacts.root
    due, timer = retained_inputs._timers[root]
    assert due == pytest.approx(retained_inputs.expiry(blob), abs=60)
    if detach:
        d.close()
    assert timer.is_alive() and retained_inputs._timers[root] == (due, timer)
    # The hour passes by the clock of the module, and its own timer comes at that time.
    monkeypatch.setattr(retained_inputs, "time", SimpleNamespace(time=lambda: due + 1))
    retained_inputs.schedule(root, due - 1)
    deadline = time.monotonic() + 30
    while blob.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not blob.exists()
    assert not saved_row(d)["input_text"]
    if not detach:
        refused_copy(d, tmp_path, 1, "after")


@pytest.mark.parametrize("legacy", [False, True])
def test_startup_sweeps_expired_orphan_without_touching_outputs(dispatcher, tmp_path, legacy):
    d, bundle = dispatcher
    bundle.asb.script = respond(copy_block("sample"))
    call(d, "spawn", name="one", prompt="copy", files=[dict(path="sample", content="expired")])
    finish_batch(d, "one")
    (blob,) = d.team.root.glob("*-input-*.blob")
    if legacy:
        with d.team.lock:
            row = d.team._load(d.team._path("one"))
            reference = row["input_text"]["1"]["one"]["sample"]
            del reference["attachment"]
            blob = blob.rename(d.team.artifacts._blob(row["id"], 1, reference))
            d.team._save(row)
        verified_copy(d, tmp_path, 1, "legacy", b"expired")
    orphan = blob.with_name("0" * 32 + "-input-" + "0" * 64 + ".blob")
    orphan.write_bytes(b"orphan")
    old = time.time() - retained_inputs.TTL_SECONDS - 1
    temp = orphan.with_name("." + orphan.name + ".staged.tmp")
    temp.write_bytes(b"interrupted")
    for p in (blob, orphan, temp):
        os.utime(p, (old, old))
    row = saved_row(d)
    item = dict(path="output", bytes=1, sha256=hashlib.sha256(b"x").hexdigest(), durable=True)
    d.team.artifacts.persist(row["id"], 1, item, b"x")
    output = d.team.artifacts._blob(row["id"], 1, item)
    os.utime(output, (old, old))
    peer = server(tmp_path, bundle, result_root=tmp_path)
    try:
        assert not blob.exists() and not orphan.exists() and not temp.exists()
        assert not saved_row(d)["input_text"] and output.read_bytes() == b"x"
    finally:
        peer.close()
