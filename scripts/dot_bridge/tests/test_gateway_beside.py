# SPDX-License-Identifier: 0BSD
"""This gateway beside a running gateway of an older release: one home, two ports."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import history
import httpx
import pytest
from provider_harness import TOKEN
from test_setup_recipe import PACKAGE, TAG

TESTS = Path(__file__).parent
TOOL = {"type": "function", "name": "exec_command", "description": "run", "parameters": {"type": "object"}}


class Gateway:
    def __init__(self, tree, name, root):
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, (tree / "src", tree / "tests")))}
        argv = [sys.executable, "-P", "-B", str(TESTS / "gateway_beside.py"), name, str(root)]
        self.errors = (root / f"{name}.err").open("w+")
        self.proc = subprocess.Popen(
            argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.errors, text=True
        )
        self.hello = self._read()

    def _read(self):
        line = self.proc.stdout.readline()
        if not line:
            self.errors.seek(0)
            pytest.fail(self.errors.read()[-2000:])
        return json.loads(line)

    def janitor(self):
        print("janitor", file=self.proc.stdin, flush=True)
        return self._read()

    def turn(self, thread, items, request=None):
        """Send the conversation. Its new items are added to `items`. Return the status and what came."""
        headers = {"Authorization": f"Bearer {TOKEN}", "thread-id": thread}
        if request:
            headers["x-client-request-id"] = request
        body = {"model": "gpt-6.3-astra", "input": items, "stream": False, "tools": [TOOL]}
        reply = httpx.post(
            self.hello["base"] + "/v1/responses", json=body, headers=headers, timeout=30, trust_env=False
        )
        if reply.status_code != 200:
            return reply.status_code, reply.json()["error"]["code"]
        items += reply.json()["output"]
        last = items[-1]
        return 200, last["name"] if last["type"] == "function_call" else last["content"][0]["text"]

    def stop(self):
        if self.proc.poll() is None:
            self.proc.stdin.close()
            try:
                self.proc.wait(20)
            finally:
                self.proc.kill()
                self.proc.wait()
        self.proc.stdout.close()
        self.errors.close()


def say(text):
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}


def turns(root):
    """Each turn that the service got: the gateway and the thread."""
    return [json.loads(line) for line in (root / "service.jsonl").read_text().splitlines()]


@pytest.fixture
def pair(request, tmp_path):
    """A gateway of an older release that runs, and a function that starts this one beside it."""
    tree, root = tmp_path / "older", tmp_path / "shared"
    root.mkdir()
    history.unpack(tree, TAG + request.param, "src/dot_bridge", "tests")
    running = [Gateway(tree, "older", root)]
    assert running[0].hello["version"] == request.param

    def start(name="newer"):
        running.append(Gateway(PACKAGE, name, root))
        return running[-1]

    try:
        yield running[0], start, root
    finally:
        for gateway in running:
            gateway.stop()


@pytest.mark.parametrize("pair", ["0.1.20", "0.2.0"], indirect=True)
def test_a_running_older_gateway_keeps_its_conversations(pair):
    older, start, root = pair
    chat, tool = [say("one")], [say("use a tool")]
    assert older.turn("chat", chat) == (200, "by older")
    assert older.turn("tool", tool) == (200, "exec_command")

    newer = start()
    assert newer.turn("other", [say("nine")]) == (200, "by newer")
    assert newer.janitor()[0]["archived"] == 0
    # A finished turn and a turn that waits for its tool both go on where they were.
    chat.append(say("two"))
    assert older.turn("chat", chat) == (200, "by older")
    tool.append({"type": "function_call_output", "call_id": tool[-1]["call_id"], "output": "done"})
    assert older.turn("tool", tool) == (200, "tool result by older")

    # The newer one never takes a worker of a living owner. While a turn waits there, it refuses. Else it goes on
    # from the history on a worker of its own. Both attempts do the older one no harm.
    waiting = [say("use a tool")]
    assert older.turn("waiting", waiting) == (200, "exec_command")
    waiting.append({"type": "function_call_output", "call_id": waiting[-1]["call_id"], "output": "done"})
    assert newer.turn("waiting", list(waiting)) == (429, "busy")
    assert older.turn("waiting", waiting) == (200, "tool result by older")
    chat.append(say("three"))
    assert newer.turn("chat", list(chat)) == (200, "by newer")
    assert older.turn("chat", chat) == (200, "by older")
    assert {thread for name, thread in turns(root) if name == "older"} == {"older-1", "older-2", "older-3"}

    # One request with one id, sent to both, runs once.
    before = len(turns(root))
    with ThreadPoolExecutor() as threads:
        both = [threads.submit(g.turn, "same", [say("same")], "request-1") for g in (older, newer)]
        answers = [reply.result() for reply in both]
    assert answers[0] == answers[1] and answers[0][0] == 200
    assert len(turns(root)) == before + 1

    # Each one goes on with a conversation of the other after the other has ended.
    back = [say("five")]
    assert newer.turn("back", back) == (200, "by newer")
    newer.stop()
    back.append(say("six"))
    assert older.turn("back", back) == (200, "by older")
    chat.append(say("seven"))
    assert older.turn("chat", chat) == (200, "by older")
    older.stop()
    chat.append(say("eight"))
    assert start("later").turn("chat", chat) == (200, "by later")
    assert {thread for name, thread in turns(root) if name == "later"} == {
        "older-1"
    }  # the same worker, with its history


@pytest.mark.parametrize("pair", ["0.1.17", "0.1.18", "0.1.19", "0.1.20", "0.2.0", "0.2.1"], indirect=True)
def test_old_and_new_requests_complete_on_the_same_home(pair):
    older, start, _ = pair
    assert older.turn("first", [say("one")]) == (200, "by older")
    newer = start()
    assert newer.turn("second", [say("two")]) == (200, "by newer")
    assert older.turn("third", [say("three")]) == (200, "by older")
