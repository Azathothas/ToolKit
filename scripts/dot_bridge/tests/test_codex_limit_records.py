# SPDX-License-Identifier: 0BSD
import json
from time import time

import pytest

from dot_bridge import codex_limits


@pytest.mark.parametrize("bad", [None, [], {"until": "later"}, {"at": 1, "until": 10**100}, {"until": 10**10}])
def test_damaged_account_does_not_break_other_refusals(tmp_path, monkeypatch, bad):
    path = tmp_path / "codex_limit.json"
    monkeypatch.setattr(codex_limits, "_path", lambda: path)
    monkeypatch.setattr(codex_limits, "scope", lambda home: home)
    now = time()
    valid = {"at": now, "until": now + 300, "named": True}
    path.write_text(json.dumps({"damaged": bad, "existing": valid}))

    assert codex_limits.member_evidence("damaged")["state"] == "unknown"
    codex_limits.remember("new")
    assert codex_limits.member_evidence("existing")["state"] == "refused"
    assert codex_limits.member_evidence("new")["state"] == "refused"
