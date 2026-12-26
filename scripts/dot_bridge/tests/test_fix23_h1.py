# SPDX-License-Identifier: 0BSD
"""Offline publication, recovery and delivery regressions for H1."""

import hashlib
import json
import threading
from types import SimpleNamespace

import pytest
from test_round3_core import dispatcher as dispatcher

from dot_bridge import agents, mcp_stdio
from dot_bridge.result_files import ResultFileError, ResultWriter, _PinnedParent


def offline():
    pytest.fail("Unexpected client acquisition")


@pytest.fixture
def job(tmp_path):
    owner, peer = (agents.AgentTeam(tmp_path, offline, result_root=tmp_path) for _ in range(2))
    peer._local_user = owner._local_user
    transport, principal = owner._custody()
    row = dict(
        v=1,
        name="job",
        id="g",
        helpers=["job"],
        created_at="2026-01-01T00:00:00Z",
        owner=owner.session,
        owner_transport=transport,
        owner_principal=principal,
        status="completed",
        turn=1,
        backend="dots",
        environment=dict(mode="managed"),
        workspace="off",
        timeout=100,
        requests=[],
        turns=[],
    )
    yield owner, peer, row
    peer.close()
    owner.close()


def read(team, member=None, **options):
    ctx = SimpleNamespace(http_client=None, progress_token=None, cancel_event=threading.Event())
    return team._result("job", member, options, ctx)


def finish(team, row, members, number):
    parts, confirmed = {}, {}
    single = row["helpers"] == ["job"]
    for member in members:
        prefix = "" if single else member + "-"
        parts[member] = "\n".join(f"=== FILE: {prefix}{p} ===\n{number}\n=== END FILE ===" for p in ("a.txt", "b.txt"))
        files = [(p, str(number).encode()) for p in ("a.txt", "b.txt")]
        items = team.artifacts.collect(dict(row, turn=number), member, [], files)
        confirmed[member] = dict(status="completed", artifacts=items)
    row["turn"] = number
    answer = dict(turn=number, status="completed", text="\n".join(parts.values()), settings=dict(confirmed=confirmed))
    if not single:
        answer.update(parts=parts, helpers=members)
    row["turns"].append(answer)
    team._save(row)


@pytest.mark.parametrize(
    "options",
    [
        dict(save_to="copy"),
        dict(extract_files=True, save_to="copy", limit=2),
        dict(export_artifacts=True),
        dict(extract_files=True),
    ],
)
@pytest.mark.parametrize("selector", ["job", "batch", "left"])
def test_drop_blocks_every_destination(job, tmp_path, options, selector):
    team, peer, row = job
    if selector != "job":
        row["helpers"] = ["left", "right"]
    finish(team, row, row["helpers"], 1)
    target = row["helpers"][0]
    row.update(turn=2, pending_turns={"2": [target]})
    team._record_dropped(row, [2], "Owner exited")
    team._save(row)
    member = "left" if selector == "left" else None
    page = read(peer, member, **options, ack=True, allow_partial=True, overwrite=True)
    assert page["status"] == "partial_failure" and page["written"] == []
    assert not page.get("acknowledged") and not page["retry_safe"]
    assert page["next_call"] == dict(tool="worker_adopt", arguments=dict(name="job", expected_generation_id=row["id"]))
    assert page["dropped_turns"] == [2]
    assert not [p for p in tmp_path.iterdir() if p.name != ".dot_bridge"]
    if selector == "batch":
        assert read(team, "right", save_to="safe")["status"] == "completed"
    assert read(team, member, turn=1, **options)["written"]


@pytest.mark.parametrize("selector", ["last_completed", "last_successful"])
def test_drop_explicit_history(job, tmp_path, selector):
    team, _, row = job
    finish(team, row, ["job"], 1)
    row.update(turn=2, pending_turns={"2": ["job"]})
    team._record_dropped(row, [2], "Timeout", expired=True)
    team._save(row)
    out = read(team, **{selector: True}, save_to="page", offset=1, limit=4)
    assert out["status"] == "historical" and not out["retry_safe"]
    assert out["next_call"] == dict(
        tool="worker_result",
        arguments=dict(name="job", turn=1, ack=False, expected_generation_id=row["id"], offset=5, limit=4),
    )
    assert read(team, **out["next_call"]["arguments"])["text"] == row["turns"][0]["text"][5:9]
    assert out["background_call"] == dict(
        tool="worker_result", arguments=dict(name="job", turn=1, ack=True, expected_generation_id=row["id"])
    )
    assert read(team, **out["background_call"]["arguments"])["text"] == row["turns"][0]["text"]
    if selector == "last_successful":
        assert out["selected_turn"] == 1 and out["skipped_turns"] == [{"turn": 2, "reason": "dropped"}]
    data = (tmp_path / "page").read_bytes()
    assert data == row["turns"][0]["text"][1:5].encode()
    assert out["written"][0]["sha256"] == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("second", [dict(export_artifacts=True), dict(extract_files=True), dict(save_to="a.txt")])
def test_competing_publications(job, tmp_path, monkeypatch, second):
    team, peer, row = job
    for n in (1, 2):
        finish(team, row, ["job"], n)
    write = ResultWriter.write
    receipts = []
    lock = agents.FileLock
    monkeypatch.setattr(agents, "FileLock", lambda path, **kw: lock(path, timeout=0))

    def competing(writer, rel, data, **options):
        receipt = write(writer, rel, data, **options)
        if rel == "a.txt" and data == b"1":
            receipts.append(read(peer, turn=2, **second, overwrite=True))
        return receipt

    monkeypatch.setattr(ResultWriter, "write", competing)
    first = read(team, turn=1, export_artifacts=True, overwrite=True)
    assert first["status"] == "completed"
    assert receipts[0]["error_code"] == "busy" and receipts[0]["written"] == []
    assert [(tmp_path / p).read_bytes() for p in ("a.txt", "b.txt")] == [b"1", b"1"]
    assert read(peer, turn=2, **second, overwrite=True)["written"]


def test_stage_before_publish(tmp_path, monkeypatch):
    original = _PinnedParent.open_file
    created = []

    def fail_second(parent, leaf, **kw):
        created.append(leaf)
        if len(created) == 2:
            raise OSError("disk full")
        return original(parent, leaf, **kw)

    monkeypatch.setattr(_PinnedParent, "open_file", fail_second)
    with pytest.raises((OSError, ResultFileError)):
        ResultWriter(tmp_path).write_many([("a", "first"), ("b", "second")])
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("operation", ["export_artifacts", "extract_files"])
def test_interrupted_publish_receipt_and_repair(job, tmp_path, monkeypatch, operation):
    team, peer, row = job
    finish(team, row, ["job"], 1)
    write = ResultWriter.write

    def fail_second(writer, rel, data, **options):
        if rel == "b.txt":
            raise OSError("interrupted")
        return write(writer, rel, data, **options)

    with monkeypatch.context() as patch:
        patch.setattr(ResultWriter, "write", fail_second)
        with pytest.raises(ResultFileError) as exc:
            read(peer, **{operation: True}, ack=True)
    info = exc.value.details
    assert info["status"] == "partial_failure" and not info["retry_safe"]
    assert [w["path"] for w in info["written"]] == ["a.txt"]
    assert not (tmp_path / "b.txt").exists()
    assert not info.get("next_call") and "new destination" in info["suggested_action"]
    # Do not overwrite an intervening edit to the first published path.
    (tmp_path / "a.txt").write_bytes(b"later")
    fixed = read(peer, **{operation: True}, turn=1, expected_generation_id=row["id"], dest="repair")
    assert (tmp_path / "a.txt").read_bytes() == b"later"
    assert len(fixed["written"]) == 2
    assert all((tmp_path / w["path"]).stat().st_size == w["bytes"] for w in fixed["written"])


def test_recovered_question_and_legacy_batch(job):
    team, _, row = job
    row.update(helpers=["left", "right"], question_targets=["left"], environment=dict(mode="none"))
    row["submissions"] = {"1": {m: dict(thread_id=m, turn_id="1", state="admitted") for m in row["helpers"]}}

    def recover(thread, *args, **kw):
        return "completed", ("Which?" if thread == "left" else "done"), 1, None

    team.clients = lambda: SimpleNamespace(asb=SimpleNamespace(_try_recover_completed_turn=recover))
    answer = team._recover_turn(row, 1, {}, row["helpers"])
    team._store_recovery(row, answer)
    assert row["status"] == answer["status"] == "needs_input"
    answer["status"] = "completed"
    team._save(row)
    for page in (read(team), read(team, turn=1), team._page(row, answer, waited=True)):
        assert page["status"] == "needs_input"
        assert page["assignments"][0]["question"] == "Which?"
        assert page["next_call_template"] == dict(
            tool="worker_send",
            arguments=dict(name="left", expected_generation_id=row["id"]),
            template=True,
            required=["message"],
        )
        result = dict(ready=[page], **team._guidance(row))
        mcp_stdio._reports_failure("worker_wait", result)
        assert result["counts"]["needs_input"] == 1 and result["status"] == "needs_input"
        assert result["next_call"] == page["next_call"]


@pytest.mark.parametrize("members,missing", [(["job"], ["job"]), (["a", "b"], ["a"]), (["a", "b"], ["a", "b"])])
def test_wait_counts_verified_deliveries(job, members, missing):
    team, _, row = job
    row.update(helpers=members, captures={"1": {m: dict(paths=["report"]) for m in missing}})
    confirmed = {m: dict(status="completed") for m in members}
    answer = dict(turn=1, status="completed", text="", settings=dict(confirmed=confirmed))
    if len(members) > 1:
        answer.update(parts=dict.fromkeys(members, ""), text="=== a ===\n\n=== b ===\n")
    row["turns"].append(answer)
    row.update(model="test", effort="low")
    team._save(row)
    ctx = SimpleNamespace(http_client=None, progress_token=None, cancel_event=threading.Event())
    result = team.call("wait", dict(names=["job"], timeout=0, all=True), ctx)
    page = result["ready"][0]
    assert page["generation_id"] == row["id"]
    assert not mcp_stdio._reports_failure("worker_wait", result)
    assert result["counts"]["failed"] == result["counts"]["outputs_incomplete"] == len(missing)
    assert result["counts"]["completed"] == len(members) - len(missing)
    assert page["outcome"] == "worker_failure"
    assert result["status"] == "outputs_incomplete"
    assert result["next_call"]["arguments"]["name"] == missing[0]
    assert result["next_call"]["arguments"]["export_artifacts"] and not result["retry_safe"]
    if page["text"]:
        assert "outputs_incomplete=" in mcp_stdio._answer_content("worker_wait", result)[1]["text"]


def test_missing_stored_blob_changes_only_its_member(job):
    team, _, row = job
    row["helpers"] = ["a", "b"]
    finish(team, row, row["helpers"], 1)
    answer = row["turns"][0]
    answer["settings"]["confirmed"]["b"]["artifacts"][0]["sha256"] = "0" * 64
    page = team._page(row, answer, waited=True)
    assert [m["status"] for m in page["assignments"]] == ["completed", "outputs_incomplete"]
    assert page["status"] == "outputs_incomplete"


def test_rootless_result_hints():
    tools = mcp_stdio.advertisements(
        agents.specs(mcp_stdio.ToolSpec, None), http=True, workspace=False, remote_files=True, supervise=False
    )["tools"]
    result = next(t for t in tools if t["name"] == "worker_result")
    hints = result["annotations"]
    assert not hints["readOnlyHint"] and not hints["idempotentHint"] and hints["openWorldHint"]
    assert len(json.dumps({"tools": tools}).encode()) <= 8192


def test_mcp_interrupted_export(dispatcher, tmp_path, monkeypatch):
    from test_fix20_g2b import start
    from test_fix_f import tool, wait_ready

    team = start(dispatcher, body="=== FILE: one ===\n1\n=== END FILE ===\n=== FILE: two ===\n2\n=== END FILE ===")
    wait_ready(team, ["team"])
    write = ResultWriter.write

    def fail_after_first(writer, rel, data, **options):
        write(writer, rel, data, **options)
        raise OSError("interrupted after rename")

    with monkeypatch.context() as patch:
        patch.setattr(ResultWriter, "write", fail_after_first)
        reply = tool(team, "result", name="team", extract_files=True, last_successful=True)
    page = reply["structuredContent"]
    assert reply["isError"] and page["status"] == "partial_failure"
    assert page["written"][0]["path"] == "one"
    assert page["written"][0]["sha256"] == hashlib.sha256((tmp_path / "one").read_bytes()).hexdigest()
    assert "one" in reply["content"][0]["text"] and "partial_failure" in reply["content"][0]["text"]
    assert not page.get("next_call") and not page["retry_safe"]
    assert "new destination" in page["suggested_action"]
    (tmp_path / "one").write_bytes(b"later")
    repaired = tool(team, "result", name="team", extract_files=True, last_successful=True, dest="repair")
    assert not repaired["isError"] and (tmp_path / "one").read_bytes() == b"later"
    assert (tmp_path / "repair/one").read_bytes() == b"1\n" and (tmp_path / "repair/two").read_bytes() == b"2\n"


@pytest.mark.parametrize("operation", [dict(save_to="copy"), dict(extract_files=True), dict(export_artifacts=True)])
def test_new_drop_before_lock(job, tmp_path, operation):
    team, peer, row = job
    finish(team, row, ["job"], 1)

    def drop(*args):
        row.update(turn=2, pending_turns={"2": ["job"]})
        team._record_dropped(row, [2], "Timeout", expired=True)
        row["closing"] = True
        team._save(row)

    ctx = SimpleNamespace(http_client=None, progress_token=True, emit_progress=drop, cancel_event=threading.Event())
    refused = peer._result("job", None, operation, ctx)
    assert refused["status"] == "partial_failure"
    assert refused["next_call"] == dict(
        tool="worker_adopt", arguments=dict(name="job", expected_generation_id=row["id"])
    )
    assert refused["dropped_turns"] == [2] and not refused["retry_safe"]
    assert not [p for p in tmp_path.iterdir() if p.name != ".dot_bridge"]
    assert read(peer, **operation)["written"] == []
    assert read(peer, **operation, expected_completion_id="g:1:job")["written"]


@pytest.mark.parametrize("options", [dict(save_to="copy"), dict(extract_files=True)])
def test_missing_capture_cannot_bypass_partial_consent(job, tmp_path, options):
    team, _, row = job
    row["captures"] = {"1": {"job": dict(paths=["required"])}}
    finish(team, row, ["job"], 1)
    with pytest.raises(ResultFileError) as error:
        read(team, **options)
    assert error.value.details["status"] == "outputs_incomplete"
    assert error.value.details["written"] == []
    assert not [p for p in tmp_path.iterdir() if p.name != ".dot_bridge"]
    accepted = read(team, **options, allow_partial=True)
    assert accepted["status"] == "outputs_incomplete" and accepted["written"]


@pytest.mark.parametrize("options", [dict(export_artifacts=True), dict(save_to="draft", allow_partial=True), {}])
def test_incomplete_confirmation_never_publishes_as_completed(job, options):
    team, _, row = job
    finish(team, row, ["job"], 1)
    row["turns"][0]["settings"]["confirmed"]["job"]["text_complete"] = False
    team._save(row)
    if options.get("export_artifacts"):
        with pytest.raises(ResultFileError) as exc:
            read(team, **options)
        assert not exc.value.details["written"]
    else:
        page = read(team, **options)
        assert page["status"] == "failed" and page["error_code"] == "stream_lost"
        if options:
            assert page["written"]


def test_wait_legacy_manifest_without_confirmations(job):
    team, _, row = job
    row["captures"] = {"1": {"job": dict(paths=["report"])}}
    answer = dict(turn=1, status="completed", text="", settings={"route": "dot_worker"})
    row["turns"].append(answer)
    page = team._page(row, answer, waited=True)
    assert page["status"] == "outputs_incomplete" and page["missing_outputs"] == ["report"]


def test_drop_precedes_recovery(job, tmp_path, monkeypatch):
    team, _, row = job
    finish(team, row, ["job"], 1)
    row["turns"][0].update(status="interrupted", error_code="interrupted")
    row.update(turn=2, pending_turns={"2": ["job"]})
    team._record_dropped(row, [2], "Owner exited")
    team._save(row)
    monkeypatch.setattr(team, "_recover_turn", lambda *args: pytest.fail("Recovered stale result"))
    page = read(team, save_to="copy")
    assert page["written"] == [] and page["dropped_turns"] == [2] and not page["retry_safe"]
    assert page["next_call"] == dict(
        tool="worker_result", arguments=dict(name="job", turn=1, ack=True, expected_generation_id=row["id"])
    )
    assert not (tmp_path / "copy").exists()


def test_pinned_receipt_during_unrelated_followup(job, tmp_path):
    team, peer, row = job
    row["helpers"] = ["a", "b"]
    finish(team, row, row["helpers"], 1)

    def later(*args):
        finish(team, row, ["b"], 2)

    ctx = SimpleNamespace(http_client=None, progress_token=True, emit_progress=later, cancel_event=threading.Event())
    page = peer._result("job", "a", dict(turn=1, extract_files=True), ctx)
    assert page["status"] == "completed"
    assert (tmp_path / "a-a.txt").read_bytes() == b"1\n"

    def same_member(*args):
        finish(team, row, ["a"], 3)

    ctx.emit_progress = same_member
    with pytest.raises(ResultFileError) as stale:
        peer._result("job", "a", dict(save_to="changed"), ctx)
    assert stale.value.details["written"] == [] and not (tmp_path / "changed").exists()


def test_missing_reports_do_not_become_drafts(job):
    team, _, row = job
    row.update(helpers=["a", "b"], captures={"1": {k: dict(paths=["report"]) for k in ("a", "b")}})
    answer = dict(
        turn=1,
        status="completed",
        parts={"a": "done", "b": "done"},
        text="done",
        settings=dict(confirmed={k: dict(status="completed") for k in row["helpers"]}),
    )
    row["turns"].append(answer)
    page = team._page(row, answer, waited=True)
    wait = dict(ready=[page])
    mcp_stdio._reports_failure("worker_wait", wait)
    assert wait["outcome"] == "worker_failure"
    assert wait["counts"]["completed"] == 0
    assert wait["counts"]["failed"] == wait["counts"]["outputs_incomplete"] == 2
    assert all(part["missing_outputs"] == ["report"] for part in page["assignments"])
