# SPDX-License-Identifier: 0BSD
from unittest.mock import Mock

import httpx
import pytest
from test_room_transport import FAST, ROOM, FakeRoom, ScriptedWs, _backend, _manager

from dot_bridge import dot_limits, sessions, ws

DAILY = dot_limits.DAILY
THROUGHPUT = "orbit_subagent_throughput_limit"


@pytest.mark.parametrize(
    "rows,push",
    [
        ([DAILY, THROUGHPUT], []),
        ([THROUGHPUT, DAILY], []),
        ([THROUGHPUT, DAILY, "third_notice"], []),
        ([THROUGHPUT, DAILY, THROUGHPUT], []),
        ([None, DAILY], []),
        ([DAILY, None], []),
        ([None], []),
        ([THROUGHPUT], [DAILY]),
        ([DAILY], [THROUGHPUT]),
        ([None], [DAILY, THROUGHPUT]),
        ([None], [THROUGHPUT, DAILY]),
    ],
)
@pytest.mark.parametrize("project", [False, True])
def test_room_batch(tmp_path, rows, push, project):
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("old", "completed", False)

    def respond(post):
        for notice in push:
            sock.q.put(ws.PushEvent("topic", ws.EV_MESSAGE_ADD, ROOM, {"reply_to": post["id"]}, server_notice=notice))
        for notice in rows:
            msg = room.add("u-dot", "Private. Try again at 07:17." if notice == DAILY else "reply")
            msg["reply_to_message_id"] = post["id"]
            if notice:
                msg["message_metadata"]["server_notice"] = notice
        sock.live("mine", "completed", False)

    room.on_post = respond
    client = _backend(tmp_path, lambda _: httpx.Response(200, json={"items": room.messages[1:]}))
    room.read_all_after = client.read_all_after
    if project:
        manager = sessions.ProjectSessionManager(room, Mock(), ws_client=sock)
        manager.model_resolver.resolve.return_value = ("fixture-model", "high", None)
        manager.room_timing = FAST
        result = manager.run("project", "ping", plane="room", dot="Intern", timeout=5)
    else:
        result = _manager(room, sock).delegate("ping", mode="room", dot="Intern", timeout=5)
    client.close()
    notices = {code for code in rows + push if code}
    if DAILY in notices:
        assert (result["status"], result["complete"], result.get("error_code")) == ("failed", False, DAILY)
        assert "Private" not in str(result)
    else:
        assert (result["status"], result["complete"], result.get("error_code")) == ("completed", True, None)
        assert result["text"] == "reply"
    expected = [code for code in rows if code] + [code for code in push if code not in rows]
    # Notices are listed first-observed first; here a push and the REST read race, so compare the items.
    assert sorted(result.get("server_notices", [])) == sorted(expected)


@pytest.mark.parametrize("reverse", [False, True])
def test_coordinator_wait_keeps_ws_and_rest_notices(tmp_path, reverse):
    room = FakeRoom(tmp_path)
    post = room.add("u-me", "ping")
    socket = Mock()

    def events(**_):
        codes = [DAILY, THROUGHPUT]
        for code in reversed(codes) if reverse else codes:
            yield ws.PushEvent("topic", ws.EV_MESSAGE_ADD, ROOM, {"reply_to": post["id"]}, server_notice=code)
        msg = room.add("u-dot", "done")
        msg["message_metadata"]["server_notice"] = "third_notice"
        yield ws.PushEvent("topic", ws.EV_MESSAGE_ADD, ROOM, {})

    socket.stream_events.side_effect = events
    telemetry = {}
    ws.wait_for_dot_reply(
        room,
        room_id=ROOM,
        dot={"display_name": "Intern"},
        after=post["id"],
        wait_seconds=3,
        ws_client=socket,
        telemetry_out=telemetry,
    )
    assert telemetry["server_notice"] == DAILY
    assert set(telemetry["server_notices"]) == {DAILY, THROUGHPUT, "third_notice"}


def test_ws_notices_belong_to_the_post(tmp_path):
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.q.put(ws.PushEvent("topic", ws.EV_MESSAGE_ADD, ROOM, {}, server_notice=DAILY))
    sock.ready()
    sock.live("old", "completed", False)

    def respond(post):
        sock.q.put(ws.PushEvent("topic", ws.EV_MESSAGE_ADD, ROOM, {"reply_to": "other"}, server_notice=DAILY))
        room.add("u-dot", "ok")
        sock.live("mine", "completed", False)

    room.on_post = respond
    result = _manager(room, sock).delegate("ping", mode="room", timeout=5)
    assert result["status"] == "completed" and "server_notices" not in result


def test_keyed_replay_keeps_ws_only_refusal(tmp_path):
    room, sock = FakeRoom(tmp_path), ScriptedWs()
    sock.ready()
    sock.live("old", "completed", False)

    def respond(post):
        sock.q.put(ws.PushEvent("topic", ws.EV_MESSAGE_ADD, ROOM, {"reply_to": post["id"]}, server_notice=DAILY))
        room.add("u-dot", "progress")
        sock.live("mine", "completed", False)

    room.on_post = respond
    for _ in range(2):
        result = _manager(room, sock).delegate("ping", mode="room", timeout=5, idempotency_key="same-post")
        assert result["status"] == "failed" and result["error_code"] == DAILY
    assert room.posts == ["ping"]
