# SPDX-License-Identifier: 0BSD
"""Fresh, credential-free TLS samples for the doctor and the running gateway."""

import errno
import queue
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

import httpx
from httpx._utils import URLPattern, get_environment_proxies

from . import network, wire
from .diagnostic_state import INTERVAL
from .diagnostic_state import last_sample as last_sample
from .network import elapsed
from .registry import process


def endpoints(base_url=None, asb_url=None, *, include_scheme=False):
    urls = (
        base_url or process.get("DOT_BRIDGE_BASE_URL") or wire.value("backend.base_url"),
        asb_url or process.get("DOT_BRIDGE_ASB_URL") or wire.value("asb.base_url"),
    )
    parsed = [urlsplit(url) for url in urls]
    return {
        (url.hostname, url.port or (443 if url.scheme == "https" else 80))
        if url.scheme == "https" or not include_scheme
        else (url.hostname, url.port or 80, url.scheme)
        for url in parsed
        if url.hostname
    }


def _proxy_for(url):
    mounts = {URLPattern(pattern): proxy for pattern, proxy in get_environment_proxies().items()}
    return next((mounts[pattern] for pattern in sorted(mounts) if pattern.matches(url)), None)


def _proxy_tls(url, proxy, af, deadline, row):
    # Use the same CONNECT and SOCKS negotiations as the HTTP clients. Stop
    # at the verified origin handshake, before sending any origin request.
    class HandshakeComplete(Exception):
        pass

    if httpx.URL(proxy).userinfo:
        row.update(skipped="proxy_credentials")
        return
    start = time.monotonic()

    def trace(event, info):
        nonlocal start
        if event.endswith("send_request_headers.started") and info["request"].method != b"CONNECT":
            raise OSError("Unexpected request during TLS sample")
        if event.startswith(("proxy.start_tls.", "socks.start_tls.")):
            if event.endswith(".started"):
                row["phase"] = "tls"
                start = time.monotonic()
            elif event.endswith(".complete"):
                info["return_value"].close()
                row.update(tls_ms=elapsed(start), reachable=True, phase="complete")
                raise HandshakeComplete

    try:
        with httpx.HTTPTransport(proxy=proxy) as transport:
            transport._pool._network_backend = network.Backend(family=af)
            timeout = max(0.001, deadline - time.monotonic())
            request = httpx.Request(
                "HEAD", url, extensions={"trace": trace, "timeout": httpx.Timeout(timeout).as_dict()}
            )
            transport.handle_request(request).close()
            raise OSError("Origin handshake was not observed")
    except HandshakeComplete:
        pass


def _probe(host, port, af, deadline, row, scheme="https"):
    start = time.monotonic()
    url = httpx.URL(scheme=scheme, host=host, port=port, path="/")
    timings = {}
    token = network.observation.set(timings)
    try:
        proxy = _proxy_for(url)
        if proxy:
            row["route"] = "proxy"
            _proxy_tls(url.copy_with(scheme="https", port=port), proxy, af, deadline, row)
        else:
            with network.connect(host, port, max(0.001, deadline - start), family=af) as sock:
                row["phase"] = "tls"
                context = ssl.create_default_context()
                sock.settimeout(max(0.001, deadline - time.monotonic()))
                start = time.monotonic()
                with context.wrap_socket(sock, server_hostname=host):
                    row.update(tls_ms=elapsed(start), reachable=True, phase="complete")
    except (OSError, httpx.HTTPError, ValueError, ImportError) as exc:
        row["error"] = type(exc).__name__
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            row["timed_out"] = True
        if isinstance(exc, socket.gaierror) or getattr(exc, "errno", None) in (errno.ENETUNREACH, errno.EAFNOSUPPORT):
            row["unavailable"] = True
        if row["phase"] != "tls":
            row["phase"] = timings.get("phase", row["phase"])
        row[row["phase"] + "_ms"] = elapsed(start)
    finally:
        network.observation.reset(token)
        for field in ("dns_ms", "connect_ms"):
            if field in timings:
                row[field] = timings[field]


def sample(targets, timeout=3):
    done = queue.Queue()
    end = time.monotonic() + timeout
    hosts = {}
    tasks = {}

    def run(key, host, port, af, row, scheme):
        try:
            _probe(host, port, af, end, row, *scheme)
        finally:
            done.put(key)

    mode = network.address_family()
    for host, port, *scheme in sorted(targets):
        name = host if port == 443 else f"{host}:{port}"
        if scheme and (host, port) in targets:
            name = f"{scheme[0]}://{name}"
        hosts[name] = {}
        for family, af in (("4", socket.AF_INET), ("6", socket.AF_INET6)):
            row = dict(reachable=False, phase="dns", dns_ms=None, connect_ms=None, tls_ms=None)
            if mode in ("4", "6") and mode != family:
                hosts[name][family] = dict(row, skipped="address_family")
                continue
            tasks[name, family] = row
            threading.Thread(target=run, args=((name, family), host, port, af, row, scheme), daemon=True).start()
    while tasks:
        try:
            name, family = done.get(timeout=max(0, end - time.monotonic()))
        except queue.Empty:
            break
        hosts[name][family] = tasks.pop((name, family))
    for (name, family), row in tasks.items():
        hosts[name][family] = dict(row, reachable=False, error="TimeoutError", timed_out=True)
    issues, advisories = [], []
    unknown = False
    for host, families in hosts.items():
        good = [r for r in families.values() if r["reachable"]]
        if all(r.get("skipped") for r in families.values()):
            unknown = True
            advisories.append(f"Skipped credential-free TLS sample for {host}.")
        elif not good:
            issues.append(f"No address family completed TLS to {host}.")
        elif len(good) == 1:
            if not any(r.get("timed_out") for r in families.values()):
                continue
            advisories.append(
                f"Only IPv{next(k for k, r in families.items() if r['reachable'])} completed TLS to {host}."
            )
        elif abs(good[0]["connect_ms"] - good[1]["connect_ms"]) > 500:
            advisories.append(f"TCP connect times to {host} differ by over 500 ms between families.")
    return dict(
        sampled_at=time.time(),
        hosts=hosts,
        upstream_reachable=None if unknown and not issues else bool(hosts) and not issues,
        connect_ms={h: {f: r["connect_ms"] for f, r in rows.items()} for h, rows in hosts.items()},
        issues=issues,
        advisories=advisories,
    )


def monitor(homes, targets):
    from .sessions import _atomic_write_json

    stop = threading.Event()

    def run():
        while not stop.is_set():
            result = sample(targets)
            for home in homes:
                if stop.is_set():
                    return
                try:
                    _atomic_write_json(home / ".dot_bridge" / "network-health.json", result)
                except OSError:
                    pass
            stop.wait(INTERVAL)

    threading.Thread(target=run, name="gateway-network-sample", daemon=True).start()
    return stop.set
