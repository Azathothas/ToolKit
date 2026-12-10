"""Round 28 (ToolKit migration, 2026-12-10), offline: Drive (consent, tokens), failed joins, transfers, cost."""

import hashlib
import http.server
import json
import os
import re
import stat
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gcprofile import accounting, drive, kernel, keepalive, ledger, runtimes, tailscale
from gcprofile.errors import GcError

from test_lifecycle import FakeApi, colab, created, events, profile, session  # noqa: F401

TOKEN = "ya29.fixture-not-a-token"


# ---- minting a narrow token ----------------------------------------------------------------------------------------

class _Credentials:
    token_uri = "https://oauth2.example.invalid/token"
    refresh_token = "1//fixture-refresh-token-not-real"
    client_id = "client.example.invalid"
    client_secret = "fixture-secret"
    granted_scopes = [drive.DRIVE_FILE, drive.CLOUD_PLATFORM]


class _Answer:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


@pytest.fixture
def minting(monkeypatch):
    """The token endpoint, faked: `answer` is what it says; `sent` what it was asked."""
    import requests

    from gcprofile import oauth

    state = {"answer": _Answer(200, {"access_token": TOKEN, "expires_in": 3599, "scope": drive.DRIVE_FILE}),
             "sent": []}
    monkeypatch.setattr(oauth, "load_credentials", lambda profile, refresh=True: _Credentials())

    def post(url, data=None, timeout=None):
        state["sent"].append(dict(data))
        return state["answer"]

    monkeypatch.setattr(requests, "post", post)
    return state


def test_mint_asks_for_drive_file_alone_and_refuses_a_wider_answer(colab, minting):
    minted = drive.mint(profile())
    assert minted["access_token"] == TOKEN and minted["scope"] == drive.DRIVE_FILE
    assert minting["sent"][0]["scope"] == drive.DRIVE_FILE and minting["sent"][0]["grant_type"] == "refresh_token"
    minting["answer"] = _Answer(200, {"access_token": TOKEN, "expires_in": 3599,
                                      "scope": drive.DRIVE_FILE + " " + drive.CLOUD_PLATFORM})
    with pytest.raises(GcError) as error:
        drive.mint(profile())
    assert error.value.reason == "token_mint_failed"


@pytest.mark.parametrize("status,body,reason", [
    (400, {"error": "invalid_grant", "error_description": "revoked"}, "token_revoked"),
    (503, {}, "auth_unavailable"),
    (400, {"error": "invalid_scope"}, "token_mint_failed"),
])
def test_mint_failures_are_named(colab, minting, status, body, reason):
    minting["answer"] = _Answer(status, body)
    with pytest.raises(GcError) as error:
        drive.mint(profile())
    assert error.value.reason == reason


def test_token_json_never_carries_the_token_but_raw_and_out_do(colab, minting, run_cli, tmp_path):
    code, out, err, data = run_cli("token", json_out=True)
    assert code == 0 and TOKEN not in out and data["scope"] == drive.DRIVE_FILE and data["quotaProject"] is None
    assert "drive setup" in err  # no driveProject: Drive's API would refuse the token
    code, out, _err, _ = run_cli("token", "--raw")
    assert code == 0 and out == TOKEN + "\n"
    target = tmp_path / "t.json"
    code, out, _err, data = run_cli("token", "--out", str(target), json_out=True)
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert code == 0 and TOKEN not in out and saved["access_token"] == TOKEN and saved["scope"] == drive.DRIVE_FILE
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


# ---- drive mount: consent per runtime, structured --------------------------------------------------------------------

@pytest.fixture
def runtime_kernel(monkeypatch):
    """The kernel, faked: `mounted` is what os.path.ismount says; `cells` what ran (and with which options)."""
    state = {"mounted": False, "cells": []}

    def execute(profile_, name, code, idle_timeout=600, **kwargs):
        state["cells"].append((code, kwargs))
        result = kernel.ExecResult(exit_code=0)
        if "ismount" in code:
            result.stdout = f"{state['mounted']}\n"
        elif "drive.mount(" in code:
            hook = kwargs.get("colab_request_hook")
            replies = []

            class WS:
                class session:
                    @staticmethod
                    def msg(kind, content):
                        return {"kind": kind, "content": content}

                class stdin_channel:
                    @staticmethod
                    def send(reply):
                        replies.append(reply)

            handled = hook({"content": {"request": {"authType": "dfs_ephemeral"}}, "metadata": {"colab_msg_id": 7},
                            "header": {"msg_id": "m"}}, WS) if hook else False
            state["replies"] = replies
            state["mounted"] = bool(handled and state.get("propagated"))
        else:
            result.stdout = ""
        return result

    monkeypatch.setattr(runtimes, "_exec_capture", execute)
    return state


def test_mount_without_consent_is_a_structured_error_and_runs_no_mount(colab, run_cli, runtime_kernel, monkeypatch):
    session("dev", "m-s-1")
    url = "https://accounts.example.invalid/o/oauth2/auth?client_id=x&prompt=consent"
    monkeypatch.setattr(drive, "_propagate", lambda api, endpoint, dryrun, token=None: {"granted": False, "url": url})
    code, _, _, data = run_cli("drive", "mount", "dev", json_out=True)
    assert code == 1 and data["error"]["reason"] == "drive_consent_required"
    details = data["error"]["details"]
    assert details["url"] == url and details["perRuntime"] is True and details["endpoint"] == "m-s-1"
    assert not any("drive.mount(" in cell for cell, _ in runtime_kernel["cells"])


def test_mount_waits_for_consent_then_propagates_through_the_kernels_request(colab, run_cli, runtime_kernel,
                                                                              monkeypatch, capsys):
    session("dev", "m-s-1")
    url = "https://accounts.example.invalid/consent"
    answers = iter([{"granted": False, "url": url}, {"granted": False, "url": url}, {"granted": True}])
    calls = []

    def propagate(api, endpoint, dryrun, token=None):
        calls.append(dryrun)
        if not dryrun:
            runtime_kernel["propagated"] = True
            return {"granted": True}
        return next(answers)

    monkeypatch.setattr(drive, "_propagate", propagate)
    monkeypatch.setattr(drive, "CONSENT_POLL_SECONDS", 0)
    code, _, err, data = run_cli("drive", "mount", "dev", "--wait", "30", json_out=True)
    assert code == 0, data
    assert data["mounted"] is True and data["changed"] is True and data["waitedForConsent"] is True
    assert '"event": "drive_consent_required"' in err and url in err
    assert calls == [True, True, True, False]  # dry runs until approved, then the real propagation
    assert runtime_kernel["replies"][0]["content"]["value"]["colab_msg_id"] == 7  # the kernel got its answer


def test_the_wait_settles_the_round_its_url_belongs_to(colab, run_cli, runtime_kernel, monkeypatch):
    session("dev", "m-s-1")
    url = "https://accounts.example.invalid/consent"
    rounds = []

    def propagate(api, endpoint, dryrun, token=None):
        rounds.append(token)
        if not dryrun:
            runtime_kernel["propagated"] = True
            return {"granted": True, "token": "fresh"}
        return {"granted": False, "url": url, "token": "T1"}

    settled = iter([False, True])
    seen = []
    monkeypatch.setattr(drive, "_propagate", propagate)
    monkeypatch.setattr(drive, "_settle", lambda api, endpoint, token: seen.append(token) or next(settled))
    monkeypatch.setattr(drive, "CONSENT_POLL_SECONDS", 0)
    code, _, _, data = run_cli("drive", "mount", "dev", "--wait", "30", json_out=True)
    assert code == 0, data
    assert seen == ["T1", "T1"] and rounds == [None, None]  # polled in the URL's own round, never a new one


def test_mount_of_a_mounted_drive_changes_nothing(colab, run_cli, runtime_kernel, monkeypatch):
    session("dev", "m-s-1")
    runtime_kernel["mounted"] = True
    monkeypatch.setattr(drive, "_propagate", lambda *a, **k: pytest.fail("no consent check needed"))
    code, _, _, data = run_cli("drive", "mount", "dev", json_out=True)
    assert code == 0 and data["changed"] is False and data["mounted"] is True


def test_drive_options_belong_to_their_actions(colab, run_cli):
    session("dev", "m-s-1")
    assert run_cli("drive", "status", "dev", "--wait", "5", json_out=True)[3]["error"]["reason"] == "usage"
    assert run_cli("drive", "mount", "dev", "--create", json_out=True)[3]["error"]["reason"] == "usage"
    assert run_cli("drive", "setup", "dev", json_out=True)[3]["error"]["reason"] == "usage"


# ---- drive token: on the runtime, root only, never through output --------------------------------------------------

def test_push_code_writes_the_token_root_only_and_prints_only_its_expiry(tmp_path, capsys):
    body = drive.token_file_body({"access_token": TOKEN, "expires_at": "2026-12-10T18:00:00Z",
                                  "scope": drive.DRIVE_FILE}, "proj-x")
    target = tmp_path / "shm" / "drive-token.json"
    exec(drive.push_code(body, str(target)), {})  # noqa: S102 (the cell, run here as the kernel would)
    printed = capsys.readouterr().out
    assert TOKEN not in printed and printed.startswith("GCP_RESULT ")
    assert json.loads(printed[len("GCP_RESULT "):])["expiresAt"] == "2026-12-10T18:00:00Z"
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["access_token"] == TOKEN and saved["quota_project"] == "proj-x"
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600 and stat.S_IMODE(target.parent.stat().st_mode) == 0o700


def test_drive_token_runs_outside_the_kernels_history(colab, run_cli, minting, monkeypatch):
    session("dev", "m-s-1")
    seen = {}

    def execute(profile_, name, code, idle_timeout=600, **kwargs):
        seen.update(kwargs, code=code)
        result = kernel.ExecResult(exit_code=0)
        result.stdout = 'GCP_RESULT {"ok": true, "path": "/dev/shm/gc_profile/drive-token.json", ' \
                        '"expiresAt": "2026-12-10T18:00:00Z"}\n'
        return result

    monkeypatch.setattr(runtimes, "_exec_capture", execute)
    monkeypatch.setattr(drive, "push_code", lambda body, path: "print('GCP_RESULT ' + '{}')")
    code, out, _, data = run_cli("drive", "token", "dev", json_out=True)
    assert code == 1 or code == 0  # the stub cell's answer decides; what matters is how it ran
    assert seen["history"] is False and TOKEN not in out


def test_a_drive_token_keepalive_needs_an_interval_a_token_outlives(colab):
    session("dev", "m-s-1")
    with pytest.raises(GcError) as error:
        keepalive.start(profile(), "dev", interval_minutes=45, mode="exec", max_hours=1, drive_token=True)
    assert error.value.reason == "bad_keepalive" and error.value.exit_code == 2


# ---- a failed join names the runtime that bills ----------------------------------------------------------------------

def test_a_failed_join_names_the_assigned_runtime(colab, run_cli, monkeypatch, tmp_path):
    session("dev", "m-s-1")

    def broken(*args, **kwargs):
        raise GcError("kernel_unreachable", "Could not reach the kernel: 'NoneType' object has no attribute 'sock'")

    monkeypatch.setattr(tailscale, "_join", broken)
    code, _, _, data = run_cli("tailscale", "up", "dev", json_out=True)
    details = data["error"]["details"]
    assert code == 1 and data["error"]["reason"] == "kernel_unreachable"
    assert details["assigned"] is True and details["name"] == "dev" and details["endpoint"] == "m-s-1"
    assert details["release"] == "gc_profile -p alpha down dev" and "released" not in details


def test_release_on_failure_releases_and_says_so(colab, run_cli, monkeypatch):
    session("dev", "m-s-1")
    monkeypatch.setattr(tailscale, "_join", lambda *a, **k: (_ for _ in ()).throw(GcError("tailscale_join_failed",
                                                                                          "no")))
    asked = []
    monkeypatch.setattr(runtimes, "release_by_name",
                        lambda p, n, out: asked.append(n) or {"released": True, "verifiedGone": True,
                                                              "releaseError": None})
    code, _, _, data = run_cli("tailscale", "up", "dev", "--release-on-failure", json_out=True)
    assert code == 1 and asked == ["dev"]
    assert data["error"]["details"]["released"] is True and data["error"]["details"]["assigned"] is True
    assert run_cli("tailscale", "down", "dev", "--release-on-failure", json_out=True)[3]["error"]["reason"] == "usage"


# ---- a first connection that fails at the websocket is retried --------------------------------------------------------

def test_connect_retries_a_statusless_failure_but_not_a_status(monkeypatch):
    monkeypatch.setattr(kernel, "CONNECT_RETRY_SECONDS", 0)
    tries = []

    class Runtime:
        _kernel_client = object()

        def execute_code(self, code, timeout=None):
            tries.append(code)
            if len(tries) == 1:
                raise AttributeError("'NoneType' object has no attribute 'sock'")

        def stop(self):
            pass

    kernel._connect(Runtime(), "pass")
    assert len(tries) == 2

    class Status(Exception):
        status_code = 404

    class Gone(Runtime):
        def execute_code(self, code, timeout=None):
            tries.append(code)
            error = Status("404")
            error.response = type("R", (), {"status_code": 404})()
            raise error

    monkeypatch.setattr(kernel, "_status", lambda error: 404)
    tries.clear()
    with pytest.raises(Status):
        kernel._connect(Gone(), "pass")
    assert len(tries) == 1


# ---- put in parallel parts, joined and checked on the runtime ---------------------------------------------------------

def _run_cell_locally(code: str, mapping: dict) -> dict:
    """Run a generated cell here, its runtime paths replaced by local ones; returns its GCP_RESULT."""
    import contextlib
    import io

    for old, new in mapping.items():
        code = code.replace(repr(old), repr(new))
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        exec(code, {})  # noqa: S102
    line = [x for x in buffer.getvalue().splitlines() if x.startswith("GCP_RESULT ")][-1]
    return json.loads(line[len("GCP_RESULT "):])


def test_join_cell_replaces_the_file_only_when_size_and_sha256_match(tmp_path):
    parts = tmp_path / "parts"
    parts.mkdir()
    data = os.urandom(10_000)
    for i, start in enumerate(range(0, len(data), 4096)):
        (parts / f"p{i:06d}").write_bytes(data[start:start + 4096])
    dst = tmp_path / "out" / "file.bin"
    code = runtimes._join_parts_code("tmp/parts", 3, "content/file.bin", len(data), hashlib.sha256(data).hexdigest())
    result = _run_cell_locally(code, {"/tmp/parts": str(parts), "/content/file.bin": str(dst)})
    assert result["ok"] is True and dst.read_bytes() == data and not parts.exists()
    parts.mkdir()
    (parts / "p000000").write_bytes(b"x")
    dst.write_bytes(b"keep")
    code = runtimes._join_parts_code("tmp/parts", 1, "content/file.bin", 1, "0" * 64)
    result = _run_cell_locally(code, {"/tmp/parts": str(parts), "/content/file.bin": str(dst)})
    assert result["ok"] is False and result["cause"] == "mismatch" and dst.read_bytes() == b"keep"


def test_upload_parallel_sends_every_part_then_joins(colab, monkeypatch, tmp_path):
    session("dev", "m-s-1")
    local = tmp_path / "big.bin"
    local.write_bytes(os.urandom(10_000))
    sent, lock = [], threading.Lock()

    class Contents:
        def _request(self, method, path, json_data=None, **kwargs):
            with lock:
                sent.append((method, path, json_data.get("chunk") if json_data else None))

    monkeypatch.setattr(runtimes, "_contents", lambda p, n: Contents())

    def execute(profile_, name, code, idle_timeout=600, **kwargs):
        result = kernel.ExecResult(exit_code=0)
        result.stdout = "GCP_RESULT " + json.dumps({"ok": "shutil.rmtree" in code and "hashlib" in code}) + "\n"
        return result

    monkeypatch.setattr(runtimes, "_exec_capture", execute)
    done = runtimes.upload_parallel(profile(), "dev", "content/big.bin", local, 10_000, streams=4, part=4096)
    assert done["parts"] == 3 and done["sha256"] == hashlib.sha256(local.read_bytes()).hexdigest()
    parts = sorted(p for m, p, c in sent if c == 1)
    assert len(parts) == 3 and all(re.fullmatch(r"tmp/gc_put_[0-9a-f]{12}/p00000[0-2]", p) for p in parts)


def test_put_and_get_refuse_silly_stream_counts(colab, run_cli, tmp_path):
    session("dev", "m-s-1")
    f = tmp_path / "x"
    f.write_bytes(b"x")
    assert run_cli("put", "dev", str(f), "--streams", "0", json_out=True)[3]["error"]["reason"] == "usage"
    assert run_cli("get", "dev", "x", "--streams", "99", json_out=True)[3]["error"]["reason"] == "usage"


# ---- fetch: the runtime downloads by itself ---------------------------------------------------------------------------

@pytest.fixture
def served(tmp_path):
    payload = os.urandom(50_000)
    (tmp_path / "www").mkdir()
    (tmp_path / "www" / "blob.bin").write_bytes(payload)

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(tmp_path / "www"), **k)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/blob.bin", payload
    server.shutdown()
    server.server_close()


def test_fetch_cell_downloads_checks_and_refuses_a_wrong_sha256(served, tmp_path):
    url, payload = served
    dst = tmp_path / "got" / "blob.bin"
    result = _run_cell_locally(runtimes._fetch_code(url, "content/blob.bin", hashlib.sha256(payload).hexdigest(), 60),
                               {"/content/blob.bin": str(dst)})
    assert result["ok"] is True and dst.read_bytes() == payload and result["bytes"] == len(payload)
    dst.write_bytes(b"keep")
    result = _run_cell_locally(runtimes._fetch_code(url, "content/blob.bin", "0" * 64, 60),
                               {"/content/blob.bin": str(dst)})
    assert result["ok"] is False and result["reason"] == "checksum_mismatch" and dst.read_bytes() == b"keep"


def test_fetch_takes_http_urls_only_and_keeps_them_out_of_history(colab, run_cli, monkeypatch):
    session("dev", "m-s-1")
    assert run_cli("fetch", "dev", "file:///etc/passwd", json_out=True)[3]["error"]["reason"] == "usage"
    seen = {}

    def execute(profile_, name, code, idle_timeout=600, **kwargs):
        seen.update(kwargs)
        result = kernel.ExecResult(exit_code=0)
        result.stdout = 'GCP_RESULT {"ok": true, "path": "/content/a.bin", "bytes": 3}\n'
        return result

    monkeypatch.setattr(runtimes, "_exec_capture", execute)
    code, out, _, data = run_cli("fetch", "dev", "https://example.invalid/a.bin?sig=SECRET123", json_out=True)
    assert code == 0 and data["remote"] == "/content/a.bin" and seen["history"] is False and "SECRET123" not in out


# ---- cost: compute units from the ledger -----------------------------------------------------------------------------

def _iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_runtime_costs_count_each_runtime_once_at_its_shapes_rate():
    t0 = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    records = [
        {"event": "runtime.create", "profile": "a", "endpoint": "e1", "name": "w1", "shape": "standard",
         "at": _iso(t0), "labels": {"fleet": "x"}},
        {"event": "runtime.release", "profile": "a", "endpoint": "e1", "at": _iso(t0 + timedelta(hours=2))},
        {"event": "runtime.create", "profile": "a", "endpoint": "e2", "name": "h1", "shape": "highmem",
         "at": _iso(t0)},
        {"event": "runtime.gone", "profile": "a", "endpoint": "e2", "at": _iso(t0 + timedelta(hours=1))},
        # A wrong end, then relisted: one runtime that never stopped billing, open now.
        {"event": "runtime.create", "profile": "a", "endpoint": "e3", "shape": "standard", "at": _iso(t0)},
        {"event": "runtime.gone", "profile": "a", "endpoint": "e3", "at": _iso(t0 + timedelta(minutes=30))},
        {"event": "runtime.create", "profile": "a", "endpoint": "e3", "shape": "standard", "purpose": "relisted",
         "assignedAt": None, "at": _iso(t0 + timedelta(minutes=40))},
        {"event": "runtime.create", "profile": "a", "endpoint": "e4", "purpose": "reconciled", "assignedAt": None,
         "at": _iso(t0)},
    ]
    rows = {r["endpoint"]: r for r in accounting.runtime_costs(records, now=t0 + timedelta(hours=3))}
    assert rows["e1"]["cu"] == pytest.approx(0.16) and rows["e1"]["end"] == "released"
    assert rows["e2"]["cu"] == pytest.approx(0.26) and rows["e2"]["endEstimated"] is True
    assert rows["e3"]["end"] == "open" and rows["e3"]["hours"] == pytest.approx(3.0)
    assert rows["e4"]["hours"] is None and rows["e4"]["cu"] is None


def test_cost_filters_by_label_and_open(colab, run_cli):
    created("m-s-1", name="w1", shape="standard", labels={"fleet": "vps"})
    created("m-s-2", name="w2", shape="standard")
    ledger.record("runtime.release", profile="alpha", endpoint="m-s-2", key="m-s-2")
    code, _, _, data = run_cli("cost", "--label", "fleet=vps", json_out=True)
    assert code == 0 and [r["endpoint"] for r in data["runtimes"]] == ["m-s-1"]
    code, _, _, data = run_cli("cost", "--open", json_out=True)
    assert [r["endpoint"] for r in data["runtimes"]] == ["m-s-1"] and data["totals"][0]["open"] == 1


# ---- install: a frozen copy in ~/bin, as cc_profile and ag_profile ------------------------------------------------

def test_install_copies_the_tool_writes_three_entries_and_keeps_the_previous_copy(run_cli, tmp_path):
    dest = tmp_path / "bin"
    code, _, _, data = run_cli("install", "--destination", str(dest), "--no-sync", json_out=True)
    assert code == 0 and data["previous"] is None and data["onPath"] is False
    copy = dest / "gc_profile.d"
    assert (copy / "uv.lock").is_file() and (copy / "src" / "gcprofile" / "cli.py").is_file()
    assert not (copy / "tests").exists() and not list(copy.rglob("__pycache__"))
    cmd = (dest / "gc_profile.cmd").read_bytes()
    assert b'"%~dp0gc_profile.d\\gc_profile.cmd" %*\r\n' in cmd and b".gc_profile.installing" in cmd
    assert not (dest / ".gc_profile.installing").exists()  # the marker the entries wait on is gone after install
    assert ".gc_profile.installing" in (dest / "gc_profile.ps1").read_text() and \
        ".gc_profile.installing" in (dest / "gc_profile").read_text()
    assert "gc_profile.d" in (dest / "gc_profile.ps1").read_text() and "gc_profile.d/gc_profile" in \
        (dest / "gc_profile").read_text()
    (copy / "marker").write_text("old")
    code, _, _, data = run_cli("install", "--destination", str(dest), "--no-sync", json_out=True)
    assert code == 0 and (dest / "gc_profile.d.previous" / "marker").exists() and not (copy / "marker").exists()


def test_install_refuses_a_destination_inside_the_checkout(run_cli):
    from gcprofile import install

    code, _, _, data = run_cli("install", "--destination", str(install.ROOT / "x"), "--no-sync", json_out=True)
    assert code == 2 and data["error"]["reason"] == "usage"


# ---- a tailscale tarball named any way (a static-pkgs release), pinned by its SHA-256 ---------------------------------

def test_a_tarball_url_override_is_used_only_with_its_checksum(monkeypatch):
    url = "https://example.invalid/tailscale-ws-1.106.4.2-linux-amd64.tar.gz"
    monkeypatch.setenv("GC_PROFILE_TAILSCALE_VERSION", "1.106.4.2-ws")
    monkeypatch.setenv("GC_PROFILE_TAILSCALE_URL_AMD64", url)
    release = tailscale.pin()
    assert tailscale.tarball_url(release, "amd64") == url and "amd64" not in release["sha256"]  # refused: no pin
    monkeypatch.setenv("GC_PROFILE_TAILSCALE_SHA256_AMD64", "AB" * 32)
    release = tailscale.pin()
    assert release["sha256"]["amd64"] == "ab" * 32 and tailscale.tarball_url(release, "arm64").endswith(
        "/tailscale_1.106.4.2-ws_arm64.tgz")
    assert url in tailscale.guest_install_code(release) or "urls" in tailscale.guest_install_code(release)


# ---- dogfood round 1 (2026-12-10) ------------------------------------------------------------------------------------

def test_ledger_takes_p_as_a_filter_and_keeps_the_host_view_without_it(colab, run_cli):
    created("m-s-1", who="alpha", name="a1")
    created("m-s-2", who="beta", name="b1")
    _, _, _, every = run_cli("ledger", "--open", json_out=True)
    _, _, _, mine = run_cli("-p", "beta", "ledger", "--open", json_out=True)
    assert {e["endpoint"] for e in every["entries"]} == {"m-s-1", "m-s-2"} and every["profile"] is None
    assert [e["endpoint"] for e in mine["entries"]] == ["m-s-2"] and mine["profile"] == "beta"


def test_get_into_a_new_directory_with_a_trailing_slash_makes_it(colab, run_cli, monkeypatch, tmp_path):
    session("dev", "m-s-1")
    monkeypatch.setattr(runtimes, "_download", lambda p, n, remote, local: local.write_bytes(b"abc") or 3)
    monkeypatch.chdir(tmp_path)
    code, _, _, data = run_cli("get", "dev", "/content/f5.bin", "sub/", json_out=True)
    assert code == 0 and (tmp_path / "sub").is_dir() and (tmp_path / "sub" / "f5.bin").read_bytes() == b"abc"


# ---- dogfood round 2 (2026-12-10, recovered from the sessions' notes after a crash) --------------------------------

def test_an_empty_name_is_refused_before_anything_is_assigned(colab, run_cli):
    for argv in (("up", ""), ("up", "--name", "")):
        code, _, _, data = run_cli(*argv, json_out=True)
        assert code == 2 and data["error"]["reason"] == "usage"
    assert colab["alpha"].assigned == []


def test_a_released_name_is_runtime_gone_not_unknown(colab, run_cli):
    created("m-s-9", name="old", shape="standard")
    ledger.record("runtime.release", profile="alpha", name="old", endpoint="m-s-9", key="m-s-9", verifiedGone=True)
    code, out, _, _ = run_cli("--json", "sh", "old", "--", "true")
    data = json.loads(out)
    assert code == 1 and data["error"]["reason"] == "runtime_gone" and data["error"]["details"]["end"] == "released"
    code, out, _, _ = run_cli("--json", "sh", "never", "--", "true")
    assert json.loads(out)["error"]["reason"] == "session_not_found"


def test_tailscale_down_of_a_runtime_that_never_joined_is_done(colab, run_cli, monkeypatch):
    session("dev", "m-s-1")
    monkeypatch.setattr(tailscale, "leave", lambda *a, **k: {"left": False, "attempts": [
        {"exit": 0, "guest": {"ok": False, "reason": "tailscaled_gone", "socketExists": False}}]})
    code, _, _, data = run_cli("tailscale", "down", "dev", json_out=True)
    assert code == 0 and data["ok"] is True and data["left"] is False and data["notJoined"] is True


def test_cost_defaults_to_a_week_and_every_open_runtime(colab, run_cli):
    ledger.record("runtime.create", profile="alpha", endpoint="m-old", key="m-old", name="old",
                  at="2026-01-01T00:00:00Z", shape="standard")
    ledger.record("runtime.release", profile="alpha", endpoint="m-old", key="m-old", at="2026-01-01T01:00:00Z")
    ledger.record("runtime.create", profile="alpha", endpoint="m-open", key="m-open", name="open",
                  at="2026-01-02T00:00:00Z", shape="standard")
    code, _, _, data = run_cli("cost", json_out=True)
    assert code == 0 and [r["endpoint"] for r in data["runtimes"]] == ["m-open"] and data["since"]
    _, _, _, data = run_cli("cost", "--since", "all", json_out=True)
    assert {r["endpoint"] for r in data["runtimes"]} == {"m-old", "m-open"} and data["since"] is None
