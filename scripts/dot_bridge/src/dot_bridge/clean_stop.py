# SPDX-License-Identifier: 0BSD
"""How a server ends on Ctrl-C, Ctrl-Break and SIGTERM. The watcher of a gateway needs it without the gateway."""

import os
import signal
import sys
import threading
from contextlib import contextmanager

STOP_TIMEOUT_SECONDS = 10.0


@contextmanager
def clean_stop():
    """Ctrl-Break ends `serve` like Ctrl-C: with its cleanup, and within the time of a managed stop."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    stopping = threading.Event()

    def give_up():
        sys.stderr.write("dot_bridge: cleanup takes too long. The next server of this profile finishes it.\n")
        sys.stderr.flush()
        os._exit(1)

    def stop(signum, frame):
        if not stopping.is_set():
            stopping.set()
            # It also covers threads that would keep the process alive after the cleanup.
            timer = threading.Timer(STOP_TIMEOUT_SECONDS, give_up)
            timer.daemon = True
            timer.start()
        raise KeyboardInterrupt

    names = [getattr(signal, name) for name in ("SIGINT", "SIGBREAK") if hasattr(signal, name)]
    if os.name == "posix":
        names.append(signal.SIGTERM)
    before = {name: signal.signal(name, stop) for name in names}
    try:
        yield
    finally:
        for name, handler in before.items():
            signal.signal(name, handler)
