#!/usr/bin/env python3
# SPDX-License-Identifier: 0BSD
"""Stand-in for the coding client's `exec` mode on a machine. The prompt says what to do, one order for each line.

COUNT FILE  append a line: shows how often the work ran       SLEEP S     work for a while
DETACH      leave a child in a session of its own             MODEL TEXT  one request through the provider
FAIL TEXT   end the turn as failed                            SILENT      end without any event
UNTIL FILE  work until this file exists
BIG BYTES   an answer of control characters, the worst case for JSON
TOKENS N    the size of the last model request, written where the real client writes it
SH COMMAND  run a command like the client's shell tool, and put its output into the answer
"""

import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path


def out(**event):
    print(json.dumps(event), flush=True)


def model(settings, text):
    home = Path(os.environ["CODEX_HOME"])
    config = (home / "config.toml").read_text()
    token = subprocess.check_output(["cat", re.search(r'args = \[\s*"([^"]+/token)"', config)[1]], text=True).strip()
    prefix = "model_providers.dot_bridge."
    headers = {key.split("http_headers.")[1]: value for key, value in settings.items() if ".http_headers." in key}
    headers.update({"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    context = ssl.create_default_context(cafile=os.environ["CODEX_CA_CERTIFICATE"])
    for attempt in range(6):
        request = urllib.request.Request(settings[prefix + "base_url"] + "/responses", text.encode(), headers)
        try:
            with urllib.request.urlopen(request, context=context) as reply:
                return reply.read().decode()
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                return f"HTTP {exc.code}"
        except OSError:
            pass
        time.sleep(0.2 * (attempt + 1))
    return "no model"


def main():
    if sys.argv[1:] == ["--version"]:
        print("client-cli 9.9.9")
        return 0
    args = sys.argv[1:]
    assert args.pop(0) == "exec", "only exec"
    resume = args[0] == "resume"
    args = args[resume:]
    settings, thread, answer = {}, None, None
    while args:
        word = args.pop(0)
        if word == "-c":
            key, _, value = args.pop(0).partition("=")
            settings[key] = json.loads(value)
        elif word == "-m":
            args.pop(0)
        elif word == "-o":
            answer = Path(args.pop(0))
        elif not word.startswith("-"):
            thread = word
    prompt = sys.stdin.read()
    sessions = Path(os.environ["CODEX_HOME"]) / "stand-in-sessions"
    sessions.mkdir(exist_ok=True)
    if "SILENT" in prompt:
        print("stand-in: refused to start", file=sys.stderr)
        return 3
    if resume:
        history = json.loads((sessions / thread).read_text())
    else:
        thread, history = str(uuid.uuid4()), []
    history.append(prompt)
    (sessions / thread).write_text(json.dumps(history))
    out(type="thread.started", thread_id=thread)
    out(type="turn.started")
    said = []
    for number, line in enumerate(prompt.splitlines()):
        order, _, rest = line.partition(" ")
        if order == "COUNT":
            with open(rest, "a") as stream:
                stream.write(f"{os.getpid()}\n")
        elif order == "SLEEP":
            time.sleep(float(rest))
        elif order == "DETACH":
            subprocess.Popen(["setsid", "sleep", "300"])
        elif order == "MODEL":
            said.append(model(settings, rest))
        elif order == "UNTIL":
            while not Path(rest).exists():
                time.sleep(0.05)
        elif order == "BIG":
            said.append("\x01" * int(rest))
        elif order == "TOKENS":
            place = Path(os.environ["CODEX_HOME"]) / "sessions/2026/12/28"
            place.mkdir(parents=True, exist_ok=True)
            info = dict(total_token_usage=dict(input_tokens=10**7), last_token_usage=dict(input_tokens=int(rest)))
            event = dict(type="event_msg", payload=dict(type="token_count", info=info))
            with open(place / f"rollout-2026-12-28T10-00-00-{thread}.jsonl", "a") as stream:
                stream.write(json.dumps(event) + "\n" + json.dumps(dict(type="event_msg")) + "\n")
        elif order == "SH":
            done = subprocess.run(rest, shell=True, stdin=subprocess.DEVNULL, capture_output=True, text=True)
            said.append(f"[{done.returncode}] {done.stdout}{done.stderr}")
        elif order == "FAIL":
            out(type="turn.failed", error=dict(message=rest))
            return 1
        out(type="item.completed", item=dict(id=str(number), type="agent_message", text=f"done {line[:40]}"))
    answer.write_text("\n".join([f"message {len(history)} in {os.getcwd()}", *said, f"last: {prompt.strip()[-200:]}"]))
    count = len(history)  # like the real client: the numbers cover the whole conversation
    out(
        type="turn.completed",
        usage=dict(input_tokens=10 * count, cached_input_tokens=4 * count, output_tokens=2 * count),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
