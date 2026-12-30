# SPDX-License-Identifier: 0BSD
import pytest
from unittest.mock import Mock
from test_limit_wait import until
from test_two_gateways import client, two as two


@pytest.mark.parametrize("pooled", [False, True])
def test_uncertain_turn_survives_killed_gateway(two, pooled):
    gateways = two(managed=True, pooled=pooled)
    service = gateways.service
    service.steps = 0
    service.silent = True
    service.unlisted = "lost"
    service.lose["ADD_USER_MESSAGE"] = 1
    one = client(gateways, 1).say()
    one.patience = 12
    one.body["stream"] = False
    assert one.post() is None
    (old,) = service.running()
    container = gateways.remote.asb.container_of[old["thread"]]
    (worker,) = gateways.workers()
    worker.kill()  # SIGKILL on Linux. No drain, restart command, or shutdown hook.
    worker.wait(10)
    gateways.proc.wait(10)
    gateways.start()
    service.silent = False
    one.say("check")
    service.connect = Mock(wraps=service.connect)
    for hidden in (True, False, True, False):
        service.unlisted = hidden
        service.connect.reset_mock()
        reply = one.post()
        assert service.running() == [old] and container not in gateways.remote.asb.stopped
        assert len(gateways.remote.asb.added) == 1 and not gateways.remote.asb.interrupts
        service.connect.assert_any_call("LIST_TURNS")
        assert reply is None and one.failures[-1][0] in (409, 503), one.message
    assert "still runs" in one.message and "replay stop" in one.message
    service.finish(old, "finished")

    def continued():
        reply = one.post()
        if reply is None:
            assert one.failures[-1][:2] == (429, "cloud_env_busy"), one.message
        return reply

    assert until(continued, 15) and len(gateways.remote.asb.added) == 2
