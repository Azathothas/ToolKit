# SPDX-License-Identifier: 0BSD
import json

import pytest
from test_fix20_g2b import call
from test_fix22_g3 import clients as clients
from test_fix22_g3 import snapshot
from test_fix32_f4 import reject
from test_fix33_h2c import unsubmitted
from test_fix_f import finish_batch, tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_w3_a import encoded, pdf_text
from test_w3_c import managed as managed

from dot_bridge import retained_inputs
from dot_bridge.agents import short_hash
from dot_bridge.worker_plane import WorkerPool


def reject_twice(client, monkeypatch, left, right, **options):
    args = dict(
        name="job",
        request_key="initial",
        files=[dict(path="shared", content="SHARED-PAYLOAD")],
        assignments=[dict(name="left", prompt="left", files=left), dict(name="right", prompt="right", files=right)],
        **options,
    )
    with monkeypatch.context() as patch:
        patch.setattr(WorkerPool, "_inherited_turns", reject)
        call(client, "spawn", **args)
        wait_ready(client, ["job"], all=True)
        finish_batch(client, "job")
        step = call(client, "list", name="job")["agents"][0]["next_call_template"]
        call(client, "spawn", **(args | step["arguments"]))
        wait_ready(client, ["job"], all=True)
        finish_batch(client, "job", 2)
    return args


def test_released_manifest_blocks_omission(dispatcher, monkeypatch):
    d, _ = dispatcher
    pdf = pdf_text().replace(b"%%EOF", b"%\xff\n%%EOF")
    binary = dict(path="private.bin", data_base64=encoded(pdf), mimeType="application/pdf")
    private = dict(path="private", content="PRIVATE-PAYLOAD")
    args = reject_twice(
        d,
        monkeypatch,
        [dict(path="left.txt", content="left")],
        [private, binary],
    )
    row = snapshot(d)
    row.pop("retry_inputs")
    origin = next(v for v in row["request_origins"].values() if v["turn"] == 2)
    assert set(origin["assignment_files"]["right"]) == {"shared", "private", "private.bin"}
    # A PDF can be represented as rendered images by the direct fake. Build the
    # released checkpoint explicitly from just its two persisted text inputs.
    checkpoint = next(
        items.pop("private.bin")
        for bucket in retained_inputs.BUCKETS
        if "private.bin" in (items := row.get(bucket, {}).get("2", {}).get("right", {}))
    )
    assert set(row["input_text"]["2"]["right"]) == {"shared", "private"}
    d.team._save(row)
    retry = args | unsubmitted(d, "right")["arguments"]

    def submit(files):
        return tool(d, "spawn", **(retry | dict(assignments=[args["assignments"][1] | dict(files=files)])))

    for files in ([private], [private, binary]):
        denied = submit(files)
        assert denied["isError"] and denied["structuredContent"]["error_code"] == "input_file_refused"
        assert "private.bin" in denied["structuredContent"]["error"] and snapshot(d)["turn"] == 2
    row.setdefault("input_binary", {}).setdefault("2", {}).setdefault("right", {})["private.bin"] = checkpoint
    d.team._save(row)
    assert not submit([private, binary])["isError"]
    wait_ready(d, ["job"], all=True)
    finish_batch(d, "job", 3)
    assert snapshot(d)["turns"][-1]["helpers"] == ["right"]


@pytest.mark.parametrize("shared_path", [False, True])
def test_migration_keeps_sibling_and_shared_proof(dispatcher, monkeypatch, shared_path):
    d, _ = dispatcher
    args = reject_twice(
        d, monkeypatch, [dict(path="lost.txt", content="lost")], [dict(path="private", content="PRIVATE-PAYLOAD")]
    )
    row = snapshot(d)
    for bucket in retained_inputs.BUCKETS:
        row.pop(bucket, None)
    raw = row["retry_inputs"]
    raw["assignments"] = [dict(args["assignments"][0], files=["lost.txt"]), args["assignments"][1]]
    raw["files"] = ["shared"] if shared_path else args["files"]
    d.team._save(row)
    with d.team.lock:
        retained_inputs.sweep(d.team.root)
    persisted = json.loads(d.team._path("job").read_bytes())
    assert "PAYLOAD" not in json.dumps(persisted)
    step = unsubmitted(d, "right")
    assert step["arguments"]["assignments"] == [dict(name="right", prompt="right")]
    private = args["assignments"][1]
    retry = step["arguments"] | dict(files=args["files"], assignments=[private])
    wrong = retry | dict(assignments=[private | dict(files=[dict(path="private", content="changed")])])
    assert tool(d, "spawn", **wrong)["isError"] and snapshot(d)["turn"] == 2
    changed_shared = retry | dict(files=[dict(path="shared", content="changed")])
    assert tool(d, "spawn", **changed_shared)["isError"] and snapshot(d)["turn"] == 2
    call(d, "spawn", **retry)
    finish_batch(d, "job", 3)
    assert snapshot(d)["turns"][-1]["helpers"] == ["right"]
    left = unsubmitted(d, "left")
    assert "assignments[].files" in left["required"]
    supplied = left["arguments"] | dict(
        files=args["files"],
        assignments=[dict(name="left", prompt="left", files=[dict(path="lost.txt", content="guess")])],
    )
    assert tool(d, "spawn", **supplied)["isError"] and snapshot(d)["turn"] == 3


@pytest.mark.parametrize("read_path", ["capture", "terminal", "adopting"])
def test_second_collectors_poll(clients, monkeypatch, read_path):
    adopting = read_path == "adopting"
    owner, other, peer = clients(), clients(), clients()
    call(
        owner,
        "spawn",
        name="job",
        assignments=[dict(name=h, prompt=h) for h in ("a", "b")],
        allow_writes=True,
        environment="managed",
        files=[dict(path="out", content="ok")],
        outputs=["out"],
    )
    wait_ready(owner, ["job"], all=True)
    finish_batch(owner, "job")
    row = snapshot(owner)
    captures = row["captures"]["1"]
    plans = row["captures"]["1"] = {h: captures[h] for h in ("a", "b")}
    other.team.lease.acquire(timeout=0)
    for member, client in (("a", owner), ("b", other)):
        plans[member].update(active=True, recollecting=True, collector=client.team.session)
    if adopting:
        row["adopting"] = owner.team.session
    owner.team._save(row)
    aggregate = call(peer, "result", name="job", turn=1)
    assert {e["name"] for e in aggregate["files_to_rescue"]} == {"a", "b"}
    with monkeypatch.context() as patch:
        if read_path == "terminal":
            patch.setattr(peer.team, "_capture_state", lambda *a, **kw: dict(available=True, files_status="complete"))
        page = call(peer, "result", name="b", turn=1)
    follow = page["next_call"]["arguments"]
    assert page["status"] == "running" and page["available"] is False
    assert follow["name"] == "b" and follow["turn"] == 1 and page["collector"] == short_hash(other.team.session)
    assert [p["name"] for p in page["files_to_rescue"]] == ["b"]
    plans["b"]["active"] = False
    owner.team._save(row)
    if adopting:
        history = call(peer, "result", **follow)
        assert history["error_code"] == "history_temporarily_unavailable" and not history.get("transfer_state")
        assert history["background_transfer"]["files_to_rescue"][0]["name"] == "a"
        row.pop("adopting")
        owner.team._save(row)
    completed = call(peer, "result", **follow)
    assert completed["name"] == "b" and completed["available"] and not completed.get("transfer_state")
    assert completed["background_transfer"]["files_to_rescue"][0]["name"] == "a"
    assert (completed.get("next_call") or {}).get("arguments", {}).get("name") != "a"
