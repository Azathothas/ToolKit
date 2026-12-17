# SPDX-License-Identifier: 0BSD
import os
import time

import pytest
from test_fix20_g2b import call
from test_fix33_h1d import copy_block, saved_row, verified_copy
from test_fix_f import finish_batch, tool
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond

from dot_bridge import retained_inputs
from dot_bridge.result_files import ResultFileError


@pytest.mark.parametrize("failure", ["blob", "row"])
def test_failed_send_at_capacity(dispatcher, tmp_path, monkeypatch, failure):
    d, bundle = dispatcher
    monkeypatch.setattr(retained_inputs, "MAX_FILES", 1)
    bundle.asb.script = respond(copy_block("a"))
    call(d, "spawn", name="one", prompt="copy", files=[dict(path="a", content="before\r\n")])
    finish_batch(d, "one")
    (original,) = d.team.root.glob("*-input-*.blob")
    persist = d.team.artifacts.persist

    def fail_blob(*args):
        persist(*args)
        raise ResultFileError("Injected failure after writing the blob.")

    def fail_row(row):
        assert sorted(blob.read_bytes() for blob in d.team.root.glob("*-input-*.blob")) == [b"after", b"before\r\n"]
        raise ResultFileError("Injected failure before publishing the row.")

    with monkeypatch.context() as patch:
        if failure == "blob":
            patch.setattr(d.team.artifacts, "persist", fail_blob)
        else:
            patch.setattr(d.team, "_save", fail_row)
        reply = tool(d, "send", name="one", message="copy", files=[dict(path="a", content="after")])
    assert reply["isError"] and saved_row(d)["turn"] == 1
    assert list(d.team.root.glob("*-input-*.blob")) == [original]
    verified_copy(d, tmp_path, 1, "old", b"before\r\n")
    call(d, "send", name="one", message="copy", files=[dict(path="a", content="after")])
    finish_batch(d, "one", 2)
    verified_copy(d, tmp_path, 2, "new", b"after")
    assert not original.exists()
    assert len(list(d.team.root.glob("*-input-*.blob"))) == 1


def test_row_error_after_publication_preserves_new_blob(dispatcher, monkeypatch):
    d, bundle = dispatcher
    monkeypatch.setattr(retained_inputs, "MAX_FILES", 1)
    bundle.asb.script = respond("ok")
    call(d, "spawn", name="one", prompt="work", files=[dict(path="a", content="before")])
    finish_batch(d, "one")
    (original,) = d.team.root.glob("*-input-*.blob")
    write_row = d.team._save

    def fail_after_commit(row):
        assert original.is_file()
        write_row(row)
        raise ResultFileError("Injected failure after publishing the row.")

    with monkeypatch.context() as patch:
        patch.setattr(d.team, "_save", fail_after_commit)
        assert tool(d, "send", name="one", message="copy", files=[dict(path="a", content="after")])["isError"]
    row = saved_row(d)
    assert row["turn"] == 2 and set(row["input_text"]) == {"2"}
    item = row["input_text"]["2"]["one"]["a"]
    assert d.team.artifacts.read(dict(generation_id=row["id"], turn=2), item) == b"after"
    assert not original.exists()


@pytest.mark.parametrize("cleanup", ["expiry", "member_close"])
@pytest.mark.parametrize("place", ["turn", "capture"])
def test_legacy_output_survives_input_cleanup(dispatcher, cleanup, place):
    d, bundle = dispatcher
    bundle.asb.script = respond("ok")
    call(
        d,
        "spawn",
        name="team",
        assignments=[
            dict(name="left", prompt="work", files=[dict(path="same", content="shared bytes")]),
            dict(name="right", prompt="work"),
        ],
    )
    finish_batch(d, "team")
    with d.team.lock:
        row = saved_row(d, "team")
        item = row["input_text"]["1"]["left"]["same"]
        marked = d.team.artifacts._blob(row["id"], 1, item)
        del item["attachment"]
        blob = marked.rename(d.team.artifacts._blob(row["id"], 1, item))
        if place == "turn":
            row["turns"][0]["settings"]["confirmed"]["right"]["artifacts"] = [item.copy()]
        else:
            row["captures"] = {"1": {"right": dict(paths=["same"], items={"same": item.copy()})}}
        d.team._save(row)
        if cleanup == "expiry":
            past = time.time() - retained_inputs.TTL_SECONDS - 1
            os.utime(blob, (past, past))
            retained_inputs.sweep(d.team.root)
    if cleanup == "member_close":
        assert call(d, "close", name="left", discard_unread=True)["name_free"]
    row = saved_row(d, "team")
    assert not row["input_text"]
    output = (
        row["turns"][0]["settings"]["confirmed"]["right"]["artifacts"][0]
        if place == "turn"
        else row["captures"]["1"]["right"]["items"]["same"]
    )
    assert d.team.artifacts.read(dict(generation_id=row["id"], turn=1), output) == b"shared bytes"


def test_new_batch_checks_merged_spelling(dispatcher):
    d, bundle = dispatcher
    bundle.asb.script = respond("ok")
    tasks = [
        dict(name="left", prompt="work", files=[dict(path="data/b", content="b")]),
        dict(name="right", prompt="work"),
    ]
    args = dict(name="team", files=[dict(path="Data/a", content="a")], assignments=tasks)
    result = tool(d, "spawn", **args)
    assert result["isError"] and result["structuredContent"]["error_code"] == "input_file_refused"
    assert "capitalization" in result["structuredContent"]["error"]
    assert not d.team._path("team").exists() and not list(d.team.root.glob("*.blob"))

    tasks[0]["files"][0]["path"] = "Data/b"
    call(d, "spawn", **args)
    finish_batch(d, "team")
    refs = saved_row(d, "team")["input_text"]["1"]
    assert set(refs["left"]) == {"Data/a", "Data/b"} and set(refs["right"]) == {"Data/a"}
