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
