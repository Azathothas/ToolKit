"""Run one pytest file with reproducible random pauses of the pytest process (POSIX)."""

import argparse
import random
import signal
import subprocess
import sys
import time
from pathlib import Path


def exercise(proc, rng, sleep=time.sleep):
    pauses = 0
    while True:
        try:
            code = proc.wait(timeout=rng.uniform(0.3, 2))
        except subprocess.TimeoutExpired:
            try:
                proc.send_signal(signal.SIGSTOP)
                sleep(rng.uniform(0.3, 2))
                pauses += 1
            finally:
                proc.send_signal(signal.SIGCONT)
        else:
            return code, pauses


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--seed", type=int, required=True)
    args = parser.parse_args()
    if not hasattr(signal, "SIGSTOP"):
        parser.error("Run the pause driver on POSIX.")
    if not args.file.is_file() or not args.file.match("test_*.py"):
        parser.error("Pass one test file.")
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-o", "addopts=", "-q", str(args.file)]
    # A background shell can ignore SIGINT. Its pytest children still need the normal interrupt behaviour.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    with subprocess.Popen(command) as proc:
        try:
            code, pauses = exercise(proc, random.Random(args.seed))
        finally:
            if proc.poll() is None:
                proc.kill()
    print(f"seed={args.seed} pauses={pauses} exit={code}", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
