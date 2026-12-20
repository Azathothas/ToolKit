# SPDX-License-Identifier: 0BSD
from __future__ import annotations

import json
from types import SimpleNamespace

from dot_bridge.asb import AsbInvalidArgumentError
from dot_bridge.contract import (
    STATE_FILE,
    Check,
    Requirement,
    default_checks,
    evaluate,
    key_paths,
    run_checks,
)
from dot_bridge.errors import BackendError, RpcUnavailableError, ThreadNotFoundError


def test_key_paths_records_keys_never_values():
    paths = key_paths({"a": {"secret": "tok_123"}, "items": [{"id": "x"}, {"id": "y", "z": 1}]})
    assert paths == {"a", "a.secret", "items", "items[].id", "items[].z"}
    assert not any("tok_123" in p for p in paths)


def test_evaluate_accepts_any_spelling():
    reqs = (Requirement("profile.id", ("tbo_id", "id")),)
    assert evaluate({"id": "x"}, reqs) == []
    assert evaluate({"profile": {"id": "x"}}, reqs) == []
    assert evaluate({"other": 1}, reqs) == ["profile.id"]


class _FakeBackend:
    def __init__(self, primary=None, threads=None):
        self.primary = primary if primary is not None else {"profile": {"id": "d"}, "selection": {"thread_id": "t"}}
        self.threads = threads if threads is not None else {"items": [], "cursor": None}

    def request_json(self, method, path, params=None):
        if path == "/tbo":
            return {"items": [{"id": "d", "display_name": "Dot"}], "cursor": None}
        if path == "/celsius/ws/user":
            return {"websocket_url": "wss://example.invalid"}
        raise AssertionError(path)

    def get_primary_dot(self):
        return self.primary

    def list_threads(self, *, limit, include_hidden):
        return self.threads

    def resolve_dot(self, name):
        return {"id": "d"}, "room"

    def read_messages_raw(self, room, *, limit):
        return {"items": []}

    def get_usage(self):
        return {"rate_limit": {"secondary_window": {"used_percent": 1}, "allowed": True}}

    def get_wham_models(self, client_version=None):
        return {"models": [{"slug": "m", "context_window": 1, "supported_reasoning_levels": []}]}

    def list_computers(self, *, include_cloud):
        return {"items": [{"environment_id": "env", "kind": "user", "status": "connected"}]}


class _FakeAsb:
    def __init__(self, missing=()):
        self.missing = set(missing)
        self.reads = []

    def list_models(self, *, limit):
        return {"data": {"values": [{"id": "m"}]}}

    def read_thread(self, tid):
        self.reads.append(tid)
        if tid in self.missing:
            raise ThreadNotFoundError("gone", method="ReadThread")
        return {"thread": {"id": tid, "originator": "orbit_cca", "status": {"idle": {}}}}

    def list_turns(self, tid, *, limit):
        return {"data": {"values": [{"id": "turn", "status": "TURN_STATUS_COMPLETED"}]}}

    def list_threads(self, *, limit):
        return {"data": {"values": []}}

    def unary(self, method, request, *, timeout=None):
        if method.endswith("ReadEnvironmentStatuses") and request:
            return {"data": {"values": [{"status": "ENVIRONMENT_REGISTRY_STATUS_CONNECTED"}]}}
        if method.endswith("DotBridgeCanaryNoSuchMethod"):
            raise RpcUnavailableError("unknown or unsupported HTTP gRPC method", method=method, status_code=400)
        # Every probed method is served and refuses an empty request, as the live server does.
        raise AsbInvalidArgumentError("missing threadId", method=method, status_code=400)


def _clients(**kw):
    return SimpleNamespace(
        backend=_FakeBackend(**kw.get("backend", {})),
        asb=_FakeAsb(**kw.get("asb", {})),
        client_versions=["0.177.4"],
    )


def test_default_checks_pass_on_current_shapes_and_skip_without_worker(tmp_path):
    report = run_checks(_clients(), tmp_path)
    statuses = {c["name"]: c["status"] for c in report["checks"]}
    skipped = {"asb.ephemeral_items", "asb.read_thread", "asb.list_turns", "values.enums"}
    assert all(statuses[n] == "skipped" for n in skipped)
    assert all(s == "ok" for n, s in statuses.items() if n not in skipped), statuses
    assert report["ok"] is True


def test_primary_old_shape_and_new_shape_both_pass(tmp_path):
    old = run_checks(
        _clients(backend={"primary": {"tbo_id": "d", "profile": {"active_root_thread_id": "r"}}}), tmp_path
    )
    assert {c["name"]: c["status"] for c in old["checks"]}["dots.primary"] == "ok"
    broken = run_checks(_clients(backend={"primary": {"unexpected": True}}), tmp_path, persist=False)
    row = next(c for c in broken["checks"] if c["name"] == "dots.primary")
    assert row["status"] == "drift" and row["missing"] == ["profile.id", "selection.thread_id"]
    assert broken["ok"] is False


def test_read_thread_skips_purged_children_then_reads_live_one(tmp_path):
    threads = {
        "items": [
            {"thread_id": "root", "parent_thread_id": None},
            {"thread_id": "gone", "parent_thread_id": "root"},
            {"thread_id": "live", "parent_thread_id": "root"},
        ],
        "cursor": None,
    }
    clients = _clients(backend={"threads": threads}, asb={"missing": ("gone",)})
    report = run_checks(clients, tmp_path)
    assert {c["name"]: c["status"] for c in report["checks"]}["asb.read_thread"] == "ok"
    assert clients.asb.reads[:2] == ["gone", "live"]


def test_errors_are_reported_not_raised_and_state_tracks_key_changes(tmp_path):
    def boom(_):
        raise BackendError("HTTP 500")

    def first(_):
        return {"a": 1, "b": 2}

    def second(_):
        return {"a": 1, "c": 3}

    checks = [Check("x", "room", boom, (Requirement("a"),)), Check("y", "room", first, (Requirement("a"),))]
    report = run_checks(SimpleNamespace(), tmp_path, checks=checks)
    assert report["checks"][0]["status"] == "error" and report["checks"][0]["error_code"] == "backend_error"
    state = json.loads((tmp_path / ".dot_bridge" / STATE_FILE).read_text())
    assert state["checks"]["y"]["paths"] == ["a", "b"]
    again = run_checks(SimpleNamespace(), tmp_path, checks=[Check("y", "room", second, (Requirement("a"),))])
    row = again["checks"][0]
    assert row["added_keys"] == ["c"] and row["removed_keys"] == ["b"]


def test_unexpected_exception_class_is_contained(tmp_path):
    def bad(_):
        raise RuntimeError("shape")

    report = run_checks(SimpleNamespace(), tmp_path, checks=[Check("z", "asb", bad, ())])
    assert report["checks"][0] == {
        "slow_limit_ms": 10000,
        "connect_ms": None,
        "server_ms": None,
        "name": "z",
        "plane": "asb",
        "status": "error",
        "wall_ms": report["checks"][0]["wall_ms"],
        "error_code": "unexpected",
        "error": "RuntimeError",
    }


def test_production_default_checks_cover_every_plane():
    planes = {c.plane for c in default_checks()}
    assert {"room", "worker", "quota", "catalog", "asb"} <= planes
