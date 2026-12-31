# SPDX-License-Identifier: 0BSD
"""Exercise the selected wheel's readers in a fresh interpreter."""

import json
import sys
from types import SimpleNamespace
from pathlib import Path

from dot_bridge import __version__, affinity, cloud_worker_env, compute_draft, compute_keys, compute_share
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.auth import AuthManager
from dot_bridge.env_access import Environments
from dot_bridge.compute_configurations import published
from dot_bridge.compute_session import pinned_line
from dot_bridge.gateway_share import CODEX, ShareLimit, Shares

home = Path(sys.argv[1])
assert __version__ == "0.2.5"
info = json.loads((home / "made.json").read_bytes())
first, second, third = (info["handles"][n] for n in info["names"])
manager = Environments(home, None, SimpleNamespace(auth=AuthManager(home)))
rows = manager.records()
assert rows.keys() == {first, second, third}
assert rows[first]["compute"]["keep"]["until"]
assert [rows[h]["compute"]["group"]["name"] for h in (first, second)] == ["crew", "crew"]
assert rows[third]["compute"]["assigned_to"] == "reader"
assert list(rows[first]["compute"]["machine"]["jobs"].values()) == [["build", 0]]
assert compute_share.views(rows[third]["compute"])[0]["state"] == "open"
with compute_keys.directory(home, first) as folder:
    pins = compute_keys.read_pins(folder)
    assert set(pins) == {first}
assert pinned_line(manager, first, first, rows[first]) == f"{first} {pins[first]}"
assert AuthManager(home).read(refresh_if_expired=False).account_id
assert cloud_worker_env.readiness_history(manager.asb, home)["managed"]["state"] == "ready"
assert set(published(manager).values()) == {r["environment_config_id"] for r in rows.values()}
for handle, row in rows.items():
    assert compute_draft.local(manager, handle, row) == row["compute"]
ledger = AnalyticsLedger(home)
assert ledger._segments()
assert sorted(row["total_tokens"] for row in ledger.read_records()) == list(range(1050, 1080))
store = affinity.Affinity(home / ".dot_bridge/pools/fixture")
for n in range(3):
    with store.lock(
        fingerprint=f"{n:064x}",
        explicit=f"conv-{n}",
        fallback=f"conv-{n}",
        scope="s",
        deadline=None,
        revision="rev",
        previous="",
        prefixes=[],
        outputs=[],
    ) as conv:
        assert (conv.route.account, conv.route.binding, conv.response) == ("acct-a", f"b{n}", f"resp-{n}")
        assert conv.window == 272000 and bool(conv.route.intent) == (n == 2)
assert store.health("acct-a").success and store.health("acct-b").until
limits = Shares(home)
assert limits.list() == [{"codex": "all", "max": 1, "until": None}]
try:
    limits.admit([CODEX], "new")
except ShareLimit:
    pass
else:
    raise AssertionError("The occupied place became free during the upgrade")
limits.admit([CODEX], "occupied")
limits.close()
