# SPDX-License-Identifier: 0BSD
"""Measure CPU for each gateway completion after warming the private index."""

import argparse
import cProfile
import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dot_bridge import dot_limits, placement
from dot_bridge.analytics import AnalyticsLedger

BASE = 2_000_000_000


def history(ledger, count):
    ledger.state_dir.mkdir(parents=True)
    # Fixed-size JSON lines keep byte counts exact. Split at the normal segment size.
    for first in range(0, count, 8000):
        path = ledger.state_dir / f"analytics.{first // 8000 + 1:012d}.jsonl"
        with path.open("wb") as stream:
            for i in range(first, min(count, first + 8000)):
                row = dict(
                    ts=dot_limits._stamp(BASE - 5 * (count - i)),
                    plane="worker",
                    status="completed",
                    usage_known=True,
                    total_tokens=100,
                    response_digest=str(i),
                )
                stream.write(json.dumps(row).encode().ljust(3999) + b"\n")
    ledger.ledger_path.touch()


def end(ledger, i):
    batch, slot = divmod(i, 8)
    opened = BASE + 40 * batch - slot
    ledger.record_turn(
        profile="default",
        plane="worker",
        status="completed",
        response_id=f"new-{i}",
        usage={"total_tokens": 100},
        ts=dot_limits._stamp(time.time()),
        turn_started=opened,
        quota_log=lambda event: None,
    )


def run(root, size, profile):
    with TemporaryDirectory(dir=root) as folder:
        home = Path(folder)
        ledger = AnalyticsLedger(home)
        count = size * 250
        history(ledger, count)
        now = BASE
        with patch.object(time, "time", lambda: now):
            placement.worker_usage(home)
            elapsed = []
            for i in range(200):
                now = BASE + 5 * (i + 1)
                start = time.process_time_ns()
                end(ledger, i)
                elapsed.append(time.process_time_ns() - start)
            assert placement.worker_usage(home)["tokens"] == dot_limits.worker_estimate(home)["tokens"]
            print(json.dumps(dict(mb=size, cpu_ns=elapsed, total_s=sum(elapsed) / 1e9)), flush=True)
            if profile:
                profiler = cProfile.Profile(timer=time.process_time)
                profiler.enable()
                for i in range(200, 400):
                    now = BASE + 5 * (i + 1)
                    end(ledger, i)
                profiler.disable()
                profiler.dump_stats(profile)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("mb", type=int, choices=(100, 400))
    parser.add_argument("--profile")
    args = parser.parse_args()
    run(args.root, args.mb, args.profile)
