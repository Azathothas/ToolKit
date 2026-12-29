# SPDX-License-Identifier: 0BSD
"""Admission and routing of a paused tool batch through the live and persisted binding paths."""

import json
import os
import shutil
import subprocess
import sys
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dot_bridge import provider_bridge as pb
from dot_bridge.errors import BridgeError


def result(cid, text):
    return {"type": "function_call_output", "call_id": cid, "output": text}


def declaration(cid):
    return {"type": "function_call", "call_id": cid, "name": "run", "arguments": "{}"}


def request(items, method, previous=None):
    body = {"model": "m", "input": items}
    if method == "previous_response_id":
        body["previous_response_id"] = previous
    headers = {"thread-id": "conversation"} if method == "header" else {}
    return pb.parse_request(body, headers, wire="responses", defaults=pb.RequestDefaults())


def legacy_record(binding):
    # Field set and display window of the released 06a48fa writer.
    record = binding.to_record()
    return {
        key: record[key]
        for key in (
            "schema_version",
            "hash_version",
            "worker_key",
            "kind",
            "paused",
            "answered",
            "scope",
            "prefix",
            "thread_tag",
            "generation",
            "emitted_calls",
            "emitted_texts",
            "emitted_images",
            "last_response_id",
            "environment",
            "updated_at",
        )
    }


class Conversation:
    def __init__(self, root, count, origin, method, restart, imported=(), snapshot=None):
        self.bridge = pb.WorkerBridge(None, janitor=False)
        self.store = pb.BindingStore(root)
        self.method = method
        self.history = [*imported, {"type": "message", "role": "user", "content": "start"}]
        req = request(self.history, "header")
        key = pb.binding_key("principal", "conversation", req.agent_name, req.lane)
        scope = pb.binding_scope("principal", req.agent_name, req.lane)
        self.session = SimpleNamespace(
            origin="fork", environment=pb.NONE, generation=0, thread_id="thread", requested={"model": "m"}
        )
        self.handle = Mock(session=self.session, turn_id="turn", status="running", signals={})
        self.pool = Mock()
        self.pool.acquire.return_value = self.session
        self.session.recover_existing = Mock(return_value=self.handle)
        self.session.tool_timeout_started = Mock(return_value=False)
        self.handle.events.return_value = []

        old_ids = [f"call_{i:024x}" for i in range(count - 1)]
        self.old = result(old_ids[0], "first")
        self.current = result(f"call_{count - 1:024x}", "  last\r\n\u0915\t")
        batch = [result(cid, "first") for cid in old_ids]
        if origin == "0.1.16":
            # At 513 the release has evicted the first ID. The unprovable
            # oldest echo gets its own refusal test below.
            self.old = batch[max(0, count - 512)]
        if snapshot is not None:
            shutil.copytree(snapshot, root, dirs_exist_ok=True)
            self.binding = self.store.get(key)
            self.history.extend(batch)
            cid = self.current["call_id"]
            self.handle.pending_tool_calls.return_value = [SimpleNamespace(request_id="rpc-" + cid, call_id=cid)]
            return

        self.binding = self.store.create(key, "header", scope)
        self.binding.prefix = list(map(pb.item_hash, self.history))
        self.binding.handle = self.handle
        self.pause(old_ids)
        self.admit(request(self.history + batch, "header"))
        self.history.extend(batch)
        assert self.handle.submit_tool_output.call_count == count - 1
        if origin == "upgrade":
            self.load_legacy(key)
        self.pause([self.current["call_id"]])
        self.binding.last_response_id = "resp_latest"
        self.store.save(self.binding, required=True)
        if origin == "0.1.16":
            self.load_legacy(key)
        self.store.index_prefix(self.binding)
        self.handle.submit_tool_output.reset_mock()
        if restart:
            self.store = pb.BindingStore(root)
            self.binding = self.store.get(key)

    def load_legacy(self, key):
        self.store._path(key).write_text(json.dumps(legacy_record(self.binding)))
        self.store = pb.BindingStore(self.store.root)
        self.binding = self.store.get(key)
        self.binding.handle = self.handle
        self.binding.calls = dict(self.binding.paused.get("calls", {}))

    def pause(self, ids):
        binding = self.binding
        calls = {cid: "rpc-" + cid for cid in ids}
        binding.emitted_calls.update({cid: {"kind": "function", "name": "run"} for cid in ids})
        binding.calls = calls.copy()
        binding.paused = dict(calls=calls, generation=0, thread_hash=pb.short_hash("thread", 32), turn_id="turn")
        self.handle.pending_tool_calls.return_value = [
            SimpleNamespace(request_id=rid, call_id=cid) for cid, rid in calls.items()
        ]

    def admit(self, req):
        state = SimpleNamespace(store=self.store, pool=self.pool)
        hashes = list(map(pb.item_hash, req.items))
        binding, kind = self.bridge._resolve_binding(state, req, "principal", hashes)
        assert binding is self.binding
        exchange = self.bridge._admit(state, binding, req, kind, hashes, plane="worker", environment=pb.NONE)
        assert exchange.mode == "continue" and exchange.handle is self.handle

    def resume(self, suffix):
        items = suffix if self.method == "previous_response_id" else self.history + suffix
        self.admit(request(items, self.method, "resp_latest"))


@pytest.fixture(scope="module")
def cold_snapshot(tmp_path_factory):
    """The writer process exits before any cold reader can see the binding."""

    @cache
    def write_snapshot(origin, count):
        root = tmp_path_factory.mktemp("pause-writer")
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join([str(Path(pb.__file__).resolve().parents[1]), env.get("PYTHONPATH", "")])
        subprocess.run([sys.executable, "-B", __file__, str(root), origin, str(count)], env=env, check=True)
        return root

    return write_snapshot


@pytest.mark.parametrize("origin", ["0.1.16", "current"])
@pytest.mark.parametrize("method", ["header", "headerless", "previous_response_id"])
@pytest.mark.parametrize("shape", ["current", "current_then_echo", "echo_first", "unknown", "conflict"])
@pytest.mark.parametrize("restart", [False, True], ids=["live", "restart"])
@pytest.mark.parametrize("count", [3, 512, 513])
def test_pause_matrix(tmp_path, cold_snapshot, origin, method, shape, restart, count):
    snapshot = cold_snapshot(origin, count) if restart else None
    turn = Conversation(tmp_path, count, origin, method, restart, snapshot=snapshot)
    current, old = turn.current, turn.old
    suffix = {
        "current": [current],
        "current_then_echo": [current, old],
        "echo_first": [old, current],
        "unknown": [current, result("other", "first")],
        "conflict": [current, dict(current, is_error=True)],
    }[shape]
    if shape in ("unknown", "conflict"):
        before = turn.binding.to_record()
        with pytest.raises(BridgeError) as exc:
            turn.resume(suffix)
        assert exc.value.code == ("validation_error" if shape == "conflict" else "conversation_conflict")
        assert turn.binding.to_record() == before
        turn.handle.submit_tool_output.assert_not_called()
        suffix = [current]
    turn.resume(suffix)
    turn.handle.submit_tool_output.assert_called_once_with("rpc-" + current["call_id"], current["output"], success=True)
    assert turn.binding.prefix == list(map(pb.item_hash, turn.history + suffix))


@pytest.mark.parametrize("count", [511, 512, 513])
@pytest.mark.parametrize("method", ["header", "headerless", "previous_response_id"])
def test_declarations_and_client_context(tmp_path, method, count):
    turn = Conversation(tmp_path, count, "current", method, True)
    fresh = declaration("call_" + "f" * 24)
    note = {"type": "message", "role": "user", "content": "keep this note"}
    turn.resume([turn.current, declaration(turn.old["call_id"]), fresh, note])
    payload = turn.handle.submit_tool_output.call_args.args[1]
    assert payload == (
        turn.current["output"] + "\n\n[The client added this while the tool ran]\n"
        f"[tool call run (call {fresh['call_id']})]\n" + "{}"
        "\n\n[The client added this while the tool ran]\n[user]\nkeep this note"
    )


def test_unproven_legacy_output_fails_closed(tmp_path):
    turn = Conversation(tmp_path, 513, "current", "previous_response_id", True)
    record = legacy_record(turn.binding)
    assert turn.old["call_id"] not in record["emitted_calls"]
    turn.store._path(turn.binding.key).write_text(json.dumps(record))
    turn.store = pb.BindingStore(tmp_path)
    turn.binding = turn.store.get(turn.binding.key)
    for echo in [turn.old, declaration(turn.old["call_id"])]:
        with pytest.raises(BridgeError) as exc:
            turn.resume([turn.current, echo])
        assert exc.value.code == "conversation_conflict"
    turn.handle.submit_tool_output.assert_not_called()
    turn.resume([turn.current])


def test_malformed_optional_proof(tmp_path):
    turn = Conversation(tmp_path, 3, "current", "header", True)
    record = turn.binding.to_record() | {"answer_proofs": 42, "archived_outputs": 42}
    turn.store._path(turn.binding.key).write_text(json.dumps(record))
    turn.store = pb.BindingStore(tmp_path)
    turn.binding = turn.store.get(turn.binding.key)
    with pytest.raises(BridgeError) as exc:
        turn.resume([result("unknown", "wrong"), turn.current])
    assert exc.value.code == "conversation_conflict"
    # The replayed history itself proves this copy.
    turn.resume([turn.old, turn.current])
    turn.handle.submit_tool_output.assert_called_once_with(
        "rpc-" + turn.current["call_id"], turn.current["output"], success=True
    )


def test_upgrade_before_display_eviction(tmp_path):
    turn = Conversation(tmp_path, 513, "upgrade", "previous_response_id", True)
    assert turn.old["call_id"] not in turn.binding.emitted_calls
    turn.resume([turn.old, turn.current])
    turn.handle.submit_tool_output.assert_called_once_with(
        "rpc-" + turn.current["call_id"], turn.current["output"], success=True
    )


@pytest.mark.parametrize("method", ["header", "previous_response_id"])
def test_answer_beyond_proof_cache(tmp_path, method):
    turn = Conversation(tmp_path, 1030, "current", method, True)
    assert len(turn.binding.to_record().get("answer_proofs", {})) <= 1024
    turn.resume([turn.current, declaration(turn.old["call_id"]), turn.old])
    turn.handle.submit_tool_output.assert_called_once_with(
        "rpc-" + turn.current["call_id"], turn.current["output"], success=True
    )


@pytest.mark.parametrize("restart", [False, True])
def test_mixed_paused_owners(tmp_path, restart):
    turn = Conversation(tmp_path, 3, "current", "headerless", False)
    other = turn.store.create("another", "one_shot", turn.binding.scope)
    other.prefix = turn.binding.prefix.copy()
    other.paused = {"calls": {"another-call": "another-request"}}
    turn.store.save(other, required=True)
    if restart:
        turn.store = pb.BindingStore(tmp_path)
        turn.binding = turn.store.get(turn.binding.key)
    with pytest.raises(BridgeError) as exc:
        turn.resume([turn.current, result("another-call", "foreign")])
    assert exc.value.code == "conversation_conflict"
    turn.handle.submit_tool_output.assert_not_called()
    assert turn.store.get("another").paused == other.paused
    turn.resume([turn.current])


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("declare_pending", [False, True])
def test_unpaired_result(tmp_path, restart, declare_pending):
    turn = Conversation(tmp_path, 3, "current", "headerless", restart)
    with pytest.raises(BridgeError) as exc:
        suffix = [declaration(turn.current["call_id"])] if declare_pending else []
        turn.resume([*suffix, result("unknown", "wrong")])
    assert exc.value.code == "conversation_conflict"
    turn.handle.submit_tool_output.assert_not_called()


def test_changed_history_with_identical_copies(tmp_path):
    turn = Conversation(tmp_path, 3, "current", "header", True)
    turn.history[0]["content"] = "edited"
    turn.pool.effective_instructions.return_value = ""
    turn.pool.acquire.side_effect = RuntimeError("new worker")
    # The edited history is a new start. Its results never reach the old pause.
    with pytest.raises(RuntimeError, match="new worker"):
        turn.resume([turn.current, turn.current])
    assert turn.pool.acquire.call_args.kwargs["fresh"] is True
    turn.handle.submit_tool_output.assert_not_called()


def test_old_candidate_without_declaration_identity(tmp_path):
    turn = Conversation(tmp_path, 513, "current", "previous_response_id", True)
    record = legacy_record(turn.binding) | {"verified_from": 1}
    turn.store._path(turn.binding.key).write_text(json.dumps(record))
    turn.store = pb.BindingStore(tmp_path)
    turn.binding = turn.store.get(turn.binding.key)
    batch = [turn.current, declaration(turn.old["call_id"])]
    with pytest.raises(BridgeError) as exc:
        turn.resume(batch)
    assert exc.value.code == "conversation_conflict"
    turn.handle.submit_tool_output.assert_not_called()
    turn.method = "headerless"
    turn.resume(batch)
    turn.handle.submit_tool_output.assert_called_once_with(
        "rpc-" + turn.current["call_id"], turn.current["output"], success=True
    )


def test_imported_output_cannot_become_an_answer(tmp_path):
    imported = result("imported", "first")
    turn = Conversation(tmp_path, 3, "current", "header", True, imported=[declaration("imported"), imported])
    turn.resume([turn.current, imported])
    turn.handle.submit_tool_output.assert_called_once_with(
        "rpc-" + turn.current["call_id"], turn.current["output"], success=True
    )


if __name__ == "__main__":
    directory, writer, emitted_count = sys.argv[1:]
    Conversation(Path(directory), int(emitted_count), writer, "header", False)
