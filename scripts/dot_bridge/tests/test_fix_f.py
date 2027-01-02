# SPDX-License-Identifier: 0BSD
"""Fix F (TOOL-57 QA round 2): one call shape for both backends, one spec for tools/instructions/skill,
bridge_capabilities, input files, verbose results, batch addressing, polish, network=false through the
offline config, the thread-level sandbox, the version handshake, result-file hardening and ASB retries."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from test_agent_tools import long_waits
from test_cloud_env import EnvAsb, computers_backend
from test_qa_blind_fixes import answer_script, make_bundle, write_catalog
from test_worker_plane import FakeAsb

from dot_bridge import agent_spec as spec_mod
from dot_bridge import agents as agents_mod
from dot_bridge import cloud_worker_env
from dot_bridge.agent_spec import worker_tool
from dot_bridge.asb import AsbClient, is_idempotent_method
from dot_bridge.cloud_env import EnvironmentSpec
from dot_bridge.cloud_worker_env import Resolution
from dot_bridge.errors import AsbRpcError, BridgeError, ValidationError
from dot_bridge.input_files import InputFile, check_inline, read_inputs
from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.profiles import resolve_profile
from dot_bridge.result_files import ResultFileError, ResultWriter, extract_files

pytest_plugins = ["test_agent_tools"]

SRC = Path(agents_mod.__file__).resolve().parent


@pytest.fixture
def dots(monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    asb = FakeAsb()
    answer_script(asb)
    return make_bundle(asb)


def codex_bundle():
    """A bundle whose ASB run_turn answers like the Codex route (AsbTurnResult-shaped)."""
    b = make_bundle(FakeAsb())
    b.sessions.model_resolver.resolve.side_effect = lambda model=None, effort=None, context_window=None: (
        model or "gpt-6.2-astra",
        effort or "medium",
        context_window or 872000,
    )
    b.sessions.model_resolver.get_catalog.return_value = []
    b.quota.preflight.return_value = {"allowed": True}
    seq = iter(range(1000))

    def run(prompt, **kw):
        kw["on_thread_ready"](f"codex-thread-{next(seq)}")
        if "FAIL" in prompt:
            raise AsbRpcError("server text /oaiproto.internal", method="x")
        return SimpleNamespace(
            status="completed",
            text="answer to: " + prompt.splitlines()[-1],
            usage={"input_tokens": 10},
            model=kw["model"],
            effort=kw["effort"],
            turn_id="t",
        )

    b.asb.run_turn = run
    b.asb.archive_thread = Mock(return_value={})
    return b


def server(tmp_path, bundle, *, allow_codex=True, result_root=None, max_chars=3000):
    (tmp_path / "home").mkdir(exist_ok=True)
    d = McpDispatcher(
        resolve_profile(codex_home=tmp_path / "home"),
        client_factory=lambda ctx: bundle,
        tool_set="workers",
        max_wait_seconds=2,
        max_result_chars=max_chars,
        allow_codex_credits=allow_codex,
        result_root=result_root,
    )
    d.handle_message({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "t", "version": "1"}}})
    return d


def tool(d, _tool, **args):
    msg = {"id": 7, "method": "tools/call", "params": {"name": worker_tool(_tool), "arguments": args}}
    return d.handle_message(msg)["result"]


def finish_batch(d, name, turn=1):
    # A member can be delivered before the aggregate is committed.
    with d.team.lock:
        job = d.team.jobs.get((name, turn))
    if job:
        job[1].join(15)
        assert not job[1].is_alive()


def resolve_next_call(page, row):
    """Resolve a retry before detaching a nested receipt from the MCP response."""
    if not (ref := row.get("next_call_ref")):
        return row.get("next_call")
    assert ref.startswith("#/")
    value = page
    for key in ref[2:].split("/"):
        value = value[int(key) if isinstance(value, list) else key.replace("~1", "/").replace("~0", "~")]
    return value


def poll(d, done=lambda page: True, *, timeout=0, **args):
    """Repeat worker_wait until `done` accepts the page. A busy registry leaves the inbox unread."""
    end = time.monotonic() + 30
    while True:
        page = tool(d, "wait", timeout=timeout, **args)["structuredContent"]
        if page.get("error_code") != "busy" and done(page):
            return page
        assert time.monotonic() < end, page


def adopt(d, name):
    """worker_adopt answers after 1.5 s at the latest. Let the recovery behind it finish."""
    page = tool(d, "adopt", name=name)["structuredContent"]
    if page.get("status") == "recovering":
        if thread := d.team._rescues.get(d.team._path(name)):
            thread.join(30)
        page = tool(d, "adopt", name=name)["structuredContent"]
    return page


def wait_ready(d, names, n=1, **kw):
    got = []
    limit = 30 if kw.get("all") else 1
    for _ in range(40):
        with long_waits(d):
            page = tool(d, "wait", names=names, timeout=limit, **kw)["structuredContent"]
        # A timed registry poll can report contention without consuming the inbox.
        if page.get("error_code") == "busy":
            continue
        assert "ready" in page, page
        for row in page["ready"]:
            got.append(dict(row, next_call=resolve_next_call(page, row)) if row.get("next_call_ref") else row)
        if len(got) >= n:
            return got
    raise AssertionError(f"no answers for {names}")


# --- B1: one call shape for both backends ---


@pytest.mark.parametrize("backend", ["dots", "codex"])
def test_both_backends_share_the_call_shape_result_schema_and_paging(tmp_path, monkeypatch, backend):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    bundle = codex_bundle() if backend == "codex" else make_bundle(FakeAsb())
    if backend == "dots":
        answer_script(bundle.asb)
    d = server(tmp_path, bundle, max_chars=20)
    spawn = tool(
        d,
        "spawn",
        name="team",
        backend=backend,
        prompt="shared preamble",
        effort="high",
        assignments=[{"name": "a1", "prompt": "first long question"}, {"name": "a2", "prompt": "q2", "effort": "low"}],
    )
    assert not spawn["isError"], spawn
    view = spawn["structuredContent"]
    assert view["effort"] == "mixed" and view["assignments"] == {"a1": "gpt-6.2-astra/high", "a2": "gpt-6.2-astra/low"}
    # A timed wait can deliver just a2. This check needs the complete two-member page.
    finish_batch(d, "team")
    page = wait_ready(d, ["team"], all=True, verbose=True)[0]
    # The same keys, text first, for both backends.
    assert list(page)[0] == "text"
    for key in ("name", "turn", "status", "backend", "error_code", "requested", "confirmed", "settings", "total_chars"):
        assert key in page, (backend, key)
    assert page["status"] == "completed" and page["error_code"] is None and page["next_offset"] == 20
    assert set(page["settings"]["confirmed"]) == {"a1", "a2"}
    for row in page["settings"]["confirmed"].values():
        assert {"status", "model", "effort", "effort_evidence", "model_accepted", "duration_ms", "completed_at"} <= set(
            row
        )
    assert {r["name"] for r in page["assignments"]} == {"a1", "a2"}
    assert all({"status", "confirmed", "duration_ms", "completed_at"} <= set(r) for r in page["assignments"])
    # Paging and per-assignment addressing are identical too.
    nxt = tool(d, "result", name="team", offset=20, limit=20)["structuredContent"]
    assert nxt["text"] and list(nxt)[0] == "text"
    own = tool(d, "result", name="a2")["structuredContent"]
    assert own["name"] == "a2" and own["batch"] == "team" and own["requested"].startswith("gpt-6.2-astra/low")
    assert "first long question" not in own["text"]
    # A partial batch page does not confirm either member's complete answer.
    pending = tool(d, "close", name="team")["structuredContent"]
    assert pending["status"] == "unread_results" and pending["name_free"] is False
    assert pending["next_call"]["tool"] == "worker_result"
    for member in ("a1", "a2"):
        part = tool(d, "result", name=member, turn=1, ack=True)["structuredContent"]
        if not part["eof"]:
            part = tool(d, "result", name=member, turn=1, ack=True, offset=part["next_offset"])["structuredContent"]
        assert part["eof"]
    closed = tool(d, "close", name="team")["structuredContent"]
    assert closed["status"] == "closed" and closed["remote_archive"] in ("confirmed", "not_needed")
    d.close()


@pytest.mark.parametrize("backend", ["dots", "codex"])
def test_failed_turns_carry_the_same_error_code_field_and_no_server_text(tmp_path, monkeypatch, backend):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    if backend == "codex":
        bundle = codex_bundle()
    else:
        bundle = make_bundle(FakeAsb())
        answer_script(bundle.asb)
        real = bundle.asb.add_user_message

        def add(tid, text, **kw):
            if "FAIL" in text:
                raise AsbRpcError("server text /oaiproto.internal", method="x")
            return real(tid, text, **kw)

        bundle.asb.add_user_message = add
    d = server(tmp_path, bundle)
    assert not tool(d, "spawn", name="bad", backend=backend, prompt="FAIL now")["isError"]
    page = wait_ready(d, ["bad"])[0]
    assert page["status"] == "failed" and page["error_code"] == "asb_rpc_error"
    assert "oaiproto" not in page["text"] and "oaiproto" not in page["error"]
    assert "asb_rpc_error" in page["error"] and page["suggested_action"] not in page["error"]
    d.close()


def test_codex_refusal_says_exactly_how_to_opt_in(tmp_path, dots):
    d = server(tmp_path, dots, allow_codex=False)
    refused = tool(d, "spawn", name="c", backend="codex", prompt="x")
    sc = refused["structuredContent"]
    assert refused["isError"] and sc["code"] == sc["error_code"] == "codex_credits_disabled"
    assert "--allow-codex-credits" in sc["error"] and "install-mcp" in sc["error"] and "restart" in sc["error"]
    d.close()


# --- B2: one source of truth ---


def test_skill_blocks_and_stamp_match_the_spec():
    text = spec_mod.SKILL_PATH.read_text(encoding="utf-8")
    assert spec_mod.render_skill(text) == text, "run: python -m dot_bridge.agent_spec --write-skill"
    assert set(spec_mod.skill_block_names(text)) == set(spec_mod.SKILL_BLOCKS)
    assert spec_mod.skill_stamp() == agents_mod.spec_hash()
    for code in spec_mod.ERROR_CODES:
        assert f"`{code}`" in text


def test_drift_is_detected():
    text = spec_mod.SKILL_PATH.read_text(encoding="utf-8")
    stale = text.replace(str(spec_mod.MAX_RUNNING_WORKERS) + " for each session", "4 for each session")
    assert stale != text and spec_mod.render_skill(stale) == text
    assert spec_mod.main(["--path", str(spec_mod.SKILL_PATH)]) == 0


def test_instructions_and_descriptions_come_from_the_spec_with_no_stale_text(tmp_path, dots):
    for allow in (False, True):
        d = server(tmp_path, dots, allow_codex=allow)
        init = d.handle_message({"id": 1, "method": "initialize", "params": {}})["result"]
        text = init["instructions"]
        assert text == spec_mod.server_instructions(allow_codex_credits=allow, max_wait=2, page_chars=3000)
        listing = d.handle_message({"id": 2, "method": "tools/list"})["result"]["tools"]
        blob = text + json.dumps(listing)
        for stale in ("Limit four", "default backend uses Codex", "four active", "select backend=dots explicitly"):
            assert stale not in blob
        assert next(t for t in listing if t["name"] == "worker_spawn")["description"] == spec_mod.spawn_description()
        assert len(json.dumps({"tools": listing}).encode()) < 8192
        d.close()
    skill = spec_mod.SKILL_PATH.read_text(encoding="utf-8")
    for stale in ("Limit four", "default backend uses Codex", "`codex` (default)", "22.5k"):
        assert stale not in skill


def test_every_error_code_the_agent_path_raises_is_documented():
    files = ["agents.py", "dots_workers.py", "result_files.py", "input_files.py", "credits.py", "cloud_worker_env.py"]
    found = set()
    for name in files:
        found |= set(re.findall(r'(?<![a-z_])code\s*=\s*"([a-z_]+)"', (SRC / name).read_text(encoding="utf-8")))
    internal = {"cloud_env_config_error"}  # documented too; listed to make the intent explicit
    missing = sorted(c for c in found - internal if c not in spec_mod.ERROR_CODES)
    assert not missing, missing
    for code, text in spec_mod.ERROR_CODES.items():
        own = code in spec_mod.OWN_MESSAGE_CODES or code.startswith(spec_mod.OWN_MESSAGE_PREFIXES)
        msg = agents_mod.error_message(RuntimeError("server text"), code)
        assert msg == ("server text" if own else text)
        assert "Check the selected backend and quota" not in text


# --- B3: bridge_capabilities ---


def test_capabilities_reports_backends_models_limits_and_slot_without_network(tmp_path, dots):
    write_catalog(
        tmp_path / "home",
        [{"slug": "gpt-6.2-astra", "default_reasoning_level": "low", "supported_reasoning_levels": ["low", "high"]}],
    )
    dots.quota.preflight.return_value = {
        "allowed": False,
        "weekly_window": {"used_percent": 100, "reset_at": "2026-12-20T00:00:00Z"},
    }
    d = server(tmp_path, dots, allow_codex=False)
    cap = tool(d, "capabilities")["structuredContent"]
    if "codex_quota" in cap.get("unknown", ()):
        # Local models can be ready while the first background quota probe is still publishing.
        cache = dots._capability_caches[tmp_path / "home"]
        with cache.lock:
            assert cache.lock.wait_for(lambda: not cache.running, timeout=5)
        cap = tool(d, "capabilities")["structuredContent"]
    dots.quota.preflight.assert_called_with(use_cache=True)
    assert cap["backends"]["dots"]["default"] is True
    codex = cap["backends"]["codex"]
    assert codex["enabled"] is False and "--allow-codex-credits" in codex["opt_in"]
    assert codex["quota"]["weekly_window"]["reset_at"] == "2026-12-20T00:00:00Z"
    assert cap["models"] == [
        {
            "model": "gpt-6.2-astra",
            "worker_status": "untested",
            "efforts": ["low", "high"],
            "catalog_effort_hint": "low",
            "max_context_window": spec_mod.CONTEXT_WINDOW_FALLBACK,
            "dots_default_context_window": spec_mod.CONTEXT_WINDOW_FALLBACK,
            "estimated_effective_at_max": spec_mod.CONTEXT_WINDOW_FALLBACK * 95 // 100,
        },
    ]
    assert "dots_default_context_window" in cap["defaults"]["context_window"]
    lim = cap["limits"]
    assert lim["running_workers"] == spec_mod.MAX_RUNNING_WORKERS and lim["wait_cap_s"] == 2
    assert lim["page_chars"] == 3000 and lim["files"]["count"] == spec_mod.MAX_INPUT_FILES
    assert cap["server_version"].endswith("+" + agents_mod.spec_hash())
    assert tool(d, "capabilities", refresh=True)["structuredContent"]["managed_slot"] == {
        "scope": "account_fork",
        "drafts": "one per owned configuration",
        "free": True,
    }
    dots.quota.preflight.assert_called_with(use_cache=False)
    d.close()


def test_capabilities_shows_a_taken_managed_slot_with_retry_after(tmp_path, dots, monkeypatch):
    d = server(tmp_path, dots)
    pool = d.team._worker_pool(dots)
    monkeypatch.setattr(
        pool, "managed_slot_busy", lambda: {"holder": "abc", "reason": "container_stopping", "retry_after_s": 77}
    )
    slot = tool(d, "capabilities", refresh=True)["structuredContent"]["managed_slot"]
    assert slot == {
        "scope": "account_fork",
        "drafts": "one per owned configuration",
        "free": False,
        "error_code": "cloud_env_busy",
        "retry_after_s": 77,
    }
    d.close()


# --- version handshake ---


def test_version_handshake_and_stale_skill_advisory(tmp_path, dots, monkeypatch):
    d = server(tmp_path, dots)
    init = d.handle_message({"id": 1, "method": "initialize", "params": {}})["result"]
    version = init["serverInfo"]["server_version"]
    assert version.endswith("+" + agents_mod.spec_hash())
    listed = tool(d, "list")["structuredContent"]
    assert listed["server_version"] == version and "advisory" not in listed
    monkeypatch.setattr(spec_mod, "skill_stamp", lambda paths=None: "000000000000")
    stale = tool(d, "list")["structuredContent"]
    assert "restart or reconnect" in stale["advisory"]
    assert "restart or reconnect" in tool(d, "capabilities")["structuredContent"]["advisory"]
    d.close()


# --- C1: input files ---


def test_inputs_are_confined_to_the_root(tmp_path):
    root = tmp_path / "root"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_bytes(b"print(1)\n")
    (tmp_path / "secret.txt").write_text("x", encoding="utf-8")
    got = read_inputs(root, ["src/a.py"])
    assert got[0].path == "src/a.py" and got[0].data == b"print(1)\n"
    assert read_inputs(root, [str(root / "src" / "a.py")]) == got
    for bad in ["../secret.txt", str(tmp_path / "secret.txt"), "src/../../secret.txt", ".git/config", "src", "nope.py"]:
        with pytest.raises(ResultFileError) as e:
            read_inputs(root, [bad])
        assert e.value.code == "input_file_refused"
    with pytest.raises(ResultFileError):
        read_inputs(root, ["src/a.py", "src/a.py"])
    with pytest.raises(ResultFileError):
        read_inputs(root, ["x"] * (spec_mod.MAX_INPUT_FILES + 1))
    with pytest.raises(ResultFileError):
        read_inputs(None, ["src/a.py"])


def test_inputs_refuse_symlinks_and_junctions(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "k.txt").write_text("secret", encoding="utf-8")
    made = []
    try:
        (root / "link.txt").symlink_to(outside / "k.txt")
        made.append("link.txt")
    except OSError:
        pass
    if sys.platform == "win32":
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "jn"), str(outside)], capture_output=True)
        if r.returncode == 0:
            made.append("jn/k.txt")
    else:
        (root / "jn").symlink_to(outside, target_is_directory=True)
        made.append("jn/k.txt")
    assert made, "no link could be created"
    for rel in made:
        with pytest.raises(ResultFileError) as e:
            read_inputs(root, [rel])
        assert "Links are refused" in str(e.value)


def test_inline_takes_text_only_within_the_cap():
    check_inline([InputFile("a.py", b"x = 1\n")])
    with pytest.raises(ResultFileError) as e:
        check_inline([InputFile("a.bin", b"\x00\x01")])
    assert "binary" in str(e.value)
    with pytest.raises(ResultFileError):
        check_inline([InputFile("big.txt", b"a" * (spec_mod.MAX_INLINE_TOTAL_BYTES + 1))])


def test_fork_workers_get_files_inlined_and_binary_is_refused(tmp_path, dots):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "core.py").write_bytes(b"def f():\n    return 41\n")
    (root / "blob.bin").write_bytes(b"\x00\xff")
    d = server(tmp_path, dots, result_root=root)
    refused = tool(d, "spawn", name="b", prompt="x", files=["blob.bin"])
    assert refused["isError"] and refused["structuredContent"]["code"] == "input_file_refused"
    assert not tool(d, "spawn", name="w", prompt="Fix it", files=["core.py"])["isError"]
    page = wait_ready(d, ["w"], verbose=True)[0]
    sent = dots.asb.added[0]["text"]
    assert "=== FILE: core.py ===\ndef f():\n    return 41\n=== END FILE ===" in sent
    assert page["inputs"] == {"count": 1, "bytes": len(b"def f():\n    return 41\n")}
    assert page["settings"]["confirmed"]["w"]["inputs"]["delivery"] == "inline"
    d.close()


def test_managed_workers_get_files_written_into_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    monkeypatch.setattr("dot_bridge.agents.CONTAINER_STOP_WAIT_S", 2.0)
    asb = EnvAsb()
    answer_script(asb)
    bundle = make_bundle(asb)
    bundle.backend = computers_backend({"environment_id": "pc-env"})
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "data.bin").write_bytes(b"\x00\x01binary")
    (root / "run.sh").write_bytes(b"echo hi\n")
    d = server(tmp_path, bundle, result_root=root)
    spawn = tool(d, "spawn", name="m", prompt="go", environment="managed", allow_writes=True, files=["pkg/data.bin"])
    assert not spawn["isError"], spawn
    page = wait_ready(d, ["m"], verbose=True)[0]
    env = next(iter(asb.container_of.values()))
    assert asb.files[env]["/workspace/pkg/data.bin"] == b"\x00\x01binary"
    assert asb.files[env]["/workspace/.dot-bridge-inputs"].decode().endswith("  pkg/data.bin\n")
    assert ["mkdir", "-p", "/workspace/pkg"] in asb.execs
    first = asb.added[0]["text"]
    assert "/workspace/pkg/data.bin" in first and ".dot-bridge-inputs" in first and "\x00" not in first
    assert page["settings"]["confirmed"]["m"]["inputs"]["delivery"] == "managed_upload"
    # A follow-up's files land before its turn starts.
    assert not tool(d, "send", name="m", message="again", files=["run.sh"])["isError"]
    wait_ready(d, ["m"])
    assert asb.files[env]["/workspace/run.sh"] == b"echo hi\n"
    assert "wait until" not in asb.added[1]["text"]
    tool(d, "close", name="m")
    d.close()


# --- C1: result files hardening ---


def test_result_writer_refuses_short_name_aliases_of_git(tmp_path):
    (tmp_path / ".git" / "hooks").mkdir(parents=True)
    w = ResultWriter(tmp_path)
    for bad in ["GIT~1/hooks/pre-commit", "git~1/x", "PROGRA~2.TXT"]:
        with pytest.raises(ResultFileError):
            w.write(bad, b"x")
    assert not (tmp_path / ".git" / "hooks" / "pre-commit").exists()
    if sys.platform == "win32":
        short = subprocess.run(["cmd", "/c", "dir", "/x", "/a", str(tmp_path)], capture_output=True, text=True).stdout
        alias = re.search(r"\s(GIT~\d)\s+\.git", short)
        if alias:
            with pytest.raises(ResultFileError):
                w.write(alias.group(1) + "/hooks/pre-commit", b"x")


def test_marker_parsing_is_linear_and_keeps_content_bytes():
    start = time.monotonic()
    with pytest.raises(ResultFileError, match="Malformed or overlong"):
        extract_files("=== FILE:" + " " * 20000 + "x\n" + "\n" * 100000)
    assert time.monotonic() - start < 1.0
    files = extract_files("=== FILE: a.txt ===\r\nl1\u2028l2\fz\x85\r\n=== END FILE ===\n")
    assert files == [("a.txt", "l1\u2028l2\fz\x85\r\n")]


def test_outer_fence_is_ignored_and_file_bodies_preserve_literal_fences():
    wrapped = (
        "Here:\n```text\n=== FILE: a.py ===\nx = 1\n=== END FILE ===\n"
        "=== FILE: b.py ===\n```python\ny = 2\n```\n=== END FILE ===\n```\n"
    )
    assert extract_files(wrapped) == [("a.py", "x = 1\n"), ("b.py", "```python\ny = 2\n```\n")]
    readme = "=== FILE: README.md ===\n```bash\nls\n```\ntext\n```py\nx\n```\n=== END FILE ==="
    assert extract_files(readme) == [("README.md", "```bash\nls\n```\ntext\n```py\nx\n```\n")]


def test_write_many_refuses_file_and_folder_conflicts_before_writing(tmp_path):
    w = ResultWriter(tmp_path)
    with pytest.raises(ResultFileError) as e:
        w.write_many([("a", "1"), ("A/b", "2")])
    assert "both a file and a folder" in str(e.value)
    assert list(tmp_path.iterdir()) == []


def test_a_failed_write_leaves_nothing_and_overwrite_keeps_the_mode(tmp_path, monkeypatch):
    w = ResultWriter(tmp_path)
    real = os.fdopen

    class Boom:
        def __init__(self, fd, *a, **k):
            self.fh = real(fd, *a, **k)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.fh.close()

        def write(self, data):
            self.fh.write(data[:3])
            raise OSError(28, "No space left on device")

    monkeypatch.setattr("dot_bridge.result_files.os.fdopen", Boom)
    with pytest.raises(OSError):
        w.write("x.txt", b"abcdef")
    monkeypatch.undo()
    assert list(tmp_path.iterdir()) == []
    w.write("s.sh", b"one")
    if sys.platform != "win32":
        os.chmod(tmp_path / "s.sh", 0o755)
        w.write("s.sh", b"two", overwrite=True)
        assert (tmp_path / "s.sh").stat().st_mode & 0o777 == 0o755
    with pytest.raises(ResultFileError):
        w.write("s.sh", b"three")
    assert (tmp_path / "s.sh").read_bytes() in (b"one", b"two")


# --- C2/C3: verbose, compact, batch addressing ---


def test_verbose_returns_full_settings_every_time_and_compact_is_default(tmp_path, dots):
    d = server(tmp_path, dots)
    tool(d, "spawn", name="v", prompt="one")
    first = wait_ready(d, ["v"])[0]
    assert "settings" in first and {"completed_at", "duration_ms"} <= set(first)
    tool(d, "send", name="v", message="two")
    second = wait_ready(d, ["v"])[0]
    assert "settings" not in second and second["confirmed"] and {"completed_at", "duration_ms"} <= set(second)
    assert "settings" in tool(d, "result", name="v", turn=2, verbose=True)["structuredContent"]
    tool(d, "send", name="v", message="three")
    third = wait_ready(d, ["v"], verbose=True)[0]
    assert "settings" in third and "started_at" in third
    d.close()


def test_wait_accepts_assignment_names_and_prompt_is_optional_with_assignments(tmp_path, dots):
    d = server(tmp_path, dots)
    spawn = tool(
        d,
        "spawn",
        name="batch",
        assignments=[{"name": "x1", "prompt": "alpha", "effort": "xhigh"}, {"name": "x2", "prompt": "beta"}],
    )
    assert not spawn["isError"], spawn
    got = wait_ready(d, ["x2"])
    assert [p["name"] for p in got] == ["x2"] and got[0]["batch"] == "batch" and "beta" in got[0]["text"]
    assert "alpha" not in got[0]["text"] and dots.asb.added[0]["text"] in ("alpha", "beta")
    with long_waits(d):
        one = tool(d, "wait", names=["x1"], timeout=30)["structuredContent"]
    assert one["unknown"] == [] and one["ready"][0]["requested"] == "gpt-6.2-astra/xhigh (requested)"
    assert tool(d, "spawn", name="none")["structuredContent"]["code"] == "validation_error"
    d.close()


# --- D: polish ---


def test_interrupt_replaces_the_queued_follow_up_and_close_confirms_the_archive(tmp_path, dots):
    gate = threading.Event()
    real = dots.asb.script
    dots.asb.script = lambda thread, turn, text: (gate.wait(10), real(thread, turn, text))[1]
    d = server(tmp_path, dots)
    tool(d, "spawn", name="w", prompt="long")
    assert tool(d, "send", name="w", message="queued one")["structuredContent"]["status"] == "queued"
    busy = tool(d, "send", name="w", message="second")
    assert busy["structuredContent"]["code"] == "busy" and "interrupt=true" in busy["structuredContent"]["error"]
    stopped = tool(d, "send", name="w", message="instead", interrupt=True)["structuredContent"]
    assert stopped["replaced_queued_follow_up"] is True and "remote_archive" not in stopped
    gate.set()
    for _ in range(40):
        over = not d.team.jobs  # The last result can come after a wait. So one wait follows the end of the last job.
        tool(d, "wait", timeout=1, all=True)
        if over:
            break
    assert any("instead" in a["text"] for a in dots.asb.added) and not any(
        "queued one" in a["text"] for a in dots.asb.added
    )
    closed = tool(d, "close", name="w")["structuredContent"]
    assert closed["remote_archive"] == "confirmed"
    again = tool(d, "send", name="w", message="hi")["structuredContent"]
    assert again["code"] == "closed_generation" and "generation ended" in again["error"]
    assert not again.get("next_call")
    d.close()


def test_a_fresh_server_closes_a_dead_owners_worker_and_not_owner_says_adopt(tmp_path, dots):
    first = server(tmp_path, dots)
    tool(first, "spawn", name="left", prompt="x")
    wait_ready(first, ["left"])
    # The owner process is gone: its session lease and its worker-pool lease are free.
    first.team.lease.release()
    first.team._pool._lease.release()
    second = server(tmp_path, dots)
    refused = tool(second, "send", name="left", message="y")["structuredContent"]
    assert refused["code"] == "not_owner" and "Adopt" in refused["error"]
    assert refused["next_call"]["tool"] == "worker_adopt"
    assert refused["next_call"]["arguments"]["name"] == "left"
    assert refused["next_call"]["arguments"]["expected_generation_id"]
    closed = tool(second, "close", name="left")["structuredContent"]
    assert closed["status"] == "closed" and closed["remote_archive"] == "confirmed"
    second.close()


def test_unknown_model_is_refused_with_a_fetched_catalog_when_none_is_cached(tmp_path, dots):
    dots.backend.get_wham_models = lambda client_version=None: {
        "models": [{"slug": "gpt-6.2-astra", "supported_reasoning_levels": ["low", "medium"]}]
    }
    d = server(tmp_path, dots)
    refused = tool(d, "spawn", name="u", prompt="x", model="gpt-0-nonexistent")["structuredContent"]
    assert refused["code"] == "validation_error" and "gpt-6.2-astra" in refused["error"]
    bad_effort = tool(d, "spawn", name="u", prompt="x", effort="turbo")["structuredContent"]
    assert "Valid: low, medium" in bad_effort["error"]
    d.close()


def test_cancel_during_fork_creation_archives_the_forks(tmp_path, dots):
    gate, started = threading.Event(), threading.Event()
    real = dots.asb.fork_thread

    def slow_fork(tid, **kw):
        started.set()
        gate.wait(10)
        return real(tid, **kw)

    dots.asb.fork_thread = slow_fork
    d = server(tmp_path, dots)
    tool(d, "spawn", name="early", assignments=[{"name": "e1", "prompt": "a"}, {"name": "e2", "prompt": "b"}])
    assert started.wait(5)
    assert tool(d, "close", name="early")["structuredContent"]["status"] == "stopping"
    gate.set()
    for _ in range(40):
        if not d.team.jobs:
            break
        time.sleep(0.1)
    # The first call was dispatched. The second is queued behind its source lock.
    assert len(dots.asb.forks) == len(dots.asb.archived) == 1
    assert not dots.asb.added
    closed = tool(d, "close", name="early")["structuredContent"]
    assert closed["remote_archive"] == "confirmed"
    d.close()


# --- network=false and the offline config ---


def offline_resolution():
    return Resolution("asenvcfg_offlinefake", "/workspace", "offline:named", name=cloud_worker_env.OFFLINE_CONFIG_NAME)


def test_network_false_prepares_missing_config_and_fails_closed_if_still_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    missing = Mock(
        side_effect=BridgeError(
            "no verified offline config", code="network_isolation_unsupported", details={"needs_setup": True}
        )
    )
    prepare = Mock()
    monkeypatch.setattr(cloud_worker_env, "resolve_offline", missing)
    monkeypatch.setattr(cloud_worker_env, "ensure_config", prepare)
    bundle = make_bundle(EnvAsb())
    d = server(tmp_path, bundle)
    try:
        spawn = tool(d, "spawn", name="off", prompt="x", environment="managed", network=False)
        assert not spawn["isError"] and spawn["structuredContent"]["status"] == "queued"
        refused = wait_ready(d, ["off"])[0]
        prepare.assert_called_once_with(bundle.asb, tmp_path / "home", offline=True, timeout_s=900)
        assert missing.call_count == 2
        assert refused["error_code"] == "network_isolation_unsupported"
        assert not bundle.asb.forks and not bundle.asb.added
    finally:
        d.close()


def test_network_false_forks_onto_the_offline_config_with_no_network(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    monkeypatch.setattr("dot_bridge.agents.CONTAINER_STOP_WAIT_S", 2.0)
    monkeypatch.setattr(cloud_worker_env, "resolve_offline", lambda asb, home, **kw: offline_resolution())
    asb = EnvAsb()
    answer_script(asb)
    forks = []
    real = asb.fork_thread

    def fork(tid, **kw):
        forks.append(kw.get("environments"))
        return real(tid, **kw)

    asb.fork_thread = fork
    d = server(tmp_path, make_bundle(asb))
    assert not tool(d, "spawn", name="off", prompt="x", environment="managed", network=False)["isError"]
    page = wait_ready(d, ["off"], verbose=True)[0]
    assert forks[0] == [{"managed": {"environment_config_id": "asenvcfg_offlinefake", "cwd": "/workspace"}}]
    assert asb.added[0]["sandbox_policy"] == {"read_only": {"network_access": False}}
    assert "no network" in asb.added[0]["developer_instructions"]
    env = page["settings"]["environment"]
    assert env == {"mode": "managed", "allow_writes": False, "network": False, "offline": True}
    assert page["settings"]["confirmed"]["off"]["environment_config"]["network"] == "disabled"
    tool(d, "close", name="off")
    d.close()


def test_resolve_offline_requires_an_owned_ready_disabled_config():
    class Svc:
        def __init__(self, configs):
            self.configs = configs

        def unary(self, method, request=None, timeout=None):
            if method.endswith("ListConfigs"):
                return {"data": {"values": self.configs}}
            raise AssertionError(method)

    base = {"name": cloud_worker_env.OFFLINE_CONFIG_NAME, "is_owner": True, "id": "asenvcfg_x"}
    ok = {**base, "network_policy": {"disabled": {}}, "latest_ready_version_id": "v1"}
    cloud_worker_env._offline_cache.clear()
    res = cloud_worker_env.resolve_offline(Svc([ok]), Path("h1"), environ={})
    assert res.config_id == "asenvcfg_x"
    for bad in ([], [{**ok, "network_policy": {"unrestricted": {}}}], [{**ok, "latest_ready_version_id": None}]):
        cloud_worker_env._offline_cache.clear()
        with pytest.raises(BridgeError) as e:
            cloud_worker_env.resolve_offline(Svc(bad), Path("h2"), environ={})
        assert e.value.code == "network_isolation_unsupported"
    spec = cloud_worker_env.offline_spec()
    req = spec.create_request()
    assert (
        req["network_policy"] == {"disabled": {}} and req["install_script"] == "" and req["name"].endswith("(offline)")
    )
    assert cloud_worker_env.build_spec().create_request()["network_policy"] == {"unrestricted": {}}


def test_offline_environment_spec_is_distinct_from_network_not_requested():
    off = EnvironmentSpec("managed", offline=True)
    assert off.to_dict()["offline"] is True and EnvironmentSpec.from_dict(off.to_dict()) == off
    assert "no network" in off.preamble()
    plain = EnvironmentSpec("managed")
    assert "offline" not in plain.to_dict() and "no network" not in plain.preamble()
    with pytest.raises(ValidationError):
        EnvironmentSpec("managed", network=True, offline=True)


# --- the writable worker's thread sandbox ---


def test_writable_managed_worker_sets_the_thread_sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    monkeypatch.setattr("dot_bridge.agents.CONTAINER_STOP_WAIT_S", 2.0)
    asb = EnvAsb()
    answer_script(asb)
    d = server(tmp_path, make_bundle(asb))
    tool(d, "spawn", name="wr", prompt="x", environment="managed", allow_writes=True)
    page = wait_ready(d, ["wr"], verbose=True)[0]
    assert {"thread": asb.updates[-1]["thread"], "sandbox": "SANDBOX_MODE_WORKSPACE_WRITE"} in asb.updates
    assert page["settings"]["confirmed"]["wr"]["environment_config"]["thread_sandbox"] == "workspace_write"
    tool(d, "close", name="wr")
    d.close()


def test_a_refused_thread_sandbox_is_recorded_not_fatal(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    monkeypatch.setattr("dot_bridge.agents.CONTAINER_STOP_WAIT_S", 2.0)
    asb = EnvAsb()
    answer_script(asb)
    real = asb.update_config

    def update(tid, **kw):
        if "sandbox" in kw:
            from dot_bridge.asb import AsbInvalidArgumentError

            raise AsbInvalidArgumentError("bad field", method="UpdateConfig")
        return real(tid, **kw)

    asb.update_config = update
    d = server(tmp_path, make_bundle(asb))
    tool(d, "spawn", name="wr", prompt="x", environment="managed", allow_writes=True)
    page = wait_ready(d, ["wr"], verbose=True)[0]
    assert page["status"] == "completed"
    assert page["settings"]["confirmed"]["wr"]["environment_config"]["thread_sandbox"].startswith("refused:")
    tool(d, "close", name="wr")
    d.close()


# --- ASB retries ---


def test_unary_retries_only_idempotent_methods():
    assert is_idempotent_method("x.ThreadService/ReadThread") and not is_idempotent_method(
        "x.EnvironmentService/WriteFile"
    )
    calls = []

    def handler(request):
        calls.append(json.loads(request.content)["method"])
        return httpx.Response(503, json={"message": "unavailable"})

    asb = AsbClient.__new__(AsbClient)
    asb.auth = None  # This transport-only fixture has no profile for failure diagnostics.
    asb._client = httpx.Client(transport=httpx.MockTransport(handler))
    asb.asb_url = "https://asb.invalid/rpc"
    asb.timeout = 5
    asb._headers = lambda accept=None: ({}, "tok")
    with pytest.raises(AsbRpcError):
        asb.unary("EnvironmentService/WriteFile", {"data_base64": base64.b64encode(b"x").decode()})
    assert len(calls) == 1
    calls.clear()
    with pytest.raises(AsbRpcError):
        asb.unary("ThreadService/ReadThread", {})
    assert len(calls) == 3
