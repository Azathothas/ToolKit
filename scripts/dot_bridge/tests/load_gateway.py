# SPDX-License-Identifier: 0BSD
"""Accelerated two-profile load check. Run pytest -s tests/load_gateway.py explicitly."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import time

import httpx
from test_pool_recovery import Client, Gateway, PATH, TOKEN, intents, sse_events


def test_twenty_workers(tmp_path, monkeypatch):
    gateway = Gateway(tmp_path, monkeypatch)
    gateway.stop()
    gateway.config.update(pool_slots=10, rate_limit_per_min=2000)
    gateway.start()
    gateway.service.steps = 1

    def run(number):
        errors = Counter()
        client = Client(gateway, number, stream=number % 2 == 0)
        with httpx.Client(base_url=gateway.base, headers={"Authorization": f"Bearer {TOKEN}"}, timeout=60) as http:
            for turn in range(40):
                client.say()
                for phase in range(2):
                    for retry in range(8):
                        reply = http.post(PATH, headers=client.headers, json=client.body)
                        if reply.status_code == 200:
                            break
                        errors[reply.status_code] += 1
                        time.sleep(0.25 * (retry + 1))
                    reply.raise_for_status()
                    response = sse_events(reply.text)[-1]["response"] if client.body["stream"] else reply.json()
                    assert client.take(response) == (phase == 0), (number, turn, phase, response.get("error"))
                assert response["output_text"] == "finished after 1"
        assert len(set(client.ran)) == len(client.ran) == 40
        return errors

    try:
        with ThreadPoolExecutor(20) as pool:
            errors = sum(pool.map(run, range(1, 21)), Counter())
        members = Counter(gateway.where())
        assert len(members) == 2 and sum(members.values()) == 800
        assert not intents(gateway)
        print(
            "1600 HTTP responses, 800 tool executions, member turns",
            sorted(members.values()),
            "transient statuses",
            errors,
        )
    finally:
        gateway.stop()
