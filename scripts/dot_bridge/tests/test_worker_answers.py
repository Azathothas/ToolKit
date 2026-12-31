# SPDX-License-Identifier: 0BSD
import time

import pytest
from conftest import write_auth_json
from test_fix_f import finish_batch, tool
from test_round3_core import dispatcher as dispatcher

from dot_bridge import dot_limits


@pytest.mark.parametrize("action", ["spawn", "send"])
def test_known_limit_refuses_before_acceptance(dispatcher, tmp_path, action):
    d, bundle = dispatcher
    home = d.team.root.parent.parent
    write_auth_json(home)
    if action == "send":
        tool(d, "spawn", name="job", prompt="first")
        finish_batch(d, "job")
    count = len(bundle.asb.added)
    dot_limits._record(home, dot_limits.WORKER, dot_limits.scope(home), time.time(), source="worker")
    args = {"prompt": "work"} if action == "spawn" else {"message": "work"}
    result = tool(d, action, name="job", **args)
    assert result["isError"], result["structuredContent"]
    error = result["structuredContent"]
    assert error["code"] == dot_limits.WORKER and error["retry_in_s"] > 0
    assert len(bundle.asb.added) == count
    accepted = tool(d, action, name="job", force=True, **args)
    assert not accepted["isError"]
    finish_batch(d, "job", 1 if action == "spawn" else 2)
