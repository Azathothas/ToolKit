# SPDX-License-Identifier: 0BSD
"""Managed worker pools. Synthetic logins, loopback only and a scripted worker."""

import ast
import json
import re
import secrets
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from conftest import write_auth_json
from provider_harness import Harness
from test_fix29_m4b import clock as clock
from test_fix29_m4b import typed
from test_managed_gateway import _free_port, _wired_home

from dot_bridge import auth, cli, dot_limits, gateway, http_server, profiles, wire
from dot_bridge.errors import ProfileIsolationError, ValidationError

CREATE = ["pool", "create", "business", "--members", "first-member,polaris", "--same-workspace", "--share-history"]
ENABLE = ["gateway", "configure", "--dot-pool", "business"]


@pytest.fixture
def homes(tmp_path, monkeypatch):
    port = _free_port()
    home = _wired_home(tmp_path, port)
    other = tmp_path / "member-home" / ".codex"
    write_auth_json(other, user_id="private-second-user")
    entries = {
        "default": dict(codexHomeDir=str(home), aliases=["first-member"]),
        "member-home": dict(codexHomeDir=str(other), aliases=["polaris"]),
    }
    profiles.cg_profiles_config_path().write_text(json.dumps(dict(profiles=entries)), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(home))
    gateway.manage(home, "configure", port=port, worker_max=3, log_model_names=["sol"], environ={})
    return home, other


@pytest.mark.parametrize("argv", [["--json", *CREATE], [*CREATE, "--json"]])
def test_pool_json(homes, capsys, argv):
    assert cli.main(argv) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["pool"] == "business" and result["members"] == ["first-member", "polaris"]
    assert result["consent"] == profiles.POOL_CONSENT


def test_consent_and_aliases(homes, capsys, monkeypatch):
    home, other = homes
    path = home / ".dot_bridge" / "dot-pools.json"
    existing = dict(id="old", members=["other"], principals=["local"], share_history=True)
    path.write_text(json.dumps([existing]))
    reads = []
    read = auth.AuthManager.read

    def track(self, *, refresh_if_expired):
        assert not refresh_if_expired
        reads.append(self.codex_home)
        return read(self, refresh_if_expired=False)

    monkeypatch.setattr(auth.AuthManager, "read", track)
    with pytest.raises(SystemExit):
        cli._build_parser().parse_args(CREATE[:-1] + ["--share"])
    assert cli.main(CREATE[:-1]) != 0
    assert cli.main(CREATE[:-2] + ["--share-history"]) != 0
    assert not reads and json.loads(path.read_text()) == [existing]
    capsys.readouterr()
    assert cli.main(CREATE) == 0
    assert reads == [home, other]
    out = capsys.readouterr().out
    assert "private thread" in out and "Nothing is shared in the ChatGPT workspace" in out
    assert json.loads(path.read_text()) == [
        existing,
        dict(
            id="business",
            members=["first-member", "polaris"],
            member_key="workspace_user",
            principals=["managed-gateway"],
            share_history=True,
        ),
    ]
    assert not gateway._saved_settings(home).get("dot_pool")
    assert not path.with_name("managed-token.txt").exists()
    before = path.read_bytes()
    assert cli.main(CREATE) != 0
    assert path.read_bytes() == before
    for secret in ("acct-test", "user-test", "private-second-user", "sig_test"):
        assert secret not in out + path.read_text()


@pytest.mark.parametrize("bad", ["same_user", "other_workspace", "missing", "ambiguous", "corrupt"])
def test_invalid_pool_never_written(homes, bad, capsys):
    home, other = homes
    path = home / ".dot_bridge" / "dot-pools.json"
    if bad == "same_user":
        write_auth_json(other)
    elif bad == "other_workspace":
        write_auth_json(other, account_id="private-workspace", user_id="private-second-user")
    elif bad == "missing":
        (other / "auth.json").write_text("{}")
    elif bad == "ambiguous":
        config = profiles.cg_profiles_config_path()
        data = json.loads(config.read_text())
        data["profiles"]["default"]["aliases"].append("POLARIS")
        config.write_text(json.dumps(data))
    else:
        path.write_text("broken")
    assert cli.main(CREATE) != 0
    assert (path.read_text() if path.exists() else None) == ("broken" if bad == "corrupt" else None)
    output = str(capsys.readouterr())
    assert "private-" not in output and "acct-test" not in output


def test_managed_settings_and_child(homes, capsys):
    home, _ = homes
    root = home / ".dot_bridge"
    before = gateway._saved_settings(home)
    assert "dot_pool" not in before
    assert cli.main(ENABLE) != 0
    assert cli.main(CREATE) == cli.main(ENABLE) == 0
    assert gateway._saved_settings(home) == {**before, "dot_pool": "business"}
    for rotate in (False, True):
        try:
            if rotate:
                gateway.manage(home, "start", rotate_token=True)
            token = gateway.manage(home, "token", environ={})["token"]
            result = gateway.manage(home, "status")
            assert result["healthy"] and result["settings_match"]
            assert result["settings"]["dot_pool"] == result["dot_pool"]["name"] == "business"
            assert token not in json.dumps(result) + str(capsys.readouterr())
            assert token not in (root / "dot-pools.json").read_text()
        finally:
            gateway.manage(home, "stop")
    assert cli.main(["gateway", "configure", "--no-dot-pool"]) == 0
    assert gateway._saved_settings(home) == before
    assert "dot_pool" not in gateway.manage(home, "status")


def test_profile_launcher_explicit_port_keeps_pool(homes):
    home, _ = homes
    assert cli.main(CREATE) == cli.main(ENABLE) == 0
    port = gateway._saved_settings(home)["port"]
    gateway.manage(home, "configure", "worker", port)
    assert gateway.manage(home, "status", "worker", port)["dot_pool"]["name"] == "business"
    assert cli.main(["gateway", "configure", "--port", str(port), "--no-dot-pool"]) == 0
    assert "dot_pool" not in gateway._saved_settings(home)


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(mode="room"),
        dict(fallback="room"),
        dict(usage_passthrough=True),
        dict(allow_codex_credits=True),
        dict(dot_pool="--token"),
    ],
)
def test_pool_cannot_weaken_worker_policy(kwargs):
    with pytest.raises(ValidationError):
        gateway.gateway_settings(**{"mode": "worker", "port": 18426, "dot_pool": "business", **kwargs})


@pytest.mark.parametrize("endpoint", ["responses", "messages"])
def test_managed_failover_status(homes, tmp_path, monkeypatch, clock, endpoint):
    home, _ = homes
    assert cli.main(CREATE) == cli.main(ENABLE) == 0
    root = home / ".dot_bridge"
    token = secrets.token_hex(32)
    (root / "managed-token.txt").write_text(token)
    h = Harness(tmp_path / "harness")
    h.stop()
    h.dispatcher.profile_ctx = profiles.resolve_profile(codex_home=home)
    h.config.update(dot_pool="business", log_file=root / "gateway-access.jsonl")
    instance = secrets.token_hex(16)
    record = dict(instance=instance, mode="worker", port=gateway._saved_settings(home)["port"])
    (root / "managed.json").write_text(json.dumps(record))
    monkeypatch.setenv("DOT_BRIDGE_MANAGED_INSTANCE", instance)
    with pytest.raises(ProfileIsolationError):
        h.start()
    h.config["principals"] = http_server.parse_token_specs([token])

    def bundle(ctx):
        result = MagicMock()
        result.backend.auth.read.return_value = auth.load_auth_file(ctx.codex_home)
        result.backend.get_wham_models = h.bundle.backend.get_wham_models
        return result

    h.dispatcher._get_clients.side_effect = bundle
    dot_limits.remember_worker(home, typed(), turn="prior")
    h.start()
    try:
        request = dict(model="gpt-6.2-sol")
        if endpoint == "messages":
            request.update(messages=[dict(role="user", content="hello")], max_tokens=32)
        else:
            request.update(input="hello")
        assert h.post("/v1/" + endpoint, request).status_code == 401
        headers = {"Authorization": "Bearer " + token, "anthropic-version": "2023-06-01", "idempotency-key": "one"}
        response = h.post("/v1/" + endpoint, request, headers)
        assert response.status_code == 200, response.text
        assert response.headers["x-dot-bridge-profile-failover"] == "1"
    finally:
        h.stop()
    log = root / "gateway-access.jsonl"
    with log.open("ab") as stream:
        stream.write(b'{"pool_revision":"stale","pool_index":0,"status":200}\n{partial')
    status = gateway.manage(home, "status")["dot_pool"]
    first, second = status["members"]
    assert first["name"] == "first-member" and first["state"] == "refused"
    assert first["reset_at"] == dot_limits.health(home)["reset_at"] and first["reset_at"]
    assert second["name"] == "polaris" and second["reset_at"] is None
    (recent,) = status["recent_requests"]
    assert recent["member"] == "polaris" and recent["status"] == 200 and recent["ts"].endswith("Z")
    assert token not in log.read_text() + json.dumps(status)


def test_no_workspace_sharing_endpoints():
    package = Path(wire.__file__).parent
    forbidden = re.compile(
        r"(?i)(?<!\.local)/shar(?:e(?:d|s)?|ing)(?:[/?_'\x22\s-]|$)|"
        r"/(?:[\w-]+[-_])?shar(?:e|ing)[\w-]*(?:thread|chat|conversation|link)|"
        r"\b\w*Service/\w*shar(?:e|ing)|\b\w*Shar(?:e|ing)\w*Service/"
    )

    certificates = "/usr/local/share/ca-certificates/"
    anchors = {
        "/usr/local/share/ca-certificates/compute-proxy.crt",
        "/usr/local/share/ca-certificates/environment-proxy-ca.crt",
        # The TLS check reads these on the machine: the proxy's certificate of a strict guest and the public roots.
        "/usr/local/share/compute-proxy.pem",
        "/usr/share/ca-certificates/mozilla",
    }

    def endpoint_violations(tree):
        local_paths = {
            node.args[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("Path", "PurePosixPath")  # A path of the machine is a POSIX path on every PC.
            and len(node.args) == 1
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value in anchors
        }
        # The pattern of a save for the certificates of a guest. Only its beginning is known as local, not the rest.
        local_paths |= {
            node.args[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and ast.unparse(node.func) == "re.compile"
            and len(node.args) == 1
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and node.args[0].value.startswith(certificates)
            and not forbidden.search(node.args[0].value.removeprefix(certificates))
        }
        return [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node not in local_paths
            and forbidden.search(node.value)
        ]

    for anchor in anchors:
        assert not endpoint_violations(ast.parse(f"Path({anchor!r})"))
        assert endpoint_violations(ast.parse(f"request({anchor!r})"))
    assert not endpoint_violations(ast.parse(f"re.compile({certificates + '(a|b).crt'!r})"))
    for text in (
        f"request({certificates + 'x.crt'!r})",
        f"re.compile({certificates + 'x/share/create'!r})",
        "re.compile('/usr/local/share/create')",
        "re.compile('https://service.invalid/share/ca-certificates/x')",
        "re.compile('/share/create')",
        "Path('/conversation/share')",
    ):
        assert endpoint_violations(ast.parse(text)), text
    for path in package.rglob("*.py"):
        violations = endpoint_violations(ast.parse(path.read_text(encoding="utf-8")))
        assert not violations, (path, violations)
    for path in package.parent.parent.rglob("wire.json"):
        assert not forbidden.search(path.read_text(encoding="utf-8")), path
    assert not forbidden.search(json.dumps(wire.DEFAULT_WIRE.values))
    for path in ("/wham/shared_threads", "/conversation/share", "/share/create", "/shared_conversations"):
        assert forbidden.search(path)
        with pytest.raises(wire.WireError):
            wire.parse_wire({"version": 1, "backend": {"paths": {"dots": path}}})
    with pytest.raises(wire.WireError):
        wire.parse_wire({"version": 1, "asb": {"methods": {"FORK": "ThreadService/ShareThread"}}})
