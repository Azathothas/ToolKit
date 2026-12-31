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


def test_named_model_refusal_expires_and_names_accepted_alternative(dispatcher):
    from test_default_model import ALT, MODEL, account
    from dot_bridge import model_health

    d, bundle = dispatcher
    home = d.team.root.parent.parent
    models = account(d, bundle, home, MODEL)
    tool(d, "spawn", name="one", prompt="work", model=ALT)
    finish_batch(d, "one")
    tool(d, "spawn", name="two", prompt="work", model=MODEL)
    finish_batch(d, "two")
    error = tool(d, "spawn", name="three", prompt="work", model=MODEL)
    assert error["isError"] and error["structuredContent"]["code"] == "model_unavailable"
    assert ALT in error["structuredContent"]["error"]
    assert models() == [ALT, MODEL]
    with pytest.MonkeyPatch.context() as patch:
        from unittest.mock import Mock

        patch.setattr(model_health, "time", Mock(time=lambda: time.time() + 61))
        accepted = tool(d, "spawn", name="three", prompt="work", model=MODEL)
        assert not accepted["isError"]
        finish_batch(d, "three")
        assert models() == [ALT, MODEL, MODEL]


def test_empty_failed_export_and_real_draft(dispatcher):
    from test_fix20_g2a import _failure

    d = _failure(dispatcher, "asb_rpc_error", "unknown")
    result = tool(d, "result", name="team", save_to="answer")["structuredContent"]
    assert result["available"] is False and result["written"] == []
    assert result["outcome"] == "worker_failure"
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        row["turns"][0]["text"] = "draft"
        d.team._save(row)
    saved = tool(d, "result", name="team", save_to="answer", allow_partial=True)["structuredContent"]
    assert saved["outcome"] == "usable_draft" and saved["written"]
