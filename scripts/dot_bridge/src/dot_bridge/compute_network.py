# SPDX-License-Identifier: 0BSD
"""Small HTTPS observations. Only numeric timings and protocol outcomes leave the machine."""

import hashlib
import json
import re
from collections import Counter
from urllib.parse import unquote, urlsplit

from . import compute_probe_quiet
from .errors import ValidationError

DEFAULT = ("https://github.com/", "https://pypi.org/simple/pip/")
SLOW_MS = 4000
# Leave a comparison window even when the first 30 seconds follow admission.
MEASURE_REQUESTS = 216
MEASURE_SPAN_S = 80
TIMER_REQUESTS = 60
EARLY_S = 30

# The guest uses its normal egress route, including a transparent proxy. Disable curl startup files,
# URL globbing, redirects and response bodies. A refused CONNECT has its own HTTP code.
PROBE = (
    compute_probe_quiet.GUEST
    + r"""
import concurrent.futures, json, os, subprocess, sys, time
def cpu_snapshot():
    # Compare cgroup CPU usage with this lease's effective capacity, including fractional quotas.
    try:
        with open("/sys/fs/cgroup/cpu.max") as f:
            quota, period = f.read().split()
        capacity = len(os.sched_getaffinity(0))
        if quota != "max":
            capacity = min(capacity, int(quota) / int(period))
        with open("/sys/fs/cgroup/cpu.stat") as f:
            usage = int(dict(line.split() for line in f)["usage_usec"]) / 1000000
        return time.monotonic(), usage, capacity
    except (OSError, ValueError, KeyError, ZeroDivisionError, AttributeError):
        return None
def saturated_between(before, after):
    if not before or not after or before[2] != after[2]:
        return False
    elapsed = after[0] - before[0]
    return elapsed >= 0.1 and after[1] - before[1] >= 0.9 * elapsed * after[2]
def saturated(before):
    return saturated_between(before,cpu_snapshot())
def probe_one(url, count_bytes=False):
    fmt = "%{http_code} %{http_connect} %{time_total}"
    if count_bytes:
        fmt += " %{size_request} %{size_header}"
    try:
        done = run_request(
            ["curl", "--disable", "--noproxy", "", "--globoff", "--head", "--silent", "--max-time", "6",
             "--output", "/dev/null", "--write-out", fmt, "--", url],
            timeout=7)
        http, tunnel, elapsed, *sizes = done.stdout.decode("ascii").split()
        code = tunnel if int(tunnel) >= 400 else ("curl_%d" % done.returncode if done.returncode else http)
        result = [code, round(float(elapsed) * 1000)]
        if count_bytes and len(sizes)==2 and all(n.isdigit() for n in sizes):
            result.append(sum(map(int,sizes)))
        return result
    except (OSError, ValueError, OverflowError, subprocess.TimeoutExpired):
        return ["unavailable", 0]
def probe_rounds(urls, count, span=224):
    first = time.monotonic()
    spacing = span / (count - 1) if count > 3 else 7
    rows = []
    previous = None
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(urls)) as pool:
        for index in range(count):
            if not probe_wait(first + index * spacing):
                break
            if time.monotonic() - first >= span + 8:
                break
            stamp = time.monotonic()
            before = cpu_snapshot()
            skip = count > 3 and saturated_between(previous, before)
            previous = before
            if skip:
                continue
            answers = list(pool.map(probe_one, urls, [True]*len(urls))) if count > 3 else list(pool.map(probe_one, urls))
            rows.append((stamp, answers, True) if saturated(before) else (stamp, answers))
    return rows
def probe_ages(rows):
    now = time.monotonic()
    return [[round(now - stamp, 2), *data] for stamp, *data in rows]
"""
)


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


def has_custom_endpoint(member):
    from .compute_download import DEFAULT_URL, effective_url

    urls = member.get("probe_urls")
    download = effective_url(member.get("download_url"))
    return bool(urls and urls != list(DEFAULT) or download and download != DEFAULT_URL)


def read_probe_reply(text, urls=None, download_url=None):
    """Only the private configuration and dispatch need a literal custom endpoint."""
    from .compute_download import DEFAULT_URL

    values = json.loads(text)
    if not isinstance(values, dict):
        raise ValueError("The guest returned an invalid observation.")
    private = [url for url in [*(urls or ()), download_url] if url and url not in (*DEFAULT, DEFAULT_URL)]
    if not private:
        return values
    tokens = set(private)
    for url in private:
        path = urlsplit(url).path
        if path and path != "/":
            tokens.update((path, unquote(path)))
    bare = {p.lstrip("/") for p in tokens if p.startswith("/")}

    def reflected(value):
        if isinstance(value, str):
            return value in bare or any(t in value for t in tokens)
        if isinstance(value, list):
            return any(map(reflected, value))
        if isinstance(value, dict):
            return any(map(reflected, value)) or any(map(reflected, value.values()))
        return False

    if reflected(values):
        raise ValueError("The guest returned private endpoint data.")
    return values


def settled_after(member):
    # A newly admitted or restarted lease can still be bringing up its proxy.
    start = max(member.get("admitted_at") or 0, (member.get("restarted") or {}).get("at") or 0)
    return start + 30 if start else 0


def target_id(url):
    return hashlib.sha256(url.encode()).hexdigest()[:24]


def timing_error(elapsed, wall_elapsed, guest_elapsed=0):
    """Upper bound on the uncertainty when anchoring a guest age to the controller clock."""
    if type(guest_elapsed) not in (int, float) or not 0 <= guest_elapsed <= elapsed:
        guest_elapsed = 0
    return elapsed - guest_elapsed + abs(wall_elapsed - elapsed)


def observations(rows, urls, now, *, max_age=300, timing_error_s=0, probe_ids=None, max_rounds=3):
    """Validate the remote answer and use the PC clock across machines. Keep a digest instead of a URL."""
    if not isinstance(rows, list) or len(rows) > max_rounds:
        raise ValueError("invalid probe rounds")
    if probe_ids is not None and (
        not isinstance(probe_ids, list)
        or len(probe_ids) != len(rows)
        or any(type(t) not in (int, float) or not 0 <= t < 1e12 for t in probe_ids)
    ):
        raise ValueError("invalid probe timestamps")
    result = []
    for index, (age, answers, *flags) in enumerate(rows):
        if flags and (len(flags) != 1 or flags[0] is not True):
            raise ValueError("invalid probe load indicator")
        if not 0 <= age <= max_age or len(answers) != len(urls):
            raise ValueError("invalid probe round")
        samples = {}
        measured_bytes = []
        for url, (code, ms, *sizes) in zip(urls, answers, strict=True):
            if (
                not re.fullmatch(r"[1-5][0-9]{2}|curl_[1-9][0-9]?|unavailable", code)
                or type(ms) is not int
                or not 0 <= ms <= 300000
            ):
                raise ValueError("invalid probe observation")
            if code != "unavailable":
                samples[target_id(url)] = [code, ms]
                if len(sizes) == 1 and type(sizes[0]) is int and 0 <= sizes[0] <= 2**40:
                    measured_bytes.append(sizes[0])
        if samples:
            row = {"at": now - age, "targets": samples}
            if measured_bytes:
                row.update(http_bytes=sum(measured_bytes), byte_samples=len(measured_bytes))
            if probe_ids is not None:
                row["guest_at"] = probe_ids[index]
            if flags:
                row["busy"] = True
            if timing_error_s:
                row["timing_error_s"] = timing_error_s
            result.append(row)
    return result


def outage(failed_machines, participants):
    return participants >= 2 and failed_machines * 5 > participants * 2


def failed(code):
    return code.startswith(("curl_", "5")) or code in ("401", "407", "429")


def byte_counts(rows):
    samples = sum(r.get("byte_samples", 0) for r in rows)
    return dict(http_bytes=sum(r.get("http_bytes", 0) for r in rows), byte_samples=samples) if samples else {}


def summary(rounds):
    answers = [answer for row in rounds for answer in row["targets"].values()]
    return dict(
        asked=len(answers),
        failed=sum(failed(code) for code, _ in answers),
        slow=sum(ms >= SLOW_MS for _, ms in answers),
        worst_ms=max((ms for _, ms in answers), default=None),
        codes=dict(Counter(code for code, _ in answers)),
        rounds=rounds,
        **byte_counts(rounds),
    )


# The next visit collects the answer. The timer never waits for slow HTTPS or opens another control connection.
TIMER_PROBE = r"""
import fcntl, hashlib, os, stat
from pathlib import Path
def timer_probe(urls):
    global previous_download, previous_probe_ids
    cache = Path.home() / ".cache" / "dot-bridge"
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(cache / "network-probe", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            return []
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if probe_quiet():
            return []
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        digests = [hashlib.sha256(url.encode()).hexdigest() for url in urls]
        prior = []
        started = time.monotonic()
        head_due = True
        head_at = started
        body_due = len(sys.argv) > 3 and sys.argv[3] == "1"
        if len(sys.argv) > 2:
            previous_download = collect_download(cache / "network-download", boot, sys.argv[2])
        try:
            saved_boot, saved_urls, samples, *reservation = json.loads(os.read(fd, 16384))
            if saved_boot == boot:
                last = reservation[0] if reservation else samples[0][0]
                head_at = max(started, last + 240)
                head_due = head_at - started <= EARLY_ALLOWANCE
                if saved_urls in (digests, urls):
                    recent = [s for s in samples if 0 <= started - s[0] < 86400]
                    prior = probe_ages(recent)
                    previous_probe_ids = [s[0] for s in recent]
        except (ValueError, TypeError, IndexError):
            pass
        if not head_due and not body_due:
            return prior
        def save(descriptor, samples):
            data = json.dumps([boot, digests, samples, head_at]).encode()
            os.lseek(descriptor, 0, os.SEEK_SET)
            os.write(descriptor, data)
            os.ftruncate(descriptor, len(data))
        if head_due:
            save(fd, [])
        try:
            child = os.fork()
        except OSError:
            return prior
        if child == 0:
            try:
                os.setsid()
                os.dup2(fd, 3)
                os.closerange(4, os.sysconf("SC_OPEN_MAX"))
                with open(os.devnull, "r+b") as sink:
                    for dest in range(3): os.dup2(sink.fileno(), dest)
                os.nice(10)
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as downloads:
                    if body_due:
                        downloads.submit(save_download, cache / "network-download", boot, sys.argv[2])
                    if head_due and probe_wait(head_at):
                        save(3, probe_rounds(urls, REQUEST_BUDGET // len(urls)))
            finally:
                os._exit(0)
        return prior
    finally:
        os.close(fd)
previous_probe_ids = []
try:
    previous_probes = timer_probe(json.loads(sys.argv[1]))
except OSError:
    previous_probes, previous_probe_ids = [], []
""".replace("REQUEST_BUDGET", str(TIMER_REQUESTS)).replace("EARLY_ALLOWANCE", str(EARLY_S))


def history(groups, now):
    samples = {
        (row["at"], row["boot"]): row
        for rows in groups
        if isinstance(rows, list)
        for row in rows
        if now - 20 * 60 < row["at"] <= now
    }
    return [samples[key] for key in sorted(samples)[-1440:]]


def remember(member, rounds, boot, now, *, timer=False):
    old = member.get("network_history", [])
    existing = {(row["at"], row["boot"]) for row in old}
    cursor = member.get("network_cursor") or {}
    last = cursor["guest_at"] if cursor.get("boot") == boot else -1
    added = [
        dict(row, boot=boot)
        for row in rounds
        if (row["at"], boot) not in existing
        and now - 86400 < row["at"] <= now
        and ("guest_at" not in row or row["guest_at"] > last)
    ]
    if stamps := [row["guest_at"] for row in added if "guest_at" in row]:
        member["network_cursor"] = {"boot": boot, "guest_at": max(stamps)}
    hours = {k: v for k, v in member.get("network_hours", {}).items() if now - 86400 < v["at"] <= now}
    # At upgrade, include observations that predate hourly summaries.
    for row in added if "network_hours" in member else [*old, *added]:
        if not now - 86400 < row["at"] <= now:
            continue
        key = str(int(row["at"] // 3600))
        stats = summary([row])
        del stats["rounds"]
        stats.update(at=row["at"], since=row["at"])
        hours[key] = combined([hours[key], stats]) if key in hours else stats
    member["network_hours"] = hours
    dense = len(rounds) > 3
    if timer or dense:
        from . import compute_network_trials

        captured = compute_network_trials.remember(member, added, boot, now, measurement=not timer)
        if captured and not timer:
            for row in added:
                row["sequential"] = True
    member["network_history"] = history((old, [] if timer else added), now)


def combined(periods):
    codes = Counter()
    for period in periods:
        codes.update(period["codes"])
    return dict(
        since=min(p["since"] for p in periods),
        at=max(p["at"] for p in periods),
        asked=sum(p["asked"] for p in periods),
        failed=sum(p["failed"] for p in periods),
        slow=sum(p["slow"] for p in periods),
        worst_ms=max(p["worst_ms"] for p in periods),
        codes=dict(codes),
        **byte_counts(periods),
    )


def day_report(member, now):
    """The oldest included hour may straddle the day boundary. Report the actual time span."""
    periods = [p for p in member.get("network_hours", {}).values() if now - 86400 < p["at"] <= now]
    return combined(periods) if periods else None


def shared_endpoints(speeds, urls=None, *, accounts=None):
    result = endpoint_incidents(speeds, urls)
    shared = {r["target"] for r in result}
    groups = {}
    for name, account in (accounts or {}).items():
        if account is not None and name in speeds:
            groups.setdefault(account, {})[name] = speeds[name]
    if len(groups) > 1:
        for group in groups.values():
            result.extend(
                dict(row, scope="account") for row in endpoint_incidents(group, urls) if row["target"] not in shared
            )
    return result


def endpoint_incidents(speeds, urls):
    """An endpoint that failed or was slow for more than forty percent of overlapping participants."""
    looks = {}
    for name, speed in speeds.items():
        for index, row in enumerate(((speed or {}).get("network") or {}).get("rounds", [])):
            if row.get("busy"):
                continue
            for target, (code, ms) in row["targets"].items():
                looks.setdefault((target, index), []).append((row["at"], name, failed(code), ms >= SLOW_MS))

    affected = {}
    for (target, _), samples in looks.items():
        ordered = sorted(samples)
        while ordered:
            end = next((i for i, row in enumerate(ordered) if row[0] - ordered[0][0] > 30), len(ordered))
            group, ordered = ordered[:end], ordered[end:]
            count = sum(row[2] or row[3] for row in group)
            if count >= 2 and outage(count, len(group)):
                affected.setdefault(target, []).extend(group)
    result = []
    numbers = {target_id(url): i for i, url in enumerate(urls or DEFAULT, 1)}
    for target, samples in affected.items():
        result.append(
            dict(
                target=target,
                **({"probe": numbers[target]} if target in numbers else {}),
                since=min(s[0] for s in samples),
                at=max(s[0] for s in samples),
                machines=len({s[1] for s in samples if s[2] or s[3]}),
                participants=len({s[1] for s in samples}),
                asked=len(samples),
                failed=sum(s[2] for s in samples),
                slow=sum(s[3] for s in samples),
            )
        )
    return result


def shared_text(incident):
    endpoint = incident.get("probe", incident["target"])
    group = " among leases of one account" if incident.get("scope") == "account" else ""
    return (
        f"Shared HTTPS problem{group} on probe {endpoint}: {incident['machines']} of {incident['participants']} machines were affected, "
        f"{incident['failed']} failed and {incident['slow']} slow of {incident['asked']} requests. Check the endpoint."
    )
