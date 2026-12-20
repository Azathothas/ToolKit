# SPDX-License-Identifier: 0BSD
"""Regression cases from the independent H18d review."""

import copy
import json

import pytest
import room_cases as rc
import room_drivers as rd
from provider_harness import CATALOG, Harness
from test_h18b_room_outcome import INFO, _dot, _drive
from test_h18c_room_outcome import _invoke
from test_h18d_generated import _case, _daily_push, _row, _run
from test_room_transport import FakeRoom, ScriptedWs, _manager


@pytest.mark.parametrize("path", ["delegate", "messages", "responses"])
@pytest.mark.parametrize("damage", ["null-row", "missing-flag-cache-first"])
def test_invalid_shard_after_persisted_refusal(tmp_path, path, damage):
    room = FakeRoom(tmp_path)
    sockets = [ScriptedWs() for _ in range(3)]
    managers = [_manager(room, sock) for sock in sockets]

    def respond(post):
        _dot(room, post["id"], "answer")
        sockets[0].live("mine", "completed", False)

    room.on_post = respond

    def call(i):
        sockets[i].ready()
        sockets[i].live("old", "completed", False)
        if path != "responses":
            return _invoke(tmp_path, path, room, sockets[i], key="one", manager=managers[i])
        gateway = Harness(tmp_path, force_plane="room")
        gateway.bundle.delegates = managers[i]
        try:
            return gateway.post(
                "/v1/responses", {"model": CATALOG[0]["slug"], "input": "ping"}, headers={"Idempotency-Key": "one"}
            ).status_code
        finally:
            gateway.stop()

    assert call(0) == (None if path == "delegate" else 200)
    refused = rc.DAILY if path == "delegate" else 429
    _dot(room, room.messages[0]["id"], "refusal", rc.DAILY)
    assert call(1) == refused
    room.messages.pop()
    (shard,) = (tmp_path / ".dot_bridge" / "room-replies").glob("*.json")
    data = json.loads(shard.read_bytes())
    if damage == "null-row":
        data["row"] = None
        order = (2, 0)
    else:
        del data["row"]["refused"]
        # A fresh manager could repair this row before the caching manager sees it.
        order = (0, 2)
    shard.write_text(json.dumps(data))
    assert [call(i) for i in order] == [refused, refused]
    assert len(room.posts) == 1


@pytest.mark.parametrize("linked", [True, False])
def test_envelope_code_and_references_have_one_owner(tmp_path, linked):
    frames = _daily_push(rc.POST if linked else rc.OTHER)
    frames[0][0]["payload"]["message"]["message"] = {"reply_to": rc.OTHER if linked else rc.POST}
    case = _case([_row("answer", rc.REPORT)], frames=frames)
    assert_outcome(tmp_path, case, "daily" if linked else "completed")


def assert_outcome(tmp_path, case, expected):
    # Exercise real locks, ledger, filesystem writes and the default HTTP rate limit.
    from unittest.mock import patch

    original = Harness.__init__

    def default_rate(self, *args, **kwargs):
        kwargs.pop("rate_limit_per_min", None)
        original(self, *args, **kwargs)

    with patch.object(rd, "LEDGER", None), patch.object(Harness, "__init__", default_rate):
        for consumer in rc.CONSUMERS:
            driver = rd.Drivers(tmp_path / consumer)
            try:
                actual = driver.run(case, consumer)
            finally:
                driver.close()
            assert actual == rc.expect(case, consumer)
            assert actual[0][0] == expected, consumer


@pytest.mark.parametrize("identified_first", [True, False])
@pytest.mark.parametrize(
    "identified_link,partial_link,expected",
    [(rc.POST, rc.OTHER, "daily"), (rc.OTHER, rc.POST, "completed"), (rc.POST, rc.POST, "daily")],
)
def test_tied_copy_needs_its_own_author_and_link(tmp_path, identified_first, identified_link, partial_link, expected):
    good = _row("notice", "notice", parent=identified_link, code=rc.DAILY, slot=2)
    partial = copy.deepcopy(good)
    del partial["account_user_id"]
    partial["reply_to_message_id"] = partial_link
    rows = [good, partial] if identified_first else [partial, good]
    assert_outcome(tmp_path, _case([_row("answer", rc.REPORT), *rows]), expected)


@pytest.mark.parametrize("root", [["foreign"], {"target": "foreign"}])
def test_non_string_root_of_chained_notice_is_foreign(tmp_path, root):
    case = _case([_row("r1", rc.REPORT), _row("r2", parent="r1", code=rc.DAILY, slot=2, root_message_id=root)])
    assert_outcome(tmp_path, case, "completed")


def test_unapplied_terminal_event_fails_the_fixture(tmp_path):
    room = rd.Room(tmp_path, {"rows": []}, "delegate")
    room.sock = rd.Socket()
    with pytest.raises(AssertionError, match="pending=1, idle=False"):
        room._new_turn()


def test_anonymous_system_notices_with_distinct_content(tmp_path):
    def build(room, post, answer):
        _dot(room, post["id"], answer)
        a, b = [_dot(room, post["id"], text, INFO, system=True) for text in ("status A", "status B")]
        a["id"] = b["id"] = None
        a["content"]["text"], b["content"]["text"] = "status A", "status B"
        b["created_at"] = a["created_at"]

    status, code, result = _drive(tmp_path, "delegate", build)
    assert (status, code, result.get("server_notices")) == ("completed", None, [INFO, INFO])


@pytest.mark.parametrize("status", [502, 504])
@pytest.mark.parametrize("daily", [True, False])
def test_cancellation_beats_failed_read_and_preserves_verified_push(tmp_path, status, daily):
    case = _case(
        [_row("r1", rc.REPORT)],
        {"run": 0, "cancel": True, "fail": [0, status]},
        {"run": 1, "cancel": False, "fail": None},
        keyed=True,
        frames=_daily_push() if daily else [],
    )
    for consumer, actual in _run(tmp_path, case).items():
        assert actual == rc.expect(case, consumer)
        assert actual[0] == ("cancelled",)
        if consumer != "dots":
            assert actual[1][0] == ("daily" if daily else "completed")


def test_2014_3004_empty_reply_object_preserves_replay_proof(tmp_path):
    case = rc.generate(2014, 3005)[3004]
    a, b = case["rows"][0], case["rows"][4]
    assert a["id"] == b["id"] == "r1" and "reply_to" not in a and b["reply_to"] == {}
    assert rc._signature([rc.Group([a], "r1")]) == rc._signature([rc.Group([b], "r1")])
    for consumer, actual in _run(tmp_path, case).items():
        assert actual == rc.expect(case, consumer)
        assert all(result[0] == "completed" for result in actual)
