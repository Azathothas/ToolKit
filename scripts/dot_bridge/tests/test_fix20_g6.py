# SPDX-License-Identifier: 0BSD
"""Offline G6 tests. All credential files and Tailscale responses are synthetic."""

import base64
import io
import json
import secrets
import urllib.error
from types import SimpleNamespace

import pytest
from test_tailnet_worker import KEY, NODE_ID, TAG, FakeApi, FakePc, NodeAsb, everything_written, oauth_file, seed_worker

from dot_bridge import cli
from dot_bridge import tailnet_worker as tw
from dot_bridge.errors import BridgeError

HUJSON = "application/hujson"
POLICY = (
    '{\r\n  // "tagOwners": {}\r\n  "nested": {"tagOwners": {}},\r\n'
    '  "tagOwners": {\r\n    /* keep */ "tag:other": ["group:test"],\r\n  },\r\n'
    '  "note": "slashes // and \\"quotes\\" /* */",\r\n}\r\n'
)


class Reply(io.BytesIO):
    def __init__(self, body, status=200, media="application/json", etag=None):
        super().__init__(body.encode() if isinstance(body, str) else json.dumps(body).encode())
        self.status = status
        self.headers = {"content-type": media + "; charset=utf-8"}
        if etag:
            self.headers["ETag"] = etag


@pytest.fixture
def token():
    return "tskey-api-" + secrets.token_hex()


@pytest.fixture
def path(tmp_path, token):
    file = tmp_path / "synthetic"
    file.write_text(token, encoding="utf-8-sig")
    return file


@pytest.mark.parametrize("kind", ["raw", "named", "oauth"])
def test_join_leave_reap_scope_and_local_only(tmp_path, path, token, kind, monkeypatch, caplog, capsys):
    devices, pc = FakeApi(), FakePc()
    asb = NodeAsb(devices, pc)
    khash = seed_worker(tmp_path, asb)
    if kind == "named":
        path.write_text("# comment\napi_key=opaque-" + token, encoding="utf8")
        token = "opaque-" + token
    if kind == "oauth":
        path = oauth_file(tmp_path)
    calls = []

    def respond(req, timeout):
        url = req.full_url.removeprefix(tw.API_BASE)
        calls.append((req.method, url))
        assert token.encode() not in (req.data or b"")
        if url == "/oauth/token":
            assert kind == "oauth"
            return Reply({"access_token": token})
        assert req.get_header("Authorization") == "Bearer " + token
        if url == "/tailnet/-/keys":
            assert json.loads(req.data)["capabilities"]["devices"]["create"] == {
                "reusable": False,
                "ephemeral": True,
                "preauthorized": True,
                "tags": [TAG],
            }
            return Reply({"key": KEY})
        if url.startswith("/tailnet/-/devices"):
            return Reply({"devices": list(devices.devices.values())})
        assert url == "/device/" + NODE_ID
        if req.method == "DELETE":
            devices.delete_device(NODE_ID)
            return Reply("", 204)
        return Reply({}, 404)

    monkeypatch.setattr(tw.urllib.request, "urlopen", respond)
    workers = tw.TailnetWorkers(tmp_path, asb, tw.TailnetConfig(path), pc=pc)
    assert workers.join(khash, asb.container_of["thread-1"])["status"] == "joined"
    devices.devices["other"] = {"nodeId": "other", "tags": ["tag:unrelated"]}
    pc.peers.clear()
    assert workers.leave(khash)["verified_gone"]
    devices.devices[NODE_ID] = {"nodeId": NODE_ID, "tags": [TAG]}
    assert workers.reap()["deleted"] == 0  # Reappearance without a matching host proves no ownership.
    assert devices.deleted == [NODE_ID]
    assert calls.count(("POST", "/oauth/token")) == int(kind == "oauth")
    assert workers.status()["config"]["credential_kind"] == ("oauth" if kind == "oauth" else "api_key")
    for method, data in asb.unary_calls:
        if method == "WriteFile":
            assert token.encode() not in base64.b64decode(data["data_base64"])
    assert token not in str(asb.unary_calls) + str(asb.argv_seen) + everything_written(tmp_path)
    assert token not in caplog.text + str(capsys.readouterr()) + json.dumps(workers.status())


@pytest.mark.parametrize("field", ["", "api_key=", "client_id=foo\nclient_secret="])
def test_auth_key_refusal(path, field, token):
    path.write_text(field + "tskey-auth-" + token, encoding="utf8")
    cfg = tw.TailnetConfig(path)
    with pytest.raises(tw.TailnetUnavailable) as error:
        cfg.credentials()
    assert error.value.code == error.value.reason == "tailnet_credential_auth_key"
    assert cfg.public()["credential_kind"] == "auth_key"
    message = str(error.value)
    assert all(word in message for word in ["list", "delete", "teardown", "Settings", "OAuth", "tailnet setup"])
    assert token not in message + str(error.value.details) + str(cfg.public())


@pytest.mark.parametrize(
    "prefix",
    [
        "unknown-",
        "tskey-other-",
        "tskey-client-",
        "api_key=tskey-client-",
        "api_key=x\n",
        "client_id=a\nclient_secret=b\n",
    ],
)
def test_invalid_or_mixed_credentials(path, token, prefix):
    path.write_text(prefix + token, encoding="utf8")
    with pytest.raises(tw.TailnetUnavailable) as err:
        tw.TailnetConfig(path).credentials()
    assert "tailnet setup" in str(err.value) and token not in str(err.value)


def test_status_doctor_and_aliases(path, tmp_path, token, monkeypatch, capsys):
    monkeypatch.setenv("DOT_BRIDGE_TS_CREDENTIAL_FILE", str(path))
    monkeypatch.setenv("DOT_BRIDGE_TS_OAUTH_FILE", str(tmp_path / "absent"))
    for command in (["doctor", "--local-only"], ["tailnet", "status"]):
        cli.main(["--codex-home", str(tmp_path), *command, "--json"])
        out = capsys.readouterr().out
        assert token not in out and str(path) not in out
        report = json.loads(out)
        assert report.get("config", report.get("tailnet"))["credential_kind"] == "api_key"
    for opt in ("--tailscale-oauth-file", "--tailscale-credential-file"):
        parsed = cli._build_parser().parse_args(["tailnet", "status", opt, str(oauth_file(tmp_path))])
        assert tw.TailnetConfig.from_env(parsed.tailscale_oauth_file).public()["credential_kind"] == "oauth"


@pytest.mark.parametrize("mode", ["reject", "echo", "bad-list"])
def test_api_errors_never_expose_token(path, token, mode):
    def respond(req, timeout):
        if mode == "reject":
            raise urllib.error.HTTPError(req.full_url, 403, token, {}, None)
        return Reply({"key": token, "message": token})

    with pytest.raises(BridgeError) as err:
        api = tw.TailscaleApi(*tw.TailnetConfig(path).credentials(), opener=respond)
        if mode == "echo":
            api.mint_key(TAG, expiry_s=300, description="test")
        else:
            api.tagged_devices(TAG)
    assert token not in str(err.value) + str(err.value.details)
    assert "API" in str(err.value) and "tailnet setup" in str(err.value)


def test_join_error_names_credential_and_next_call(tmp_path):
    workers = tw.TailnetWorkers(tmp_path, None, tw.TailnetConfig(oauth_file(tmp_path)))
    with pytest.raises(BridgeError) as exc:
        workers.join("unknown")
    assert "OAuth" in str(exc.value) and "tailnet status" in str(exc.value)


@pytest.mark.parametrize("verb", ["join", "leave"])
def test_auth_key_refused_before_worker_access(tmp_path, path, token, verb, capsys):
    path.write_text("tskey-auth-" + token, encoding="utf8")
    code = cli.main(
        [
            "--codex-home",
            str(tmp_path),
            "tailnet",
            verb,
            "--worker",
            "absent",
            "--tailscale-oauth-file",
            str(path),
            "--json",
        ]
    )
    output = capsys.readouterr()
    assert token not in str(output)
    assert code and json.loads(output.out)["code"] == "tailnet_credential_auth_key"


def test_malformed_oauth_response_never_exposes_values(token):
    api = tw.TailscaleApi("fake", "fake", opener=lambda *a, **k: Reply({"access_token": token, "expires_in": token}))
    with pytest.raises(BridgeError) as err:
        api.tagged_devices(TAG)
    assert token not in str(err.value) and "OAuth" in str(err.value) and "tailnet setup" in str(err.value)


def test_api_token_cannot_expand_to_another_recorded_tag(tmp_path, path, monkeypatch):
    pc = FakePc()
    asb = NodeAsb(FakeApi(), pc)
    khash = seed_worker(tmp_path, asb)
    workers = tw.TailnetWorkers(tmp_path, asb, tw.TailnetConfig(path), pc=pc)
    workers._set(khash, status="joined", tag="tag:other", node_sha=tw.sha(NODE_ID))
    seen = []

    def respond(req, timeout):
        seen.append(req.method)
        return Reply({"devices": [{"tags": ["tag:other"], "nodeId": NODE_ID}]})

    monkeypatch.setattr(tw.urllib.request, "urlopen", respond)
    with pytest.raises(tw.TailnetLeaveUnverified) as exc:
        workers.leave(khash)
    assert "DOT_BRIDGE_TS_TAG" in str(exc.value) and not seen
    workers.reap()
    assert seen == ["GET"] and workers.status()["workers"][0]["status"] == "leave_unverified"


def test_tag_must_have_a_name():
    with pytest.raises(BridgeError):
        tw.TailnetConfig(tag="tag:")


@pytest.mark.parametrize("verb", ["leave", "reap"])
def test_failed_deletion_names_permission_and_next_call(tmp_path, path, monkeypatch, token, verb):
    pc = FakePc()
    asb = NodeAsb(FakeApi(), pc)
    khash = seed_worker(tmp_path, asb)
    workers = tw.TailnetWorkers(tmp_path, asb, tw.TailnetConfig(path), pc=pc)

    old = "2025-01-01T00:00:00Z"
    device = dict(tags=[TAG], nodeId=NODE_ID, hostname="worker", connectedToControl=False, created=old, lastSeen=old)

    def respond(req, timeout):
        if req.full_url.endswith("devices?fields=all"):
            return Reply({"devices": [device]})
        return Reply(token, 403)

    monkeypatch.setattr(tw.urllib.request, "urlopen", respond)
    if verb == "leave":
        workers._set(khash, status="joined", tag=TAG, node_sha=tw.sha(NODE_ID))
        with pytest.raises(tw.TailnetLeaveUnverified) as exc:
            workers.leave(khash)
        message = str(exc.value)
    else:
        workers.registry.update(khash, lambda row: dict(row, status="archived"))
        workers._set(khash, status="joined", tag=TAG, node_sha=tw.sha(NODE_ID), host_sha=tw.sha("worker"))
        report = workers.reap()
        assert report["failed"] == 1
        message = report["error"]
    assert all(word in message for word in ("API access token", "403", "devices:core", "dot_bridge tailnet"))
    assert token not in message + everything_written(tmp_path)


def test_expired_token_has_renewal_guidance(setup_cli):
    code, report, calls = setup_cli("--yes", read=401)
    assert code and len(calls) == 1
    assert all(word in report["error"] for word in ("401", "Generate access token", "tailnet setup"))


def test_failed_reap_exit(tmp_path, path, monkeypatch, capsys):
    asb = NodeAsb(FakeApi(), FakePc())
    khash = seed_worker(tmp_path, asb, status="archived")
    workers = tw.TailnetWorkers(tmp_path, asb, tw.TailnetConfig(path))
    workers._set(khash, status="joined", tag=TAG, node_sha=tw.sha(NODE_ID), host_sha=tw.sha("worker"))
    monkeypatch.setattr("dot_bridge.container_lock.compute_root", lambda *_: tmp_path / "compute")
    old = "2025-01-01T00:00:00Z"

    def respond(req, timeout):
        if req.method == "DELETE":
            return Reply({}, 403)
        node = dict(tags=[TAG], nodeId=NODE_ID, hostname="worker", connectedToControl=False, created=old, lastSeen=old)
        return Reply({"devices": [node]})

    monkeypatch.setattr(tw.urllib.request, "urlopen", respond)
    code = cli.main(
        ["--codex-home", str(tmp_path), "tailnet", "reap", "--tailscale-credential-file", str(path), "--json"]
    )
    assert code == 1 and json.loads(capsys.readouterr().out)["failed"] == 1


def test_setup_custom_tag_and_safe_manual_insertion(setup_cli, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_TS_TAG", "tag:custom-workers")
    code, report, calls = setup_cli("--yes", policy='{"groups":{}}', media="application/json")
    assert code and len(calls) == 1
    assert '"tagOwners": {"tag:custom-workers": []},' in report["error"] and "first" in report["error"]
    assert "tag:dot-cloud-workers" not in str(report)


def test_setup_uses_no_dot_profile(path, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(tw.urllib.request, "urlopen", lambda *a, **k: Reply({"tagOwners": {TAG: []}}))
    home = tmp_path / "missing"
    code = cli.main(["--codex-home", str(home), "tailnet", "setup", "--tailscale-oauth-file", str(path), "--json"])
    assert code == 0 and json.loads(capsys.readouterr().out)["ready"] and not home.exists()


def test_cli_join_reads_the_credential_once(tmp_path, path, monkeypatch, capsys):
    from dot_bridge import env_access

    reads = []
    original = tw.TailnetConfig.credentials

    def read(cfg):
        reads.append(True)
        return original(cfg)

    monkeypatch.setattr(tw.TailnetConfig, "credentials", read)
    monkeypatch.setattr(env_access, "resolve_worker_row", lambda *args: ("example", {}))
    monkeypatch.setattr(tw.TailnetWorkers, "_join_locked", lambda self, *args: {"credential_kind": self.api.kind})
    args = cli._build_parser().parse_args(
        ["tailnet", "join", "--worker", "example", "--tailscale-credential-file", str(path), "--json"]
    )
    cli._run_tailnet(args, SimpleNamespace(codex_home=tmp_path), None)
    assert json.loads(capsys.readouterr().out)["credential_kind"] == "api_key" and len(reads) == 1


def test_validation_explicit_false_prevents_write(setup_cli):
    code, report, calls = setup_cli("--yes", validation=Reply({"valid": False}))
    assert code and "validation" in report["error"] and len(calls) == 2


@pytest.fixture
def setup_cli(tmp_path, path, token, monkeypatch, capsys):
    def run(*flags, policy=POLICY, media=HUJSON, etag='"rev"', validation=None, write=200, read=200, oauth=False):
        calls = []

        def respond(req, timeout):
            if req.full_url.endswith("/oauth/token"):
                assert oauth
                return Reply({"access_token": token})
            assert req.get_header("Authorization") == "Bearer " + token
            route = req.full_url.removeprefix(tw.API_BASE + "/tailnet/-")
            calls.append((req.method, route, req.data, req.get_header("If-match")))
            if req.method == "GET":
                assert route == "/acl" and HUJSON in req.get_header("Accept")
                return Reply(policy, read, media, etag)
            assert req.get_header("Content-type") == HUJSON
            if route == "/acl/validate":
                return validation or Reply({})
            assert route == "/acl"
            return Reply({} if write == 200 else {"error": token}, write)

        monkeypatch.setattr(tw.urllib.request, "urlopen", respond)
        credential = oauth_file(tmp_path) if oauth else path
        code = cli.main(
            [
                "--codex-home",
                str(tmp_path),
                "tailnet",
                "setup",
                "--tailscale-credential-file",
                str(credential),
                "--json",
                *flags,
            ]
        )
        out = capsys.readouterr()
        assert token not in str(out) and "group:test" not in str(out)
        return code, json.loads(out.out), calls

    return run


@pytest.mark.parametrize("flags", [(), ("--dry-run",), ("--yes",)])
def test_setup_minimal_validated_change_and_if_match(setup_cli, flags):
    code, report, calls = setup_cli(*flags)
    assert code == 0
    apply = "--yes" in flags
    assert report["ready"] is apply and report["applied"] is apply
    assert report["credential_kind"] == "api_key"
    assert calls[1][:2] == ("POST", "/acl/validate")
    expected = POLICY.replace("    /* keep */", f'    "{TAG}": [],\r\n    /* keep */')
    assert calls[1][2] == expected.encode() and report["change"].strip() == f'"{TAG}": [],'
    assert len(calls) == 2 + int(apply)
    if apply:
        assert calls[-1] == ("POST", "/acl", expected.encode(), '"rev"')


@pytest.mark.parametrize("policy", ["{}", '{"groups":{}}', '{"tagOwners":{}}'])
def test_create_missing_section_or_entry(setup_cli, policy):
    code, report, calls = setup_cli("--yes", policy=policy, oauth=True)
    assert code == 0 and report["ready"] and report["credential_kind"] == "oauth"
    assert json.loads(calls[-1][2]) == {**json.loads(policy), "tagOwners": {TAG: []}}


def test_setup_already_defined_no_write(setup_cli):
    code, report, calls = setup_cli(
        "--yes", policy=json.dumps({"tagOwners": {TAG: ["group:test"]}}), media="application/json"
    )
    assert code == 0 and report["ready"] and not report["applied"] and len(calls) == 1


@pytest.mark.parametrize(
    "problem", ["json", "missing", "weak", "duplicate", "stale", "invalid", "denied", "scope", "invalid-body"]
)
def test_setup_fails_closed(setup_cli, problem, token):
    kwargs = {
        "json": dict(media="application/json", policy='{"tagOwners":{}}'),
        "missing": dict(etag=None),
        "weak": dict(etag='W/"rev"'),
        "duplicate": dict(policy='{"tagOwners":{}, "tagOwners":{}}'),
        "stale": dict(write=412),
        "invalid": dict(validation=Reply({"errors": [token]})),
        "denied": dict(validation=Reply({"message": token}, 403)),
        "scope": dict(read=403, oauth=True),
        "invalid-body": dict(validation=Reply(token)),
    }[problem]
    code, report, calls = setup_cli("--yes", **kwargs)
    assert code != 0 and "tailnet setup" in report["error"]
    assert ("OAuth" if problem == "scope" else "API") in report["error"]
    assert sum(c[:2] == ("POST", "/acl") for c in calls) == int(problem == "stale")
    if problem == "stale":
        assert "412" in report["error"] and calls[-1][3] == '"rev"'
    elif problem == "scope":
        assert "policy_file" in report["error"]
    elif problem in {"json", "weak", "missing"}:
        assert f'"{TAG}": []' in report["error"]
