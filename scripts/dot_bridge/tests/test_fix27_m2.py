# SPDX-License-Identifier: 0BSD
import base64
import io

import pytest
from test_fix22_g2 import call, tool, until, worker_plane
from test_mcp_remote import remote as remote
from test_round3_core import dispatcher as dispatcher
from test_w3_c import managed as managed

from dot_bridge import asb, documents, media


@pytest.mark.parametrize(
    ("budget", "limit", "label"),
    [
        ("MAX_FILE_BYTES", 2, "Decoded part bytes"),
        ("MAX_TOTAL_BYTES", 2, "Decoded total bytes"),
        ("MAX_TOTAL_PIXELS", 2, "Rendered pixels"),
        ("MAX_TEXT_BYTES", 2, "Extracted text bytes"),
        ("MAX_AUDIO_SECONDS", 2, "Audio duration"),
    ],
)
def test_decoder_budgets(monkeypatch, budget, limit, label):
    monkeypatch.setattr(documents, budget, limit)
    with pytest.raises(media.MediaError) as exc:
        documents._Output(True).add("text/plain", b"abc", pixels=3, seconds=3)
    assert exc.value.code == "media_too_large" and exc.value.status_code == 413
    message = str(exc.value)
    assert label in message and "3" in message and "limit 2" in message
    assert any(word in message for word in ("Split", "Reduce", "Trim"))


@pytest.mark.parametrize(
    ("budget", "label"),
    [
        ("MAX_FILE_BYTES", "file bytes"),
        ("MAX_TOTAL_BYTES", "total bytes"),
        ("MAX_TOTAL_PIXELS", "pixels"),
        ("MAX_AUDIO_SECONDS", "duration"),
        ("MAX_PARTS", "count"),
    ],
)
def test_request_budgets(monkeypatch, budget, label):
    monkeypatch.setattr(media, budget, 2)
    with pytest.raises(media.MediaError) as exc:
        usage = media.MediaBudget().source
        for _ in range(3):
            usage.add(media.MediaPart("image", "user", None, None, "image/png", b"abc", pixels=3, audio_seconds=3))
    assert label in str(exc.value) and "3 (limit 2)" in str(exc.value)


def test_http_responses_budget(tmp_path):
    from provider_harness import Harness
    from test_w3_d import MODEL, msg

    server = Harness(tmp_path)
    try:
        count = documents.MAX_PAGES + 1
        block = dict(type="input_file", file_data=base64.b64encode(deck(count)).decode())
        reply = server.post("/v1/responses", dict(model=MODEL, input=[msg("read", block)]), {"thread-id": "deck"})
        assert reply.status_code == 413
        error = reply.json()["error"]
        assert error["code"] == "media_too_large"
        assert f"PDF pages: {count} (limit {documents.MAX_PAGES})" in error["message"]
        assert "Split the PDF" in error["message"]
        assert not server.asb.added
    finally:
        server.stop()


def test_http_and_cli(remote, monkeypatch, tmp_path, capsys):
    import json

    from test_mcp_remote import call as http_call

    from dot_bridge import cli, http_server

    client, _, _ = remote
    monkeypatch.setattr(media, "MAX_FILE_BYTES", 2)
    reply = http_call(
        client,
        "spawn",
        name="team",
        assignments=[dict(name="a", prompt="x", files=[dict(path="a", data_base64="YWJj")])],
    )
    assert reply["code"] == "media_too_large" and "3 (limit 2)" in reply["error"]

    def fail(*_):
        media.decode_base64("YWJj")

    with pytest.raises(media.MediaError) as caught:
        fail()
    assert http_server._status_for(caught.value) == 413
    monkeypatch.setattr(cli, "run_stdio_server", fail)
    assert cli.main(["--json", "--codex-home", str(tmp_path), "mcp"]) == 1
    assert json.loads(capsys.readouterr().out) == dict(code="media_too_large", error=str(caught.value))


def test_managed_files(tmp_path, managed):
    from test_w3_c import server, wait_ready

    d = server(tmp_path, managed, result_root=tmp_path)
    d.team.max_wait = 20
    try:
        tasks = [dict(name=n, prompt="go", files=[dict(path="state", content=n)]) for n in ("a", "b")]
        r = call(
            d, "spawn", name="team", environment="managed", allow_writes=True, assignments=tasks, outputs=["state"]
        )
        assert "Whole batch" in r["cancellation"]
        wait_ready(d, ["team"], all=True)
        # The first member may publish before its sibling finishes capture.
        for _ in range(10):
            if not d.team.jobs:
                break
            call(d, "wait", names=["team"], all=True, timeout=1)
        assert call(d, "result", name="team", export_artifacts=True)["status"] == "completed"
        assert [(tmp_path / n / "state").read_text() for n in ("a", "b")] == ["a", "b"]
    finally:
        d.close()


def test_private_input_never_shared(dispatcher, monkeypatch):
    from unittest.mock import Mock

    from dot_bridge.worker_plane import WorkerUnavailable

    d, _ = dispatcher
    room = Mock()
    monkeypatch.setattr("dot_bridge.agents.run_dots", room)
    monkeypatch.setattr("dot_bridge.agents.run_dot_workers", Mock(side_effect=WorkerUnavailable("no source", [])))
    call(
        d,
        "spawn",
        name="team",
        assignments=[
            dict(name="a", prompt="go", files=[dict(path="file", content="private")]),
            dict(name="b", prompt="go"),
        ],
    )
    settled(d)
    room.assert_not_called()
    assert call(d, "result", name="team")["error_code"] == "worker_unavailable"


def test_interrupt_during_acquisition(dispatcher, monkeypatch):
    import threading

    d, b = dispatcher
    pool = d.team._worker_pool(b)
    acquire = pool.acquire
    entered, release = threading.Event(), threading.Event()

    def blocked(key, **kw):
        if key.endswith(":two") and not release.is_set():
            entered.set()
            assert release.wait(8)
            worker_plane.worker_startup.get().remaining(5)
        return acquire(key, **kw)

    monkeypatch.setattr(pool, "acquire", blocked)
    tasks = [dict(name=n, prompt=n) for n in ("one", "two", "three")]
    try:
        call(d, "spawn", name="team", assignments=tasks)
        assert entered.wait(5)
        call(d, "send", name="two", message="again", interrupt=True)
    finally:
        release.set()
    settled(d)
    assert sorted(item["text"] for item in b.asb.added) == ["again", "one", "three"]


@pytest.mark.parametrize("replace", [True, False])
def test_interrupt_rpc(dispatcher, replace):
    from test_worker_plane import done

    d, b = dispatcher
    original = b.asb.script
    b.asb.script = lambda thread, turn, text: original(thread, turn, text) if text == "again" else []
    tasks = [dict(name=n, prompt=n) for n in ("one", "two", "three")]
    call(d, "spawn", name="team", assignments=tasks)
    try:
        until(lambda: len(b.asb.added) == 3)
        target = next(x for x in b.asb.added if x["text"] == "two")
        if replace:
            call(d, "send", name="two", message="again", interrupt=True)
            until(lambda: len(b.asb.added) == 4)
            assert b.asb.added[-1]["thread"] == target["thread"]
            until(lambda: ("team", 2) not in d.team.jobs)
        receipt = call(d, "close", name="two", discard_unread=True)
        if not replace:
            assert receipt["status"] == "stopping" and not receipt["name_free"]
            until(lambda: "two" in d.team.close_receipts)
            receipt = call(d, "close", name="two", expected_generation_id=receipt["generation_id"])
        assert b.asb.interrupts == [target["turn"]]
        assert receipt["name_free"] and receipt["remote_archive"] == "confirmed"
        assert b.asb.archived == [target["thread"]]
        call(d, "spawn", name="two", prompt="again")
    finally:
        for item in b.asb.added:
            b.asb.feed(item["thread"]).put(done(item["thread"], item["turn"]))
    settled(d)
    for member in ("one", "three"):
        assert call(d, "result", name=member)["status"] == "completed"
    assert call(d, "close", name="team", discard_unread=True)["name_free"]
    assert b.asb.archived.count(target["thread"]) == 1


def test_discard_frees_names(dispatcher):
    d, b = dispatcher
    original = b.asb.script
    b.asb.script = lambda *_: []
    call(d, "spawn", name="team", assignments=[dict(name=n, prompt=n) for n in ("one", "two")])
    until(lambda: len(b.asb.added) == 2)
    assert not call(d, "close", name="team", discard_unread=True)["name_free"]
    until(lambda: not d.team._path("team").exists())
    b.asb.script = original
    call(d, "spawn", name="one", prompt="again")
    settled(d)


def test_private_error_location(dispatcher, monkeypatch):
    d, _ = dispatcher
    monkeypatch.setattr(media, "MAX_FILE_BYTES", 2)
    common = [dict(path="common", content="ok")]
    own = [dict(path="private", data_base64="YWJj")]
    task = dict(name="a", prompt="go", files=own)
    error = tool(d, "spawn", name="team", files=common, assignments=[task])["structuredContent"]
    assert "assignments[0].files[0].data_base64" in error["error"]
    assert "3 (limit 2)" in error["error"]


def test_aggregate_inputs(dispatcher, monkeypatch):
    from dot_bridge import agent_spec

    d, b = dispatcher
    monkeypatch.setattr(agent_spec, "MAX_INPUT_TOTAL_BYTES", 5)
    tasks = [dict(name=n, prompt=n, files=[dict(path="own", content="abc")]) for n in ("a", "b")]
    reply = tool(d, "spawn", name="team", assignments=tasks)
    assert reply["isError"] and "5 bytes" in reply["structuredContent"]["error"]
    assert not b.asb.added


def test_spawn_file_receipt_replay(dispatcher):
    import threading

    from test_worker_plane import done

    d, b = dispatcher
    release = threading.Event()

    def blocked(thread, turn, _):
        assert release.wait(10)
        return [done(thread, turn)]

    b.asb.script = blocked
    tasks = [dict(name=n, prompt=n, files=[dict(path="brief", content=n + "-private-body")]) for n in ("a", "b")]
    args = dict(name="pair", assignments=tasks, files=[dict(path="shared", content="common-body")], request_key="plan")
    expected = {"a": ["shared", "brief"], "b": ["shared", "brief"]}
    try:
        assert call(d, "spawn", **args)["assignment_files"] == expected
        until(lambda: len(b.asb.added) == 2)
        running = call(d, "spawn", **args)
    finally:
        release.set()
    settled(d)
    finished = call(d, "spawn", **args)
    for reply in (finished, running):
        assert reply["replayed"] and reply.get("assignment_files") == expected
    assert len(b.asb.added) == 2
    saved = d.team._path("pair").read_text(encoding="utf-8")
    assert "private-body" not in saved and "common-body" not in saved
    follow = dict(name="a", message="more", request_key="follow")
    call(d, "send", **follow)
    settled(d)
    assert "assignment_files" not in call(d, "send", **follow)
    assert call(d, "spawn", **args)["assignment_files"] == expected
    assert len(b.asb.added) == 3


def settled(d):
    """Wait for the jobs themselves: on a full computer they need longer than any fixed time."""
    while jobs := dict(d.team.jobs):
        for _, thread, _ in jobs.values():
            thread.join()
        assert not jobs.keys() & d.team.jobs.keys()


@pytest.mark.parametrize("with_private", ["abcd", "ac"])
def test_common_png_prepared_once(dispatcher, with_private):
    from unittest.mock import patch

    from test_w3_a import encoded, picture
    from test_worker_plane import done

    d, b = dispatcher
    b.asb.script = lambda thread, turn, text: [done(thread, turn)]
    common = [dict(path="main.png", data_base64=encoded(picture()), mimeType="image/png")]
    tasks = [dict(name=n, prompt=n) for n in "abcd"]
    for task in tasks:
        if task["name"] in with_private:
            task["files"] = [dict(path="own.txt", content=task["name"] + "-body")]
    args = dict(name="team", files=common, assignments=tasks, request_key="shared")
    with (
        patch.object(media, "normalize_parts", wraps=media.normalize_parts) as normalize,
        patch.object(d.team.artifacts, "persist", wraps=d.team.artifacts.persist) as persist,
    ):
        original = call(d, "spawn", **args)
        settled(d)
        replay = call(d, "spawn", **args)
        assert normalize.call_count == 1
        snapshots = [(c.args[2]["path"], c.args[3]) for c in persist.call_args_list]
        assert [path for path, _ in snapshots].count("main.png") == 1
        assert sorted(body for path, body in snapshots if path == "own.txt") == [
            f"{name}-body".encode() for name in sorted(with_private)
        ]
        assert len(snapshots) == 1 + len(with_private)
    assert replay["assignment_files"] == original["assignment_files"]
    assert len(b.asb.added) == 4
    for item in b.asb.added:
        prompt, label, image, *own = item["text"]
        assert label.text == "Input file: main.png"
        assert image is b.asb.added[0]["text"][2]
        if prompt.text in with_private:
            assert len(own) == 1 and prompt.text + "-body" in own[0].text
        else:
            assert not own and replay["assignment_files"][prompt.text] == ["main.png"]


@pytest.mark.parametrize("limit", ["MAX_PARTS", "MAX_CONVERTED_PARTS"])
def test_common_media_budget_per_member(monkeypatch, limit):
    from test_w3_a import picture

    from dot_bridge.input_files import InputFile, member_files, prepare_batch

    common = [InputFile("note", b"common"), InputFile("shared.png", picture())]
    private = {n: [*common, InputFile("own.png", picture(compress_level=i))] for i, n in enumerate("ab")}
    monkeypatch.setattr(media, limit, 2)
    batch = prepare_batch(common, private, False, ())
    for name in private:
        plan = member_files(batch, name)
        assert [p.data for p in plan.parts if p.kind == "image"] == [common[1].data, private[name][-1].data]
        assert "common" in plan.parts[0].text
    monkeypatch.setattr(media, limit, 1)
    with pytest.raises(media.MediaError, match="media count: 2 .*limit 1"):
        prepare_batch(common, private, False, ())


def test_common_text_with_private_media(monkeypatch):
    from test_w3_a import picture

    from dot_bridge import agent_spec
    from dot_bridge.input_files import InputFile, InputFileError, member_files, prepare_batch

    common = [InputFile("intro", b"shared")]
    private = {"a": [*common, InputFile("own.png", picture()), InputFile("tail", b"end")]}
    monkeypatch.setattr(agent_spec, "MAX_INLINE_TOTAL_BYTES", 9)
    batch = prepare_batch(common, private, False, ["out"])
    parts = member_files(batch, "a").parts
    assert "shared" in parts[0].text and parts[2].kind == "image" and "end" in parts[3].text
    assert not member_files(batch, "b").parts
    assert batch.text_outputs == member_files(batch, "a").text_outputs == ("out",)
    monkeypatch.setattr(agent_spec, "MAX_INLINE_TOTAL_BYTES", 8)
    with pytest.raises(InputFileError, match="9 UTF-8 bytes"):
        prepare_batch(common, private, False, ())


def test_private_and_empty(dispatcher, tmp_path):
    d, b = dispatcher
    path = tmp_path / "item"
    path.write_text("private")
    args = dict(
        name="team",
        request_key="read-key",
        assignments=[dict(name="a", prompt="a", files=["item"]), dict(name="b", prompt="b")],
    )
    assert call(d, "spawn", **args)["assignment_files"] == {"a": ["item"], "b": []}
    settled(d)
    assert "b" in [item["text"] for item in b.asb.added]
    replay = call(d, "spawn", **args)
    assert replay["replayed"] and replay.get("assignment_files") == {"a": ["item"], "b": []}
    path.write_text("changed")
    assert tool(d, "spawn", **args)["structuredContent"]["code"] == "request_key_conflict"
    assert tool(d, "spawn", name="other", files=["item"], assignments=[dict(name="c", prompt="c", files=["item"])])[
        "isError"
    ]


def deck(count):
    import pypdfium2 as pdf
    from test_w3_a import pdf_text

    buf = io.BytesIO()
    with pdf.PdfDocument(pdf_text().replace(b"220 110", b"612 792")) as page, pdf.PdfDocument.new() as doc:
        for _ in range(count):
            doc.import_pages(page)
        doc.save(buf)
    raw = buf.getvalue()
    return raw.replace(b"%%EOF", b" " * (111000 - len(raw)) + b"%%EOF")


def test_notes_pages():
    parts = media.normalize_parts({"type": "input_file", "data": base64.b64encode(deck(36)).decode()})
    assert len(asb.checked_input(parts)) == 72
    assert 0 < sum(p.pixels for p in parts) <= media.MAX_TOTAL_PIXELS
    assert "36/36" in parts[-2].text
    assert sum("LIME" in p.text for p in parts) == 36


def test_pages_message(dispatcher):
    d, _ = dispatcher
    size = documents.MAX_PAGES + 1
    data = base64.b64encode(deck(size)).decode()
    reply = tool(d, "spawn", name="deck", prompt="read", files=[dict(path="deck.pdf", data_base64=data)])
    error = reply["structuredContent"]
    assert error["code"] == "media_too_large"
    for fragment in ("pages", str(size), str(documents.MAX_PAGES), "split"):
        assert fragment in error["error"].lower()


def test_batch_inputs(dispatcher):
    d, b = dispatcher
    tasks = [dict(name=n, prompt=n, files=[dict(path="own", content=n + "-private")]) for n in ("left", "right")]
    receipt = call(d, "spawn", name="team", assignments=tasks, files=[dict(path="all", content="shared")])
    settled(d)
    assert receipt["assignment_files"] == {n: ["all", "own"] for n in ("left", "right")}
    assert len(b.asb.added) == 2
    for item in b.asb.added:
        text = item["text"]
        assert "shared" in text
        assert ("left-private" in text) != ("right-private" in text)
        assert text.splitlines()[0] + "-private" in text


@pytest.mark.parametrize("action", ["send", "close"])
def test_stop_one(dispatcher, monkeypatch, action):
    import threading

    d, b = dispatcher
    release = threading.Event()
    entered = {}
    original = worker_plane.WorkerSession.start_turn

    def blocked(self, prompt, **kw):
        if prompt in ("one", "two", "three"):
            entered[prompt] = kw["cancel_event"]
            assert release.wait(8)
            if kw["cancel_event"].is_set():
                from concurrent.futures import CancelledError

                raise CancelledError
        return original(self, prompt, **kw)

    monkeypatch.setattr(worker_plane.WorkerSession, "start_turn", blocked)
    try:
        call(d, "spawn", name="team", assignments=[dict(name=n, prompt=n) for n in ("one", "two", "three")])
        until(lambda: len(entered) == 3)
        if action == "send":
            call(d, "send", name="two", message="replacement", interrupt=True)
        else:
            result = call(d, "close", name="two", discard_unread=True)
            assert result["status"] == "stopping" and "name" in result["retry_advice"]
        assert {n for n, e in entered.items() if e.is_set()} == {"two"}
    finally:
        release.set()
    settled(d)
    if action == "close":
        call(d, "spawn", name="two", prompt="replacement")
        settled(d)
    assert sorted(x["text"] for x in b.asb.added) == ["one", "replacement", "three"]
