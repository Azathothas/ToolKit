# SPDX-License-Identifier: 0BSD
"""Child process for crash recovery tests. The parent runs production recovery."""

import os
import sys
from pathlib import Path

from pytest import MonkeyPatch
from test_h6_update import layout, update

from dot_bridge import gateway, updater, upgrade_install


def bootstrap(folder, boundary):
    root, bins = layout.__wrapped__(folder)
    publish = upgrade_install.publish

    def switch(src, dst):
        publish(src, dst)
        if dst.name == boundary:
            os._exit(42)

    upgrade_install.publish = switch
    write = upgrade_install.atomic_text

    def record(path, value):
        write(path, value)
        if path.name == boundary:
            os._exit(42)

    upgrade_install.atomic_text = record

    def install(candidate, private_bin):
        candidate.mkdir(parents=True)
        private_bin.mkdir()
        for name in upgrade_install.NAMES:
            (private_bin / name).write_bytes(b"new")

    def verify(*_):
        if boundary == "verify":
            os._exit(42)

    upgrade_install.replace(root, bins, install, verify)


def update_process(folder, boundary):
    args, root, home, launcher = update.__wrapped__(folder, MonkeyPatch())
    row = dict(running=True, healthy=True, owned=True, in_flight=0, instance="ours", running_version="1")
    updater.gateway_info = lambda *_: row
    updater.guarded_start_available = lambda *_: True

    def stop(*args, **kwargs):
        (home / "stopped").touch()
        if boundary == "stop":
            os._exit(42)
        return {"stopped": True}

    gateway.manage = stop

    def start(*_):
        (home / "stopped").unlink()
        if boundary == "restart":
            os._exit(42)

    updater.start_checked = start
    point = updater.point

    def switch(versions, tag):
        point(versions, tag)
        if boundary == "switch":
            os._exit(42)

    updater.point = switch

    def clients(*args, apply=False, **kwargs):
        if apply and boundary == "clients":
            os._exit(42)
        return {}

    updater.clients = clients
    if "error" in updater.update_release(args):
        raise AssertionError("interruption point not reached")
    if boundary == "commit":
        os._exit(42)


if __name__ == "__main__":
    _, transaction, boundary, folder = sys.argv
    (bootstrap if transaction == "bootstrap" else update_process)(Path(folder), boundary)
