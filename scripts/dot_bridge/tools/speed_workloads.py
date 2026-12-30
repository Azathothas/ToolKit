# SPDX-License-Identifier: 0BSD
"""Private offline workloads for speed_compare. All working files belong to a disposable sample."""

import contextlib
import json
import os
import statistics
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psutil

HOME = Path(os.environ["CODEX_HOME"])
HERE = Path(__file__).resolve()
PY = [sys.executable, "-P"]
CLI = [*PY, "-m", "dot_bridge"]
CLOCK = time.perf_counter
MIB = 1024**2


@contextlib.contextmanager
def child(argv):
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        yield proc
    finally:
        proc.stdin.close()
        try:
            proc.wait(8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class Service(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"data":{"values":[]},"items":[]}')

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.do_GET()


@contextlib.contextmanager
def service():
    from conftest import write_auth_json

    write_auth_json(HOME, refresh_token=None)
    with ThreadingHTTPServer(("127.0.0.1", 0), Service) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        os.environ.update(DOT_BRIDGE_BASE_URL=url, DOT_BRIDGE_ASB_URL=url)
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def processes(pid):
    root = psutil.Process(pid)
    return [root, *root.children(recursive=True)] if os.name == "nt" else [root]


def rss(pid):
    return sum(proc.memory_info().rss for proc in processes(pid)) / MIB


def cpu_nanoseconds(pid):
    times = (p.cpu_times() for p in processes(pid))
    return sum(round(t.user * 1_000_000_000) + round(t.system * 1_000_000_000) for t in times)


def cli():
    rows = {}
    # Park at interpreter shutdown so the parent can read the resident set of short commands.
    hold = (
        "import atexit,runpy,sys\n"
        "def hold():\n sys.stdout.flush()\n print('sample-ready', flush=True)\n sys.stdin.buffer.read(1)\n"
        "atexit.register(hold)\nrunpy.run_module('dot_bridge',run_name='__main__',alter_sys=True)"
    )
    with service() as port:
        state = HOME / ".dot_bridge"
        state.mkdir(exist_ok=True)
        (state / "gateway-settings.json").write_text(json.dumps(dict(port=port)), encoding="utf-8")
        for words in ("--version", "--help", "quota", "compute list", "usage --since 24h", "gateway status"):
            start = CLOCK()
            with child([*PY, "-c", hold, *words.split()]) as proc:
                while line := proc.stdout.readline():
                    if line == b"sample-ready\n" or line == b"sample-ready\r\n":
                        break
                require(bool(line), "Missing command completion")
                rows[words + " ms"] = (CLOCK() - start) * 1000
                rows[words + " MiB"] = rss(proc.pid)
                proc.stdin.write(b"x")
                proc.stdin.flush()
                code = proc.wait(10)
                require(code == 0, f"Command exited {code}: {words}")
    return rows


def mcp():
    def send(proc, method, params, ident=None):
        message = dict(jsonrpc="2.0", method=method, params=params)
        if ident is not None:
            message["id"] = ident
        proc.stdin.write(json.dumps(message).encode() + b"\n")
        proc.stdin.flush()
        if ident is not None:
            reply = json.loads(proc.stdout.readline())
            require(reply["id"] == ident and "result" in reply, "MCP request failed")
            return reply["result"]

    def listing(proc):
        send(
            proc,
            "initialize",
            dict(protocolVersion="2025-06-18", capabilities={}, clientInfo=dict(name="codex", version="1")),
            1,
        )
        send(proc, "notifications/initialized", {})
        tools = send(proc, "tools/list", {}, 2)["tools"]
        require(any(t["name"] == "worker_list" for t in tools), "Missing MCP tool")

    rows = {}
    for profile in ("fresh", "repeat"):
        prefix = f"MCP {profile} "
        start = CLOCK()
        with child([*CLI, "mcp"]) as proc:
            listing(proc)
            rows[prefix + "tools/list ms"] = (CLOCK() - start) * 1000
            rows[prefix + "tools/list MiB"] = rss(proc.pid)
            result = send(proc, "tools/call", dict(name="worker_list", arguments={}), 3)
            rows[prefix + "first call ms"] = (CLOCK() - start) * 1000
            require(not result.get("isError") and result["content"], "MCP tool failed")
            rows[prefix + "first call MiB"] = rss(proc.pid)
    return rows


def history(home):
    from datetime import UTC, datetime
    from dot_bridge.analytics import AnalyticsLedger

    ledger = AnalyticsLedger(home)
    ledger.state_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).isoformat()
    for segment in range(10):
        with (ledger.state_dir / f"analytics.{segment + 1:012d}.jsonl").open("wb") as stream:
            for n in range(2500):
                row = dict(
                    ts=stamp,
                    plane="worker",
                    status="completed",
                    usage_known=True,
                    total_tokens=10,
                    response_digest=str(2500 * segment + n),
                )
                stream.write(json.dumps(row).encode().ljust(3999) + b"\n")
    ledger.ledger_path.touch()


def gateway_server():
    from unittest.mock import Mock, patch

    from provider_harness import Harness
    from test_room_transport import FakeRoom
    from dot_bridge import delegate, ws
    from dot_bridge.analytics import AnalyticsLedger

    h = Harness(Path.cwd(), force_plane="room", max_concurrent=64, rate_limit_per_min=10000)
    ledger = h.bundle.ledger = AnalyticsLedger(h.home)
    h.bundle.delegates = delegate.DelegationManager(FakeRoom(h.home), Mock(), ledger=ledger, max_active=64)

    def room_reply(*args, **kwargs):
        return ws.RoomTurnResult("completed", True, "message", messages=[{"text": "finished"}])

    try:
        with patch.object(delegate, "run_room_turn", room_reply):
            print(h.base, flush=True)
            sys.stdin.buffer.read(1)
    finally:
        h.stop()


def gateway():
    import httpx
    from provider_harness import TOKEN, sse_events

    history(Path.cwd() / "codex")
    rows = {}
    start = CLOCK()
    with child([*PY, HERE, "gateway-server"]) as proc:
        base = proc.stdout.readline().decode().strip()
        with httpx.Client(
            base_url=base, trust_env=False, headers={"Authorization": "Bearer " + TOKEN}, timeout=90
        ) as client:
            client.get("/healthz").raise_for_status()
            rows["gateway ready ms"] = (CLOCK() - start) * 1000
            rows["gateway idle MiB"] = rss(proc.pid)
            used = 0

            def turn(number, barrier):
                body = dict(model="gpt-6.3-astra", input=f"turn {number}", stream=True)
                if barrier:
                    barrier.wait(timeout=60)
                begin = CLOCK()
                with client.stream("POST", "/v1/responses", json=body) as response:
                    response.raise_for_status()
                    chunks = response.iter_bytes()
                    head = next(chunks)
                    first = CLOCK()
                    wire = head + b"".join(chunks)
                    end = CLOCK()
                require(sse_events(wire.decode())[-1]["type"] == "response.completed", "Incomplete gateway turn")
                return (first - begin) * 1000, (end - begin) * 1000

            with ThreadPoolExecutor(50) as pool:
                for count in (1, 8, 50):
                    samples = []
                    wall = cycles = 0
                    for _ in range(max(1, 50 // count)):
                        gate = threading.Barrier(count + 1)
                        pending = [pool.submit(turn, used + i, gate) for i in range(count)]
                        before = cpu_nanoseconds(proc.pid)
                        begin = CLOCK()
                        gate.wait(timeout=60)
                        samples.extend(f.result() for f in pending)
                        wall += CLOCK() - begin
                        cycles += cpu_nanoseconds(proc.pid) - before
                        used += count
                    label = f"gateway {count} "
                    rows[label + "first byte ms"] = statistics.median(x for x, _ in samples)
                    rows[label + "end ms"] = statistics.median(y for _, y in samples)
                    rows[label + "requests/s"] = len(samples) / wall
                    rows[label + "CPU ms/turn"] = dict(cpu_ns=cycles, turns=len(samples))
                while used < 500:
                    count = min(8, 500 - used)
                    list(pool.map(lambda n: turn(n, None), range(used, used + count)))
                    used += count
            rows["gateway after 500 MiB"] = rss(proc.pid)
            ledger = Path.cwd() / "codex" / ".dot_bridge"
            recent = [ledger / "analytics.jsonl", *ledger.glob("analytics.pending-*.jsonl")]
            completed = sum(
                json.loads(line)["status"] == "completed" for path in recent for line in path.read_bytes().splitlines()
            )
            require(completed == used, "Gateway usage records incomplete")
    return rows


def main():
    functions = {"cli": cli, "gateway": gateway, "mcp": mcp}
    if sys.argv[1] == "gateway-server":
        gateway_server()
        return
    try:
        if sys.argv[1] not in functions:
            sys.path.insert(0, str(HERE.parent))
            from speed_compute import compute, copy, timer

            functions.update(compute=compute, copy=copy, timer=timer)
        result = functions[sys.argv[1]]()
        Path("metrics.json").write_text(json.dumps(result), encoding="utf-8")
    except Exception as exc:
        where = traceback.extract_tb(exc.__traceback__)[-1]
        # No command text, local identity, credential or server response enters a report.
        Path("failure.json").write_text(
            json.dumps(dict(type=type(exc).__name__, location=f"{Path(where.filename).name}:{where.lineno}")),
            encoding="utf-8",
        )
        raise


if __name__ == "__main__":
    main()
