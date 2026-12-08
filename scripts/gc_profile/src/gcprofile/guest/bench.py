#!/usr/bin/env python3
"""Benchmark harness for a gc_profile guest runtime, measured like a VPS.

Usage (inside the guest)::

    python3 bench.py [--repeats N] [--quick] [--only a,b,c] [--scratch DIR]
                     [--disk-mib N] [--net-bytes N] [--microbench PATH]

Tests: openssl, python_cpu, compile, memory, disk, network, syscalls. Each
test repeats N times and reports every repeat's raw value plus median, min
and max; a failing test is recorded as ``{"error": ...}`` and the others
still run. CPU steal and iowait over the whole run (and per test) come from
/proc/stat.

Every file is written under a fresh run directory inside ``--scratch``; it
is removed at the end, also on failure or SIGTERM/SIGINT/SIGHUP, and so is
any directory this script created for it. Nothing that existed before is
deleted.

Progress goes to stderr; the last stdout line is ``GCP_RESULT {json}``.
Standard library only. Importing this module has no side effects; the
parsing helpers are pure functions so they can be unit-tested anywhere.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import multiprocessing
import os
import posixpath
import re
import shutil
import signal
import socket
import ssl
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

SCHEMA = 1
KIND = "bench"
VERSION = "1"
RESULT_PREFIX = "GCP_RESULT "
DEFAULT_SCRATCH = "/content/gc_bench"
USER_AGENT = "gc-profile-bench/1"
TEST_NAMES = ("openssl", "python_cpu", "compile", "memory", "disk", "network", "syscalls")
MICROBENCH_SYSCALL_TESTS = ("syscall_getppid", "fork_wait", "fork_exec", "page_fault", "pipe_roundtrip", "cpu_xorshift")
CLOUDFLARE_DOWN_URL = "https://speed.cloudflare.com/__down?bytes={}"
CLOUDFLARE_SOFT_LIMIT = 100_000_000
FSYNC_ITERATIONS = 200


# --------------------------------------------------------------------------
# Generic helpers
# --------------------------------------------------------------------------


class Interrupted(BaseException):
    """Raised from a signal handler so that try/finally cleanup runs."""

    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


def _raise_interrupted(signum, _frame):
    raise Interrupted(signum)


def utc_now():
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def log(message):
    sys.stderr.write(message + "\n")
    sys.stderr.flush()


def describe_exception(exc, limit=300):
    return "{}: {}".format(type(exc).__name__, exc)[:limit]


def tail(text, limit=600):
    if text is None:
        return None
    text = text.strip()
    return text[-limit:] if len(text) > limit else text


def json_safe(value):
    """Recursively make ``value`` JSON-serialisable (NaN/inf become None)."""
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [json_safe(item) for item in sorted(value, key=str)]
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def format_result_line(payload):
    """The single machine-readable stdout line: ``GCP_RESULT {compact json}``."""
    body = json.dumps(json_safe(payload), separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return RESULT_PREFIX + body


def read_text(path, limit=1 << 20):
    try:
        with open(path, "rb") as handle:
            return handle.read(limit).decode("utf-8", "replace")
    except OSError:
        return None


def r4(value):
    return None if value is None else round(float(value), 4)


def percentile(values, pct):
    """Linear-interpolated percentile (numpy's default method); None if empty."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return float(ordered[int(rank)])
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def summarize(values):
    """Raw values plus median / min / max (None-valued entries are ignored)."""
    clean = [float(value) for value in values if value is not None]
    return {
        "values": [r4(value) for value in clean],
        "n": len(clean),
        "median": r4(statistics.median(clean)) if clean else None,
        "min": r4(min(clean)) if clean else None,
        "max": r4(max(clean)) if clean else None,
    }


def _kill_process_group(proc):
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def run(argv, timeout, cwd=None):
    """Run ``argv`` (no shell) in its own session; never raises for failures.

    Returns ``rc`` (None if it could not start or timed out), decoded
    ``stdout``/``stderr``, wall ``seconds`` (perf_counter around the child)
    and ``error``/``timedOut`` where relevant. An exception raised while
    waiting (for example ``Interrupted``) kills the child's process group.
    """
    record = {"argv": [str(part) for part in argv], "rc": None, "stdout": "", "stderr": ""}
    started = time.perf_counter()
    try:
        proc = subprocess.Popen(record["argv"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, cwd=cwd, start_new_session=True)
    except FileNotFoundError:
        record["error"] = "not found"
        return record
    except OSError as exc:
        record["error"] = describe_exception(exc)
        return record
    try:
        out, err = proc.communicate(timeout=timeout)
        record["rc"] = proc.returncode
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        record["timedOut"] = True
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            out, err = b"", b""
    except BaseException:
        _kill_process_group(proc)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        raise
    record["seconds"] = time.perf_counter() - started
    record["stdout"] = (out or b"").decode("utf-8", "replace")
    record["stderr"] = (err or b"").decode("utf-8", "replace")
    return record


def run_failure(record, what):
    """A one-line description of why ``record`` did not succeed."""
    if record.get("error"):
        return "{}: {}".format(what, record["error"])
    if record.get("timedOut"):
        return "{}: timed out".format(what)
    return "{}: exit {}: {}".format(what, record.get("rc"), tail(record.get("stderr") or record.get("stdout"), 300))


# --------------------------------------------------------------------------
# Pure parsers (unit-tested)
# --------------------------------------------------------------------------


PROC_STAT_FIELDS = ("user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal", "guest", "guest_nice")


def parse_proc_stat_cpu(text):
    """The aggregate ``cpu`` line of /proc/stat as a dict of tick counters."""
    for line in (text or "").splitlines():
        if line.startswith("cpu "):
            values = [int(field) for field in line.split()[1:]]
            return dict(zip(PROC_STAT_FIELDS, values))
    return None


def cpu_time_split(before, after):
    """Percentages of CPU time between two /proc/stat samples.

    guest and guest_nice are already included in user and nice, so the
    total is the sum of the first eight fields.
    """
    if not before or not after:
        return None
    keys = PROC_STAT_FIELDS[:8]
    delta = {key: after.get(key, 0) - before.get(key, 0) for key in keys}
    total = sum(delta.values())
    split = {"totalTicks": total}
    if total <= 0:
        split.update(stealPercent=None, iowaitPercent=None, idlePercent=None, userPercent=None, systemPercent=None)
        return split
    split["stealPercent"] = r4(100.0 * delta["steal"] / total)
    split["iowaitPercent"] = r4(100.0 * delta["iowait"] / total)
    split["idlePercent"] = r4(100.0 * delta["idle"] / total)
    split["userPercent"] = r4(100.0 * (delta["user"] + delta["nice"]) / total)
    split["systemPercent"] = r4(100.0 * (delta["system"] + delta["irq"] + delta["softirq"]) / total)
    return split


def parse_openssl_speed(text):
    """Parse the summary table of ``openssl speed``.

    Returns ``{"sizes": [16384], "rows": {"sha256": {16384: 1234567.89}}}``
    with values in openssl's "k" unit (1000 bytes per second). A single run
    labels the columns with a ``type  16384 bytes`` header; with ``-multi``
    the summed rows have no header and the sizes come from the children's
    ``Got: +H:16384 from N`` lines.
    """
    sizes = None
    rows = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if line.startswith("type") and "bytes" in line:
            sizes = [int(size) for size in re.findall(r"(\d+)\s+bytes", line)]
            continue
        header = re.match(r"^Got: \+H:([0-9:]+) from", line)
        if header:
            if sizes is None:
                sizes = [int(size) for size in header.group(1).split(":") if size]
            continue
        if not sizes:
            continue
        tokens = line.split()
        if len(tokens) < len(sizes) + 1:
            continue
        values = tokens[-len(sizes):]
        if not all(re.match(r"^[0-9]+(?:\.[0-9]+)?k$", value) for value in values):
            continue
        name = " ".join(tokens[:-len(sizes)])
        rows[name] = {size: float(value[:-1]) for size, value in zip(sizes, values)}
    return {"sizes": sizes or [], "rows": rows}


def openssl_mb_per_s(text, size=16384):
    """``{algorithm: MB/s}`` for the ``size``-byte column (k/1000 = MB/s)."""
    parsed = parse_openssl_speed(text)
    return {name: columns[size] / 1000.0 for name, columns in parsed["rows"].items() if size in columns}


def parse_microbench(text):
    """``name value unit`` lines of microbench into ``{name: {value, unit}}``."""
    results = {}
    for raw in (text or "").splitlines():
        parts = raw.split()
        if len(parts) != 3:
            continue
        name, value, unit = parts
        try:
            number = float(value)
        except ValueError:
            continue
        if math.isfinite(number):
            results[name] = {"value": number, "unit": unit}
    return results


def parse_dd_bytes(text):
    """Bytes copied according to dd's summary line (for cross-checking)."""
    match = re.search(r"^(\d+) bytes", text or "", re.MULTILINE)
    return int(match.group(1)) if match else None


def scaling_worker_counts(nproc):
    """1, 2, 4, ... up to nproc, always ending with nproc."""
    counts = []
    value = 1
    while value < nproc:
        counts.append(value)
        value *= 2
    counts.append(max(1, nproc))
    return counts


def generate_c_source(functions):
    """A deterministic C file with ``functions`` small loop functions."""
    lines = ["/* generated by gc_profile bench.py: compile-throughput proxy */", "#include <stddef.h>", ""]
    for index in range(functions):
        multiplier = (index * 2654435761) % 1000003 | 1
        lines.extend([
            "unsigned long gc_fn_{}(const unsigned long *v, size_t n) {{".format(index),
            "    unsigned long acc = {}UL;".format(index),
            "    for (size_t j = 0; j < n; j++) {",
            "        acc = acc * {}UL + (v[j] ^ (acc >> {}));".format(multiplier, index % 13 + 1),
            "        if (acc & {}UL) acc ^= v[(j + {}) % n];".format(1 << (index % 16), index % 7),
            "    }",
            "    return acc;",
            "}",
            "",
        ])
    return "\n".join(lines)


def find_mount_fstype(mounts_text, path):
    """Filesystem type of the mount covering ``path`` in a /proc/mounts text."""
    path = posixpath.normpath(path)
    best, best_len = None, -1
    for raw in (mounts_text or "").splitlines():
        fields = raw.split()
        if len(fields) < 3:
            continue
        point = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), fields[1])
        if point == "/" or path == point or path.startswith(point.rstrip("/") + "/"):
            if len(point) >= best_len:
                best, best_len = {"mountPoint": point, "fstype": fields[2], "source": fields[0]}, len(point)
    return best


# --------------------------------------------------------------------------
# Fixed Python workloads
# --------------------------------------------------------------------------

FIXED_BUFFER = bytes(range(256)) * 4  # 1 KiB, deterministic


def sha256_chain(rounds):
    digest = b"gc_profile"
    for _ in range(rounds):
        digest = hashlib.sha256(digest + FIXED_BUFFER).digest()
    return digest


def integer_loop(iterations):
    state = 1
    acc = 0
    for _ in range(iterations):
        state = (state * 6364136223846793005 + 1442695040888963407) & 0xFFFFFFFFFFFFFFFF
        acc ^= state >> 33
    return acc


def fixed_work_unit(sha_rounds, int_iterations):
    return sha256_chain(sha_rounds), integer_loop(int_iterations)


def _scaling_worker(ready, results, start, sha_rounds, int_iterations):
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    ready.put(os.getpid())
    start.wait()
    began = time.perf_counter()
    fixed_work_unit(sha_rounds, int_iterations)
    results.put(time.perf_counter() - began)


def run_scaling(workers, sha_rounds, int_iterations, timeout=900.0):
    """Run ``workers`` processes of one fixed work unit each, started together."""
    methods = multiprocessing.get_all_start_methods()
    context = multiprocessing.get_context("fork" if "fork" in methods else None)
    ready, results, start = context.Queue(), context.Queue(), context.Event()
    processes = [context.Process(target=_scaling_worker, args=(ready, results, start, sha_rounds, int_iterations),
                                 daemon=True) for _ in range(workers)]
    try:
        for process in processes:
            process.start()
        for _ in processes:
            ready.get(timeout=120)
        began = time.perf_counter()
        start.set()
        worker_seconds = [results.get(timeout=timeout) for _ in processes]
        wall = time.perf_counter() - began
        for process in processes:
            process.join(timeout=30)
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
    return {"workers": workers, "wallSeconds": wall, "unitsPerSecond": workers / wall,
            "workerSeconds": [r4(value) for value in worker_seconds]}


# --------------------------------------------------------------------------
# Context shared by the tests
# --------------------------------------------------------------------------


class BenchContext(object):
    def __init__(self, args, run_dir, nproc, microbench_source):
        self.args = args
        self.quick = args.quick
        self.repeats = args.repeats
        self.run_dir = run_dir
        self.nproc = nproc
        self.microbench_source = microbench_source
        self._microbench = None

    def path(self, name):
        return os.path.join(self.run_dir, name)

    def compiler(self):
        for name in ("cc", "gcc", "clang"):
            found = shutil.which(name)
            if found:
                return found
        return None

    def microbench(self):
        """Compile microbench.c and run it ``repeats`` times, once per process."""
        if self._microbench is not None:
            return self._microbench
        state = {"source": self.microbench_source, "scale": 0.1 if self.quick else 1.0,
                 "compileSeconds": [], "runs": [], "runSeconds": []}
        self._microbench = state
        compiler = self.compiler()
        state["compiler"] = compiler
        if compiler is None:
            state["error"] = "no C compiler (cc, gcc, clang) on PATH"
            return state
        if not os.path.isfile(self.microbench_source):
            state["error"] = "microbench.c not found at {}".format(self.microbench_source)
            return state
        binary = self.path("microbench")
        for attempt in range(self.repeats):
            record = run([compiler, "-O2", "-o", binary, self.microbench_source], timeout=300)
            if record.get("rc") != 0:
                state["error"] = run_failure(record, "compile microbench.c")
                return state
            state["compileSeconds"].append(record["seconds"])
        if not os.path.exists(binary):
            state["error"] = "compiler produced no binary"
            return state
        for attempt in range(self.repeats):
            log("bench: microbench run {}/{} (scale {})".format(attempt + 1, self.repeats, state["scale"]))
            record = run([binary, str(state["scale"])], timeout=900)
            parsed = parse_microbench(record.get("stdout"))
            if record.get("rc") != 0 and not parsed:
                state["error"] = run_failure(record, "run microbench")
                return state
            notes = [line for line in (record.get("stderr") or "").splitlines()
                     if line.strip() and not line.startswith("microbench: scale")]
            if record.get("rc") != 0 or notes:
                state.setdefault("warnings", []).append(tail(" | ".join(notes) or record.get("stderr"), 400))
            state["runs"].append(parsed)
            state["runSeconds"].append(record["seconds"])
        return state

    def microbench_metric(self, name):
        state = self.microbench()
        values = [run_result[name]["value"] for run_result in state["runs"] if name in run_result]
        units = {run_result[name]["unit"] for run_result in state["runs"] if name in run_result}
        if not values:
            return {"error": state.get("error") or "{} not reported by microbench".format(name)}
        summary = summarize(values)
        summary["unit"] = sorted(units)[0] if units else None
        return summary


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------


def bench_openssl(ctx):
    exe = shutil.which("openssl")
    if exe is None:
        raise RuntimeError("openssl not found on PATH")
    version = run([exe, "version"], timeout=20)
    seconds = 1 if ctx.quick else 3
    result = {"version": (version.get("stdout") or "").strip() or None, "secondsPerRun": seconds,
              "unit": "MB/s", "bytes": 16384}
    algorithms = (("sha256", ["sha256"]), ("aes-256-gcm", ["-evp", "aes-256-gcm"]))
    modes = [("single", 1)]
    if ctx.nproc > 1:
        modes.append(("multi", ctx.nproc))
    cpuinfo_line = None
    for label, algorithm_args in algorithms:
        entry = {}
        for mode, processes in modes:
            values, errors, rows = [], [], None
            for _ in range(ctx.repeats):
                argv = [exe, "speed", "-seconds", str(seconds), "-bytes", "16384"]
                if processes > 1:
                    argv += ["-multi", str(processes)]
                record = run(argv + algorithm_args, timeout=seconds * 4 + 120)
                parsed = openssl_mb_per_s(record.get("stdout"))
                if record.get("rc") != 0 or not parsed:
                    errors.append(run_failure(record, "openssl speed"))
                    continue
                rows = sorted(parsed)
                values.append(parsed[rows[0]])
                match = re.search(r"^CPUINFO:.*$", record.get("stdout", ""), re.MULTILINE)
                if match:
                    cpuinfo_line = match.group(0)[:300]
            summary = summarize(values)
            summary["processes"] = processes
            summary["row"] = rows[0] if rows else None
            if errors:
                summary["errors"] = errors[:3]
            entry[mode] = summary
        if "multi" in entry and entry["single"]["median"] and entry["multi"]["median"]:
            entry["multiSpeedup"] = r4(entry["multi"]["median"] / entry["single"]["median"])
        result[label] = entry
    result["cpuinfo"] = cpuinfo_line
    return result


def bench_python_cpu(ctx):
    divisor = 4 if ctx.quick else 1
    sha_rounds, int_iterations = 100_000 // divisor, 2_000_000 // divisor
    # One scaling work unit: roughly 0.5-1 s of one core when not quick.
    unit_sha, unit_int = 100_000 // divisor, 3_000_000 // divisor
    sha_rates, int_rates = [], []
    for _ in range(ctx.repeats):
        began = time.perf_counter_ns()
        sha256_chain(sha_rounds)
        sha_rates.append(sha_rounds / ((time.perf_counter_ns() - began) / 1e9))
        began = time.perf_counter_ns()
        integer_loop(int_iterations)
        int_rates.append(int_iterations / ((time.perf_counter_ns() - began) / 1e9))
    single = {
        "sha256Chain": dict(summarize(sha_rates), unit="hashes/s", rounds=sha_rounds, bufferBytes=len(FIXED_BUFFER)),
        "integerLoop": dict(summarize(int_rates), unit="iterations/s", iterations=int_iterations),
    }
    scaling = []
    baseline = None
    for workers in scaling_worker_counts(ctx.nproc):
        log("bench: python_cpu scaling with {} worker(s)".format(workers))
        rates, walls = [], []
        for _ in range(ctx.repeats):
            outcome = run_scaling(workers, unit_sha, unit_int)
            rates.append(outcome["unitsPerSecond"])
            walls.append(outcome["wallSeconds"])
        entry = {"workers": workers, "unitsPerSecond": summarize(rates), "wallSeconds": summarize(walls)}
        median_rate = entry["unitsPerSecond"]["median"]
        if workers == 1:
            baseline = median_rate
        if baseline:
            entry["speedup"] = r4(median_rate / baseline)
            entry["efficiency"] = r4(median_rate / (workers * baseline))
        scaling.append(entry)
    return {
        "singleThread": single,
        "scaling": scaling,
        "workUnit": {"sha256Rounds": unit_sha, "integerIterations": unit_int},
        "python": sys.version.split()[0],
    }


def bench_compile(ctx):
    state = ctx.microbench()
    result = {"compiler": state.get("compiler"), "microbenchScale": state.get("scale")}
    if state.get("compiler"):
        version = run([state["compiler"], "--version"], timeout=20)
        result["compilerVersion"] = (version.get("stdout") or "").strip().splitlines()[0] if version.get("stdout") else None
    if state.get("compileSeconds"):
        result["microbenchCompileSeconds"] = summarize(state["compileSeconds"])
    if state.get("runs"):
        names = sorted({name for run_result in state["runs"] for name in run_result})
        result["microbench"] = {name: ctx.microbench_metric(name) for name in names}
        result["microbenchRunSeconds"] = summarize(state["runSeconds"])
    if state.get("warnings"):
        result["microbenchWarnings"] = state["warnings"][:3]
    if state.get("error"):
        result["microbenchError"] = state["error"]
    if state.get("compiler") is None:
        raise RuntimeError(state.get("error") or "no C compiler")

    functions = 500 if ctx.quick else 2000
    source = ctx.path("generated.c")
    obj = ctx.path("generated.o")
    with open(source, "w") as handle:
        handle.write(generate_c_source(functions))
    rates, seconds, errors = [], [], []
    for _ in range(ctx.repeats):
        record = run([state["compiler"], "-O2", "-c", source, "-o", obj], timeout=600)
        if record.get("rc") != 0:
            errors.append(run_failure(record, "compile generated.c"))
            continue
        seconds.append(record["seconds"])
        rates.append(functions / record["seconds"])
        os.unlink(obj)
    result["generated"] = {"functions": functions, "functionsPerSecond": summarize(rates),
                           "seconds": summarize(seconds)}
    if errors:
        result["generated"]["errors"] = errors[:3]
    os.unlink(source)
    return result


def bench_memory(ctx):
    result = {
        "memcpyBandwidth": ctx.microbench_metric("memcpy_bandwidth"),
        "memLatency": ctx.microbench_metric("mem_latency"),
    }
    size = (64 if ctx.quick else 256) << 20
    source = bytearray(b"\xa5") * size  # repeated doubling copies: every page touched
    target = bytearray(size)
    view = memoryview(target)
    rates = []
    try:
        for _ in range(ctx.repeats):
            began = time.perf_counter_ns()
            view[:] = source
            elapsed = (time.perf_counter_ns() - began) / 1e9
            rates.append(size / elapsed / 1e9)
    finally:
        view.release()
        del source, target
    result["pythonBytearrayCopy"] = dict(summarize(rates), unit="GB/s", bytes=size)
    return result


def _drop_page_cache(path):
    """Evict ``path`` from the page cache: drop_caches as root, else fadvise."""
    record = {}
    try:
        os.sync()
    except (AttributeError, OSError):
        pass
    try:
        with open("/proc/sys/vm/drop_caches", "w") as handle:
            handle.write("3\n")
        record.update(ok=True, method="drop_caches")
        return record
    except OSError as exc:
        record["dropCachesError"] = describe_exception(exc, 120)
    fadvise = getattr(os, "posix_fadvise", None)
    if fadvise is not None:
        try:
            fd = os.open(path, os.O_RDONLY)
            try:
                os.fsync(fd)
                fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            finally:
                os.close(fd)
            record.update(ok=True, method="fadvise_dontneed")
            return record
        except OSError as exc:
            record["fadviseError"] = describe_exception(exc, 120)
    record["ok"] = False
    return record


def _dd(argv_base, flag, timeout):
    """Run dd with ``flag`` (e.g. oflag=direct); retry without it on failure."""
    record = run(argv_base + [flag], timeout=timeout)
    if record.get("rc") == 0:
        return record, "direct"
    first_failure = run_failure(record, " ".join(argv_base[:1] + [flag]))
    record = run(argv_base, timeout=timeout)
    record["directFailure"] = first_failure
    return record, "buffered"


def bench_disk(ctx):
    mib = ctx.args.disk_mib
    size = mib << 20
    mounts_text = read_text("/proc/self/mounts")
    result = {"scratch": ctx.run_dir, "mib": mib, "filesystem": find_mount_fstype(mounts_text, ctx.run_dir)}
    usage = shutil.disk_usage(ctx.run_dir)
    result["freeBytesBefore"] = usage.free
    if usage.free < size + (64 << 20):
        raise RuntimeError("not enough free space for {} MiB at {} ({} bytes free)".format(mib, ctx.run_dir, usage.free))
    if shutil.which("dd") is None:
        raise RuntimeError("dd not found on PATH")
    timeout = max(180.0, mib * 0.25)
    path = ctx.path("disk.bin")
    write_rates, read_rates, write_modes, read_modes, drops, errors = [], [], [], [], [], []
    for attempt in range(ctx.repeats):
        log("bench: disk repeat {}/{}".format(attempt + 1, ctx.repeats))
        try:
            record, mode = _dd(["dd", "if=/dev/zero", "of=" + path, "bs=1M", "count={}".format(mib), "conv=fsync"],
                               "oflag=direct", timeout)
            if record.get("rc") != 0:
                errors.append(run_failure(record, "dd write"))
                continue
            written = os.path.getsize(path)
            if written != size:
                errors.append("dd wrote {} bytes, expected {}".format(written, size))
                continue
            write_rates.append(size / record["seconds"] / 1e6)
            write_modes.append(mode if mode == "buffered" else "direct+fsync")
            if mode == "buffered" and attempt == 0:
                result["writeDirectFailure"] = record.get("directFailure")
            drops.append(_drop_page_cache(path))
            record, mode = _dd(["dd", "if=" + path, "of=/dev/null", "bs=1M"], "iflag=direct", timeout)
            if record.get("rc") != 0:
                errors.append(run_failure(record, "dd read"))
                continue
            copied = parse_dd_bytes(record.get("stderr"))
            if copied is not None and copied != size:
                errors.append("dd read {} bytes, expected {}".format(copied, size))
                continue
            read_rates.append(size / record["seconds"] / 1e6)
            read_modes.append(mode)
            if mode == "buffered" and attempt == 0:
                result["readDirectFailure"] = record.get("directFailure")
        finally:
            if os.path.exists(path):
                os.unlink(path)
    result["seqWrite"] = dict(summarize(write_rates), unit="MB/s", modes=sorted(set(write_modes)))
    result["seqRead"] = dict(summarize(read_rates), unit="MB/s", modes=sorted(set(read_modes)))
    result["cacheDrop"] = drops[0] if drops else None
    if drops and not all(item.get("ok") for item in drops):
        result["cacheDropNote"] = "page cache could not always be dropped; buffered reads may be cached"

    fsync_path = ctx.path("fsync.bin")
    block = b"\x5a" * 4096
    p50s, p95s, p99s, per_repeat = [], [], [], []
    for _ in range(ctx.repeats):
        latencies = []
        fd = os.open(fsync_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            for _ in range(FSYNC_ITERATIONS):
                began = time.perf_counter_ns()
                os.write(fd, block)
                os.fsync(fd)
                latencies.append((time.perf_counter_ns() - began) / 1e6)
        finally:
            os.close(fd)
            os.unlink(fsync_path)
        stats = {"p50": r4(percentile(latencies, 50)), "p95": r4(percentile(latencies, 95)),
                 "p99": r4(percentile(latencies, 99)), "max": r4(max(latencies)),
                 "mean": r4(statistics.mean(latencies))}
        per_repeat.append(stats)
        p50s.append(stats["p50"])
        p95s.append(stats["p95"])
        p99s.append(stats["p99"])
    result["fsync4k"] = {"iterations": FSYNC_ITERATIONS, "unit": "ms", "repeats": per_repeat,
                         "p50": summarize(p50s), "p95": summarize(p95s), "p99": summarize(p99s)}
    if errors:
        result["errors"] = errors[:5]
    return result


def http_download(url, timeout=60.0, max_seconds=180.0):
    """Download ``url`` into memory chunks and discard them; timing in seconds."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"})
    record = {"url": url}
    began = time.perf_counter()
    first_byte = None
    total = 0
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            record["status"] = response.status
            while True:
                chunk = response.read(1 << 20)
                if first_byte is None:
                    first_byte = time.perf_counter()
                if not chunk:
                    break
                total += len(chunk)
                if time.perf_counter() - began > max_seconds:
                    record["truncated"] = True
                    break
    except urllib.error.HTTPError as exc:
        record["status"] = exc.code
        record["error"] = "HTTP {}".format(exc.code)
        return record
    except Exception as exc:
        record["error"] = describe_exception(exc)
        return record
    ended = time.perf_counter()
    record["bytes"] = total
    record["seconds"] = ended - began
    record["ttfbMs"] = (first_byte - began) * 1000.0 if first_byte else None
    record["mbps"] = total * 8 / (ended - began) / 1e6 if ended > began else None
    if first_byte and ended > first_byte:
        record["transferMbps"] = total * 8 / (ended - first_byte) / 1e6
    return record


def tls_handshake_latency(host, port=443, tries=5, timeout=10.0):
    """Median TCP connect and TLS handshake times in ms (one DNS lookup)."""
    record = {"host": host, "port": port}
    try:
        try:
            infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
        except socket.gaierror:
            infos = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except OSError as exc:
        record["error"] = describe_exception(exc)
        return record
    family, socktype, proto, _, address = infos[0]
    record["address"] = address[0]
    context = ssl.create_default_context()
    tcp, tls, total, errors = [], [], [], []
    for _ in range(tries):
        sock = socket.socket(family, socktype, proto)
        sock.settimeout(timeout)
        try:
            began = time.perf_counter()
            sock.connect(address)
            connected = time.perf_counter()
            wrapped = context.wrap_socket(sock, server_hostname=host)
            done = time.perf_counter()
            wrapped.close()
            tcp.append((connected - began) * 1000.0)
            tls.append((done - connected) * 1000.0)
            total.append((done - began) * 1000.0)
        except (OSError, ssl.SSLError) as exc:
            errors.append(describe_exception(exc, 160))
        finally:
            sock.close()
    record["tcpConnectMs"] = summarize(tcp)
    record["tlsHandshakeMs"] = summarize(tls)
    record["totalMs"] = summarize(total)
    if errors:
        record["errors"] = errors[:3]
    return record


def bench_network(ctx):
    size = ctx.args.net_bytes
    url = CLOUDFLARE_DOWN_URL.format(size)
    result = {"url": url, "bytes": size}
    if size > CLOUDFLARE_SOFT_LIMIT:
        result["note"] = "speed.cloudflare.com may answer 403 for more than 100 MB"
    downloads, rates, transfer_rates, ttfb = [], [], [], []
    for attempt in range(ctx.repeats):
        log("bench: download {}/{} ({} bytes)".format(attempt + 1, ctx.repeats, size))
        record = http_download(url)
        downloads.append({key: (r4(value) if isinstance(value, float) else value)
                          for key, value in record.items() if key != "url"})
        if record.get("error"):
            continue
        if record.get("bytes") != size:
            downloads[-1]["error"] = "short download: {} of {} bytes".format(record.get("bytes"), size)
            continue
        rates.append(record["mbps"])
        if record.get("transferMbps"):
            transfer_rates.append(record["transferMbps"])
        if record.get("ttfbMs") is not None:
            ttfb.append(record["ttfbMs"])
    result["downloadMbps"] = summarize(rates)
    result["transferOnlyMbps"] = summarize(transfer_rates)
    result["ttfbMs"] = summarize(ttfb)
    result["downloads"] = downloads
    result["tls"] = [tls_handshake_latency(host) for host in ("www.google.com", "speed.cloudflare.com")]
    if not rates:
        result["error"] = "every download failed"
    return result


def bench_syscalls(ctx):
    result = {name: ctx.microbench_metric(name) for name in MICROBENCH_SYSCALL_TESTS}
    if all("error" in value for value in result.values()):
        raise RuntimeError(ctx.microbench().get("error") or "microbench reported no syscall results")
    return result


TESTS = {
    "openssl": bench_openssl,
    "python_cpu": bench_python_cpu,
    "compile": bench_compile,
    "memory": bench_memory,
    "disk": bench_disk,
    "network": bench_network,
    "syscalls": bench_syscalls,
}


# --------------------------------------------------------------------------
# Scratch directory handling
# --------------------------------------------------------------------------


def prepare_scratch(requested, allow_fallback):
    """Create ``requested`` (remembering what we created) and a fresh run dir."""
    attempts = [requested]
    if allow_fallback:
        attempts.append(os.path.join(tempfile.gettempdir(), "gc_bench"))
    errors = []
    for candidate in attempts:
        candidate = os.path.abspath(candidate)
        created = []
        probe = candidate
        while not os.path.exists(probe):
            created.append(probe)
            parent = os.path.dirname(probe)
            if parent == probe:
                break
            probe = parent
        try:
            os.makedirs(candidate, mode=0o700, exist_ok=True)
            run_dir = tempfile.mkdtemp(prefix="run-", dir=candidate)
        except OSError as exc:
            errors.append("{}: {}".format(candidate, describe_exception(exc)))
            for path in created:  # deepest first; only empty dirs we made
                try:
                    os.rmdir(path)
                except OSError:
                    pass
            continue
        return {"requested": requested, "root": candidate, "runDir": run_dir,
                "createdDirs": created, "fallbackErrors": errors}
    raise OSError("cannot create a scratch directory: " + "; ".join(errors))


def cleanup_scratch(scratch):
    """Remove the run dir and every (now empty) directory we created for it."""
    record = {}
    run_dir = scratch["runDir"]

    def _make_writable_and_retry(function, path, _error):
        try:
            os.chmod(os.path.dirname(path), 0o700)
        except OSError:
            pass
        try:
            if function in (os.unlink, os.remove, os.rmdir):
                function(path)
            elif os.path.isdir(path) and not os.path.islink(path):
                os.chmod(path, 0o700)
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass

    if sys.version_info >= (3, 12):
        shutil.rmtree(run_dir, onexc=_make_writable_and_retry)
    else:
        shutil.rmtree(run_dir, onerror=_make_writable_and_retry)
    record["runDirRemoved"] = not os.path.exists(run_dir)
    removed = []
    for path in scratch["createdDirs"]:
        try:
            os.rmdir(path)
            removed.append(path)
        except OSError:
            break
    record["createdDirsRemoved"] = removed
    record["leftover"] = [path for path in [run_dir] + scratch["createdDirs"] if os.path.exists(path)]
    return record


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def parse_args(argv):
    parser = argparse.ArgumentParser(description="gc_profile guest benchmark harness")
    parser.add_argument("--repeats", type=int, default=3, help="repeats per test (default 3)")
    parser.add_argument("--quick", action="store_true", help="smaller sizes, about one minute in total")
    parser.add_argument("--only", default="", help="comma-separated subset of: " + ",".join(TEST_NAMES))
    parser.add_argument("--scratch", default=None, help="scratch directory (default {})".format(DEFAULT_SCRATCH))
    parser.add_argument("--disk-mib", type=int, default=None, help="disk test file size in MiB (default 1024, quick 128)")
    parser.add_argument("--net-bytes", type=int, default=None,
                        help="download size in bytes (default 50000000, quick 10000000)")
    parser.add_argument("--microbench", default=None, help="path of microbench.c (default: next to this script)")
    args = parser.parse_args(argv)
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")
    args.only = [name.strip() for name in args.only.split(",") if name.strip()]
    unknown = [name for name in args.only if name not in TEST_NAMES]
    if unknown:
        parser.error("unknown test(s): {}".format(", ".join(unknown)))
    if args.disk_mib is None:
        args.disk_mib = 128 if args.quick else 1024
    if args.net_bytes is None:
        args.net_bytes = 10_000_000 if args.quick else 50_000_000
    if args.disk_mib < 1 or args.net_bytes < 1:
        parser.error("--disk-mib and --net-bytes must be positive")
    args.scratch_is_default = args.scratch is None
    if args.scratch is None:
        args.scratch = DEFAULT_SCRATCH
    if args.microbench is None:
        args.microbench = os.path.join(os.path.dirname(os.path.abspath(__file__)), "microbench.c")
    return args


def _loadavg():
    try:
        return [round(value, 2) for value in os.getloadavg()]
    except (AttributeError, OSError):
        return None


def _install_signal_handlers(handler):
    previous = {}
    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is not None:
            previous[signum] = signal.signal(signum, handler)
    return previous


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    selected = [name for name in TEST_NAMES if not args.only or name in args.only]
    nproc = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    started = time.monotonic()
    result = {
        "schema": SCHEMA, "kind": KIND, "version": VERSION, "quick": bool(args.quick),
        "repeats": args.repeats, "nproc": nproc, "cpuCount": os.cpu_count(), "startedAt": utc_now(),
        "args": {"only": args.only, "diskMib": args.disk_mib, "netBytes": args.net_bytes, "scratch": args.scratch},
        "tests": {},
    }
    exit_code = 0
    scratch = None
    stat_before = parse_proc_stat_cpu(read_text("/proc/stat"))
    load_before = _loadavg()
    _install_signal_handlers(_raise_interrupted)
    current = None
    try:
        scratch = prepare_scratch(args.scratch, allow_fallback=args.scratch_is_default)
        result["scratch"] = {key: scratch[key] for key in ("requested", "root", "runDir")}
        if scratch["fallbackErrors"]:
            result["scratch"]["fallbackErrors"] = scratch["fallbackErrors"]
        ctx = BenchContext(args, scratch["runDir"], nproc, args.microbench)
        for name in selected:
            current = name
            log("bench: {} ...".format(name))
            test_stat_before = parse_proc_stat_cpu(read_text("/proc/stat"))
            began = time.monotonic()
            try:
                entry = TESTS[name](ctx)
            except Exception as exc:
                entry = {"error": describe_exception(exc)}
            entry["wallSeconds"] = round(time.monotonic() - began, 3)
            entry["cpuTime"] = cpu_time_split(test_stat_before, parse_proc_stat_cpu(read_text("/proc/stat")))
            result["tests"][name] = entry
            current = None
    except Interrupted as exc:
        signame = signal.Signals(exc.signum).name if hasattr(signal, "Signals") else str(exc.signum)
        log("bench: interrupted by {}".format(signame))
        result["interrupted"] = signame
        if current:
            result["tests"][current] = {"error": "interrupted by {}".format(signame)}
        exit_code = 128 + exc.signum
    except OSError as exc:
        result["error"] = describe_exception(exc)
    finally:
        _install_signal_handlers(signal.SIG_IGN)
        if scratch is not None:
            try:
                result["cleanup"] = cleanup_scratch(scratch)
            except Exception as exc:
                result["cleanup"] = {"error": describe_exception(exc)}
        _install_signal_handlers(signal.SIG_DFL)
    result["steal"] = cpu_time_split(stat_before, parse_proc_stat_cpu(read_text("/proc/stat")))
    result["loadavg"] = {"before": load_before, "after": _loadavg()}
    result["finishedAt"] = utc_now()
    result["durationSeconds"] = round(time.monotonic() - started, 3)
    failed = [name for name, entry in result["tests"].items() if "error" in entry]
    log("bench: done in {:.1f}s; failed tests: {}; steal {}%".format(
        result["durationSeconds"], ", ".join(failed) or "none", (result["steal"] or {}).get("stealPercent")))
    sys.stdout.write(format_result_line(result) + "\n")
    sys.stdout.flush()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
