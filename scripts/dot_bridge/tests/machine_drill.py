# SPDX-License-Identifier: 0BSD
"""Drill over real SSH with a stand-in gateway and client. Not collected by pytest, no model request, no account.

python tests/machine_drill.py --ssh-config FILE --dir /remote/folder HOST [HOST ...]
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from unittest.mock import MagicMock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE / "offline")]

import psutil  # noqa: E402
from machine_harness import Gateway, make_home, until  # noqa: E402

from dot_bridge import machines  # noqa: E402
from dot_bridge.agent_spec import worker_tool  # noqa: E402
from dot_bridge.errors import BridgeError  # noqa: E402
from dot_bridge.mcp_stdio import McpDispatcher  # noqa: E402
from dot_bridge.profiles import resolve_profile  # noqa: E402

STARTED = time.monotonic()


def say(text):
    print(f"{time.monotonic() - STARTED:7.1f} s  {text}", flush=True)


class Drill:
    def __init__(self, args):
        self.args = args
        self.home = Path(tempfile.mkdtemp(prefix="mx-drill-")) / "home"
        self.gateway = Gateway()
        make_home(self.home, self.gateway)
        self.remote = f"{args.dir.rstrip('/')}/{uuid.uuid4().hex[:8]}"
        self.server = self.connect()

    def connect(self):
        """A new MCP session, as after a restart of the host application."""
        server = McpDispatcher(
            resolve_profile(codex_home=self.home), client_factory=lambda _: MagicMock(), tool_set="workers"
        )
        server.handle_message({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "drill"}}})
        return server

    def ssh(self, host, script, **kwargs):
        argv = [machines._ssh(), "-F", str(self.args.ssh_config), "-T", "-o", "BatchMode=yes", host, script]
        return subprocess.run(argv, capture_output=True, timeout=120, check=True, **kwargs).stdout.decode()

    def tool(self, tool, **args):
        call = {
            "id": uuid.uuid4().hex,
            "method": "tools/call",
            "params": {"name": worker_tool(tool), "arguments": args},
        }
        reply = self.server.handle_message(call)["result"]
        return reply["structuredContent"]

    def good(self, tool, **args):
        data = self.tool(tool, **args)
        assert "code" not in data, json.dumps(data, indent=1)
        return data

    def finish(self, *names, seconds=120):
        """name -> page, once for each name."""
        pages, end = {}, time.monotonic() + seconds
        while set(names) - pages.keys():
            assert time.monotonic() < end, self.tool("list")
            for page in self.good("wait", names=list(names), timeout=20)["ready"]:
                pages[page["name"]] = page
        return pages

    def tunnel(self, host):
        return machines.supervisor(self.home).get("tunnels", {}).get(host, {})

    def tunnel_process(self, host):
        pid = machines.supervisor(self.home)["pid"]
        for child in psutil.Process(pid).children():
            if "-R" in (line := child.cmdline()) and host in line:
                return child
        return None

    def run(self):
        hosts, folder = self.args.hosts, self.remote
        client = f"{folder}/bin/codex"
        for host in hosts:
            self.ssh(
                host,
                f"mkdir -p {folder}/bin && cat > {client} && printf '#!/bin/sh\\n' > {client}-code-mode-host "
                f"&& chmod 755 {folder}/bin/*",
                input=(HERE / "machine_client.py").read_bytes(),
            )
            machines.add(self.home, host, ssh_config=self.args.ssh_config, directory=folder + "/dir", client=client)
            report = machines.check(self.home, host)
            assert report["ready"], report
            say(machines._text(report).replace("\n", " | "))
        one, two = hosts[0], hosts[-1]
        spawn = dict(environment="machine", machine=one)

        begun = time.monotonic()
        row = self.good("spawn", name="a", workdir=f"{folder}/a", prompt=f"COUNT {folder}/a.runs\nMODEL hello", **spawn)
        say(f"spawn answered after {time.monotonic() - begun:.1f} s: {row['status']} {row['submission']}")
        page = self.finish("a")["a"]
        assert page["status"] == "completed" and "model says hello" in page["text"], page
        say("first turn with a model request through the tunnel")

        self.good("send", name="a", message="second")
        page = self.finish("a")["a"]
        assert page["turn"] == 2 and "message 2" in page["text"], page
        say("second turn in the same conversation")

        orders = {name: f"COUNT {folder}/{name}.runs\nSLEEP 25\nMODEL {name}" for name in ("b", "c", "d")}
        for name, machine in (("b", one), ("c", one), ("d", two)):
            self.good("spawn", name=name, prompt=orders[name], **dict(spawn, machine=machine))
        states = {r["name"]: r["status"] for r in self.good("list")["agents"]}
        assert states["b"] == states["c"] == states["d"] == "running", states
        child = self.tunnel_process(one)
        say(f"three workers at once on {len({one, two})} machine(s); ending the tunnel process {child.pid}")
        child.kill()
        pages = self.finish("b", "c", "d")
        assert all(f"model says {name}" in page["text"] for name, page in pages.items()), pages
        for name, machine in (("b", one), ("c", one), ("d", two)):
            assert len(self.ssh(machine, f"cat {folder}/{name}.runs").splitlines()) == 1
        say("all finished, each ran once")

        self.good("spawn", name="e", prompt=f"COUNT {folder}/e.runs\nSLEEP 45\nMODEL late", **spawn)
        until(lambda: self.tunnel(one).get("state") == "up", 60)
        child, port = self.tunnel_process(one), self.tunnel(one)["port"]
        child.suspend()
        frozen = time.monotonic()
        until(lambda: self.tunnel(one).get("port") not in (None, port), 90, 0.5)
        say(f"frozen ssh process replaced after {time.monotonic() - frozen:.0f} s, on another port")
        self.server.close()
        self.server = self.connect()
        page = self.finish("e")["e"]
        assert "model says late" in page["text"], page
        say("the worker finished over the new port, and a new session read its answer")

        self.good("spawn", name="f", prompt="DETACH\nSLEEP 300", **spawn)
        until(lambda: self.good("list", name="f")["agents"][0]["phase"] == "working", 30)
        time.sleep(2)
        receipt = self.good("close", name="f")
        assert receipt["stopped"] and not receipt.get("processes_left"), receipt
        time.sleep(1)
        assert not self.ssh(one, "pgrep -f '^sleep 300$' || true").strip()
        say("close ended the running job and its detached child")

        row = self.good("spawn", name="g", prompt="DETACH\nSLEEP 300", **spawn)
        until(lambda: self.good("list", name="g")["agents"][0]["phase"] == "working", 30)
        time.sleep(2)
        self.ssh(
            one, f"kill -9 $(grep -o '[0-9]*' {folder}/dir/*/workers/{row['generation_id']}/runner.json | head -1)"
        )
        self.good("send", name="g", message="MODEL next")
        page = self.finish("g")["g"]
        while page["turn"] < 2:
            page = self.finish("g")["g"]
        assert "model says next" in page["text"], page
        assert not self.ssh(one, "pgrep -f '^sleep 300$' || true").strip()
        say("after kill -9 of a runner the next message ran alone")

        copy = make_home(self.home.with_name("copy"), self.gateway)
        kept = shutil.ignore_patterns("*.lock", "*.log")
        shutil.copytree(self.home / ".dot_bridge/machines", copy / ".dot_bridge/machines", ignore=kept)
        port = self.tunnel(one)["port"]
        try:
            machines.check(copy, one)
            raise AssertionError("a copied profile may use the machine")
        except BridgeError as exc:
            say(f"copied profile: {exc}")
        assert not machines.ensure_supervisor(copy) and self.tunnel(one)["port"] == port

        for name in "abcdeg":
            assert self.good("close", name=name, discard_unread=True)["status"] == "closed"
        shown = self.ssh(one, "ps -eo args | grep -i '[b]earer\\|[t]oken_' || true; find " + folder + " -name token")
        token = self.ssh(one, f"cat {shown.strip().splitlines()[-1]}").strip()
        assert not self.ssh(one, f"ps -eo args | grep -c '[{token[0]}]{token[1:]}' || true").strip().strip("0")
        for host in hosts:
            machines.remove(self.home, host)
        until(lambda: not machines.supervisor(self.home), 30)
        say("machines removed, tokens revoked, supervisor ended")

    def close(self):
        self.server.close()
        for name in machines.load(self.home):
            machines.remove(self.home, name, force=True)
        self.gateway.close()
        log = self.home / ".dot_bridge/machines/supervisor.log"
        if log.exists():
            print(log.read_text(encoding="utf8")[-6000:])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--ssh-config", type=Path, required=True)
    parser.add_argument("--dir", required=True)
    parser.add_argument("hosts", nargs="+")
    drill = Drill(parser.parse_args())
    try:
        drill.run()
    finally:
        drill.close()
