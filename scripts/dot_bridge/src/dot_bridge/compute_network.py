# SPDX-License-Identifier: 0BSD
"""Small HTTPS observations. Only numeric timings and protocol outcomes leave the machine."""

import hashlib
import re
from collections import Counter
from urllib.parse import urlsplit

from .errors import ValidationError

DEFAULT = ("https://github.com/", "https://pypi.org/simple/pip/")
SLOW_MS = 4000

# The guest uses its normal egress route, including a transparent proxy. Disable curl startup files,
# URL globbing, redirects and response bodies. A refused CONNECT has its own HTTP code.
PROBE = r"""
import concurrent.futures, json, subprocess, sys, time
def probe_one(url):
    started = time.monotonic()
    try:
        done = subprocess.run(
            ["curl", "--disable", "--noproxy", "", "--globoff", "--head", "--silent", "--max-time", "6",
             "--output", "/dev/null", "--write-out", "%{http_code} %{http_connect}", "--", url],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=7)
        http, tunnel = done.stdout.decode("ascii").split()
        code = tunnel if int(tunnel) >= 400 else ("curl_%d" % done.returncode if done.returncode else http)
    except subprocess.TimeoutExpired:
        code = "curl_28"
    except (OSError, ValueError):
        code = "unavailable"
    return [code, round((time.monotonic() - started) * 1000)]
def probe_rounds(urls, count):
    first = time.monotonic()
    rows = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(urls)) as pool:
        for index in range(count):
            time.sleep(max(0, first + index * 7 - time.monotonic()))
            stamp = time.monotonic()
            rows.append((stamp, list(pool.map(probe_one, urls))))
    return rows
def probe_ages(rows):
    now = time.monotonic()
    return [[round(now - stamp, 2), results] for stamp, results in rows]
"""


def targets(urls):
    urls = list(dict.fromkeys(urls or DEFAULT))
    try:
        if len(urls) <= 4 and all(
            url.startswith("https://")
            and len(url) <= 512
            and url.isascii()
            and not any(c.isspace() or ord(c) < 32 for c in url)
            and (parts := urlsplit(url)).hostname
            and parts.username is None
            and not parts.query
            and not parts.fragment
            and (parts.port is None or parts.port > 0)
            for url in urls
        ):
            return urls
    except ValueError:
        pass
    raise ValidationError("Choose up to four HTTPS probe URLs without credentials, queries or fragments.")


def observations(rows, urls, now):
    """Validate the remote answer and use the PC clock across machines. Keep a digest instead of a URL."""
    if not isinstance(rows, list) or len(rows) > 3:
        raise ValueError("invalid probe rounds")
    result = []
    for age, answers in rows:
        if not 0 <= age <= 300 or len(answers) != len(urls):
            raise ValueError("invalid probe round")
        samples = {}
        for url, (code, ms) in zip(urls, answers, strict=True):
            if (
                not re.fullmatch(r"[1-5][0-9]{2}|curl_[1-9][0-9]?|unavailable", code)
                or type(ms) is not int
                or not 0 <= ms <= 300000
            ):
                raise ValueError("invalid probe observation")
            if code != "unavailable":
                samples[hashlib.sha256(url.encode()).hexdigest()[:24]] = [code, ms]
        if samples:
            result.append({"at": now - age, "targets": samples})
    return result


def failed(code):
    return code.startswith(("curl_", "5")) or code in ("407", "429")


def summary(rounds):
    answers = [answer for row in rounds for answer in row["targets"].values()]
    return dict(
        asked=len(answers),
        failed=sum(failed(code) for code, _ in answers),
        slow=sum(ms >= SLOW_MS for _, ms in answers),
        worst_ms=max((ms for _, ms in answers), default=None),
        codes=dict(Counter(code for code, _ in answers)),
        rounds=rounds,
    )
