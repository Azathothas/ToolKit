# SPDX-License-Identifier: 0BSD
"""Run with two disposable guest aliases. Leave both leases running."""

import sys
import time

from replace_drill import run


def drill(source, winner):
    source.run("seed")
    start = time.monotonic()
    winner.run("install", "tools", source.send(winner, "tools"))
    trial = time.monotonic()
    winner.run("trial")
    resume = time.monotonic()
    winner.run("install", "repos", source.send(winner, "repos"))
    if source.run("refs") != winner.run("refs"):
        raise ValueError("repository mismatch")
    print(f"Copy and verification {trial - start + time.monotonic() - resume:.2f}s, trial {resume - trial:.2f}s")


if __name__ == "__main__":
    sys.exit(run(drill, sys.argv[1:]))
