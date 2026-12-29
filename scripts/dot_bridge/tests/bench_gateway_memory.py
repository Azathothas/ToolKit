# SPDX-License-Identifier: 0BSD
"""Measure mixed local gateway turns on Linux. Use a fresh output directory for each run.

Use python -P with the selected revision's src and tests on PYTHONPATH. Supply the output
directory as the sole argument. The stand-in runs in the gateway child. Its counters and
allocation sites appear in the samples. The HTTP clients run in the parent.
"""

import argparse
import collections
from collections.abc import Mapping
import concurrent.futures
import contextlib
import ctypes
import gc
import json
import multiprocessing
import os
import tempfile
import threading
import pathlib
import time
import tracemalloc
import uuid

import httpx
import psutil
import pytest
from test_pool_recovery import Client, Gateway, PATH, TOKEN, sse_events
from dot_bridge import catalog, replay
from dot_bridge.http_server import HttpGatewayConfig

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("output", type=pathlib.Path)
parser.add_argument("--active-seconds", type=int, default=900)
parser.add_argument("--idle-seconds", type=int, default=600)
args = parser.parse_args()
if args.active_seconds < 2 or args.idle_seconds < 0:
    parser.error("Allow at least two active seconds and a nonnegative idle interval.")
out = args.output.resolve()
out.mkdir(exist_ok=True, parents=True)
for variable, folder in (("HOME", "home"), ("CODEX_HOME", "codex"), ("TMPDIR", "tmp")):
    target = out / folder
    target.mkdir(exist_ok=True)
    os.environ[variable] = str(target)
tempfile.tempdir = str(out / "tmp")


def sample(h, label, count):
    process = psutil.Process()
    gc.collect()
    objects = collections.Counter(type(obj).__module__ + "." + type(obj).__qualname__ for obj in gc.get_objects())
    maps = {}

    def sizes(label, obj):
        for name, value in vars(obj).items():
            if isinstance(value, (Mapping, list, set, tuple, collections.deque)):
                maps[label + "." + name] = len(value)

    state = h.server.state
    for name in ("limiter", "preauth_limiter", "bridge", "catalog", "history", "limit_waits", "files"):
        if (obj := getattr(state, name, None)) is not None:
            sizes(name, obj)
    for idx, pool in enumerate(h.pools):
        sizes("pool" + str(idx), pool)
    for name, obj in [
        ("state", state),
        ("catalog_module", catalog),
        ("replay", replay),
        ("standin", h.service),
        ("asb", h.asb),
    ]:
        sizes(name, obj)
    from dot_bridge import documents

    sizes("documents", documents)
    for obj in gc.get_objects():
        if type(obj).__name__ == "BindingStore":
            for n in ("_bindings", "_evicted", "_prefix", "_responses"):
                maps[n] = maps.get(n, 0) + len(getattr(obj, n, ()))
    import sqlite3

    tables = collections.Counter()
    disk = collections.defaultdict(lambda: [0, 0])
    for p in (out / "data").rglob("*"):
        try:
            size = p.stat().st_size
        except FileNotFoundError:
            continue
        if not p.is_file():
            continue
        k = str(p.parent.relative_to(out / "data")) + ":" + p.suffix
        disk[k][0] += 1
        disk[k][1] += size
        if p.suffix == ".sqlite3":
            with contextlib.closing(sqlite3.connect(p.as_uri() + "?mode=ro", uri=True)) as db:
                for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'"):
                    tables[name] += db.execute('SELECT count(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0]
    heap, peak = tracemalloc.get_traced_memory()
    sample = dict(
        label=label,
        count=count,
        rss=process.memory_info().rss,
        heap=heap,
        peak=peak,
        threads=process.num_threads(),
        python_threads=collections.Counter(t.name.split("-")[0] for t in threading.enumerate()),
        trace_overhead=tracemalloc.get_tracemalloc_memory(),
        fds=process.num_fds(),
        regular_files=len(process.open_files()),
        objects=objects,
        maps=maps,
        disk=disk,
        tables=tables,
        t=time.time(),
    )
    tracemalloc.take_snapshot().dump(str(out / (label + ".trace")))
    with (out / "samples.jsonl").open("a") as f:
        print(json.dumps(sample), file=f)
    print(label, count, sample["rss"], heap, flush=True)


def server(pipe):
    class ResultCounts(list):
        def append(self, item):
            pass

    with pytest.MonkeyPatch.context() as mp:
        h = Gateway(out / "data", mp)
        h.stop()
        h.config.update(max_concurrent=20, rate_limit_per_min=20000, max_body_bytes=16 * 1024 * 1024)
        if "pool_slots" in HttpGatewayConfig.__dataclass_fields__:
            h.config["pool_slots"] = 10
        h.start()
        h.service.taken = ResultCounts()
        tracemalloc.start()
        try:
            sample(h, "start", 0)
            pipe.send(h.base)
            while True:
                command = pipe.recv()
                if command is None:
                    break
                sample(h, *command)
                if command[0].startswith("idle") and hasattr(ctypes.CDLL(None), "malloc_trim"):
                    ctypes.CDLL(None).malloc_trim(0)
                    sample(h, "after_trim", command[1])
                pipe.send(True)
        finally:
            tracemalloc.stop()
            h.stop()


def main():
    if (out / "samples.jsonl").exists():
        raise SystemExit("Samples already exist. Supply a fresh output directory.")
    parent, child = multiprocessing.Pipe()
    proc = multiprocessing.get_context("spawn").Process(target=server, args=(child,))
    proc.start()
    child.close()
    clients = {}
    outcomes = collections.Counter()

    def request(i, wave):
        short = i < 14
        # Renew long conversations before client replay itself exceeds the configured body budget.
        number = 100 + wave * 20 + i if short else 20 + i + (wave // 24) * 100000
        c = clients.get(i)
        if c is None or c.number != number:
            c = clients[i] = Client(None, number % 900, stream=(i % 2 == 0))
            c.number = number
            for name, value in list(c.headers.items()):
                try:
                    uuid.UUID(value)
                except (ValueError, TypeError):
                    continue
                c.headers[name] = str(uuid.uuid5(uuid.NAMESPACE_OID, str(number) + value))
        c.padding = "x" * (5 * 1024 * 1024) if i < 3 else ""
        c.say()
        entries = collections.Counter()
        try:
            with httpx.Client(
                base_url=base, headers={"Authorization": "Bearer " + TOKEN}, trust_env=False, timeout=20
            ) as http:
                for phase in range(2):
                    if i == 12 and phase == 0:
                        with http.stream("POST", PATH, headers=c.headers, json=c.body) as r:
                            next(r.iter_bytes(), None)
                        entries["cut-" + str(r.status_code)] += 1
                        break
                    r = http.post(PATH, headers=c.headers, json=c.body)
                    if r.status_code != 200:
                        entries[str(r.status_code) + "-" + str(r.json().get("error", {}).get("code"))] += 1
                        break
                    resp = sse_events(r.text)[-1].get("response", {}) if c.body["stream"] else r.json()
                    if "output" not in resp or c.take(resp) != (phase == 0):
                        entries["unexpected-terminal"] += 1
                        break
                    entries["tool" if phase == 0 else "done"] += 1
        except httpx.TransportError as exc:
            entries[type(exc).__name__] += 1
        return entries

    try:
        base = parent.recv()
        wave = 0
        for period in range(2):
            start = time.monotonic()
            next_sample = 150
            with concurrent.futures.ThreadPoolExecutor(20) as pool:
                while time.monotonic() - start < args.active_seconds / 2 and sum(outcomes.values()) < 132000:
                    for result in pool.map(lambda i: request(i, wave), range(20)):
                        outcomes.update(result)
                    wave += 1
                    if time.monotonic() - start >= next_sample:
                        parent.send((f"p{period}-{next_sample}", sum(outcomes.values())))
                        parent.recv()
                        next_sample += 150
                    print("wave", wave, json.dumps(outcomes), flush=True)
            parent.send(("loaded" + str(period), sum(outcomes.values())))
            parent.recv()
            if period == 0:
                time.sleep(args.idle_seconds)
                parent.send((f"idle{args.idle_seconds}", sum(outcomes.values())))
                parent.recv()
    finally:
        if proc.is_alive():
            with contextlib.suppress(OSError):
                parent.send(None)
        # Closing a pool hands its workers over and may need several registry writes per worker.
        proc.join(180)
        if proc.is_alive():
            proc.kill()
            proc.join()
        parent.close()
    if proc.exitcode:
        raise RuntimeError("child exit " + str(proc.exitcode))


if __name__ == "__main__":
    main()
