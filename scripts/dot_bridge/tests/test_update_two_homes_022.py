# SPDX-License-Identifier: 0BSD
"""Both homes retain distinct fleets, even when the stand-ins give out identical lease handles."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from test_update_from_022 import TAG, make_home, pc as pc, pytestmark as pytestmark


def test_separate_inventories_after_updating(pc):
    homes = {name: make_home(pc, seed="fleet.py", name=name) for name in ("left", "right")}
    config = {"profiles": {name: {"codexHomeDir": str(home)} for name, home in homes.items()}}
    Path(pc.env["CG_PROFILES_CONFIG"]).write_text(json.dumps(config), encoding="utf-8")
    pc.env["CODEX_HOME"] = str(homes["left"])
    registries = [home / ".dot_bridge/env/leases.json" for home in homes.values()]
    before = [path.read_bytes() for path in registries]
    expected = {name: set(json.loads((home / "made.json").read_bytes())) for name, home in homes.items()}
    assert expected["left"].isdisjoint(expected["right"])
    assert len(set(json.loads(before[0])) & set(json.loads(before[1]))) == 28
    result = json.loads(pc.run(pc.launcher, "update", "--to", TAG, "--json").stdout)
    assert result["path_version"] == "0.2.4" and not result["profile_errors"]

    def inventory(name):
        cli = [pc.launcher, "--codex-home", homes[name]]
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "compute_list", "arguments": {"offline": True}},
        }
        out = pc.run(*cli, "mcp", "--tool-set", "compute", stdin=json.dumps(request) + "\n")
        result = json.loads(out.stdout)["result"]
        assert not result["isError"]
        direct = json.loads(pc.run(*cli, "compute", "list", "--offline", "--json").stdout)
        assert not direct["errors"] and result["structuredContent"]["exit_code"] == 0
        for report in (result["structuredContent"], direct):
            leases = [r for r in report["resources"] if r["kind"] == "lease"]
            assert len(leases) == 28 and {r["compute"]["name"] for r in leases} == expected[name]

    with ThreadPoolExecutor(2) as executor:
        list(executor.map(inventory, homes))
    assert [p.read_bytes() for p in registries] == before
