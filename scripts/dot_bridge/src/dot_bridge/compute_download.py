# SPDX-License-Identifier: 0BSD
"""A bounded HTTPS body transfer from a compute lease."""

import math

from . import compute_network

DEFAULT_URL = "https://speed.cloudflare.com/__down?bytes=1000000"
SIZE = 1_000_000

# The child has a wall-clock deadline even when the server continues to send one byte at a time.
# Only the body time measures throughput. A failure before response headers has no speed.
GET = r"""
import http.client, json, os, signal, sys, time, urllib.error, urllib.request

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
    count, started, code, state = 0, None, "transport", "unavailable"
    signal.signal(signal.SIGALRM, deadline)
    signal.setitimer(signal.ITIMER_REAL, 8)
    try:
        with opener.open(request, timeout=8) as reply:
            code = str(reply.status)
            length = reply.headers.get("Content-Length")
            if reply.status not in (200, 206) or (length is not None and int(length) != size):
                state = "wrong_size"
            elif reply.headers.get("Content-Encoding", "identity").lower() != "identity":
                state = "encoded"
            else:
                started = time.monotonic()
                while count < size:
                    block = reply.read1(min(size - count, 65536))
                    if not block:
                        break
                    count += len(block)
                state = "complete" if count == size else "short"
    except TimeoutError:
        state = "body_timeout" if started is not None else "unavailable"
    except urllib.error.HTTPError as exc:
        code = str(exc.code)
        exc.close()
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    return dict(code=code, bytes=count, seconds=0 if started is None else time.monotonic()-started, state=state)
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
    try:
        reply = subprocess.run([sys.executable, "-IB", "-c", DOWNLOAD_PROGRAM, url, str(DOWNLOAD_SIZE)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
        result = json.loads(reply.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        result = dict(code="transport", bytes=0, seconds=0, state="unavailable")
    return stamp, result
"""
)


def target(value):
    return DEFAULT_URL if value is None or value == DEFAULT_URL else compute_network.targets([value])[0]


def observation(raw, url, now):
    if not raw:
        return None
    age, result = raw
    count, seconds, state, code = (result[k] for k in ("bytes", "seconds", "state", "code"))
    if (
        type(age) not in (float, int)
        or not 0 <= age <= 86400
        or type(count) is not int
        or not 0 <= count <= SIZE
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
        and (state == "body_timeout" or count == SIZE)
    ):
        rate = round(count / seconds / 1_000_000, 4)
    return dict(
        at=now - age,
        target=compute_network.target_id(url),
        bytes=count,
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
    from .compute_draft import local, state
    from .compute_record import quiet_deadline
    from .errors import BridgeError

    def due(member):
        last = member.get("download_attempt_at")
        return (last is None or now - last >= 21600) and quiet_deadline(member) <= now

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
    rows = [*member.get("download_history", []), dict(sample, boot=boot)]
    recent = {(r["at"], r["target"], r["boot"]): r for r in rows if now - 86400 < r["at"] <= now}
    member["download_history"] = [recent[key] for key in sorted(recent)[-96:]]
