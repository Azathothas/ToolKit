# SPDX-License-Identifier: 0BSD
"""Run thirty local HTTP turns against a scripted upstream in a fresh interpreter."""

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from provider_harness import Harness
from test_worker_plane import done, notif

from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.dot_limits import repeated_estimate


def measure(folder):
    home = folder / "codex"
    home.mkdir(parents=True, exist_ok=True)
    ledger = AnalyticsLedger(home)
    row = ledger.record_turn(profile="default", plane="worker", status="completed", usage={"total_tokens": 1})
    row["logical_request_digest"] = "SERIAL"
    prefix, suffix = (json.dumps(row) + "\n").encode().split(b"SERIAL")
    with ledger.ledger_path.open("wb") as handle:
        history = 1 + 120 * 1024**2 // (len(prefix) + 16 + len(suffix))
        for n in range(history):
            handle.write(prefix + f"{n:016x}".encode() + suffix)
    instructions = "Read each project instruction carefully. " * 16000
    start = time.monotonic()
    gateway = Harness(folder)
    gateway.bundle.ledger = ledger

    def with_usage(thread, turn, prompt):
        usage = {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}
        return [
            notif("threadTokenUsageUpdated", threadId=thread, turnId=turn, tokenUsage={"last": usage, "total": usage}),
            notif("itemCompleted", threadId=thread, turnId=turn, item={"agentMessage": {"text": "completed"}}),
            done(thread, turn),
        ]

    gateway.asb.script = with_usage
    try:

        def send(n):
            reply = gateway.post(
                "/v1/responses",
                {"model": "gpt-6.3-astra", "input": f"Turn {n}", "instructions": instructions},
                {"thread-id": f"session-{n}"},
            )
            result = reply.json()
            assert reply.status_code == 200, result.get("error", {}).get("code")
            assert result["status"] == "completed"
            assert any(item.get("text") == "completed" for msg in result["output"] for item in msg.get("content", []))

        with ThreadPoolExecutor(4) as callers:
            list(callers.map(send, range(30)))
        # A client can read its final byte before its handler appends the terminal ledger row.
        server = gateway.server
        with server._drain:
            assert server._drain.wait_for(lambda: not server._connections, timeout=120)
        for worker in threading.enumerate():
            if worker.name == "quota-estimate":
                worker.join(120)
                assert not worker.is_alive()
        assert repeated_estimate(home)["requests"] == history + 30
        if sys.platform == "win32":
            import psutil

            peak = psutil.Process().memory_info().peak_wset / 1024**2
        elif sys.platform == "linux" and Path("/proc/self/status").is_file():
            # ru_maxrss carries the launching process's RSS across exec. VmHWM starts with this interpreter.
            status = Path("/proc/self/status").read_text().splitlines()
            peak = int(next(line.split()[1] for line in status if line.startswith("VmHWM:"))) / 1024
        else:
            import resource

            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024**2 if sys.platform == "darwin" else 1024)
        print(json.dumps({"peak_mib": peak, "seconds": time.monotonic() - start}), flush=True)
    finally:
        gateway.stop()


if __name__ == "__main__":
    measure(Path(sys.argv[1]))
