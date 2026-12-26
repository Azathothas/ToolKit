# SPDX-License-Identifier: 0BSD
"""MCP transfers and compute without model turns. All upstream calls are fixtures."""

import argparse
import base64
import hashlib
import io
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image
from test_cloud_env import EnvAsb
from test_fix_f import codex_bundle, server, tool, wait_ready
from test_mcp_remote import call, initialize
from test_qa_blind_fixes import answer_script, make_bundle
from test_w3_a import encoded, pdf_text, picture, wav_data
from test_worker_plane import FakeAsb, FakeBackend, done, notif

from dot_bridge import env_access as env
from dot_bridge.container_lock import ContainerLock
from dot_bridge.errors import BridgeError, CloudEnvBusyError
from dot_bridge.input_files import InputFileError, prepare_inputs, read_inputs, with_inputs
from dot_bridge.result_files import ResultFileError, TurnArtifacts, _PinnedParent, capture_outputs
from dot_bridge.worker_plane import WorkerPool

pytest_plugins = ["test_mcp_remote"]


@pytest.fixture(autouse=True)
def options(monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")


def image_file(data):
    return dict(type="image", data=encoded(data), mimeType="image/png")


def test_mixed_order_and_marker(tmp_path):
    png = picture()
    (tmp_path / "a").write_bytes(png)
    files = read_inputs(
        tmp_path,
        [
            "a",
            dict(path="z", content="\u4e16\u754c"),
            image_file(png),
            dict(type="resource", resource=dict(uri="file:///never/open", blob=encoded(png), mimeType="image/png")),
            dict(path="page.pdf", data_base64=encoded(pdf_text()), mimeType="application/pdf"),
        ],
    )
    parts = with_inputs("inspect", prepare_inputs(files, False))
    assert parts[0].text == "inspect" and parts[2].data == png and "\u4e16\u754c" in parts[3].text
    assert sum(p.kind == "image" for p in parts) == 4
    assert "never/open" not in str(parts)
    assert [f.data for f in prepare_inputs(files, True)] == [f.data for f in files]


@pytest.mark.parametrize(
    "item",
    [
        dict(path="a", data_base64="YQ==\n"),
        dict(type="resource", resource=dict(uri="file:///x")),
        dict(path="../a", data_base64="AQ=="),
        dict(path=".dot-bridge-inputs", data_base64="AQ=="),
        dict(type="image", data="YQ==", mimeType="image/png"),
        dict(type="audio", data=encoded(picture()), mimeType="image/png"),
        dict(type="image", data=encoded(picture()), mimeType="image/jpeg"),
        dict(path="a", data_base64="AQ==", content="bad"),
        dict(type="resource", resource=dict(blob="YQ==", text="a")),
    ],
)
def test_invalid_files(item):
    with pytest.raises(BridgeError):
        prepare_inputs(read_inputs(None, [item]), False)


def test_audio_transport_gated():
    raw = wav_data()
    files = read_inputs(None, [dict(type="audio", mimeType="audio/wav", data=encoded(raw))])
    assert prepare_inputs(files, True)[0].data == raw
    with pytest.raises(BridgeError) as error:
        prepare_inputs(files, False)
    assert error.value.code == "unsupported_media"


def test_root_race_on_binary(tmp_path, monkeypatch):
    (tmp_path / "a").write_bytes(picture())
    (tmp_path / "other").write_bytes(picture("JPEG"))
    real = _PinnedParent.open_file
    monkeypatch.setattr(_PinnedParent, "open_file", lambda self, leaf: real(self, "other"))
    with pytest.raises(InputFileError):
        read_inputs(tmp_path, ["a"])


def script(thread, turn, _):
    return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="ok"), done(thread, turn)]


def test_http_inline_no_root(remote):
    client, _, asb = remote
    client.headers["Mcp-Session-Id"] = initialize(client, "media")
    asb.script = script
    stream = io.BytesIO()
    Image.new("RGB", (2, 3), "blue").save(stream, "PNG")
    assert call(client, "spawn", name="a", prompt="go", files=["private"])["code"] == "input_file_refused"
    call(client, "spawn", name="a", prompt="go", files=[image_file(stream.getvalue())])
    page = call(client, "wait", names=["a"], timeout=5)["ready"][0]
    assert page["status"] == "completed"
    assert asb.added[-1]["text"][-1].data == stream.getvalue()
    assert call(client, "result", name="a", export_artifacts=True)["code"] == "file_output_disabled"
    call(client, "close", name="a")


@pytest.mark.parametrize("backend", ["dots", "codex", "workspace"])
def test_send_and_spawn_both_routes(tmp_path, backend):
    raw = picture()
    (tmp_path / "img.png").write_bytes(raw)
    bundle = make_bundle(FakeAsb()) if backend == "dots" else codex_bundle()
    bundle.asb.script = script
    bundle.asb.turns_seen = []

    def run(prompt, **kw):
        bundle.asb.turns_seen.append(prompt)
        kw["on_thread_ready"]("codex")
        return SimpleNamespace(text='{"final":"ok"}', status="completed", thread_id="codex", usage={})

    bundle.asb.run_turn = run
    d = server(tmp_path, bundle, result_root=tmp_path)
    try:
        options = {"backend": "codex" if backend != "dots" else "dots"}
        if backend == "workspace":
            options.update(workspace="read", workspace_root=str(tmp_path))
        receipt = tool(d, "spawn", name="one", prompt="read", files=["img.png"], **options)
        assert not receipt["isError"], receipt
        first = wait_ready(d, ["one"])[0]
        assert first["status"] == "completed", first
        assert not tool(d, "send", name="one", message="again", files=[image_file(raw)])["isError"]
        assert wait_ready(d, ["one"])[0]["status"] == "completed"
        sent = bundle.asb.turns_seen or [a["text"] for a in bundle.asb.added]
        assert len(sent) == 2 and all(m[-1].data == raw for m in sent)
        assert encoded(raw) not in d.team._path("one").read_text(encoding="utf8")
    finally:
        d.close()


def test_capture_rejects_tamper_and_changed_generation():
    session = Mock()
    session.pool._managed_target.return_value = "stable"
    session.binding.return_value = {"generation": 1}
    digest = hashlib.sha256(b"a").hexdigest()
    session.pool.asb.unary.return_value = {"exitCode": 0, "stdout": digest + " Yg=="}
    with pytest.raises(ResultFileError, match="digest"):
        capture_outputs(session, ["out"])
    session.pool.asb.unary.return_value = {"exitCode": 0, "stdout": digest + " YQ=="}
    session.binding.side_effect = [{"generation": 1}, {"generation": 2}]
    with pytest.raises(ResultFileError, match="changed"):
        capture_outputs(session, ["out"])
    with pytest.raises(ResultFileError):
        prepare_inputs([], True, ["../x"])


def test_scoped_generation_and_ttl(tmp_path, monkeypatch):
    cache = TurnArtifacts("first", tmp_path)
    row = dict(id="g", turn=3)
    record = cache.scope("g", 3, "a").put(picture(), purpose="generated")
    images = [dict(artifact=record.metadata())]
    with pytest.raises(BridgeError):
        cache.collect(row, "b", images)
    (item,) = cache.collect(row, "a", images)
    page = dict(turn=3, generation_id="g")
    assert cache.read(page, item) == record.data
    for other in [dict(page, turn=4), dict(page, generation_id="old")]:
        with pytest.raises(ResultFileError):
            cache.read(other, item)
    with pytest.raises(ResultFileError):
        cache.read(page, dict(item, path="wrong"))
    with pytest.raises(ResultFileError):
        TurnArtifacts("second", tmp_path).read(page, item)
    cache.drop("g")
    with pytest.raises(ResultFileError):
        cache.read(page, item)
    cache.drop()


class Capture(EnvAsb):
    def _exec(self, fs, argv, req):
        if argv[:2] == ["sh", "-c"] and len(argv) >= 7 and argv[-3].startswith("/workspace/.stage-"):
            # This fixture models individual uploads. Signal an unavailable unpacker before installation.
            fs.pop(argv[-3], None)
            return {"exitCode": 127, "stdout": ""}
        if argv[0] == "/usr/bin/python3":
            assert req["environment_id"] not in self.stopped
            data = fs["/workspace/" + argv[-2]]
            return {"exitCode": 0, "stdout": hashlib.sha256(data).hexdigest() + " " + encoded(data) + "\n"}
        return super()._exec(fs, argv, req)


@pytest.fixture
def managed(monkeypatch):
    asb = Capture()
    answer_script(asb)
    monkeypatch.setattr(ContainerLock, "cooldown_left", lambda self: 0)
    monkeypatch.setattr(WorkerPool, "managed_slot_busy", lambda *args: None)
    monkeypatch.setattr(WorkerPool, "post_provision", lambda *args: None)
    return make_bundle(asb)


def test_capture_paging_export_and_restore(tmp_path, managed):
    d = server(tmp_path, managed, result_root=tmp_path)
    raw = picture()
    args = dict(environment="managed", allow_writes=True)
    try:
        files = [dict(path="a.png", data_base64=encoded(raw)), dict(path="check", data_base64=encoded(b"\0state"))]
        spawn = tool(d, "spawn", name="one", prompt="checkpoint", files=files, outputs=["a.png", "check"], **args)
        assert not spawn["isError"], spawn
        page = wait_ready(d, ["one"])[0]
        assert page["status"] == "completed", page
        assert [a["path"] for a in page["artifacts"]] == ["a.png", "check"]
        assert encoded(raw) not in json.dumps(page)
        result = tool(d, "result", name="one", limit=1)
        assert all(c["type"] == "text" for c in result["content"])
        assert all(c["type"] == "text" for c in tool(d, "result", name="one", offset=1)["content"])
        export = dict(name="one", export_artifacts=True, dest="out", inline_artifacts=True)
        result = tool(d, "result", **export)
        assert not result["isError"]
        assert base64.b64decode(result["content"][-2]["data"]) == raw
        assert base64.b64decode(result["content"][-1]["resource"]["blob"]) == b"\0state"
        repeat = tool(d, "result", **export)
        assert not repeat["isError"] and repeat["structuredContent"]["written"] == []
        assert repeat["structuredContent"]["already_published"] == result["structuredContent"]["written"]
        assert (tmp_path / "out/check").read_bytes() == b"\0state"
        assert (tmp_path / "out/a.png").read_bytes() == raw
        tool(d, "close", name="one")
        tool(d, "spawn", name="two", prompt="restore", files=["out/check"], **args)
        wait_ready(d, ["two"])
        assert list(managed.asb.files.values())[-1]["/workspace/out/check"] == b"\0state"
    finally:
        d.close()


def test_batch_captures_before_release(tmp_path, managed):
    d = server(tmp_path, managed, result_root=tmp_path)
    d.team.max_wait = 20  # Match the requested wait through both releases, overriding the fixture's 2s cap.
    try:
        receipt = tool(
            d,
            "spawn",
            name="batch",
            environment="managed",
            allow_writes=True,
            assignments=[dict(name=h, prompt="go") for h in ("a", "b")],
            files=[dict(path="state", content="ok")],
            outputs=["state"],
        )
        assert not receipt["isError"], receipt
        wait_ready(d, ["batch"], all=True)
        for _ in range(10):
            page = tool(d, "result", name="batch")["structuredContent"]
            if page["status"] == "completed":
                break
            tool(d, "wait", names=["batch"], timeout=1, all=True)
        assert page["status"] == "completed", page
        assert len(managed.asb.stopped) == 2
        assert len(page["artifacts"]) == 2
        member = tool(d, "result", name="b")["structuredContent"]
        assert [item["assignment"] for item in member["artifacts"]] == ["b"]
        assert not tool(d, "result", name="batch", export_artifacts=True)["isError"]
        assert (tmp_path / "a/state").read_text() == "ok"
    finally:
        d.close()


def test_warning_and_released_send(tmp_path, managed, monkeypatch):
    monkeypatch.setattr("dot_bridge.agents.RELEASE_GRACE_S", 1)
    first, second = server(tmp_path, managed), server(tmp_path, managed)
    try:
        tool(first, "spawn", name="one", environment="managed", prompt="run")
        wait_ready(first, ["one"])
        access = env.open_target(first.team.root.parent.parent, managed.backend, managed.asb, worker="one")
        access.status()
        access.write("/workspace/check", b"hi")
        ack = tool(second, "spawn", name="two", environment="managed", prompt="run")
        assert ack["structuredContent"]["release_warning"]["worker"] == "one"
        for _ in range(60):
            row = tool(first, "list", compact=True)["structuredContent"]["agents"][0]
            if row.get("release_warning"):
                break
            time.sleep(0.05)
        assert row["release_warning"] and not row.get("released")

        def lifecycle(row):
            detail = row["detail_call"]
            assert detail == dict(
                tool="worker_list", arguments=dict(name="one", expected_generation_id=row["generation_id"])
            )
            return tool(first, "list", **detail["arguments"])["structuredContent"]["agents"][0]["lifecycle"]

        held = lifecycle(row)
        assert held["age_s"] >= 0
        assert set(held["last_activity"]) >= {"turn", "write", "status"}
        wait_ready(second, ["two"])
        row = tool(first, "list", compact=True)["structuredContent"]["agents"][0]
        assert row["released"] and lifecycle(row)["state"] == "released"
        for client in first, second:
            assert tool(client, "send", name="one", message="again")["structuredContent"]["code"] == "worker_lost"
        assert tool(first, "result", name="one")["structuredContent"]["status"] == "completed"
    finally:
        first.close()
        second.close()


class Compute(EnvAsb):
    def __init__(self):
        super().__init__()
        self.discards = []
        self.revision = 17

    def fork_thread(self, tid, **kwargs):
        assert not kwargs["ephemeral"] and kwargs["last_turn_id"]
        assert kwargs["environments"][0]["managed"]
        receipt = super().fork_thread(tid, **kwargs)
        self.container_of[receipt["thread"]["id"]] = "env-live"
        return receipt

    def add_user_message(self, *args, **kw):
        pytest.fail("model call")

    def unary(self, method, request=None, **opts):
        name = method.split("/")[-1]
        if name == "CreateOnboardingDraft":
            assert request["start_thread"] is False
            return dict(draftId="owned", environmentId="draft-live")
        if name == "ReadOnboardingDraft":
            return dict(config=dict(draft=dict(revision=self.revision)))
        if name == "DiscardOnboardingDraft":
            assert request["expected_revision"] == 17
            self.discards.append(request["draft_id"])
            self.stopped.add("draft-live")
            return {}
        assert "Approval" not in method and "Snapshot" not in method
        return super().unary(method, request, **opts)


def parser():
    result = argparse.ArgumentParser()
    env.add_env_commands(result.add_subparsers(dest="env_verb"), argparse.ArgumentParser(add_help=False))
    return result


@pytest.mark.parametrize("draft", [True, False])
def test_direct_cli_cross_process(tmp_path, draft):
    upstream = Compute()
    backend = FakeBackend()

    def cli(*args):
        return env.env_command(parser().parse_args(args), tmp_path, backend, upstream)

    worker = cli("start", *(["--draft"] if draft else []))["worker"]
    assert bool(upstream.forks) != draft
    manager = env.Environments(tmp_path, backend, upstream)
    slot = manager._reservation(manager.records()[worker])
    assert "host_hash" not in slot.holder()
    with pytest.raises(CloudEnvBusyError):
        slot.acquire(client="test", session="other", worker="other")
    access = env.open_target(tmp_path, backend, upstream, worker=worker)
    assert access.status()["lifecycle"]["state"] == "running"
    access.write("/workspace/test", b"text")
    assert access.read("/workspace/test")["text"] == "text"
    assert cli("stop", "--worker", worker)["phase"] == "deleted"
    assert not slot.holder()
    assert (upstream.discards if draft else upstream.archived) == (["owned"] if draft else ["fork-1"])
    assert not upstream.added
    with pytest.raises(BridgeError):
        env.open_target(tmp_path, backend, upstream, worker=worker)


@pytest.mark.parametrize("draft", [False, True])
def test_cleanup_in_finally(tmp_path, draft, monkeypatch):
    upstream = Compute()
    leases = env.Environments(tmp_path, FakeBackend(), upstream)
    monkeypatch.setattr(leases.service, "info", Mock(side_effect=KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        leases.start(draft=draft)
    assert upstream.stopped and not leases.records() and not leases.slot.holder()


@pytest.mark.parametrize("doctor", [False, True])
def test_gc_pending_drafts_and_retry_missing_revision(tmp_path, doctor):
    upstream = Compute()
    backend = FakeBackend()
    leases = env.Environments(tmp_path, backend, upstream)
    worker = leases.start(draft=True)["worker"]
    rows = leases.records()
    other = "env-" + "f" * 32
    rows[worker]["state"] = "cleanup_pending"
    rows[other] = dict(rows[worker], draft_id="other")  # unmatched owner must never be discarded
    leases._save(rows)
    upstream.revision = None
    assert set(leases.gc()["pending"]) == {worker, other}
    assert len(leases.records()) == 2 and not upstream.discards
    upstream.revision = 17
    result = (
        env.doctor_environments(tmp_path, backend, upstream)
        if doctor
        else env.env_command(parser().parse_args(["gc"]), tmp_path, backend, upstream)
    )
    assert result["released"] == [worker] and result["pending"] == [other]
    assert upstream.discards == ["owned"]
    assert list(leases.records()) == [other]


def test_unconfirmed_close_pins_slot(tmp_path, monkeypatch):
    upstream = Compute()
    leases = env.Environments(tmp_path, FakeBackend(), upstream)
    worker = leases.start()["worker"]
    real = leases._wait
    monkeypatch.setattr(leases, "_wait", Mock(side_effect=BridgeError("failed")))
    with pytest.raises(BridgeError) as failure:
        leases.stop(worker)
    assert failure.value.code == "cleanup_pending" and leases.slot.holder()
    assert leases.records()[worker]["closed"]
    monkeypatch.setattr(leases, "_wait", real)
    assert leases.gc()["released"] == [worker]
    assert len(upstream.archived) == 1


def test_refuse_changed_attachment(tmp_path):
    upstream = Compute()
    leases = env.Environments(tmp_path, FakeBackend(), upstream)
    worker = leases.start()["worker"]
    upstream.container_of["fork-1"] = "wrong"
    with pytest.raises(BridgeError, match="attachment"):
        leases.target(worker)
    upstream.container_of["fork-1"] = "env-live"
    leases.stop(worker)


def test_draft_refuses_account_computer(tmp_path):
    upstream = Compute()
    backend = FakeBackend()
    backend.list_computers = lambda **kw: dict(items=[dict(environmentId="draft-live")])
    leases = env.Environments(tmp_path, backend, upstream)
    with pytest.raises(BridgeError, match="Unverified"):
        leases.start(draft=True)
    assert upstream.discards == ["owned"]


def test_staged_corruption_blocks_ready_marker(tmp_path, managed, monkeypatch):
    d = server(tmp_path, managed)
    original = managed.asb.unary

    def corrupt(method, request=None, **kwargs):
        if method.endswith("ReadFile"):
            return {"dataBase64": encoded(b"wrong")}
        return original(method, request, **kwargs)

    monkeypatch.setattr(managed.asb, "unary", corrupt)
    try:
        tool(
            d,
            "spawn",
            name="bad",
            prompt="read",
            environment="managed",
            allow_writes=True,
            files=[dict(path="input.bin", data_base64=encoded(b"\0ok"))],
        )
        result = wait_ready(d, ["bad"])[0]
        assert result["error_code"] == "input_upload_failed"
        fs = next(iter(managed.asb.files.values()))
        assert fs.get("/workspace/.dot-bridge-inputs", b"FAILED").startswith(b"FAILED")
    finally:
        d.close()


def test_chunked_output_is_one_snapshot():
    data = b"1" * (512 * 1024) + b"2"
    session = Mock()
    session.pool._managed_target.return_value = "env"
    session.binding.return_value = {"generation": 1}

    def chunk(method, request, **kw):
        assert method.endswith("ExecuteCommand")
        assert request["output_bytes_cap"] < 1024 * 1024
        offset, size = map(int, request["command"]["values"][-4:-2])
        return {"exitCode": 0, "stdout": hashlib.sha256(data).hexdigest() + " " + encoded(data[offset : offset + size])}

    session.pool.asb.unary.side_effect = chunk
    assert capture_outputs(session, ["test"]) == [("test", data)]
    assert session.pool.asb.unary.call_count == 2


@pytest.mark.parametrize("draft", [False, True])
def test_mcp_standalone_shutdown(tmp_path, draft):
    from dot_bridge.mcp_stdio import McpDispatcher
    from dot_bridge.profiles import resolve_profile

    upstream = Compute()
    bundle = make_bundle(upstream)
    d = McpDispatcher(resolve_profile(codex_home=tmp_path), tool_set="full", client_factory=lambda _: bundle)

    def invoke(name, **kwargs):
        packet = {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": kwargs}}
        return d.handle_message(packet)["result"]["structuredContent"]

    try:
        d.enable_destructive_tools = False
        assert invoke("env_start")["code"] == "destructive_tool_disabled"
        d.enable_destructive_tools = True
        handle = invoke("env_start", draft=draft)["worker"]
        status = invoke("env_status", worker=handle)
        assert status["phase"] == "running" and status["lifecycle"]["mode"] == ("draft" if draft else "fork")
        if not draft:
            assert invoke("env_stop", worker=handle)["lifecycle"]["state"] == "released"
    finally:
        d.close()
    assert len(upstream.stopped) == 1 and not ContainerLock(tmp_path).holder()


def test_doctor_without_leases_is_local(tmp_path):
    assert env.doctor_cleanup(tmp_path, None) == dict(released=[], pending=[], active=[])


def test_doctor_protects_running_draft(tmp_path, monkeypatch):
    from contextlib import nullcontext

    upstream = Compute()
    backend = FakeBackend()
    leases = env.Environments(tmp_path, backend, upstream)
    worker = leases.start(draft=True)["worker"]
    monkeypatch.setattr("dot_bridge.auth.AuthManager", Mock())
    monkeypatch.setattr("dot_bridge.asb.AsbClient", Mock(return_value=nullcontext(upstream)))
    monkeypatch.setattr("dot_bridge.backend.DotsBackendClient", Mock(return_value=nullcontext(backend)))
    result = env.doctor_cleanup(tmp_path, SimpleNamespace(allow_direct_refresh=False, base_url=None, asb_url=None))
    assert result["active"] == [worker] and not upstream.discards


def test_generated_image_no_text_scoped_to_team(tmp_path):
    from test_w3_b import completed, generation

    from dot_bridge.media import binary_part

    raw = picture()
    item = generation(binary_part(raw))
    bundle = make_bundle(FakeAsb())
    bundle.asb.script = lambda t, n, _: [completed(item, n, t), done(t, n)]
    first = server(tmp_path, bundle, result_root=tmp_path)
    other = server(tmp_path, bundle, result_root=tmp_path)
    try:
        assert not tool(first, "spawn", name="image", prompt="image")["isError"]
        ready = wait_ready(first, ["image"])[0]
        assert ready["status"] == "completed", ready
        assert ready["artifacts"][0]["sha256"] == hashlib.sha256(raw).hexdigest()
        assert "never-open-me" not in json.dumps(ready)
        assert encoded(raw) not in json.dumps(tool(first, "result", name="image"))
        exported = tool(first, "result", name="image", export_artifacts=True, inline_artifacts=True)
        assert exported["content"][-1]["data"] == encoded(raw)
        remote = tool(other, "result", name="image")
        assert remote["structuredContent"]["artifacts"][0]["unavailable"]
        assert encoded(raw) not in json.dumps(remote)
        assert tool(other, "result", name="image", export_artifacts=True)["isError"]
    finally:
        first.close()
        other.close()


def test_text_resource_budget(monkeypatch):
    monkeypatch.setattr("dot_bridge.agent_spec.MAX_INLINE_TOTAL_BYTES", 3)
    item = dict(type="resource", resource=dict(blob=encoded(b"text"), mimeType="text/plain"))
    with pytest.raises(InputFileError):
        prepare_inputs(read_inputs(None, [item]), False)


def test_decline_media_room_fallback(tmp_path, monkeypatch):
    from dot_bridge.worker_plane import WorkerUnavailable

    bundle = make_bundle(FakeAsb())
    d = server(tmp_path, bundle)
    room = Mock()
    monkeypatch.setattr("dot_bridge.agents.run_dots", room)
    monkeypatch.setattr("dot_bridge.agents.run_dot_workers", Mock(side_effect=WorkerUnavailable("no source", [])))
    try:
        tool(d, "spawn", name="one", prompt="ask", files=[image_file(picture())])
        assert wait_ready(d, ["one"])[0]["error_code"] == "worker_unavailable"
        room.assert_not_called()
    finally:
        d.close()
