# SPDX-License-Identifier: 0BSD
"""A machine turn through the supervisor, TLS tunnel and a real pool over the stand-in service."""

import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

if sys.platform != "linux":
    pytest.skip("The machine side is a Linux program.", allow_module_level=True)

from machine_harness import farm as farm, until
from provider_harness import TOKEN
from test_codex_reserve import CODEX, CODEX_MODEL, Clock, ended, reserve as reserve
from test_limit_wait import clock as clock, h as h, never_idle

from dot_bridge import machine_workers


@pytest.mark.parametrize("opens", [True, False])
def test_capped_machine_request(farm, reserve, monkeypatch, opens):
    monkeypatch.setattr("dot_bridge.http_server.SHARE_WAIT_S", 0.2)
    never_idle(monkeypatch)
    wall = Clock(monkeypatch)
    if not opens:
        reserve.h.config["limit_wait_seconds"] = 0.6
        reserve.h.restart()
    reserve.shares.set(*CODEX, 1, None)
    assert reserve.ask("first").status_code == 200
    ended(reserve.shares)
    farm.add("m1")
    farm.up()
    go = farm.folder / "go"
    body = json.dumps(dict(model=CODEX_MODEL, stream=True, input="work"))
    farm.spawn(prompt=f"UNTIL {go}\nMODEL {body}" + ("" if opens else "\nFAIL no answer"))

    async def connect():
        address = reserve.h.server.server_address
        reader, writer = await asyncio.open_connection(*address)
        return reader, writer, dict(port=address[1]), TOKEN

    monkeypatch.setattr(farm.supervisor.value.gateway, "connect", connect)
    go.touch()
    if opens:
        until(lambda: farm.good("list", name="w")["agents"][0].get("waiting_since"), 10)
        wall.ahead += 70
        page = farm.one()
        assert page["status"] == "completed", page
        text = page["text"]
        while not page["eof"]:
            page = farm.good("result", name="w", turn=page["turn"], offset=page["next_offset"])
            text += page["text"]
        assert '"OK"' in text, text
        assert len(reserve.turns) == 2
    else:
        page = farm.one()
        assert page["error_code"] == "gateway_share_limit" and page["retry_at"]
        args = SimpleNamespace(machine_action="answer", name="m1", worker="w")
        answer = machine_workers.cli_command(farm.home, args)
        assert answer["retry_at"] == page["retry_at"] and "machine send m1 w FILE" in answer["error"]
        assert len(reserve.turns) == 1
