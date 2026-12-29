"""Test-only SSH command proxy. Both directions and all logins share one bandwidth budget.

Pass a ledger directory, then the remote shell command. SAVE_LINK_REAL=1 enables wall-clock
pacing. By default the same charges advance a virtual link clock for the regression test.
"""

import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time

from filelock import FileLock

RATE = 5_000_000
LOGIN = 2
RTT = 0.3


def forward(directory, command):
    ledger = directory / "wire"
    real = os.environ.get("SAVE_LINK_REAL") == "1"

    def charge(count):
        with FileLock(str(directory / "bandwidth.lock")):
            old = float(ledger.read_text()) if ledger.exists() else 0
            end = max(old, time.monotonic() if real else 0) + count / RATE
            # The bridge ends this program when it breaks a transfer off. That may leave no empty file behind.
            (directory / "wire.new").write_text(str(end))
            os.replace(directory / "wire.new", ledger)
        if real:
            time.sleep(max(0, end - time.monotonic()))

    # One command and its first response constitute a round trip. Reading another pipe
    # buffer from a streaming response incurs bandwidth, but no new request or login.
    with (directory / "calls").open("a") as log:
        print(os.getpid(), file=log)

    def round_trip():
        with (directory / "trips").open("a") as log:
            print(os.getpid(), file=log)
        if real:
            time.sleep(RTT)

    if real:
        time.sleep(LOGIN)
    round_trip()
    charge(len(command.encode()))
    # What the caller sent before there was any answer belongs to the request: ssh does not wait to send it.
    early = sys.stdin.buffer.read1(128 * 1024) if select.select([sys.stdin], [], [], 0)[0] else b""
    charge(len(early))
    proc = subprocess.Popen(["sh", "-c", command], stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    answered = threading.Event()

    def pump(source, dest):
        while data := source.read1(128 * 1024):
            if source is sys.stdin.buffer:
                if answered.is_set():
                    answered.clear()
                    round_trip()
            else:
                answered.set()
            charge(len(data))
            dest.write(data)
            dest.flush()

    def upload():
        try:
            proc.stdin.write(early)
            proc.stdin.flush()
            pump(sys.stdin.buffer, proc.stdin)
        finally:
            proc.stdin.close()

    thread = threading.Thread(target=upload, daemon=True)
    thread.start()
    pump(proc.stdout, sys.stdout.buffer)
    return proc.wait()


if __name__ == "__main__":
    sys.exit(forward(Path(sys.argv[1]), sys.argv[2]))
