# SPDX-License-Identifier: 0BSD
"""A bounded HTTPS body transfer from a compute lease."""

import math

from . import compute_network

DEFAULT_URL = (
    "https://files.pythonhosted.org/packages/"
    "71/46/17f022dd3e953bf20a04a028a21ec746d942f8d2af30fa0f124fa0e6a684/"  # PinnedDigest: wheel path from uv.lock.
    "pygments-2.21.0-py3-none-any.whl"
)
LEGACY_URL = "https://speed.cloudflare.com/__down?bytes=1000000"
SIZE = 1_000_000

# The child has a wall-clock deadline even when the server continues to send one byte at a time.
# Only the body time measures throughput. A failure before response headers has no speed.
GET = r"""
import http.client, json, os, re, signal, sys, time, urllib.error, urllib.request

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None

def deadline(signum, frame):
    raise TimeoutError

def fetch(url, size):
    os.environ["no_proxy"] = ""
    os.environ["NO_PROXY"] = ""
    opener = urllib.request.build_opener(NoRedirect())
    request = urllib.request.Request(url, headers={"Range": f"bytes=0-{size-1}", "Accept-Encoding": "identity"})
    count, expected, started, code, state = 0, size, None, "transport", "unavailable"
    signal.signal(signal.SIGALRM, deadline)
    signal.setitimer(signal.ITIMER_REAL, 8)
    try:
        with opener.open(request, timeout=8) as reply:
            code = str(reply.status)
            length = reply.headers.get("Content-Length")
            if reply.status == 206:
                span = re.fullmatch(r"bytes 0-([0-9]+)/(\*|[0-9]+)", reply.headers.get("Content-Range", ""), re.I)
                if not span or int(span[1]) >= size or (span[2] != "*" and int(span[1]) >= int(span[2])):
                    return dict(code=code, bytes=0, sample_bytes=size, seconds=0, state="wrong_size")
                expected = int(span[1]) + 1
            elif length is not None and 0 < int(length) <= size:
                expected = int(length)
            if reply.status not in (200, 206) or (length is not None and int(length) != expected):
                state = "wrong_size"
            elif reply.headers.get("Content-Encoding", "identity").lower() != "identity":
                state = "encoded"
            else:
                started = time.monotonic()
                while count < expected:
                    block = reply.read1(min(expected - count, 65536))
                    if not block:
                        break
                    count += len(block)
                if reply.status == 200 and length is None and count:
                    expected = count
                state = "complete" if count == expected else "short"
    except TimeoutError:
        state = "body_timeout" if started is not None else "unavailable"
    except urllib.error.HTTPError as exc:
        code = str(exc.code)
        exc.close()
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    return dict(code=code, bytes=count, sample_bytes=expected, seconds=0 if started is None else time.monotonic()-started, state=state)
print(json.dumps(fetch(sys.argv[1], int(sys.argv[2]))))
"""

REMOTE = (
    "DOWNLOAD_PROGRAM = "
    + repr(GET)
    + "\nDOWNLOAD_SIZE = "
    + str(SIZE)
    + r"""
def fetch_download(url):
    stamp = time.monotonic()
    before = cpu_snapshot()
    try:
        reply = run_request([sys.executable, "-IB", "-c", DOWNLOAD_PROGRAM, url, str(DOWNLOAD_SIZE)], timeout=10)
        result = json.loads(reply.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        result = dict(code="transport", bytes=0, seconds=0, state="unavailable")
    if saturated(before):
        result["busy"] = True
    return stamp, result
"""
)


def effective_url(value):
    return DEFAULT_URL if value in (None, LEGACY_URL) else value


def target(value):
    return compute_network.targets([effective_url(value)])[0]


def observation(raw, url, now, *, timing_error_s=0):
    if not raw:
        return None
    age, result = raw
    count, seconds, state, code = (result[k] for k in ("bytes", "seconds", "state", "code"))
    expected = result.get("sample_bytes", SIZE)
    if (
        type(expected) is not int
        or not 0 < expected <= SIZE
        or type(age) not in (float, int)
        or not 0 <= age <= 86400
        or type(count) is not int
        or not 0 <= count <= expected
        or type(seconds) not in (float, int)
        or not math.isfinite(seconds)
        or not 0 <= seconds <= 60
        or state not in ("complete", "body_timeout", "unavailable", "wrong_size", "encoded", "short")
        or not isinstance(code, str)
        or not (code == "transport" or code.isascii() and code.isdigit() and len(code) == 3)
    ):
        raise ValueError("invalid download observation")
    rate = None
    if (
        state in ("complete", "body_timeout")
        and code in ("200", "206")
        and seconds > 0
        and ((state == "body_timeout" and seconds >= 2) or (state == "complete" and count == expected))
    ):
        rate = round(count / seconds / 1_000_000, 4)
    return dict(
        at=now - age,
        **({"busy": True} if result.get("busy") is True else {}),
        **({"timing_error_s": timing_error_s} if timing_error_s else {}),
        target=compute_network.target_id(url),
        bytes=count,
        sample_bytes=expected,
        seconds=seconds,
        code=code,
        state=state,
        mb_s=rate,
    )


# Called under the timer's existing probe lock. HEAD results retain their original disk format.
TIMER = r"""
import hashlib, os, stat, tempfile
def read_download_record(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return None
        return json.load(stream) if os.fstat(stream.fileno()).st_size <= 4096 else None

def write_download_record(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = stream.name
        try:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

def collect_download(path, boot, url):
    try:
        data = read_download_record(path)
        if data is None:
            return None
        path.unlink()
        previous_boot, digest, stamp, answer = data
        age = time.monotonic() - stamp
        if boot == previous_boot and digest == hashlib.sha256(url.encode()).hexdigest() and 0 <= age < 86400:
            return [age, answer]
    except (OSError, TypeError, ValueError):
        pass
    return None

def save_download(path, boot, url):
    # The existing probe lock serializes reservations on the lease, even across controller restores.
    budget = path.with_name("network-download-budget")
    now, wall = time.monotonic(), time.time()
    try:
        saved = read_download_record(budget)
        if saved is not None:
            old_boot, previous, previous_wall = saved
            elapsed = now - previous if old_boot == boot else wall - previous_wall
            if elapsed < 21600:
                return
        elif budget.exists():
            return
        write_download_record(budget, [boot, now, wall])
    except (OSError, TypeError, ValueError):
        return
    stamp, result = fetch_download(url)
    write_download_record(path, [boot, hashlib.sha256(url.encode()).hexdigest(), stamp, result])
"""


def reserve(manager, row, now):
    """Charge the lease before dispatch. Losing the reply or changing the target cannot buy another probe."""
    from filelock import Timeout
    from .compute_draft import local, service_time, state
    from .compute_record import quiet_deadline
    from .errors import BridgeError

    def due(member):
        last = member.get("download_attempt_at")
        return (last is None or last > now or now - last >= 21600) and quiet_deadline(member) <= service_time(now)

    worker = row["compute"].get("generation")
    if not worker or not due(row["compute"]):
        return False
    try:
        with state(manager, worker, wait=0):
            current = manager.record(worker)
            if not current or current.get("state") != "running" or not due(current["compute"]):
                return False
            local(manager, worker, current)
            current["compute"]["download_attempt_at"] = now
            manager._store(worker, current)
    except (Timeout, OSError, BridgeError):
        return False
    return True


def remember(member, sample, boot, now):
    if not sample:
        return
    sample = dict(sample, boot=boot)
    if sample["at"] < compute_network.settled_after(member):
        sample["warming_up"] = True
    rows = [*member.get("download_history", []), sample]
    recent = {(r["at"], r["target"], r["boot"]): r for r in rows if now - 86400 < r["at"] <= now}
    member["download_history"] = [recent[key] for key in sorted(recent)[-96:]]


def histories(members, boots, now):
    return {
        name: [s for s in m.get("download_history", []) if s["boot"] == boots[name] and now - 86400 < s["at"] <= now]
        for name, m in members.items()
    }


def comparable(sample):
    return not sample.get("busy") and not sample.get("warming_up")


def together(a, b):
    return abs(a["at"] - b["at"]) + max(a.get("timing_error_s", 0), b.get("timing_error_s", 0)) <= 30


def baseline(sample, peers, batch):
    from statistics import median

    if not comparable(sample):
        return None
    size = sample.get("sample_bytes", SIZE)
    simultaneous = [sample]
    if batch:
        simultaneous.extend(
            s for s in batch if comparable(s) and s["target"] == sample["target"] and together(s, sample)
        )
    daily = []
    for history in peers:
        eligible = [
            s
            for s in history
            if comparable(s) and s["target"] == sample["target"] and sample["at"] - 86400 < s["at"] <= sample["at"] + 30
        ]
        if not eligible:
            continue
        if not batch:
            nearest = min(eligible, key=lambda s: abs(sample["at"] - s["at"]))
            if together(nearest, sample):
                simultaneous.append(nearest)
        values = [
            s["mb_s"]
            for s in eligible
            if s["mb_s"] is not None
            and s.get("sample_bytes", SIZE) == size
            and not (s.get("comparison") or {}).get("outage")
        ]
        if values:
            daily.append(median(values))
    if len(simultaneous) > 1:
        failures = sum(s["mb_s"] is None or s["state"] == "body_timeout" for s in simultaneous)
        if compute_network.outage(failures, len(simultaneous)):
            return dict(outage=True, machines=len(simultaneous), failed=failures, scope="call" if batch else "together")
    rates = [s["mb_s"] for s in simultaneous if s["mb_s"] is not None and s.get("sample_bytes", SIZE) == size]
    scope = "call" if batch else "together"
    if len(rates) < 3:
        rates = daily + ([sample["mb_s"]] if sample["mb_s"] is not None else [])
        scope = "day"
    if len(rates) >= 3:
        return dict(median_mb_s=median(rates), machines=len(rates), scope=scope)
    return None


def compare(name, histories, batch):
    """One vote per lease. Preserve observed cohort medians when a spare later leaves the registry."""
    rows = histories[name]
    if not rows:
        return []
    result = list(rows)
    peers = [history for other, history in histories.items() if other != name and history]
    for index in range(len(rows) - 1, -1, -1):
        sample = rows[index]
        previous = sample.get("comparison")
        if previous and previous.get("scope") == "call":
            continue
        # A cached historical comparison only needs revisiting while its contemporaries can still arrive.
        if previous and rows[-1]["at"] - sample["at"] > 900:
            continue
        cohort = (
            [value for key, value in batch.items() if key != name]
            if (batch.get(name) or {}).get("at") == sample["at"]
            else []
        )
        found = baseline(sample, peers, cohort)
        if (
            found
            and previous
            and previous.get("scope") == found.get("scope") == "together"
            and found["machines"] < previous["machines"]
        ):
            continue
        if found and (not previous or found.get("scope") != "day" or previous.get("scope") == "day"):
            result[index] = dict(sample, comparison=found)
    return result


def fault(rows, now, *, after=0):
    """Two independent low looks at the currently selected object and boot."""
    if not rows:
        return None
    latest = rows[-1]
    slow = []
    for row in reversed(rows):
        if (row["boot"], row["target"]) != (latest["boot"], latest["target"]) or not now - 86400 < row["at"] <= now:
            continue
        if not comparable(row) or row["at"] < after:
            continue
        comparison = row.get("comparison") or {}
        middle = comparison.get("median_mb_s")
        if not middle or row["mb_s"] is None:
            continue
        if 3 * row["mb_s"] > middle:
            break
        if comparison.get("scope") == "day":
            continue
        if not slow or slow[-1]["at"] - row["at"] >= 5:
            slow.append(row)
    if len(slow) >= 2:
        return dict(
            since=slow[-1]["at"], at=slow[0]["at"], mb_s=slow[0]["mb_s"], looks=len(slow), **slow[0]["comparison"]
        )
    return None


def latest(member, now, boot):
    url = effective_url(member.get("download_url"))
    for row in reversed(member.get("download_history", [])):
        if row["boot"] == boot and row["target"] == compute_network.target_id(url) and now - 86400 < row["at"] <= now:
            return {k: v for k, v in row.items() if k != "boot"}
    return None


def text(sample):
    if not sample:
        return "-"
    rate = sample.get("mb_s")
    value = f"{rate:.2f} MB/s" if rate is not None else f"{sample['state']} ({sample['code']})"
    comparison = sample.get("comparison") or {}
    if comparison.get("outage"):
        return f"{value} (shared outage)"
    if comparison.get("median_mb_s") is not None:
        value += f" (median {comparison['median_mb_s']:.2f})"
    return value
