# SPDX-License-Identifier: 0BSD
"""One gateway in a process of its own on a shared home (not a test module). It runs in the tree on its PYTHONPATH,
so the code of an older release serves with the stand-ins of that release."""

import json
import os
import sys
from pathlib import Path

from provider_harness import Harness
from test_worker_plane import done, notif, tool_req

from dot_bridge import __version__


def serve(name, root):
    answers = os.fdopen(os.dup(1), "w")
    sys.stdout = sys.stderr
    bridge = Harness(root)
    service = bridge.asb
    fork, read, submit = service.fork_thread, service.read_thread, service.add_user_message

    def forked(tid, **kw):
        # Both gateways talk to the same service, so a thread id must say who made it.
        reply = fork(tid, **kw)
        old, new = reply["thread"]["id"], f"{name}-{len(service.forks)}"
        service.meta[new] = service.meta.pop(old)
        reply["thread"]["id"] = new
        return reply

    def known(tid):
        service.meta.setdefault(tid, {"originator": "orbit_cca", "threadSource": "aeon_child"})
        return read(tid)

    def submitted(tid, text, **kw):
        with (root / "service.jsonl").open("a") as log:
            log.write(json.dumps([name, tid]) + "\n")
        return submit(tid, text, **kw)

    def said(tid, turn, text):
        return [notif("itemAgentMessageDelta", threadId=tid, turnId=turn, delta=text), done(tid, turn)]

    def script(tid, turn, text):
        if "use a tool" in text[-40:]:
            return [tool_req(tid, turn, "r1", "local__exec_command", {"cmd": "x"})]
        return said(tid, turn, "by " + name)

    service.fork_thread, service.read_thread, service.add_user_message = forked, known, submitted
    service.script = script
    service.on_tool = lambda tid, turn, rid, out, ok: said(tid, turn, "tool result by " + name)
    print(json.dumps(dict(version=__version__, base=bridge.base)), file=answers, flush=True)
    for line in sys.stdin:
        if line.strip() == "janitor":
            print(json.dumps([pool.janitor_pass() for pool in bridge.pools]), file=answers, flush=True)
    bridge.stop()


if __name__ == "__main__":
    serve(sys.argv[1], Path(sys.argv[2]))
