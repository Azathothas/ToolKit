# SPDX-License-Identifier: 0BSD
"""The router observed on a lease and its effect on TLS."""

import time
from pathlib import PurePosixPath

from .compute_errors import printable, redact_addresses
from .errors import redact_text, ValidationError


def wish(member):
    cfg = member.get("guest_options", {})
    return "passt" if cfg.get("net") == "passt" else cfg.get("via", "out")


def way_in_use(data):
    """Interpret only the route and startup reports. No certificate-based routing decisions."""
    if data.get("offline"):
        return "offline"
    network = data.get("network")
    if network == "passt":
        return "passt"
    status = data.get("route_status") or {}
    told = status.get("way")
    if isinstance(told, dict) and not told.get("refused") and told.get("now") in ("warp", "out"):
        return told["now"]
    route = status.get("via") or data.get("route") or {"warp": "warp", "podnet": "out"}.get(network)
    fallback = status.get("fallback_in_use", data.get("fallback_in_use"))
    for item in status.get("networks", []):
        if (
            item.get("name") == route
            and item.get("fallback_in_use") is True
            and item.get("fallback") in ("out", "passt")
        ):
            return item["fallback"]
    if fallback in ("out", "passt"):
        return fallback
    if route == "warp" and fallback is True:
        return "out"
    if route in ("warp", "out"):
        return route
    skipped = [item.get("route") for item in data.get("fallback", []) if isinstance(item, dict)]
    if skipped:
        return "passt" if "out" in skipped else "out" if "warp" in skipped else None


def told_by_router(status, way):
    """{cause, since} of this way in the words of the router, or nothing from a router before beta.34."""
    told = (status or {}).get("way")
    if not isinstance(told, dict) or told.get("now") != way:
        return {}
    since, reason = told.get("since"), told.get("reason")
    return {
        **({"cause": reason} if isinstance(reason, str) and told.get("fallback_in_use") is True else {}),
        **({"since": since} if type(since) in (int, float) and 0 < since <= time.time() else {}),
    }


def record(member, way, failures=(), *, cause=None, running=False, since=None):
    """`running`: the guest goes on although it has no network."""
    previous = member.get("guest_route", {})
    if previous.get("way") == way:
        if bool(previous.get("running")) != running:
            rest = {key: value for key, value in previous.items() if key != "running"}
            member["guest_route"] = {**rest, **({"running": True} if running else {})}
        return
    cause = cause or next(
        (item.get("detail") for item in failures if isinstance(item, dict) and item.get("route") == wish(member)), None
    )
    route = {"way": way, "since": since or time.time(), **({"running": True} if running else {})}
    if isinstance(cause, str):
        route["cause"] = redact_addresses(redact_text(printable(cause)))[:180]
    member["guest_route"] = route
    member.pop("tls", None)


def returns(member):
    """The timer starts this guest again by itself: it was admitted once."""
    return bool(member.get("admitted_at") or member.get("admission") == "admitted") and not member.get("replaced")


def pause(member, now):
    """A start that found no network costs minutes of a visit: try again later each time, and for ever."""
    count = member.get("guest_retry", {}).get("count", 0) + 1
    member["guest_retry"] = {"count": count, "at": now + min(900, 60 * 2 ** min(count, 4))}


def findings(member, name):
    """Compare the router report and the independent handshake separately from the saved policy."""
    found = []
    if text := warning(member, name):
        found.append({"reason": "guest_route", "text": text})
    elif text := unseen(member, time.time()):
        found.append({"reason": "guest_route_unseen", "text": text})
    if member.get("guest_trusts_proxy"):
        found.append(
            {
                "reason": "proxy_trusted",
                "text": "This strict guest trusts the certificate of the platform's proxy, which was installed in it. "
                "Remove it there, then run update-ca-certificates.",
            }
        )
    # A certificate of a public authority on the way `out` is no fault: the proxy did not open that connection.
    if member.get("guest_route", {}).get("way") == "warp" and member.get("tls", {}).get("state") == "readable":
        found.append(
            {
                "reason": "tls_mismatch",
                "text": f"The router says warp, the certificate is the proxy's. Run dot_bridge compute guest restart {name}.",
            }
        )
    return found


def faults(member, name):
    """What makes `compute check` say that a machine is not good. A guest that asked for no other way than the default
    works as well on passt, and the proxy can read both: `compute top` and `compute status` say it."""
    usual = wish(member) == "out" and member.get("guest_route", {}).get("way") == "passt"
    # The check asks the machine itself. What the timer did not see before does not count there.
    skip = {"guest_route_unseen", *(["guest_route"] if usual else [])}
    return [one for one in findings(member, name) if one["reason"] not in skip]


def unseen(member, now):
    """A router that hangs looks like a busy guest, and the way on record is then only the last one that was seen."""
    timer = member.get("timer") or {}
    failed = timer.get("failed") or {}
    seen = (member.get("proof") or {}).get("wall")
    if wish(member) != "warp" or member.get("guest_route", {}).get("way") != "warp" or not seen or now - seen < 60:
        return None
    if not failed.get("contact_lost") or failed.get("at", 0) <= (timer.get("last_tick") or 0):
        return None
    return (
        f"The way of this guest was last seen {int((now - seen) // 60)} min ago. Until the guest answers, "
        "nobody knows whether it still has its network."
    )


def warning(member, name):
    from .compute_lifecycle import utc

    route = member.get("guest_route", {})
    way = route.get("way")
    if not way or way == wish(member):
        return None
    if way == "offline" and route.get("running"):
        return (
            f"The guest has had no network since {utc(route['since'])}. Fallback is disabled. "
            "The guest keeps running and its router connects again by itself. "
            f"If it stays so, run dot_bridge compute guest kill {name}, then compute guest up {name}. "
            "That ends its programs."
        )
    if way == "offline":
        again = "The timer starts it again by itself. To do that now, run" if returns(member) else "Run"
        return f"The guest has no network. Fallback is disabled. {again} dot_bridge compute guest restart {name}."
    why = route.get("cause") or "the router did not report a cause"
    since = utc(route["since"])
    if wish(member) == "warp" and member.get("tls", {}).get("state") != "whole":
        return f"The TLS of this machine is readable by the platform's proxy again since {since}. WARP failed: {why}."
    return f"The guest has used {way} since {since}. The requested route {wish(member)} failed: {why}."


INTERVAL = 6 * 3600
DEFAULT = ("https://api.github.com/", "https://pypi.org/")
# The certificate of the platform's proxy, under the name that a guest and a plain machine have it.
PROXY_CA = PurePosixPath("/usr/local/share/ca-certificates/compute-proxy.crt")
PLAIN_PROXY_CA = PurePosixPath("/usr/local/share/ca-certificates/environment-proxy-ca.crt")
STRICT_PROXY_CA = PurePosixPath("/usr/local/share/compute-proxy.pem")  # Kept, and trusted by nothing.
PUBLIC = PurePosixPath("/usr/share/ca-certificates/mozilla")

# A daemon thread bounds DNS too. This is the last work of the short-lived observation program.
REMOTE = r"""
def tls_check(addresses, proxy_ca, public):
    import socket,ssl
    from pathlib import Path
    from urllib.parse import urlsplit
    from urllib.request import getproxies_environment,proxy_bypass_environment

    proxies=getproxies_environment()
    proxy=proxies.get("https")
    def connect(host,port):
        if not proxy or proxy_bypass_environment(host,proxies):
            return socket.create_connection((host,port),timeout=2)
        from http.client import HTTPConnection
        target=urlsplit(proxy)
        if target.scheme!="http" or not target.hostname:
            raise ValueError("unsupported proxy")
        tunnel=HTTPConnection(target.hostname,target.port or 80,timeout=2)
        tunnel.set_tunnel(host,port)
        tunnel.connect()
        return tunnel.sock

    contexts=[]
    path=Path(proxy_ca)
    anchor=None
    if path.is_file():
        anchor=ssl.PEM_cert_to_DER_cert(path.read_text())
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=anchor)
        contexts.append(("readable",context))
    roots=Path(public)
    reason="no certificate"
    for host,port in addresses:
        for state,context in [*contexts,("whole",None)]:
            try:
                if context is None:
                    context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                    # Only distribution roots. The system bundle includes locally installed CAs.
                    paths=roots.glob("*.crt") if roots.is_dir() else [roots]
                    for cert in paths:
                        der=ssl.PEM_cert_to_DER_cert(cert.read_text())
                        if der!=anchor:
                            context.load_verify_locations(cadata=der)
                with connect(host,port) as raw,context.wrap_socket(raw,server_hostname=host) as stream:
                    issuer=stream.getpeercert()["issuer"]
                    return dict(state=state,issuer=", ".join(k+"="+v for group in issuer for k,v in group)[:300])
            except ssl.SSLCertVerificationError:
                reason="certificate did not verify" if anchor else "proxy CA missing and public verification failed"
            except (OSError,ValueError) as error:
                reason=type(error).__name__
                break
    return dict(state="unknown",reason=reason)

def tls_bounded(*args):
    try:
        import threading
        result=[]
        def run():
            try:
                result.append(tls_check(*args))
            except Exception as error:
                result.append(dict(state="unknown",reason=type(error).__name__))
        task=threading.Thread(target=run,daemon=True)
        task.start()
        task.join(4.8)
        return result[0] if result else dict(state="unknown",reason="TLS check timed out")
    except Exception as error:
        return dict(state="unknown",reason=type(error).__name__)
"""


def program(addresses, proxy_ca=PROXY_CA, public=PUBLIC):
    return REMOTE + f"\ntls_result=tls_bounded({addresses!r},{str(proxy_ca)!r},{str(public)!r})\n"


def due(member, now):
    last = member.get("tls", {})
    return not isinstance(last.get("at"), (int, float)) or not 0 <= now - last["at"] < INTERVAL


def source(member):
    from urllib.parse import urlsplit
    from .compute_network import targets

    try:
        urls = targets(member.get("probe_urls") or DEFAULT)
        addresses = [(u.hostname, u.port or 443) for u in map(urlsplit, urls[:2])]
    except (ValueError, TypeError, AttributeError, ValidationError):
        return 'tls_result=dict(state="unknown",reason="invalid TLS targets")\n'
    if "guest_options" not in member:
        return program(addresses, PLAIN_PROXY_CA)
    strict = wish(member) == "warp" and not member["guest_options"].get("fallback", True)
    return program(addresses, STRICT_PROXY_CA if strict else PROXY_CA)


def observation(result, now):
    if not isinstance(result, dict) or result.get("state") not in ("readable", "whole", "unknown"):
        result = {"state": "unknown", "reason": "no TLS result"}
    item = {"state": result["state"], "at": now}
    for key in ("issuer", "reason"):
        if isinstance(result.get(key), str):
            item[key] = printable(result[key][:300])
    return item


def report(member):
    from .compute_lifecycle import utc

    route = member.get("guest_route", {})
    way = route.get("way", None if "guest_options" in member else "out")
    last = member.get("tls", {})
    info = dict(
        state=last.get("state", "unknown"),
        issuer=last.get("issuer"),
        checked_at=utc(last["at"]) if last.get("at") else None,
        way=way,
        wish=wish(member),
        fallback=bool(way and way != "offline" and way != wish(member)),
        since=utc(route["since"]) if route else None,
    )
    if info["state"] == "unknown":
        info["reason"] = last.get("reason", "not checked yet")
    return info
