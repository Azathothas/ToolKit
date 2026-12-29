# SPDX-License-Identifier: 0BSD
"""`compute connections off|on`: end the SSH connections of one profile and keep them away, for example while you sign
in again. A client that keeps its connection gets exit 75 until they are on again, and comes back by itself.

The lease timer goes on: it renews, checks and copies as before."""

import threading
import time

from .profile_paths import make_directory
from .errors import BridgeError
from .fileio import atomic_write_text

LOOK_S = 1
TEXT = "The connections of this profile are switched off. dot_bridge compute connections on switches them on again."


def mark(home):
    return home / ".dot_bridge" / "compute-ssh" / "connections-off"


def is_off(home):
    return mark(home).exists()


def refuse(home):
    if is_off(home):
        raise BridgeError(TEXT, code="environment_unverified", details={"reason": "connections_off"})


def command(home, action):
    path = mark(home)
    if action == "off":
        make_directory(path.parent, parents=True, exist_ok=True)
        if not path.exists():
            atomic_write_text(path, str(time.time()))
    elif action == "on":
        path.unlink(missing_ok=True)
    return {"connections": "off" if is_off(home) else "on", "profile": str(home.resolve())}


class Watch:
    """Ends one open connection as soon as somebody switches them off. `lost` then says so."""

    def __init__(self, home, ws):
        self.home, self.ws, self.lost, self.over = home, ws, None, threading.Event()

    def __enter__(self):
        threading.Thread(target=self.run, daemon=True).start()
        return self

    def run(self):
        while not self.over.wait(LOOK_S):
            if is_off(self.home):
                self.lost = "the connections of this profile were switched off"
                getattr(self.ws, "abandon", self.ws.close)()
                return

    def __exit__(self, *exc):
        self.over.set()
