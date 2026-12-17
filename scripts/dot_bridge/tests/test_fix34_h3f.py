# SPDX-License-Identifier: 0BSD
import pytest
from test_fix20_g2b import call
from test_fix_f import finish_batch, tool
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond

from dot_bridge.input_files import read_inputs
from dot_bridge.retained_inputs import restore_retry_files


@pytest.mark.parametrize("reference", ["absolute", "relative", "other_root"])
def test_copy_across_roots(dispatcher, tmp_path, reference):
    d, bundle = dispatcher
    roots = tuple(tmp_path / name for name in ("left", "right"))
    d.team.client_roots = roots
    key = "notes/source.md"
    sources = [root / key for root in roots]
    for number, path in enumerate(sources, 1):
        path.parent.mkdir(parents=True)
        path.write_bytes(f"turn {number}\r\n".encode())
    for number, path in enumerate(sources, 1):
        bundle.asb.script = respond("ok")
        if number == 1:
            call(d, "spawn", name="job", prompt="attach", files=[str(path)])
        else:
            call(d, "send", name="job", message="attach", files=[str(path)])
        finish_batch(d, "job", number)
        path.unlink()

    refs = (
        [str(p) for p in sources]
        if reference == "absolute"
        else [key if reference == "relative" else str(tmp_path / "unattached" / key)]
    )
    body = "\n".join(f"=== FILE: copy-{i}.md ===\n@input {ref}\n=== END FILE ===" for i, ref in enumerate(refs))
    bundle.asb.script = respond(body)
    call(d, "send", name="job", message="copy")
    finish_batch(d, "job", 3)
    reply = tool(d, "result", name="job", extract_files=True)
    page = reply["structuredContent"]
    if reference == "absolute":
        assert not reply["isError"], page.get("error")
        assert [w["source_turn"] for w in page["written"]] == [1, 2]
        assert [(roots[0] / f"copy-{i}.md").read_bytes() for i in range(2)] == [b"turn 1\r\n", b"turn 2\r\n"]
    else:
        assert reply["isError"] and page["code"] == "input_root_ambiguous"
        assert "root" in page["error"].lower()
        assert not (roots[0] / "copy-0.md").exists()


def test_restored_local_input_keeps_root(dispatcher, tmp_path):
    d, bundle = dispatcher
    source = tmp_path / "source.md"
    source.write_bytes(b"saved")
    bundle.asb.script = respond("ok")
    call(d, "spawn", name="job", prompt="attach", files=[str(source)])
    finish_batch(d, "job")
    source.unlink()
    with d.team.lock:
        row = d.team._load(d.team._path("job"))
        item = row["input_text"]["1"]["job"]["source.md"]
        restored = restore_retry_files(d.team.artifacts, row, "job", 1, [item])
    (attachment,) = read_inputs(None, restored)
    assert attachment.source_root == str(tmp_path)
    assert attachment.data == b"saved" and attachment.summary()["path"] == "source.md"


@pytest.mark.parametrize("multi_root", [False, True])
def test_legacy_relative_key(dispatcher, tmp_path, multi_root):
    d, bundle = dispatcher
    roots = [tmp_path / "first", tmp_path / "second"]
    for root in roots:
        root.mkdir()
    d.team.client_roots = tuple(roots) if multi_root else (roots[0],)
    key = "source.md"
    for turn, root in enumerate(d.team.client_roots if multi_root else (roots[0], roots[0]), 1):
        path = root / key
        path.write_bytes(str(turn).encode())
        bundle.asb.script = respond(f"=== FILE: copy.md ===\n@input {key}\n=== END FILE ===")
        if turn == 1:
            call(d, "spawn", name="job", prompt="attach", files=[str(path)])
        else:
            call(d, "send", name="job", message="attach", files=[str(path)])
        finish_batch(d, "job", turn)
    # A pre-upgrade row and its blob both used the descriptor without a root.
    with d.team.lock:
        row = d.team._load(d.team._path("job"))
        item = row["input_text"]["1"]["job"][key]
        blob = d.team.artifacts._blob(row["id"], 1, item)
        item.pop("source_root")
        blob.rename(d.team.artifacts._blob(row["id"], 1, item))
        d.team._save(row)
    reply = tool(d, "result", name="job", extract_files=True)
    if multi_root:
        assert reply["isError"] and reply["structuredContent"]["code"] == "input_root_ambiguous"
        assert not (roots[0] / "copy.md").exists()
    else:
        assert not reply["isError"] and reply["structuredContent"]["written"][0]["source_turn"] == 2
        assert (roots[0] / "copy.md").read_bytes() == b"2"
