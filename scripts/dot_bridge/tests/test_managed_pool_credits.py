# SPDX-License-Identifier: 0BSD
import json

import pytest
from conftest import write_auth_json
from test_managed_gateway import _free_port, _wired_home
from test_credit_policy import _doctor
from dot_bridge import gateway as gw
from dot_bridge.autostart import Gateway
from dot_bridge.distribution import installed_command
from dot_bridge.gateway_restart import request_restart
from dot_bridge.profiles import MANAGED_PRINCIPAL
from dot_bridge.cli import _build_parser


@pytest.fixture
def wired(tmp_path, monkeypatch):
    port = _free_port()
    home = _wired_home(tmp_path, port)
    profiles = tmp_path / "profiles.json"
    profiles.write_text(json.dumps({"root": str(tmp_path), "profiles": {"first": {}, "second": {}}}))
    monkeypatch.setenv("CG_PROFILES_CONFIG", str(profiles))
    for member in ("first", "second"):
        write_auth_json(tmp_path / member / ".codex", account_id=member)
    root = home / ".dot_bridge"
    root.mkdir(exist_ok=True)
    (root / "dot-pools.json").write_text(
        json.dumps([dict(id="pair", members=["first", "second"], principals=[MANAGED_PRINCIPAL], share_history=True)])
    )
    try:
        yield home, port
    finally:
        gw.manage(home, "stop")


def test_token_during_pending_change(wired):
    home, port = wired
    gw.manage(home, "start", port=port)
    before = gw.manage(home, "token")
    gw.manage(home, "configure", dot_pool="pair")
    assert gw.manage(home, "token") == before
    assert not gw.manage(home, "status")["settings_match"]


def test_replace_saved_pool(wired):
    home, port = wired
    gw.manage(home, "start", port=port)
    gw.manage(home, "configure", dot_pool="pair")
    request_restart(home, port)
    status = gw.manage(home, "status")
    assert status["settings_match"] and status["settings"]["dot_pool"] == "pair"


def configure(home, *options):
    return gw.run_gateway_command(home, _build_parser().parse_args(["gateway", "configure", *options]))


def test_scheduled_pool_models(wired, capsys):
    home, port = wired
    configure(
        home,
        "--port",
        str(port),
        "--dot-pool",
        "pair",
        "--allow-codex-credits",
        "--codex-model",
        "alpha",
        "--codex-model",
        "beta",
    )
    assert Gateway.check(home, installed_command())["healthy"]
    assert gw.manage(home, "token")["token"]
    status = gw.manage(home, "status")
    assert status["settings"]["codex_models"] == ["alpha", "beta"]
    assert "gateway share set --codex --max" in str(status["advisories"])
    assert _doctor(home, capsys)["gateway_codex_models"]["active"] == ["alpha", "beta"]
    configure(home, "--no-codex-models")
    assert gw.manage(home, "token")["token"]
    request_restart(home, port)
    assert "codex_models" not in gw.manage(home, "status")["settings"]
