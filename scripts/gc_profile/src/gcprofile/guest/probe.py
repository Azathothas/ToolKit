#!/usr/bin/env python3
"""Read-mostly host inventory of a gc_profile guest runtime.

Usage (inside the guest, normally as root with cwd /content)::

    python3 probe.py [--only a,b] [--skip a,b]

Progress and a short human summary go to stderr. The last line on stdout is
``GCP_RESULT {json}`` with one compact JSON object. Every section is
independent: a section that fails is recorded as ``{"error": "..."}`` and the
script still exits 0.

Constraints: standard library only, Python >= 3.8, no package installs, no
large writes, every subprocess bounded by a timeout, missing binaries are
tolerated. The GCE metadata section never requests token or identity paths.

Importing this module has no side effects; the parsing helpers are pure
functions (text in, dicts out) so they can be unit-tested on any platform.
Linux-only modules (fcntl, resource, ctypes syscalls) are imported lazily.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import errno
import glob
import json
import math
import os
import platform
import posixpath
import re
import shutil
import signal
import socket
import stat
import statistics
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

SCHEMA = 1
KIND = "probe"
VERSION = "1"
RESULT_PREFIX = "GCP_RESULT "
SUBPROCESS_TIMEOUT = 20.0
TOOL_TIMEOUT = 5.0
USER_AGENT = "gc-profile-probe/1"
REDACTED = "<redacted>"


# --------------------------------------------------------------------------
# Generic helpers
# --------------------------------------------------------------------------


def utc_now():
    """Current UTC time as an ISO-8601 string with millisecond precision."""
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def log(message):
    sys.stderr.write(message + "\n")
    sys.stderr.flush()


def describe_exception(exc, limit=300):
    text = "{}: {}".format(type(exc).__name__, exc)
    return text[:limit]


def errno_name(number):
    if number is None:
        return None
    return errno.errorcode.get(number, "E{}".format(number))


def tail(text, limit=600):
    """Last ``limit`` characters of ``text`` (None stays None)."""
    if text is None:
        return None
    text = text.strip()
    return text[-limit:] if len(text) > limit else text


def first_line(text):
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line
    return None


def json_safe(value):
    """Recursively convert ``value`` into something json.dumps accepts.

    Non-finite floats become None (JSON has no NaN), bytes are decoded,
    tuples and sets become lists and unknown objects become strings.
    """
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
    """File contents decoded as UTF-8, or None when unreadable."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(limit)
    except (OSError, ValueError):
        return None
    return data.decode("utf-8", "replace")


def read_value(path, limit=65536):
    """Stripped file contents, or None when unreadable."""
    text = read_text(path, limit)
    return None if text is None else text.replace("\x00", "").strip()


def to_int(text):
    try:
        return int(str(text).strip())
    except (TypeError, ValueError):
        return None


def _kill_process_group(proc):
    killpg = getattr(os, "killpg", None)
    sigkill = getattr(signal, "SIGKILL", None)
    try:
        if killpg is not None and sigkill is not None:
            killpg(proc.pid, sigkill)
        else:
            proc.kill()
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def run(argv, timeout=SUBPROCESS_TIMEOUT, input_bytes=None, env=None):
    """Run ``argv`` without a shell and never raise for ordinary failures.

    Returns a dict with ``rc`` (None when the program could not be started or
    timed out), decoded ``stdout`` / ``stderr``, ``seconds`` and, where
    relevant, ``timedOut`` or ``error``. The child gets its own session so a
    timeout kills its whole process group.
    """
    record = {"argv": [str(part) for part in argv], "rc": None, "stdout": "", "stderr": ""}
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            [str(part) for part in argv],
            stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
    except FileNotFoundError:
        record["error"] = "not found"
        return record
    except OSError as exc:
        record["error"] = describe_exception(exc)
        return record
    try:
        out, err = proc.communicate(input=input_bytes, timeout=timeout)
        record["rc"] = proc.returncode
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        record["timedOut"] = True
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            for stream in (proc.stdout, proc.stderr):
                try:
                    stream.close()
                except OSError:
                    pass
            out, err = b"", b""
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
    except BaseException:
        _kill_process_group(proc)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        raise
    record["stdout"] = (out or b"").decode("utf-8", "replace")
    record["stderr"] = (err or b"").decode("utf-8", "replace")
    record["seconds"] = round(time.monotonic() - started, 3)
    return record


def run_summary(record, limit=600):
    """A compact, JSON-friendly view of a ``run`` record."""
    summary = {"argv": record.get("argv"), "rc": record.get("rc")}
    for key in ("error", "timedOut", "seconds"):
        if key in record:
            summary[key] = record[key]
    if record.get("stdout"):
        summary["stdoutTail"] = tail(record["stdout"], limit)
    if record.get("stderr"):
        summary["stderrTail"] = tail(record["stderr"], limit)
    return summary


def http_get(url, headers=None, timeout=8.0, max_bytes=1 << 20, use_proxy=True):
    """GET ``url``; returns (record, body bytes or None). Never raises."""
    request_headers = {"User-Agent": USER_AGENT}
    request_headers.update(headers or {})
    handlers = [] if use_proxy else [urllib.request.ProxyHandler({})]
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(url, headers=request_headers)
    record = {"url": url}
    body = None
    started = time.perf_counter()
    try:
        with opener.open(request, timeout=timeout) as response:
            record["status"] = response.status
            body = response.read(max_bytes)
    except urllib.error.HTTPError as exc:
        record["status"] = exc.code
        record["error"] = "HTTP {}".format(exc.code)
    except Exception as exc:  # URLError, socket.timeout, ssl errors, ...
        reason = getattr(exc, "reason", None)
        record["error"] = describe_exception(reason if isinstance(reason, BaseException) else exc)
    record["ms"] = round((time.perf_counter() - started) * 1000.0, 1)
    return record, body


def median(values):
    return statistics.median(values) if values else None


# --------------------------------------------------------------------------
# Pure parsers (unit-tested)
# --------------------------------------------------------------------------


def parse_os_release(text):
    """Parse /etc/os-release KEY=VALUE lines, removing surrounding quotes."""
    result = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        result[key.strip()] = value
    return result


LSCPU_SUMMARY_KEYS = (
    "Architecture", "CPU op-mode(s)", "Address sizes", "Byte Order", "CPU(s)",
    "On-line CPU(s) list", "Vendor ID", "Model name", "CPU family", "Model",
    "Stepping", "Thread(s) per core", "Core(s) per socket", "Socket(s)",
    "NUMA node(s)", "CPU max MHz", "CPU min MHz", "BogoMIPS",
    "Hypervisor vendor", "Virtualization type", "Virtualization",
    "L1d cache", "L1i cache", "L2 cache", "L3 cache",
    "L1d", "L1i", "L2", "L3",  # util-linux >= 2.37 text output under "Caches (sum of all)"
)


def parse_lscpu_text(text):
    """Parse plain ``lscpu`` output ("Key:   value", possibly indented)."""
    result = {}
    for raw in (text or "").splitlines():
        if ":" not in raw:
            continue
        key, _, value = raw.partition(":")
        key = key.strip()
        if not key or key in result:
            continue
        result[key] = value.strip()
    return result


def parse_lscpu_json(text):
    """Flatten ``lscpu -J`` output (``{"lscpu": [{"field", "data", "children"}]}``)."""
    document = json.loads(text)
    result = {}

    def walk(entries):
        for entry in entries or ():
            field = str(entry.get("field", "")).strip()
            if field.endswith(":"):
                field = field[:-1].strip()
            if field and field not in result:
                data = entry.get("data")
                result[field] = data.strip() if isinstance(data, str) else data
            walk(entry.get("children"))

    walk(document.get("lscpu"))
    return result


def summarize_lscpu(fields):
    """The key lscpu fields (``Flags`` is deliberately left to /proc/cpuinfo)."""
    return {key: fields[key] for key in LSCPU_SUMMARY_KEYS if key in fields and fields[key] not in (None, "")}


def parse_cpuinfo(text):
    """Parse /proc/cpuinfo into per-processor dicts plus a summary of the first."""
    blocks = []
    current = {}
    for raw in (text or "").splitlines():
        if not raw.strip():
            if current:
                blocks.append(current)
                current = {}
            continue
        key, sep, value = raw.partition(":")
        if not sep:
            continue
        current.setdefault(key.strip(), value.strip())
    if current:
        blocks.append(current)
    processors = [block for block in blocks if "processor" in block]
    first = processors[0] if processors else (blocks[0] if blocks else {})
    flags_text = first.get("flags") or first.get("Features") or ""
    bugs_text = first.get("bugs") or ""
    mhz_values = []
    for block in processors:
        try:
            mhz_values.append(float(block["cpu MHz"]))
        except (KeyError, ValueError):
            pass
    physical_ids = {block.get("physical id") for block in processors if "physical id" in block}
    return {
        "processors": len(processors),
        "modelName": first.get("model name") or first.get("Model") or first.get("Hardware"),
        "vendorId": first.get("vendor_id") or first.get("CPU implementer"),
        "cpuFamily": first.get("cpu family") or first.get("CPU architecture"),
        "model": first.get("model") or first.get("CPU part"),
        "stepping": first.get("stepping") or first.get("CPU revision"),
        "microcode": first.get("microcode"),
        "cpuMHz": mhz_values[0] if mhz_values else None,
        "cpuMHzMin": min(mhz_values) if mhz_values else None,
        "cpuMHzMax": max(mhz_values) if mhz_values else None,
        "cacheSize": first.get("cache size"),
        "siblings": to_int(first.get("siblings")),
        "cpuCores": to_int(first.get("cpu cores")),
        "physicalPackages": len(physical_ids) if physical_ids else None,
        "addressSizes": first.get("address sizes"),
        "bogomips": first.get("bogomips") or first.get("BogoMIPS"),
        "flags": flags_text.split(),
        "bugs": bugs_text.split(),
    }


CPU_FEATURES = ("avx2", "avx512f", "aes", "sha_ni", "vmx", "svm", "hypervisor")


def cpu_feature_flags(flags):
    present = set(flags or ())
    return {name: name in present for name in CPU_FEATURES}


def parse_cpu_max(text):
    """Parse cgroup v2 ``cpu.max``: ``"max 100000"`` or ``"200000 100000"``."""
    parts = (text or "").split()
    if not parts:
        raise ValueError("empty cpu.max")
    period = int(parts[1]) if len(parts) > 1 else 100000
    if parts[0] == "max":
        return {"quotaUs": None, "periodUs": period, "cpus": None}
    quota = int(parts[0])
    cpus = round(quota / float(period), 4) if period > 0 else None
    return {"quotaUs": quota, "periodUs": period, "cpus": cpus}


def parse_cpu_list(text):
    """Expand a kernel CPU list such as ``"0-3,6,8-9"`` into sorted ints."""
    cpus = set()
    for chunk in (text or "").strip().split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            low, _, high = chunk.partition("-")
            cpus.update(range(int(low), int(high) + 1))
        else:
            cpus.add(int(chunk))
    return sorted(cpus)


def parse_limit_value(text):
    """cgroup v2 limit file: ``"max"`` -> None (unlimited), digits -> int."""
    value = (text or "").strip()
    if not value or value == "max":
        return None
    return int(value)


CGROUP_V1_UNLIMITED = 1 << 62


def parse_proc_cgroup(text):
    """Parse /proc/<pid>/cgroup lines ``id:controllers:path``."""
    entries = []
    for raw in (text or "").splitlines():
        parts = raw.strip().split(":", 2)
        if len(parts) != 3:
            continue
        hierarchy, controllers, path = parts
        entries.append({
            "hierarchyId": int(hierarchy) if hierarchy.isdigit() else hierarchy,
            "controllers": [name for name in controllers.split(",") if name],
            "path": path,
        })
    return entries


def unescape_mount_field(text):
    """Undo the octal escaping (``\\040`` for space) used in mount tables."""
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), text)


def parse_mountinfo(text):
    """Parse /proc/self/mountinfo into dicts."""
    mounts = []
    for raw in (text or "").splitlines():
        left, sep, right = raw.partition(" - ")
        if not sep:
            continue
        lf = left.split()
        rf = right.split()
        if len(lf) < 6 or len(rf) < 2:
            continue
        mounts.append({
            "mountId": lf[0],
            "parentId": lf[1],
            "majorMinor": lf[2],
            "root": unescape_mount_field(lf[3]),
            "mountPoint": unescape_mount_field(lf[4]),
            "options": lf[5],
            "fstype": rf[0],
            "source": unescape_mount_field(rf[1]),
            "superOptions": rf[2] if len(rf) > 2 else "",
        })
    return mounts


def parse_proc_mounts(text):
    """Parse /proc/self/mounts (fstab format) into dicts."""
    mounts = []
    for raw in (text or "").splitlines():
        fields = raw.split()
        if len(fields) < 4:
            continue
        mounts.append({
            "source": unescape_mount_field(fields[0]),
            "mountPoint": unescape_mount_field(fields[1]),
            "fstype": fields[2],
            "options": fields[3],
        })
    return mounts


def find_mount(mounts, path):
    """The mount covering ``path``: longest mount point prefix, last one wins."""
    path = posixpath.normpath(path)
    best = None
    best_len = -1
    for mount in mounts:
        point = mount["mountPoint"]
        if point == "/" or path == point or path.startswith(point.rstrip("/") + "/"):
            length = len(point)
            if length >= best_len:
                best, best_len = mount, length
    return best


def resolve_cgroup_dir(mount_point, mount_root, proc_path):
    """Map a /proc/self/cgroup path onto a mounted cgroup hierarchy."""
    relative = proc_path or "/"
    root = (mount_root or "/").rstrip("/")
    if root and (relative == root or relative.startswith(root + "/")):
        relative = relative[len(root):]
    relative = relative.strip("/")
    return posixpath.join(mount_point, relative) if relative else mount_point


def cgroup_ancestry(leaf_dir, mount_point):
    """``leaf_dir`` and each parent up to and including ``mount_point``."""
    mount_point = mount_point.rstrip("/") or "/"
    levels = []
    current = leaf_dir.rstrip("/") or "/"
    while True:
        levels.append(current)
        if current == mount_point or len(current) <= len(mount_point):
            break
        parent = posixpath.dirname(current)
        if parent == current:
            break
        current = parent
    return levels


CGROUP_V2_FILES = (
    "cpu.max", "cpu.weight", "cpuset.cpus.effective", "memory.max", "memory.high",
    "memory.current", "memory.swap.max", "pids.max", "io.max",
)


def effective_cgroup_v2(levels):
    """Combine per-level cgroup v2 files (leaf first) into effective limits.

    ``levels`` is a list of ``{"path": ..., "files": {name: text}}``. Limits
    are the tightest value on the path to the root; usage and weight are read
    at the deepest level that has them.
    """
    def present(name):
        return [level["files"][name] for level in levels if name in level.get("files", {})]

    effective = {}
    quotas = []
    for text in present("cpu.max"):
        parsed = parse_cpu_max(text)
        if parsed["cpus"] is not None:
            quotas.append(parsed["cpus"])
    effective["cpuMaxCpus"] = min(quotas) if quotas else None
    for name, key in (("memory.max", "memoryMaxBytes"), ("memory.high", "memoryHighBytes"),
                      ("memory.swap.max", "memorySwapMaxBytes"), ("pids.max", "pidsMax")):
        finite = []
        for text in present(name):
            try:
                value = parse_limit_value(text)
            except ValueError:
                continue
            if value is not None:
                finite.append(value)
        effective[key] = min(finite) if finite else None
    weights = present("cpu.weight")
    effective["cpuWeight"] = to_int(weights[0]) if weights else None
    current = present("memory.current")
    effective["memoryCurrentBytes"] = to_int(current[0]) if current else None
    cpusets = [text for text in present("cpuset.cpus.effective") if text.strip()]
    if cpusets:
        effective["cpusetCpus"] = cpusets[0].strip()
        effective["cpusetCount"] = len(parse_cpu_list(cpusets[0]))
    else:
        effective["cpusetCpus"] = None
        effective["cpusetCount"] = None
    effective["ioMax"] = [
        {"path": level["path"], "value": level["files"]["io.max"].strip()}
        for level in levels
        if level.get("files", {}).get("io.max", "").strip()
    ]
    return effective


def effective_cgroup_v1(levels):
    """Combine cgroup v1 files (leaf first, merged across controllers)."""
    def present(name):
        return [level["files"][name] for level in levels if name in level.get("files", {})]

    effective = {}
    quotas = []
    for level in levels:
        files = level.get("files", {})
        quota = to_int(files.get("cpu.cfs_quota_us"))
        period = to_int(files.get("cpu.cfs_period_us"))
        if quota is not None and quota > 0 and period:
            quotas.append(round(quota / float(period), 4))
    effective["cpuQuotaCpus"] = min(quotas) if quotas else None
    limits = [value for value in (to_int(text) for text in present("memory.limit_in_bytes"))
              if value is not None and value < CGROUP_V1_UNLIMITED]
    effective["memoryLimitBytes"] = min(limits) if limits else None
    usage = present("memory.usage_in_bytes")
    effective["memoryUsageBytes"] = to_int(usage[0]) if usage else None
    shares = present("cpu.shares")
    effective["cpuShares"] = to_int(shares[0]) if shares else None
    cpusets = [text for text in present("cpuset.effective_cpus") + present("cpuset.cpus") if text.strip()]
    effective["cpusetCpus"] = cpusets[0].strip() if cpusets else None
    effective["cpusetCount"] = len(parse_cpu_list(cpusets[0])) if cpusets else None
    pids = [value for value in (to_int(text) for text in present("pids.max")) if value is not None]
    effective["pidsMax"] = min(pids) if pids else None
    return effective


def parse_meminfo(text):
    """Parse /proc/meminfo; ``kB`` values are converted to bytes, counts kept."""
    result = {}
    for raw in (text or "").splitlines():
        key, sep, rest = raw.partition(":")
        if not sep:
            continue
        parts = rest.split()
        if not parts:
            continue
        try:
            value = int(parts[0])
        except ValueError:
            continue
        if len(parts) > 1 and parts[1].lower() == "kb":
            value *= 1024
        result[key.strip()] = value
    return result


def parse_bracket_choice(text):
    """``"always [madvise] never"`` -> ``"madvise"``."""
    match = re.search(r"\[([^\]]+)\]", text or "")
    return match.group(1) if match else ((text or "").strip() or None)


def parse_df(text):
    """Parse ``df -PT -B1`` output into dicts (byte counts as ints)."""
    rows = []
    for raw in (text or "").strip().splitlines()[1:]:
        parts = raw.split()
        if len(parts) < 7:
            continue
        try:
            size, used, avail = int(parts[2]), int(parts[3]), int(parts[4])
        except ValueError:
            continue
        rows.append({
            "filesystem": parts[0],
            "fstype": parts[1],
            "sizeBytes": size,
            "usedBytes": used,
            "availBytes": avail,
            "usePercent": parts[5],
            "mountPoint": " ".join(parts[6:]),
        })
    return rows


def parse_resolv_conf(text):
    result = {"nameservers": [], "search": [], "options": []}
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        fields = line.split()
        if fields[0] == "nameserver" and len(fields) > 1:
            result["nameservers"].append(fields[1])
        elif fields[0] in ("search", "domain"):
            result["search"].extend(fields[1:])
        elif fields[0] == "options":
            result["options"].extend(fields[1:])
    return result


def hex_le_ipv4(text):
    """Little-endian hex IPv4 as found in /proc/net/route and /proc/net/tcp."""
    return socket.inet_ntoa(struct.pack("<I", int(text, 16)))


def hex_le_ipv6(text):
    packed = b"".join(struct.pack("<I", int(text[i:i + 8], 16)) for i in range(0, 32, 8))
    return socket.inet_ntop(socket.AF_INET6, packed)


def parse_proc_net_route(text):
    """Default routes from /proc/net/route."""
    routes = []
    for raw in (text or "").splitlines()[1:]:
        fields = raw.split()
        if len(fields) < 8:
            continue
        if fields[1] == "00000000" and fields[7] == "00000000":
            routes.append({"dev": fields[0], "gateway": hex_le_ipv4(fields[2]), "metric": to_int(fields[6])})
    return routes


def parse_ss_listen(text):
    """Parse ``ss -ltnpH`` output into listening sockets with owners."""
    sockets = []
    for raw in (text or "").splitlines():
        parts = raw.split(None, 5)
        if len(parts) < 5 or parts[0] != "LISTEN":
            continue
        address, _, port = parts[3].rpartition(":")
        owners = [{"name": name, "pid": int(pid)}
                  for name, pid in re.findall(r'\("([^"]*)",pid=(\d+)', parts[5] if len(parts) > 5 else "")]
        sockets.append({
            "address": address,
            "port": int(port) if port.isdigit() else port,
            "processes": owners,
        })
    return sockets


def parse_proc_net_tcp(text, ipv6=False):
    """Listening sockets (state 0A) from /proc/net/tcp or /proc/net/tcp6."""
    sockets = []
    for raw in (text or "").splitlines()[1:]:
        fields = raw.split()
        if len(fields) < 10 or fields[3] != "0A":
            continue
        address_hex, _, port_hex = fields[1].partition(":")
        try:
            address = hex_le_ipv6(address_hex) if ipv6 else hex_le_ipv4(address_hex)
        except (ValueError, OSError, struct.error):
            address = address_hex
        sockets.append({"address": address, "port": int(port_hex, 16), "inode": to_int(fields[9])})
    return sockets


def parse_status_fields(text):
    """``Key:\\tvalue`` lines of /proc/<pid>/status."""
    result = {}
    for raw in (text or "").splitlines():
        key, sep, value = raw.partition(":")
        if sep:
            result[key.strip()] = value.strip()
    return result


CAPABILITY_NAMES = (
    "CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_DAC_READ_SEARCH", "CAP_FOWNER", "CAP_FSETID",
    "CAP_KILL", "CAP_SETGID", "CAP_SETUID", "CAP_SETPCAP", "CAP_LINUX_IMMUTABLE",
    "CAP_NET_BIND_SERVICE", "CAP_NET_BROADCAST", "CAP_NET_ADMIN", "CAP_NET_RAW",
    "CAP_IPC_LOCK", "CAP_IPC_OWNER", "CAP_SYS_MODULE", "CAP_SYS_RAWIO", "CAP_SYS_CHROOT",
    "CAP_SYS_PTRACE", "CAP_SYS_PACCT", "CAP_SYS_ADMIN", "CAP_SYS_BOOT", "CAP_SYS_NICE",
    "CAP_SYS_RESOURCE", "CAP_SYS_TIME", "CAP_SYS_TTY_CONFIG", "CAP_MKNOD", "CAP_LEASE",
    "CAP_AUDIT_WRITE", "CAP_AUDIT_CONTROL", "CAP_SETFCAP", "CAP_MAC_OVERRIDE",
    "CAP_MAC_ADMIN", "CAP_SYSLOG", "CAP_WAKE_ALARM", "CAP_BLOCK_SUSPEND", "CAP_AUDIT_READ",
    "CAP_PERFMON", "CAP_BPF", "CAP_CHECKPOINT_RESTORE",
)


def decode_capabilities(hex_mask):
    """Capability names for the bits set in a /proc status Cap* hex mask."""
    mask = int(hex_mask, 16)
    names = []
    bit = 0
    while mask >> bit:
        if (mask >> bit) & 1:
            names.append(CAPABILITY_NAMES[bit] if bit < len(CAPABILITY_NAMES) else "CAP_{}".format(bit))
        bit += 1
    return names


ENV_VALUE_NAME = re.compile(r"^(COLAB_|GCE_|CLOUDSDK_|TPU_|LANG|LC_|PATH$|HOME$|SHELL$|TZ$)")
ENV_SECRET_NAME = re.compile(r"TOKEN|SECRET|KEY|PASSWORD|CREDENTIAL|AUTH", re.IGNORECASE)


def filter_env(environ, value_limit=2048):
    """All variable names; values only for allow-listed, non-secret names."""
    names = sorted(environ)
    values = {}
    for name in names:
        if not ENV_VALUE_NAME.match(name):
            continue
        if ENV_SECRET_NAME.search(name):
            values[name] = REDACTED
        else:
            values[name] = str(environ[name])[:value_limit]
    return {"names": names, "values": values}


GVISOR_DEFAULT_UNAME_VERSION = "#1 SMP Sun Jan 10 15:06:54 PST 2016"


def gvisor_signals(dmesg_text, uname_version, mounts):
    """Heuristics that this process runs under gVisor (runsc)."""
    root = find_mount(mounts or [], "/") if mounts else None
    root_options = (root or {}).get("options", "")
    signals = {
        "dmesgMentionsGvisor": "gvisor" in (dmesg_text or "").lower(),
        "unameVersionIsGvisorDefault": (uname_version or "").strip() == GVISOR_DEFAULT_UNAME_VERSION,
        # runsc serves the root filesystem from its gofer as 9p over fds; other
        # 9p mounts (WSL's drvfs, virtio-9p shares) are not a sign of gVisor.
        "rootIsGoferMount": bool(root and root.get("fstype") == "9p" and "trans=fd" in root_options),
    }
    signals["likely"] = any(signals.values())
    return signals


MITIGATION_PARAMS = (
    "mitigations", "spectre_v2", "spectre_v2_user", "spec_store_bypass_disable", "pti", "nopti", "mds",
    "tsx_async_abort", "l1tf", "retbleed", "srbds", "mmio_stale_data", "nospectre_v1", "nospectre_v2",
    "gather_data_sampling", "spec_rstack_overflow",
)


def parse_kernel_cmdline(text):
    """/proc/cmdline as {key: value}, True for a bare flag; a later duplicate wins.

    A double-quoted value may contain spaces (``dm-mod.create="a b"``); the
    quotes are dropped.
    """
    params = {}
    for word in re.findall(r'(?:[^\s"]+|"[^"]*")+', text or ""):
        key, sep, value = word.partition("=")
        params[key.replace('"', "")] = value.replace('"', "") if sep else True
    return params


def kernel_hardening(version_text, cmdline):
    """Container-Optimized OS and kernel lockdown signals from /proc/version and the parsed cmdline.

    COS heuristic: its kernels are built by ChromeOS tooling ("chromeos" in
    /proc/version, "Chromium OS" toolchains) or name COS in the version or
    cmdline (``cos-``, "Container-Optimized OS").
    """
    version = (version_text or "").lower()
    cmdline = cmdline or {}
    flat = " ".join(k if v is True else "{}={}".format(k, v) for k, v in cmdline.items()).lower()
    return {
        "cos": any(mark in version or mark in flat for mark in ("container-optimized os", "chromeos", "chromium os",
                                                                 "cos-")),
        "dmVerity": any(key in cmdline for key in ("dm-mod.create", "dm")) or "verity" in flat,
        "loadpin": any(key.startswith("loadpin.") for key in cmdline)
        or "loadpin" in str(cmdline.get("lsm", "")).lower(),
        "moduleSigEnforce": str(cmdline.get("module.sig_enforce", "")) in ("1", "y", "Y"),
        "lockdown": cmdline.get("lockdown"),
        "mitigations": {key: cmdline[key] for key in MITIGATION_PARAMS if key in cmdline},
    }


PERF_ATTR_SIZE = 128  # PERF_ATTR_SIZE_VER7: through sig_data
PERF_FLAG_FD_CLOEXEC = 1 << 3
PERF_ATTR_EXCLUDE_KERNEL = 1 << 5
PERF_ATTR_EXCLUDE_HV = 1 << 6
PERF_EVENT_OPEN_NR = {"x86_64": 298, "amd64": 298, "aarch64": 241, "arm64": 241, "i386": 336, "i686": 336}
PERF_EVENTS = (
    # name, perf_type, config
    ("task_clock", 1, 1),     # PERF_TYPE_SOFTWARE, PERF_COUNT_SW_TASK_CLOCK
    ("cpu_cycles", 0, 0),     # PERF_TYPE_HARDWARE, PERF_COUNT_HW_CPU_CYCLES
    ("instructions", 0, 1),   # PERF_TYPE_HARDWARE, PERF_COUNT_HW_INSTRUCTIONS
)


def build_perf_event_attr(perf_type, config):
    """Bytes of ``struct perf_event_attr`` (size 128) for a counting event.

    Layout: u32 type @0, u32 size @4, u64 config @8, sample_period @16,
    sample_type @24, read_format @32, flag bitfield @40 (bit 0 disabled,
    bit 5 exclude_kernel, bit 6 exclude_hv). Everything else is zero, so the
    counter starts enabled and counts user space of this thread only.
    """
    buffer = bytearray(PERF_ATTR_SIZE)
    struct.pack_into("=IIQ", buffer, 0, perf_type, PERF_ATTR_SIZE, config)
    struct.pack_into("=Q", buffer, 40, PERF_ATTR_EXCLUDE_KERNEL | PERF_ATTR_EXCLUDE_HV)
    return bytes(buffer)


def bounded_tree_size(root, max_entries=20000, max_seconds=5.0):
    """Total file bytes under ``root`` without crossing filesystems; bounded."""
    deadline = time.monotonic() + max_seconds
    try:
        root_dev = os.lstat(root).st_dev
    except OSError as exc:
        return {"error": describe_exception(exc)}
    stack = [root]
    total = files = dirs = 0
    complete = True
    while stack and complete:
        directory = stack.pop()
        try:
            iterator = os.scandir(directory)
        except OSError:
            continue
        with iterator:
            for entry in iterator:
                if files + dirs >= max_entries or time.monotonic() > deadline:
                    complete = False
                    break
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    dirs += 1
                    if info.st_dev == root_dev:
                        stack.append(entry.path)
                else:
                    files += 1
                    total += info.st_size
    return {"bytes": total, "files": files, "dirs": dirs, "complete": complete}


# --------------------------------------------------------------------------
# Sections
# --------------------------------------------------------------------------


def section_os():
    release = parse_os_release(read_text("/etc/os-release") or read_text("/usr/lib/os-release"))
    uname = platform.uname()
    uptime_text = read_value("/proc/uptime")
    localtime = None
    if os.path.islink("/etc/localtime"):
        try:
            localtime = os.readlink("/etc/localtime")
        except OSError:
            localtime = None
    return {
        "id": release.get("ID"),
        "versionId": release.get("VERSION_ID"),
        "prettyName": release.get("PRETTY_NAME"),
        "kernelRelease": uname.release,
        "kernelVersion": uname.version,
        "machine": uname.machine,
        "cmdline": read_value("/proc/cmdline"),
        "uptimeSeconds": float(uptime_text.split()[0]) if uptime_text else None,
        "bootId": read_value("/proc/sys/kernel/random/boot_id"),
        "hostname": socket.gethostname(),
        "timezone": {
            "tzEnv": os.environ.get("TZ"),
            "etcTimezone": read_value("/etc/timezone"),
            "localtimeLink": localtime,
            "tzname": list(time.tzname),
            "utcOffsetSeconds": time.localtime().tm_gmtoff,
        },
        "python": {"version": platform.python_version(), "executable": sys.executable},
    }


def section_cpu():
    result = {}
    lscpu = run(["lscpu", "-J"], timeout=10)
    fields = None
    if lscpu.get("rc") == 0:
        try:
            fields = parse_lscpu_json(lscpu["stdout"])
            result["lscpuSource"] = "json"
        except ValueError:
            fields = None
    if fields is None:
        lscpu = run(["lscpu"], timeout=10)
        if lscpu.get("rc") == 0:
            fields = parse_lscpu_text(lscpu["stdout"])
            result["lscpuSource"] = "text"
        else:
            result["lscpuError"] = lscpu.get("error") or tail(lscpu.get("stderr"), 200)
    result["lscpu"] = summarize_lscpu(fields or {})

    info = parse_cpuinfo(read_text("/proc/cpuinfo", 4 << 20) or "")
    result["cpuinfo"] = info
    result["features"] = cpu_feature_flags(info.get("flags"))
    result["osCpuCount"] = os.cpu_count()
    if hasattr(os, "sched_getaffinity"):
        result["affinityCount"] = len(os.sched_getaffinity(0))
    result["online"] = read_value("/sys/devices/system/cpu/online")
    result["present"] = read_value("/sys/devices/system/cpu/present")

    vulnerabilities = {}
    vuln_dir = "/sys/devices/system/cpu/vulnerabilities"
    if os.path.isdir(vuln_dir):
        for name in sorted(os.listdir(vuln_dir)):
            vulnerabilities[name] = read_value(os.path.join(vuln_dir, name))
    result["vulnerabilities"] = vulnerabilities

    freq_dir = "/sys/devices/system/cpu/cpu0/cpufreq"
    if os.path.isdir(freq_dir):
        result["cpufreq"] = {
            "governor": read_value(os.path.join(freq_dir, "scaling_governor")),
            "driver": read_value(os.path.join(freq_dir, "scaling_driver")),
            "curKHz": to_int(read_value(os.path.join(freq_dir, "scaling_cur_freq"))),
            "maxKHz": to_int(read_value(os.path.join(freq_dir, "cpuinfo_max_freq"))),
        }
    else:
        result["cpufreq"] = None
    return result


def _read_cgroup_files(directory, names):
    files = {}
    for name in names:
        text = read_text(os.path.join(directory, name), 65536)
        if text is not None:
            files[name] = text.strip()
    return files


def _cgroup_v2(entries, mounts):
    unified = [entry for entry in entries if entry["hierarchyId"] == 0 and not entry["controllers"]]
    proc_path = unified[0]["path"] if unified else "/"
    cg_mounts = [mount for mount in mounts if mount["fstype"] == "cgroup2"]
    mount = None
    for candidate in cg_mounts:
        if candidate["mountPoint"] == "/sys/fs/cgroup":
            mount = candidate
    if mount is None and cg_mounts:
        mount = cg_mounts[0]
    mount_point = mount["mountPoint"] if mount else "/sys/fs/cgroup"
    mount_root = mount["root"] if mount else "/"
    leaf = resolve_cgroup_dir(mount_point, mount_root, proc_path)
    notes = []
    if not os.path.isdir(leaf):
        notes.append("cgroup dir {} not visible; using the mount root".format(leaf))
        leaf = mount_point
    levels = []
    for directory in cgroup_ancestry(leaf, mount_point):
        relative = posixpath.relpath(directory, mount_point)
        levels.append({"path": "/" if relative == "." else "/" + relative,
                       "files": _read_cgroup_files(directory, CGROUP_V2_FILES)})
    effective = effective_cgroup_v2(levels)
    candidates = [(value, source) for value, source in ((effective["cpuMaxCpus"], "cpu.max"),
                                                        (effective["cpusetCount"], "cpuset"))
                  if value is not None]
    best = min(candidates) if candidates else (None, None)
    return {
        "procPath": proc_path,
        "mountPoint": mount_point,
        "mountRoot": mount_root,
        "dir": leaf,
        "controllers": read_value(os.path.join(mount_point, "cgroup.controllers")),
        "levels": levels,
        "effective": effective,
        "effectiveCpus": best[0],
        "effectiveCpusSource": best[1],
        "memoryLimitBytes": effective["memoryMaxBytes"],
        "notes": notes,
    }


CGROUP_V1_CONTROLLERS = {
    "cpu": ("cpu.cfs_quota_us", "cpu.cfs_period_us", "cpu.shares"),
    "memory": ("memory.limit_in_bytes", "memory.usage_in_bytes", "memory.soft_limit_in_bytes",
               "memory.memsw.limit_in_bytes"),
    "cpuset": ("cpuset.effective_cpus", "cpuset.cpus"),
    "pids": ("pids.max",),
}


def _cgroup_v1(entries, mounts):
    merged = []
    details = {}
    for controller, names in CGROUP_V1_CONTROLLERS.items():
        entry = next((item for item in entries if controller in item["controllers"]), None)
        mount = next((item for item in mounts if item["fstype"] == "cgroup"
                      and controller in item["superOptions"].split(",")), None)
        if entry is None or mount is None:
            continue
        leaf = resolve_cgroup_dir(mount["mountPoint"], mount["root"], entry["path"])
        if not os.path.isdir(leaf):
            leaf = mount["mountPoint"]
        levels = []
        for directory in cgroup_ancestry(leaf, mount["mountPoint"]):
            levels.append({"path": directory, "files": _read_cgroup_files(directory, names)})
        details[controller] = {"procPath": entry["path"], "dir": leaf, "levels": levels}
        merged.append(levels)
    flattened = []
    depth = max((len(levels) for levels in merged), default=0)
    for index in range(depth):
        files = {}
        for levels in merged:
            if index < len(levels):
                files.update(levels[index]["files"])
        flattened.append({"path": str(index), "files": files})
    effective = effective_cgroup_v1(flattened)
    candidates = [(value, source) for value, source in ((effective["cpuQuotaCpus"], "cfs_quota"),
                                                        (effective["cpusetCount"], "cpuset"))
                  if value is not None]
    best = min(candidates) if candidates else (None, None)
    return {
        "controllers": details,
        "effective": effective,
        "effectiveCpus": best[0],
        "effectiveCpusSource": best[1],
        "memoryLimitBytes": effective["memoryLimitBytes"],
    }


def section_cgroup():
    entries = parse_proc_cgroup(read_text("/proc/self/cgroup"))
    mounts = parse_mountinfo(read_text("/proc/self/mountinfo"))
    has_v2 = os.path.exists("/sys/fs/cgroup/cgroup.controllers")
    has_v1 = any(mount["fstype"] == "cgroup" for mount in mounts)
    if has_v2 and not has_v1:
        version = "v2"
    elif has_v1 and (has_v2 or any(mount["fstype"] == "cgroup2" for mount in mounts)):
        version = "hybrid"
    elif has_v1:
        version = "v1"
    else:
        version = None
    result = {"version": version, "procSelfCgroup": entries}
    if version == "v2":
        result.update(_cgroup_v2(entries, mounts))
    elif version in ("v1", "hybrid"):
        result.update(_cgroup_v1(entries, mounts))
        if version == "hybrid":
            try:
                result["unified"] = _cgroup_v2(entries, mounts)
            except Exception as exc:  # a broken unified tree should not hide v1 data
                result["unified"] = {"error": describe_exception(exc)}
    return result


MEMINFO_KEYS = (
    "MemTotal", "MemFree", "MemAvailable", "Buffers", "Cached", "SwapTotal", "SwapFree",
    "Shmem", "Hugepagesize", "HugePages_Total", "HugePages_Free", "AnonHugePages",
    "CommitLimit", "Committed_AS", "Dirty", "Mlocked",
)


def section_memory():
    info = parse_meminfo(read_text("/proc/meminfo"))
    thp_dir = "/sys/kernel/mm/transparent_hugepage"
    return {
        "meminfo": {key: info[key] for key in MEMINFO_KEYS if key in info},
        "transparentHugepage": {
            "enabled": parse_bracket_choice(read_value(os.path.join(thp_dir, "enabled"))),
            "defrag": parse_bracket_choice(read_value(os.path.join(thp_dir, "defrag"))),
        },
        "overcommitMemory": to_int(read_value("/proc/sys/vm/overcommit_memory")),
        "overcommitRatio": to_int(read_value("/proc/sys/vm/overcommit_ratio")),
        "swappiness": to_int(read_value("/proc/sys/vm/swappiness")),
        "maxMapCount": to_int(read_value("/proc/sys/vm/max_map_count")),
    }


SKIPPED_BLOCK_PREFIXES = ("loop", "ram", "zram", "nbd", "sr", "fd")


def section_storage():
    result = {}
    by_mount = {}
    df_errors = []
    for path in ("/", "/content", "/tmp", "/dev/shm"):
        if not os.path.exists(path):
            continue
        record = run(["df", "-PT", "-B1", path], timeout=10)
        rows = parse_df(record["stdout"]) if record.get("rc") == 0 else []
        if not rows:
            df_errors.append(run_summary(record, 200))
            continue
        row = rows[0]
        existing = by_mount.setdefault(row["mountPoint"], dict(row, paths=[]))
        existing["paths"].append(path)
    result["df"] = list(by_mount.values())
    if df_errors:
        result["dfErrors"] = df_errors

    lsblk = run(["lsblk", "-J", "-b", "-o", "NAME,SIZE,TYPE,ROTA,MODEL,FSTYPE,MOUNTPOINT,TRAN"], timeout=10)
    if lsblk.get("rc") == 0:
        try:
            result["lsblk"] = json.loads(lsblk["stdout"]).get("blockdevices")
        except ValueError as exc:
            result["lsblk"] = {"error": describe_exception(exc)}
    else:
        result["lsblk"] = {"error": lsblk.get("error") or tail(lsblk.get("stderr"), 200)}

    mounts = parse_proc_mounts(read_text("/proc/self/mounts"))
    counts = {}
    for mount in mounts:
        counts[mount["fstype"]] = counts.get(mount["fstype"], 0) + 1
    result["mounts"] = {
        "total": len(mounts),
        "fstypeCounts": dict(sorted(counts.items())),
        "root": find_mount(mounts, "/"),
        "content": find_mount(mounts, "/content") if os.path.exists("/content") else None,
    }

    disks = {}
    if os.path.isdir("/sys/block"):
        for name in sorted(os.listdir("/sys/block")):
            if name.startswith(SKIPPED_BLOCK_PREFIXES):
                continue
            base = os.path.join("/sys/block", name)
            sectors = to_int(read_value(os.path.join(base, "size")))
            scheduler = read_value(os.path.join(base, "queue", "scheduler"))
            disks[name] = {
                "sizeBytes": sectors * 512 if sectors is not None else None,
                "rotational": to_int(read_value(os.path.join(base, "queue", "rotational"))),
                "scheduler": parse_bracket_choice(scheduler) if scheduler else None,
                "schedulersAvailable": scheduler,
                "model": read_value(os.path.join(base, "device", "model")),
                "removable": to_int(read_value(os.path.join(base, "removable"))),
            }
    result["blockDevices"] = disks
    return result


def _interfaces_from_ip():
    record = run(["ip", "-j", "addr"], timeout=10)
    if record.get("rc") != 0:
        return None
    interfaces = []
    for item in json.loads(record["stdout"]):
        interfaces.append({
            "name": item.get("ifname"),
            "operstate": item.get("operstate"),
            "mtu": item.get("mtu"),
            "mac": item.get("address"),
            "flags": item.get("flags"),
            "addresses": [
                {"family": addr.get("family"), "local": addr.get("local"), "prefixlen": addr.get("prefixlen")}
                for addr in item.get("addr_info", [])
            ],
        })
    return interfaces


def _interfaces_from_proc():
    interfaces = []
    for raw in (read_text("/proc/net/dev") or "").splitlines()[2:]:
        name, sep, _ = raw.partition(":")
        if not sep:
            continue
        name = name.strip()
        base = os.path.join("/sys/class/net", name)
        interfaces.append({
            "name": name,
            "operstate": read_value(os.path.join(base, "operstate")),
            "mtu": to_int(read_value(os.path.join(base, "mtu"))),
            "mac": read_value(os.path.join(base, "address")),
        })
    return interfaces


def tcp_connect_latency(host, port=443, tries=3, timeout=3.0):
    """Median TCP connect time in ms, after one untimed DNS lookup (IPv4 first)."""
    record = {"host": host, "port": port}
    started = time.perf_counter()
    try:
        try:
            infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
        except socket.gaierror:
            infos = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except OSError as exc:
        record["error"] = describe_exception(exc)
        return record
    record["dnsMs"] = round((time.perf_counter() - started) * 1000.0, 3)
    family, socktype, proto, _, address = infos[0]
    record["address"] = address[0]
    samples, errors = [], []
    for _ in range(tries):
        sock = socket.socket(family, socktype, proto)
        sock.settimeout(timeout)
        began = time.perf_counter()
        try:
            sock.connect(address)
            samples.append((time.perf_counter() - began) * 1000.0)
        except OSError as exc:
            errors.append(describe_exception(exc, 120))
        finally:
            sock.close()
    record["samplesMs"] = [round(value, 3) for value in samples]
    record["medianMs"] = round(median(samples), 3) if samples else None
    if errors:
        record["errors"] = errors
    return record


def section_network():
    result = {}
    try:
        interfaces = _interfaces_from_ip()
        result["interfacesSource"] = "ip" if interfaces is not None else "proc"
    except ValueError:
        interfaces = None
        result["interfacesSource"] = "proc"
    result["interfaces"] = interfaces if interfaces is not None else _interfaces_from_proc()

    route = run(["ip", "-j", "route", "show", "default"], timeout=10)
    routes = None
    if route.get("rc") == 0:
        try:
            routes = [{"gateway": item.get("gateway"), "dev": item.get("dev"), "metric": item.get("metric")}
                      for item in json.loads(route["stdout"] or "[]")]
        except ValueError:
            routes = None
    result["defaultRoutes"] = routes if routes is not None else parse_proc_net_route(read_text("/proc/net/route"))

    resolv = parse_resolv_conf(read_text("/etc/resolv.conf"))
    result["dns"] = resolv
    result["tcpCongestionControl"] = read_value("/proc/sys/net/ipv4/tcp_congestion_control")
    result["tcpCongestionAvailable"] = read_value("/proc/sys/net/ipv4/tcp_available_congestion_control")
    if6 = read_text("/proc/net/if_inet6")
    disable_all = to_int(read_value("/proc/sys/net/ipv6/conf/all/disable_ipv6"))
    result["ipv6"] = {
        "procPresent": if6 is not None,
        "addressCount": len([line for line in (if6 or "").splitlines() if line.strip()]),
        "disableIpv6All": disable_all,
        "enabled": if6 is not None and disable_all != 1,
    }

    record, body = http_get("https://ipinfo.io/json", headers={"Accept": "application/json"}, timeout=8.0)
    egress = {"status": record.get("status"), "ms": record.get("ms")}
    if record.get("error"):
        egress["error"] = record["error"]
    if body:
        try:
            document = json.loads(body.decode("utf-8", "replace"))
            for key in ("ip", "city", "region", "country", "org", "timezone"):
                egress[key] = document.get(key)
        except ValueError as exc:
            egress["error"] = describe_exception(exc)
    result["egress"] = egress

    targets = (("1.1.1.1", 443), ("8.8.8.8", 443), ("www.google.com", 443))
    result["tcpConnectMs"] = [tcp_connect_latency(host, port) for host, port in targets]
    return result


GCE_METADATA_BASE = "http://metadata.google.internal/computeMetadata/v1/"
GCE_METADATA_FALLBACK_BASE = "http://169.254.169.254/computeMetadata/v1/"
GCE_METADATA_PATHS = (
    "instance/zone", "instance/machine-type", "instance/cpu-platform",
    "instance/hostname", "instance/id", "project/project-id",
)
FORBIDDEN_METADATA_FRAGMENTS = ("token", "identity", "service-accounts")


def metadata_path_allowed(path):
    lowered = path.lower()
    return not any(fragment in lowered for fragment in FORBIDDEN_METADATA_FRAGMENTS)


def section_gce():
    result = {"base": GCE_METADATA_BASE, "values": {}}
    base = GCE_METADATA_BASE
    try:
        socket.getaddrinfo("metadata.google.internal", 80)
        result["dns"] = "ok"
    except OSError as exc:
        result["dns"] = describe_exception(exc)
        base = GCE_METADATA_FALLBACK_BASE
        result["base"] = base
    unreachable = None
    for path in GCE_METADATA_PATHS:
        if not metadata_path_allowed(path):
            raise ValueError("refusing metadata path {}".format(path))
        if unreachable:
            result["values"][path] = {"ok": False, "skipped": unreachable}
            continue
        record, body = http_get(base + path, headers={"Metadata-Flavor": "Google"},
                                timeout=3.0, max_bytes=4096, use_proxy=False)
        entry = {"ok": record.get("status") == 200 and body is not None, "status": record.get("status"),
                 "ms": record.get("ms")}
        if record.get("error"):
            entry["error"] = record["error"]
        if entry["ok"]:
            entry["value"] = body.decode("utf-8", "replace").strip()[:256]
        elif record.get("status") is None:
            unreachable = "metadata endpoint unreachable: {}".format(record.get("error"))
        result["values"][path] = entry
    result["succeeded"] = [path for path, entry in result["values"].items() if entry.get("ok")]
    return result


def _pid1_container_env():
    text = read_text("/proc/1/environ", 1 << 16)
    if text is None:
        return None
    for item in text.split("\0"):
        if item.startswith("container="):
            return item[len("container="):]
    return None


def section_virt():
    result = {}
    detect = run(["systemd-detect-virt"], timeout=10)
    detect_container = run(["systemd-detect-virt", "-c"], timeout=10)
    result["systemdDetectVirt"] = first_line(detect.get("stdout")) or detect.get("error") or detect.get("rc")
    result["systemdDetectVirtContainer"] = (first_line(detect_container.get("stdout"))
                                            or detect_container.get("error") or detect_container.get("rc"))
    dmi = {}
    for name in ("sys_vendor", "product_name", "product_version", "bios_vendor", "bios_version"):
        dmi[name] = read_value(os.path.join("/sys/class/dmi/id", name))
    result["dmi"] = dmi
    pid1_cgroup = read_text("/proc/1/cgroup", 65536)
    result["pid1Cgroup"] = (pid1_cgroup or "").splitlines()[:20] if pid1_cgroup is not None else None
    cmdline = read_text("/proc/1/cmdline", 4096)
    argv1 = [part for part in (cmdline or "").split("\0") if part]
    result["pid1"] = {
        "comm": read_value("/proc/1/comm"),
        "name": os.path.basename(argv1[0]) if argv1 else None,
        "cmdline": " ".join(argv1)[:300] if argv1 else None,
    }
    result["dockerenv"] = os.path.exists("/.dockerenv")
    result["containerenv"] = os.path.exists("/run/.containerenv")
    result["containerEnv"] = os.environ.get("container")
    result["pid1ContainerEnv"] = _pid1_container_env()

    dmesg = run(["dmesg"], timeout=10)
    dmesg_lines = (dmesg.get("stdout") or "").splitlines()[:40]
    result["dmesg"] = {"rc": dmesg.get("rc"), "head": dmesg_lines}
    if dmesg.get("rc") != 0:
        result["dmesg"]["error"] = dmesg.get("error") or tail(dmesg.get("stderr"), 200)
    uname_version = platform.uname().version
    mounts = parse_proc_mounts(read_text("/proc/self/mounts"))
    gvisor = gvisor_signals("\n".join(dmesg_lines), uname_version, mounts)
    result["gvisor"] = gvisor

    joined_cgroup = (pid1_cgroup or "").lower()
    if gvisor["likely"]:
        runtime = "gvisor"
    elif result["containerenv"]:
        runtime = "podman"
    elif result["dockerenv"] or "docker" in joined_cgroup:
        runtime = "docker"
    elif "kubepods" in joined_cgroup:
        runtime = "kubernetes"
    elif "containerd" in joined_cgroup:
        runtime = "containerd"
    elif "lxc" in joined_cgroup:
        runtime = "lxc"
    elif result["containerEnv"] or result["pid1ContainerEnv"]:
        runtime = result["containerEnv"] or result["pid1ContainerEnv"]
    elif isinstance(result["systemdDetectVirtContainer"], str) and result["systemdDetectVirtContainer"] not in ("none", "not found"):
        runtime = result["systemdDetectVirtContainer"]
    else:
        runtime = None
    result["containerRuntimeGuess"] = runtime
    return result


KVM_GET_API_VERSION = 0xAE00
KVM_CHECK_EXTENSION = 0xAE03
KVM_CAPS = (("KVM_CAP_NR_VCPUS", 9), ("KVM_CAP_MAX_VCPUS", 66))


def section_kvm():
    result = {"path": "/dev/kvm", "exists": os.path.exists("/dev/kvm")}
    if result["exists"]:
        info = os.stat("/dev/kvm")
        result["isCharDevice"] = stat.S_ISCHR(info.st_mode)
        result["major"] = os.major(info.st_rdev)
        result["minor"] = os.minor(info.st_rdev)
        result["mode"] = oct(stat.S_IMODE(info.st_mode))
        result["uid"] = info.st_uid
        result["gid"] = info.st_gid
        try:
            fd = os.open("/dev/kvm", os.O_RDWR | getattr(os, "O_CLOEXEC", 0))
        except OSError as exc:
            result["open"] = {"ok": False, "errno": exc.errno, "errnoName": errno_name(exc.errno)}
        else:
            result["open"] = {"ok": True}
            try:
                import fcntl  # Linux-only; imported here so the module imports anywhere
                try:
                    result["apiVersion"] = fcntl.ioctl(fd, KVM_GET_API_VERSION, 0)
                except OSError as exc:
                    result["apiVersion"] = {"errno": exc.errno, "errnoName": errno_name(exc.errno)}
                capabilities = {}
                for name, number in KVM_CAPS:
                    try:
                        capabilities[name] = fcntl.ioctl(fd, KVM_CHECK_EXTENSION, number)
                    except OSError as exc:
                        capabilities[name] = {"errno": exc.errno, "errnoName": errno_name(exc.errno)}
                result["capabilities"] = capabilities
            finally:
                os.close(fd)
    nested = {}
    for module in ("kvm_intel", "kvm_amd"):
        nested[module] = read_value("/sys/module/{}/parameters/nested".format(module))
    result["nested"] = nested
    modules = read_text("/proc/modules")
    if modules is not None:
        result["modules"] = [line.split()[0] for line in modules.splitlines() if line.startswith("kvm")]
    else:
        lsmod = run(["lsmod"], timeout=10)
        result["modules"] = [line.split()[0] for line in (lsmod.get("stdout") or "").splitlines()
                             if line.startswith("kvm")] if lsmod.get("rc") == 0 else None
    return result


SECURITY_SYSCTLS = (
    "kernel/perf_event_paranoid", "kernel/kptr_restrict", "kernel/unprivileged_userns_clone",
    "kernel/yama/ptrace_scope", "kernel/dmesg_restrict", "user/max_user_namespaces",
    "kernel/unprivileged_bpf_disabled",
)
UNSHARE_TESTS = (
    ("userns_root_map", ["unshare", "-Ur", "true"]),
    ("mount_ns", ["unshare", "-m", "true"]),
    ("net_ns", ["unshare", "-n", "true"]),
    ("pid_ns_fork", ["unshare", "-p", "-f", "true"]),
)


def _tmpfs_mount_test():
    record = {}
    if shutil.which("mount") is None:
        record["error"] = "mount not found"
        return record
    target = tempfile.mkdtemp(prefix="gcp-probe-mnt-")
    mounted = False
    try:
        attempt = run(["mount", "-t", "tmpfs", "-o", "size=1m,mode=0700", "gcp-probe", target], timeout=10)
        record["mount"] = run_summary(attempt, 300)
        mounted = attempt.get("rc") == 0 or os.path.ismount(target)
        record["ok"] = mounted
    finally:
        if mounted:
            umount = run(["umount", target], timeout=10)
            if umount.get("rc") != 0:
                umount = run(["umount", "-l", target], timeout=10)
            record["umount"] = run_summary(umount, 300)
        try:
            os.rmdir(target)
            record["cleanedUp"] = True
        except OSError as exc:
            record["cleanedUp"] = False
            record["cleanupError"] = describe_exception(exc)
    return record


def section_security():
    status = parse_status_fields(read_text("/proc/self/status"))
    capabilities = {}
    for key in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"):
        if key in status:
            capabilities[key] = {"hex": status[key], "names": decode_capabilities(status[key])}
    result = {
        "capabilities": capabilities,
        "noNewPrivs": to_int(status.get("NoNewPrivs")),
        "seccomp": to_int(status.get("Seccomp")),
        "seccompFilters": to_int(status.get("Seccomp_filters")),
        "uid": os.getuid() if hasattr(os, "getuid") else None,
        "euid": os.geteuid() if hasattr(os, "geteuid") else None,
        "gid": os.getgid() if hasattr(os, "getgid") else None,
        "groups": os.getgroups() if hasattr(os, "getgroups") else None,
        "sysctl": {name: read_value(os.path.join("/proc/sys", name)) for name in SECURITY_SYSCTLS},
        "apparmor": {
            "enabled": read_value("/sys/module/apparmor/parameters/enabled"),
            "profile": read_value("/proc/self/attr/current"),
        },
        "selinux": {
            "present": os.path.isdir("/sys/fs/selinux"),
            "enforce": read_value("/sys/fs/selinux/enforce"),
        },
    }
    unshare = {}
    if shutil.which("unshare") is None:
        unshare["error"] = "unshare not found"
    else:
        for name, argv in UNSHARE_TESTS:
            record = run(argv, timeout=10)
            unshare[name] = {"argv": argv, "rc": record.get("rc"), "ok": record.get("rc") == 0,
                             "stderrTail": tail(record.get("stderr"), 300) or None}
            if record.get("error") or record.get("timedOut"):
                unshare[name]["error"] = record.get("error") or "timed out"
    result["unshare"] = unshare
    result["tmpfsMount"] = _tmpfs_mount_test()
    return result


def _busy_loop(iterations=200000):
    total = 0
    for value in range(iterations):
        total += value * value
    return total


def _perf_event_count(syscall_nr, perf_type, config):
    import ctypes  # imported lazily: only meaningful on Linux

    libc = ctypes.CDLL(None, use_errno=True)
    syscall = libc.syscall
    syscall.restype = ctypes.c_long
    attr = (ctypes.c_char * PERF_ATTR_SIZE).from_buffer_copy(build_perf_event_attr(perf_type, config))
    fd = syscall(ctypes.c_long(syscall_nr), ctypes.byref(attr), ctypes.c_int(0), ctypes.c_int(-1),
                 ctypes.c_int(-1), ctypes.c_ulong(PERF_FLAG_FD_CLOEXEC))
    if fd < 0:
        number = ctypes.get_errno()
        return {"ok": False, "errno": number, "errnoName": errno_name(number)}
    try:
        _busy_loop()
        data = os.read(fd, 8)
    finally:
        os.close(fd)
    if len(data) != 8:
        return {"ok": False, "error": "short read of {} bytes".format(len(data))}
    return {"ok": True, "value": struct.unpack("=Q", data)[0]}


def section_perf():
    machine = platform.machine().lower()
    result = {"machine": machine}
    syscall_nr = PERF_EVENT_OPEN_NR.get(machine)
    events = {}
    if syscall_nr is None:
        result["error"] = "no perf_event_open syscall number known for {}".format(machine)
    else:
        result["syscallNr"] = syscall_nr
        for name, perf_type, config in PERF_EVENTS:
            try:
                events[name] = _perf_event_count(syscall_nr, perf_type, config)
            except Exception as exc:
                events[name] = {"ok": False, "error": describe_exception(exc)}
    result["events"] = events
    result["paranoid"] = to_int(read_value("/proc/sys/kernel/perf_event_paranoid"))
    if shutil.which("perf"):
        version = run(["perf", "--version"], timeout=10)
        result["perfVersion"] = first_line(version.get("stdout")) or tail(version.get("stderr"), 300)
        stat_run = run(["perf", "stat", "-e", "task-clock,cycles,instructions", "true"], timeout=20)
        result["perfStat"] = {"rc": stat_run.get("rc"), "tail": tail(stat_run.get("stderr") or stat_run.get("stdout"), 1200)}
    else:
        result["perfVersion"] = None
    return result


TOOL_NAMES = (
    "gcc", "g++", "clang", "cc", "make", "cmake", "ninja", "git", "python3", "pip3", "node",
    "npm", "go", "rustc", "cargo", "java", "docker", "podman", "apptainer", "singularity",
    "unshare", "systemctl", "sudo", "curl", "wget", "openssl", "tailscale", "ssh", "sshd",
    "rsync", "tmux", "screen", "htop", "perf", "strace", "gdb", "qemu-system-x86_64", "nvidia-smi",
)
TOOL_VERSION_ARGS = {
    "java": ["-version"], "go": ["version"], "ssh": ["-V"], "sshd": ["-V"], "tmux": ["-V"],
    "screen": ["-v"], "openssl": ["version"], "tailscale": ["version"], "strace": ["-V"],
}


def _tool_info(name):
    path = shutil.which(name)
    if path is None:
        return {"path": None}
    record = run([path] + TOOL_VERSION_ARGS.get(name, ["--version"]), timeout=TOOL_TIMEOUT)
    version = first_line(record.get("stdout")) or first_line(record.get("stderr"))
    info = {"path": path, "version": version[:200] if version else None, "rc": record.get("rc")}
    if record.get("timedOut"):
        info["timedOut"] = True
    if record.get("error"):
        info["error"] = record["error"]
    return info


def section_tools():
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        infos = list(pool.map(_tool_info, TOOL_NAMES))
    return dict(zip(TOOL_NAMES, infos))


def _socket_inode_owners():
    owners = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        fd_dir = os.path.join("/proc", pid, "fd")
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        comm = read_value(os.path.join("/proc", pid, "comm"))
        for fd in fds:
            try:
                target = os.readlink(os.path.join(fd_dir, fd))
            except OSError:
                continue
            if target.startswith("socket:["):
                owners.setdefault(int(target[8:-1]), []).append({"name": comm, "pid": int(pid)})
    return owners


def section_processes():
    processes = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        status = parse_status_fields(read_text(os.path.join("/proc", pid, "status"), 16384))
        if not status:
            continue
        rss = status.get("VmRSS")
        rss_kb = to_int(rss.split()[0]) if rss else 0
        cmdline = (read_text(os.path.join("/proc", pid, "cmdline"), 8192) or "").replace("\0", " ").strip()
        processes.append({"pid": int(pid), "comm": status.get("Name"), "rssKb": rss_kb or 0,
                          "cmdline": cmdline[:160]})
    processes.sort(key=lambda item: item["rssKb"], reverse=True)
    pid1 = next((item for item in processes if item["pid"] == 1), None)
    result = {
        "pid1": {"comm": pid1["comm"], "cmdline": pid1["cmdline"]} if pid1 else None,
        "count": len(processes),
        "topByRss": processes[:15],
    }
    ss = run(["ss", "-ltnpH"], timeout=10)
    if ss.get("rc") == 0:
        result["listeningSource"] = "ss"
        result["listening"] = parse_ss_listen(ss["stdout"])
    else:
        listening = parse_proc_net_tcp(read_text("/proc/net/tcp")) + parse_proc_net_tcp(read_text("/proc/net/tcp6"), ipv6=True)
        owners = _socket_inode_owners() if listening else {}
        for item in listening:
            item["processes"] = owners.get(item.pop("inode"), [])
        result["listeningSource"] = "proc"
        result["listening"] = listening
    return result


RLIMIT_NAMES = ("NOFILE", "NPROC", "AS", "STACK", "CORE", "MEMLOCK")


def section_limits():
    import resource  # Unix-only; imported lazily

    def fmt(value):
        return "unlimited" if value == resource.RLIM_INFINITY else value

    rlimits = {}
    for name in RLIMIT_NAMES:
        constant = getattr(resource, "RLIMIT_" + name, None)
        if constant is None:
            continue
        soft, hard = resource.getrlimit(constant)
        rlimits[name] = {"soft": fmt(soft), "hard": fmt(hard)}
    return {
        "rlimits": rlimits,
        "fileMax": to_int(read_value("/proc/sys/fs/file-max")),
        "fileNr": read_value("/proc/sys/fs/file-nr"),
        "pidMax": to_int(read_value("/proc/sys/kernel/pid_max")),
        "threadsMax": to_int(read_value("/proc/sys/kernel/threads-max")),
    }


def section_env():
    return filter_env(dict(os.environ))


def section_colab():
    paths = {}
    for path in ("/content", "/content/drive", "/datalab", "/opt/google"):
        entry = {"exists": os.path.exists(path)}
        if entry["exists"]:
            entry["isDir"] = os.path.isdir(path)
            entry["isMount"] = os.path.ismount(path)
            if path == "/content/drive":
                entry["note"] = "not walked (Drive FUSE mount)"
            elif entry["isDir"]:
                entry["size"] = bounded_tree_size(path)
            else:
                entry["sizeBytes"] = os.path.getsize(path)
        paths[path] = entry
    packages = {}
    for site in sorted(glob.glob("/usr/local/lib/python3*/dist-packages")):
        try:
            names = os.listdir(site)
        except OSError:
            continue
        packages[site] = len([name for name in names if name.endswith((".dist-info", ".egg-info"))])
    pip = run(["pip3", "--version"], timeout=10)
    jupyter = run(["jupyter", "--version"], timeout=15)
    var_colab = sorted(os.listdir("/var/colab")) if os.path.isdir("/var/colab") else None
    return {
        "paths": paths,
        "distPackagesCounts": packages,
        "pip3Version": first_line(pip.get("stdout")) or pip.get("error"),
        "jupyterVersion": first_line(jupyter.get("stdout")) or jupyter.get("error"),
        "varColab": var_colab,
    }


def measured_resolution_ns(clock_ns, samples=1000, max_spins=1000000):
    """Smallest observed non-zero step of ``clock_ns`` (ns)."""
    best = None
    for _ in range(samples):
        start = clock_ns()
        current = clock_ns()
        spins = 0
        while current == start and spins < max_spins:
            current = clock_ns()
            spins += 1
        delta = current - start
        if delta > 0 and (best is None or delta < best):
            best = delta
    return best


def section_time():
    base = "/sys/devices/system/clocksource/clocksource0"
    result = {
        "clocksource": read_value(os.path.join(base, "current_clocksource")),
        "clocksourcesAvailable": (read_value(os.path.join(base, "available_clocksource")) or "").split() or None,
    }
    if shutil.which("timedatectl"):
        show = run(["timedatectl", "show"], timeout=10)
        if show.get("rc") == 0:
            fields = dict(line.split("=", 1) for line in show["stdout"].splitlines() if "=" in line)
            result["timedatectl"] = {key: fields.get(key) for key in ("Timezone", "NTP", "NTPSynchronized", "CanNTP")}
        else:
            result["timedatectl"] = {"rc": show.get("rc"), "error": show.get("error") or tail(show.get("stderr"), 200)}
    else:
        result["timedatectl"] = None
    clocks = {}
    for name in ("monotonic", "time", "perf_counter"):
        info = time.get_clock_info(name)
        clocks[name] = {"implementation": info.implementation, "resolution": info.resolution,
                        "monotonic": info.monotonic, "adjustable": info.adjustable}
    result["clockInfo"] = clocks
    result["measuredResolutionNs"] = {
        "monotonic": measured_resolution_ns(time.monotonic_ns),
        "time": measured_resolution_ns(time.time_ns),
    }
    return result


def _device_check(path):
    entry = {"exists": os.path.exists(path)}
    if entry["exists"]:
        try:
            fd = os.open(path, os.O_RDWR | getattr(os, "O_CLOEXEC", 0))
            os.close(fd)
            entry["openRw"] = True
        except OSError as exc:
            entry["openRw"] = False
            entry["errno"] = errno_name(exc.errno)
    return entry


def _tail_or_ok(record):
    if record.get("rc") == 0:
        return {"ok": True}
    return {"ok": False, "rc": record.get("rc"), "error": record.get("error") or tail(record.get("stderr"), 200)}


FLEET_MOUNTS = (
    # name, fstype, source, options
    ("proc", "proc", "proc", None),
    ("tmpfs", "tmpfs", "gcp-probe", "size=1m"),
    ("cgroup2", "cgroup2", "cgroup2", None),
    ("sysfs", "sysfs", "sysfs", None),
    ("devpts", "devpts", "devpts", "newinstance,ptmxmode=0666"),
    ("mqueue", "mqueue", "mqueue", None),
)
FLEET_NODES = (("tun", 10, 200), ("loop-control", 10, 237))


def _private_mount_namespace():
    """(argv prefix, unshare's own result): ["unshare", "-m"] when a private mount namespace can be made,
    else [] - so a refused unshare is recorded as itself, never as the failure of what would run inside."""
    if not shutil.which("unshare"):
        return [], {"ok": False, "error": "not found"}
    record = _tail_or_ok(run(["unshare", "-m", "true"], timeout=10))
    return (["unshare", "-m"] if record["ok"] else []), record


def _fleet_mount_tests(scratch):
    """Each filesystem type mounted in a private mount namespace: the mount vanishes with it.

    `unshare` is unshare -m's own result; when it is refused the mounts are not tried (outside a private
    namespace they would land in the runtime's own), and each type says so instead of failing.
    """
    if not (shutil.which("unshare") and shutil.which("mount")):
        return {"error": "unshare or mount not found"}
    private, unshare = _private_mount_namespace()
    if not private:
        return {"unshare": unshare, "error": "unshare -m refused: no private mount namespace to mount in"}
    results = {"unshare": unshare}
    for name, fstype, source, options in FLEET_MOUNTS:
        target = os.path.join(scratch, "mnt-" + name)
        try:
            os.mkdir(target)
        except OSError as exc:
            results[name] = {"ok": False, "error": describe_exception(exc)}
            continue
        argv = ["unshare", "-m", "mount", "-t", fstype] + (["-o", options] if options else []) + [source, target]
        results[name] = _tail_or_ok(run(argv, timeout=10))
    return results


OVERLAY_ON_TMPFS = (
    # $1 tmpfs mount point, $2 lower dir, $3 merged dir: upper and work on a fresh tmpfs, and a file written
    # through the overlay must land in the upper dir.
    'mount -t tmpfs -o size=8m gcp-probe "$1" && mkdir "$1/u" "$1/w" && '
    'mount -t overlay overlay -o "lowerdir=$2,upperdir=$1/u,workdir=$1/w" "$3" && '
    'touch "$3/probe" && test -e "$1/u/probe"'
)


def _fleet_overlay_tests(scratch):
    """overlayfs as a container runtime mounts it, two ways.

    overlayMount: upper and work dirs on the runtime's root filesystem, which
    is itself an overlay (observed to fail: overlayfs refuses an overlay
    upper dir). overlayMountTmpfs: upper and work on a fresh tmpfs, the
    variant Apptainer's --writable-tmpfs and nested guests use. Both run in
    a private mount namespace (unshare -m), so every mount vanishes with it;
    without unshare, or when unshare -m itself is refused, they are made here
    and unmounted again. `overlayUnshare` is unshare -m's own result, kept
    apart: its refusal is not an overlay failure.
    """
    lower, upper, work, merged, tmp, merged2 = (os.path.join(scratch, d) for d in ("l", "u", "w", "m", "t", "m2"))
    for d in (lower, upper, work, merged, tmp, merged2):
        os.mkdir(d)
    private, unshare = _private_mount_namespace()
    results = {"overlayUnshare": unshare, "overlayPrivateNamespace": bool(private)}
    options = "lowerdir={},upperdir={},workdir={}".format(lower, upper, work)
    overlay = run(private + ["mount", "-t", "overlay", "overlay", "-o", options, merged], timeout=10)
    results["overlayMount"] = _tail_or_ok(overlay)
    on_tmpfs = run(private + ["sh", "-c", OVERLAY_ON_TMPFS, "sh", tmp, lower, merged2], timeout=15)
    results["overlayMountTmpfs"] = _tail_or_ok(on_tmpfs)
    if not private:
        for target in (merged, merged2, tmp):  # innermost first
            run(["umount", target], timeout=10)
    return results


def _fleet_mknod_tests(scratch):
    """Character device nodes made in a scratch directory (never /dev), then opened: the device cgroup decides."""
    results = {}
    for name, major, minor in FLEET_NODES:
        path = os.path.join(scratch, name)
        entry = {"device": "c {} {}".format(major, minor)}
        try:
            os.mknod(path, stat.S_IFCHR | 0o600, os.makedev(major, minor))
            entry["mknod"] = True
        except (OSError, AttributeError) as exc:
            entry["mknod"] = False
            entry["errno"] = errno_name(getattr(exc, "errno", None)) if isinstance(exc, OSError) else str(exc)
        if entry["mknod"]:
            try:
                os.close(os.open(path, os.O_RDWR | getattr(os, "O_CLOEXEC", 0)))
                entry["openRw"] = True
            except OSError as exc:
                entry["openRw"] = False
                entry["openErrno"] = errno_name(exc.errno)
            try:
                os.unlink(path)
            except OSError:
                pass
        results[name] = entry
    return results


def _cgroupfs_rw():
    mount = find_mount(parse_mountinfo(read_text("/proc/self/mountinfo")), "/sys/fs/cgroup") or {}
    options = (mount.get("options") or "").split(",")
    result = {"fstype": mount.get("fstype"), "mountPoint": mount.get("mountPoint"),
              "readOnly": "ro" in options if mount else None}
    if shutil.which("unshare"):
        # A bind remount changes only this mount's own flag, and only in the private
        # namespace unshare made: nothing to restore, the runtime's mount is untouched.
        result["remountRw"] = _tail_or_ok(run(["unshare", "-m", "sh", "-c",
                                               "mount -o remount,bind,rw /sys/fs/cgroup"], timeout=10))
    return result


def _own_ipv4():
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))  # UDP: picks the route, sends nothing
            return sock.getsockname()[0]
        finally:
            sock.close()
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return None


def _jupyter_exposure():
    """Whether Colab's Jupyter API answers without a token at the container's own address.

    A 200 means any process (or nested guest) that can open a TCP connection
    there can start a kernel and run code as root. Only the status is kept.
    """
    address = _own_ipv4()
    result = {"address": address}
    if address:
        for port in (9000, 8080):
            record, _body = http_get("http://{}:{}/api/kernels".format(address, port), timeout=3, use_proxy=False,
                                     max_bytes=64)
            result[str(port)] = {key: record[key] for key in ("status", "error") if key in record}
    return result


def section_fleet():
    """What a VPS-style fleet setup needs: init, devices, net admin, cgroups, mounts, kernel hardening,
    and whether the runtime's Jupyter API is open to anything that can reach the container's address.

    Every mount test runs in a private mount namespace, device nodes are made
    in a scratch directory, and everything made is removed again.
    """
    import tempfile

    result = {}
    result["apparmorLabel"] = read_value("/proc/self/attr/apparmor/current") or read_value("/proc/self/attr/current")
    try:
        result["pid1"] = {"comm": read_value("/proc/1/comm"),
                          "cmdline": (read_text("/proc/1/cmdline") or "").replace("\0", " ").strip()[:200]}
    except Exception as exc:  # noqa: BLE001 (report, never raise)
        result["pid1"] = {"error": describe_exception(exc)}
    result["systemdRunning"] = os.path.isdir("/run/systemd/system")
    result["devices"] = {path: _device_check(path) for path in
                         ("/dev/net/tun", "/dev/fuse", "/dev/kvm", "/dev/loop-control", "/dev/vhost-net")}
    result["loopDevices"] = len([n for n in os.listdir("/dev") if re.fullmatch(r"loop\d+", n)]) if os.path.isdir("/dev") else None
    caps = (read_text("/proc/self/status") or "")
    eff = re.search(r"^CapEff:\s*([0-9a-f]+)", caps, re.M)
    if eff:
        value = int(eff.group(1), 16)
        result["capNetAdmin"] = bool(value & (1 << 12))
        result["capSysModule"] = bool(value & (1 << 16))
        result["capSysAdmin"] = bool(value & (1 << 21))
    result["libModules"] = os.path.isdir("/lib/modules/" + os.uname().release)
    result["procSysWritable"] = os.access("/proc/sys/net/ipv4/ip_forward", os.W_OK)
    result["ipForward"] = read_value("/proc/sys/net/ipv4/ip_forward")
    # Network admin in the container's own netns (bridges, tun, iptables need it).
    if shutil.which("ip"):
        name = "gcpdummy0"
        added = run(["ip", "link", "add", name, "type", "dummy"], timeout=10)
        result["ipLinkAddDummy"] = _tail_or_ok(added)
        if added.get("rc") == 0:
            run(["ip", "link", "del", name], timeout=10)
        # ... and inside a fresh user+net namespace, where an unprivileged user owns it.
        if shutil.which("unshare"):
            nested = run(["unshare", "-Urn", "sh", "-c", "ip link add v0 type veth peer name v1 && ip link set v0 up"],
                         timeout=15)
            result["vethInUserNetns"] = _tail_or_ok(nested)
    if shutil.which("iptables"):
        result["iptables"] = _tail_or_ok(run(["iptables", "-L", "-n"], timeout=10))
    # cgroup v2 delegation: can we make a child group and enable controllers?
    base = "/sys/fs/cgroup"
    probe_group = os.path.join(base, "gcp-probe")
    try:
        os.mkdir(probe_group)
        result["cgroupMkdir"] = True
        try:
            controllers = read_value(os.path.join(base, "cgroup.subtree_control"))
            result["cgroupSubtreeControl"] = controllers
        finally:
            os.rmdir(probe_group)
    except OSError as exc:
        result["cgroupMkdir"] = False
        result["cgroupMkdirError"] = errno_name(exc.errno)
    # Mounts a container runtime would make.
    scratch = tempfile.mkdtemp(prefix="gcp-fleet-")
    try:
        result.update(_fleet_overlay_tests(scratch))
        image = os.path.join(scratch, "img")
        with open(image, "wb") as handle:
            handle.truncate(8 << 20)
        loop = run(["losetup", "--find", "--show", image], timeout=10)
        result["loopAttach"] = _tail_or_ok(loop)
        if loop.get("rc") == 0 and (loop.get("stdout") or "").strip():
            run(["losetup", "-d", loop["stdout"].strip()], timeout=10)
    except Exception as exc:  # noqa: BLE001
        result["mountError"] = describe_exception(exc)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    extras = (
        ("fsMounts", _fleet_mount_tests, True),
        ("mknod", _fleet_mknod_tests, True),
        ("cgroupfs", _cgroupfs_rw, False),
        ("kernelHardening", lambda: kernel_hardening(read_text("/proc/version"),
                                                     parse_kernel_cmdline(read_text("/proc/cmdline"))), False),
        ("jupyterUnauthenticated", _jupyter_exposure, False),
    )
    for key, check, needs_scratch in extras:
        scratch = None
        try:
            if needs_scratch:
                scratch = tempfile.mkdtemp(prefix="gcp-fleet-")
                result[key] = check(scratch)
            else:
                result[key] = check()
        except Exception as exc:  # noqa: BLE001 (report, never raise)
            result[key] = {"error": describe_exception(exc)}
        finally:
            if scratch:
                shutil.rmtree(scratch, ignore_errors=True)
    result["tools"] = {name: bool(shutil.which(name)) for name in
                       ("incus", "lxc", "lxd", "docker", "podman", "runc", "crun", "systemd-nspawn", "debootstrap",
                        "apt-get", "iptables", "nft", "ip", "tailscale", "sshd")}
    sshd_ports = []
    for line in (read_text("/proc/net/tcp") or "").splitlines()[1:]:
        parts = line.split()
        if len(parts) > 3 and parts[3] == "0A":
            sshd_ports.append(int(parts[1].split(":")[1], 16))
    result["listeningTcpPorts"] = sorted(set(sshd_ports))
    return result


SECTIONS = (
    ("os", section_os),
    ("cpu", section_cpu),
    ("cgroup", section_cgroup),
    ("memory", section_memory),
    ("storage", section_storage),
    ("network", section_network),
    ("gce", section_gce),
    ("virt", section_virt),
    ("kvm", section_kvm),
    ("security", section_security),
    ("perf", section_perf),
    ("tools", section_tools),
    ("processes", section_processes),
    ("limits", section_limits),
    ("env", section_env),
    ("colab", section_colab),
    ("time", section_time),
    ("fleet", section_fleet),
)


# --------------------------------------------------------------------------
# Summary and entry point
# --------------------------------------------------------------------------


def _gib(value):
    return "{:.1f} GiB".format(value / float(1 << 30)) if isinstance(value, (int, float)) else "?"


def human_summary(result):
    """A few lines for a person reading stderr; tolerant of failed sections."""
    lines = []

    def section(name):
        value = result.get(name)
        return value if isinstance(value, dict) else {}

    osinfo = section("os")
    lines.append("os: {} kernel {} ({})".format(osinfo.get("prettyName"), osinfo.get("kernelRelease"), osinfo.get("machine")))
    cpu = section("cpu")
    info = cpu.get("cpuinfo") or {}
    lines.append("cpu: {} | os.cpu_count={} affinity={} | avx2={} avx512f={} vmx={} svm={} hypervisor={}".format(
        info.get("modelName"), cpu.get("osCpuCount"), cpu.get("affinityCount"),
        *[(cpu.get("features") or {}).get(name) for name in ("avx2", "avx512f", "vmx", "svm", "hypervisor")]))
    cgroup = section("cgroup")
    lines.append("cgroup: {} effectiveCpus={} memoryLimit={}".format(
        cgroup.get("version"), cgroup.get("effectiveCpus"),
        _gib(cgroup.get("memoryLimitBytes")) if cgroup.get("memoryLimitBytes") else "none"))
    meminfo = section("memory").get("meminfo") or {}
    lines.append("memory: total {} available {} swap {}".format(
        _gib(meminfo.get("MemTotal")), _gib(meminfo.get("MemAvailable")), _gib(meminfo.get("SwapTotal"))))
    for row in section("storage").get("df") or []:
        lines.append("disk: {} {} size {} avail {} ({})".format(
            row.get("mountPoint"), row.get("fstype"), _gib(row.get("sizeBytes")), _gib(row.get("availBytes")),
            ",".join(row.get("paths") or [])))
    egress = section("network").get("egress") or {}
    lines.append("egress: {} {} {} {}".format(egress.get("ip"), egress.get("city"), egress.get("country"), egress.get("org")))
    gce = section("gce")
    zone = ((gce.get("values") or {}).get("instance/zone") or {}).get("value")
    machine_type = ((gce.get("values") or {}).get("instance/machine-type") or {}).get("value")
    lines.append("gce: zone={} machineType={}".format(zone, machine_type))
    virt = section("virt")
    lines.append("virt: detect={} container={} runtime={} gvisor={}".format(
        virt.get("systemdDetectVirt"), virt.get("systemdDetectVirtContainer"),
        virt.get("containerRuntimeGuess"), (virt.get("gvisor") or {}).get("likely")))
    kvm = section("kvm")
    lines.append("kvm: exists={} open={} api={}".format(
        kvm.get("exists"), (kvm.get("open") or {}).get("ok"), kvm.get("apiVersion")))
    lines.append("failed sections: {}".format(", ".join(result.get("failedSections") or []) or "none"))
    return "\n".join(lines)


def parse_args(argv):
    names = [name for name, _ in SECTIONS]
    parser = argparse.ArgumentParser(description="gc_profile guest host inventory")
    parser.add_argument("--only", default="", help="comma-separated sections to run ({})".format(",".join(names)))
    parser.add_argument("--skip", default="", help="comma-separated sections to skip")
    args = parser.parse_args(argv)
    only = [item.strip() for item in args.only.split(",") if item.strip()]
    skip = {item.strip() for item in args.skip.split(",") if item.strip()}
    unknown = [item for item in list(only) + sorted(skip) if item not in names]
    if unknown:
        parser.error("unknown section(s): {}".format(", ".join(unknown)))
    return [name for name in names if (not only or name in only) and name not in skip]


def main(argv=None):
    selected = parse_args(sys.argv[1:] if argv is None else argv)
    started_monotonic = time.monotonic()
    result = {"schema": SCHEMA, "kind": KIND, "version": VERSION, "startedAt": utc_now()}
    section_seconds = {}
    failed = []
    for name, function in SECTIONS:
        if name not in selected:
            continue
        log("probe: {} ...".format(name))
        began = time.monotonic()
        try:
            result[name] = function()
        except Exception as exc:
            result[name] = {"error": describe_exception(exc)}
            failed.append(name)
        section_seconds[name] = round(time.monotonic() - began, 3)
    result["sectionSeconds"] = section_seconds
    result["failedSections"] = failed
    result["finishedAt"] = utc_now()
    result["durationSeconds"] = round(time.monotonic() - started_monotonic, 3)
    try:
        log(human_summary(result))
    except Exception as exc:  # the summary is cosmetic; never lose the result over it
        log("probe: summary failed: {}".format(describe_exception(exc)))
    sys.stdout.write(format_result_line(result) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
