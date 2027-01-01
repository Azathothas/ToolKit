"""Classify failures at compute authority boundaries without relying on message text."""

import errno
import http.client
import ipaddress
import re
import socket
import subprocess
import sys
from enum import Enum
from urllib.error import HTTPError, URLError

from websockets.exceptions import InvalidMessage, ProxyError

from .errors import AsbRpcError, AuthError, BackendError, BridgeError, CloudEnvExpiredError, ObservationConflict

# Include a dotted suffix for IPv4-mapped IPv6, and an optional interface zone.
_IPV6 = re.compile(r"(?<!\w)(?:[0-9a-f]{1,4}:(?=[0-9a-f:.]*:)|::)[0-9a-f:.]*(?:%[\w.-]+)?", re.I)
_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?!\w|\.\d)")


def _redact_address(match):
    literal = match[0]
    value = literal.rstrip(".")
    # An SSH error may append a colon directly to an unbracketed IPv6 host.
    for candidate in (value, value.removesuffix(":")):
        try:
            address = ipaddress.ip_address(candidate.split("%", 1)[0])
        except ValueError:
            continue
        if not address.is_global:
            return "[redacted]" + literal[len(candidate) :]
        break
    return literal


def redact_addresses(text):
    """Replace private and local IP literals (not global ones) with [redacted]. Idempotent."""
    return _IPV4.sub(_redact_address, _IPV6.sub(_redact_address, text))


def printable(text):
    """Text of a machine for a terminal, which takes some bytes for orders. Letters of every language stay."""
    return "".join(c if c.isprintable() else "?" for c in str(text))


# What Python says of a command that ended badly begins with its whole command line.
_COMMAND_END = re.compile(
    r"(?P<close>['\]]) (?:timed out after (?P<seconds>[\d.]+) seconds"
    r"|returned non-zero exit status (?P<status>-?\d+)|died with (?P<signal><Signals\.\w+(?:: -?\d+)?>|unknown signal \d+))"
)


def _without_commands(text, ended):
    """`text` with ended(seconds=, status=) for each such command line. One pass, also over a long log."""
    out, at, seen = [], 0, {"'": 0, "]": 0}
    for end in _COMMAND_END.finditer(text) if "Command " in text else ():
        close = end["close"]
        begin = text.find("Command " + ("'" if close == "'" else "["), max(at, seen[close]), end.start())
        seen[close] = end.end()
        if begin >= 0:
            out += text[at:begin], ended(seconds=end["seconds"], status=end["status"])
            at = end.end()
    return "".join([*out, text[at:]])


# The folder of a person in what another program says. A name with spaces needs the separator after it, so that the
# reason behind a path stays. Python writes a backslash twice.
_NAME = r"[^\s/\\'\":;,]+"
_HOMES = r"(?:(?i:\b[a-z]:[\\/]{1,2}users[\\/]{1,2})|(?<![\w.-])/(?:Users|home)/)"
_HOME = re.compile(_HOMES + "(?:" + _NAME + "(?: " + _NAME + r"){1,3}(?=[/\\])|" + _NAME + ")")


def _ended(seconds=None, status=None):
    if seconds is not None:
        return f"A command did not end within {float(seconds):,.0f} seconds"
    return f"A command failed (exit status {status})" if status is not None else "A command was ended by the system"


def said(exc):
    """What an exception says, for a user: never the command line that this program started."""
    from .errors import redact_text

    if isinstance(exc, subprocess.TimeoutExpired):
        return _ended(seconds=exc.timeout) + "."
    if isinstance(exc, subprocess.CalledProcessError):
        why = stderr_detail(exc.stderr, child=True)
        return _ended(status=exc.returncode) + (f": {why.rstrip('.')}." if why else ".")
    return redact_text(_without_commands(str(exc), _ended))


def stderr_detail(raw, *, bake=False, limit=400, child=False):
    """Return one diagnostic line without PEM, SSH identities or embedded command payloads."""
    if bake:
        from .guest_kit.release_cache import failure_detail

        return failure_detail(raw)
    from .errors import redact_text

    text = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw or "")
    text = re.sub(r"-----BEGIN [A-Z0-9 ]+-----.*?(?:-----END [A-Z0-9 ]+-----|$)", "[redacted]", text, flags=re.S)
    text = re.sub(r"((?:ssh|ecdsa|sk)-[\w@.-]+\s+)[A-Za-z0-9+/=]+", r"\1[redacted]", text)
    text = _without_commands(
        text,
        lambda seconds, status: f"Child process exited with status {status}" if status else _ended(seconds=seconds),
    )
    lines = redact_text(text).strip().splitlines()
    if not lines:
        return ""
    line = redact_addresses(lines[-1])
    if child:
        line = _HOME.sub("<home>", line)
    # A raw subprocess traceback line embeds argv; a kit line that only names the type is kept (CMP-17).
    if re.match(r"(?:subprocess\.)?CalledProcessError:", line) or "Command '[" in line:
        match = re.search(r"(?:returned non-zero exit|exited with) status (-?\d+)", line)
        return f"Child process exited with status {match[1]}." if match else "Child process failed."
    return printable(" ".join(line.split())[:limit])


def told(exc, step=None, name=None):
    """What a user reads of a failure. Our own messages say what happened. Any other exception says at most a word of
    Python, so this names the step, the kind of the fault and the next command."""
    text = stderr_detail(str(exc))
    if isinstance(exc, BridgeError) or getattr(exc, "work", None) is not None:
        return text
    where = f'The step "{step}"' if step else "The command"
    silent = classify_failure(exc) == Outcome.TRANSIENT
    what = "got no answer" if silent else "met an unexpected fault"
    look = f"dot_bridge compute status {name} shows the lease" if name else "dot_bridge compute list shows your leases"
    after = (
        "Then repeat the command." if silent else "Then repeat the command. If it fails again, run dot_bridge doctor."
    )
    if isinstance(exc, subprocess.SubprocessError):  # Its name is a word of Python, and its text a command line.
        what, why = "was not finished", said(exc)
        return f"{where} {what}. {why} {look}. {after}"
    return f"{where} {what} ({type(exc).__name__}{': ' + text if text else ''}). {look}. {after}"


# Public reason shared by every compute verb for a missing local lease.
NO_ACTIVE_RECORD = "no_active_record"


# Reasons (details["reason"]) that end without the user: the lease timer, the platform or a command that runs now ends
# them. `compute proxy` says 75 for these. Every other refusal of ours is one that somebody has to look at.
PASSING = frozenset(
    {
        "admission_running",
        "check_unfinished",
        "computer_inventory_incomplete",
        "connections_off",
        "container_stopped",
        "guest_unavailable",
        "inventory_ambiguous",
        "lease_starting",
        "platform_crowded",
        "platform_key_unreadable",
        "platform_unreachable",
        "portal_unavailable",
        "renewal_due",
        "renewal_refused",
        "unreadable_answer",
    }
)


def reason_of(exc):
    reason = (getattr(exc, "details", None) or {}).get("reason")
    return reason if isinstance(reason, str) else None


# One code for a list whose parts ended in different ways. Each part has its own.
PARTIAL = "partial_result"
_NAME_OF_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_LISTS = ("machines", "results", "receivers")


def with_codes(report, exit_code, verb="compute"):
    """`code` beside the words of each refusal and partial answer, for a caller that reads no words.

    It is the `reason` of the same object, as the MCP tools have it. Every other field stays as it is. A command of the
    user that ended badly on a machine was not refused: it has its own exit code and gets no `code` here."""
    if not isinstance(report, dict):
        return report
    codes = []
    # A preview that went well says "pending", too.
    refused = ("refused", "pending") if exit_code else ("refused",)

    def mark(part):
        if "code" not in part:
            reason = part.get("reason")
            part["code"] = reason if isinstance(reason, str) and _NAME_OF_CODE.fullmatch(reason) else f"{verb}_failed"
        codes.append(part["code"])

    parts = [part for key in _LISTS if isinstance(report.get(key), list) for part in report[key]]
    for part in parts:
        if not isinstance(part, dict):
            continue
        end = part.get("end")
        if isinstance(end, dict) and end.get("state") in refused:
            mark(end)
        if part.get("code"):
            codes.append(part["code"])
        elif part.get("state") in refused or part.get("reason") and part.get("exit_code", "schema" not in part):
            mark(part)
    errors = report.get("errors")
    if isinstance(errors, dict):
        codes += [v if isinstance(v, str) and _NAME_OF_CODE.fullmatch(v) else PARTIAL for v in errors.values()]
    setup = report.get("setup")
    if exit_code and report.get("state") == "ready" and isinstance(setup, dict):
        codes.append(setup.get("reason") or "setup_failed")  # The lease itself is well, and its reason says so.
    if "code" in report or not exit_code and report.get("state") not in refused:
        return report
    if report.get("reason") and (report.get("state") in refused or not codes):
        mark(report)
    elif codes:
        report["code"] = codes[0] if len(set(codes)) == 1 else PARTIAL
    elif report.get("state") in refused:
        mark(report)
    elif report.get("state") in ("failed", "partial"):
        report["code"] = f"{verb}_{report['state']}"
    elif any("exit_code" not in part for part in parts if isinstance(part, dict)):
        report["code"] = PARTIAL  # Else only commands of the user ended badly, and nothing was refused.
    return report


class Outcome(Enum):
    REFUSED = "definitive_refusal"
    TRANSIENT = "transient"
    UNKNOWN = "unknown"


class ConfirmedRefusal(BridgeError):
    """A locally verified observation of revoked access or a replaced machine."""


class InventoryReadError(BridgeError):
    """The list of the account's computers could not be read (the cause is attached) or came in part (no cause)."""

    def __init__(self, message, *, reason="computer_inventory_incomplete"):
        super().__init__(message, code="environment_unverified", details={"reason": reason})


class RenewalRefused(BridgeError):
    """The service refused to renew a grant although the machine is ours and is there. Seen for one of 70 renewals
    (2026-12-27): "environment registry rejected the acquisition request", and two minutes later it was accepted."""

    def __init__(self, message):
        details = {"reason": "renewal_refused", "retry_after_s": RENEWAL_REFUSED_S}
        super().__init__(message, code="renewal_refused", details=details)


RENEWAL_REFUSED_S = 120


def of_the_moment(exc):
    """A refusal that says nothing about this lease and ends by itself. Nobody is told that a renewal failed for it."""
    return isinstance(exc, RenewalRefused) or (isinstance(exc, InventoryReadError) and exc.__cause__ is None)


# The service hands these calls on to its program on the machine. Without that program it answers 404, for example in the
# first minutes after a restart. That says nothing about the machine: its status and its draft do.
ON_MACHINE = {"ExecuteCommand", "ReadFile", "WriteFile", "ReadDirectory", "ReadEnvironmentInfo"}


def no_way_there(exc, status, rpc):
    return status == 404 and not rpc and str(getattr(exc, "method", "") or "").rpartition("/")[2] in ON_MACHINE


DENIED_RPC = {"7", "16", "PERMISSION_DENIED", "UNAUTHENTICATED"}
ABSENT_RPC = {"5", "NOT_FOUND"}
REJECTED_RPC = {
    "3",
    "6",
    "9",
    "11",
    "12",
    "INVALID_ARGUMENT",
    "ALREADY_EXISTS",
    "FAILED_PRECONDITION",
    "OUT_OF_RANGE",
    "UNIMPLEMENTED",
}


# What an event loop of Windows says for: semaphore timeout, network or host unreachable, connection aborted.
WINDOWS_NETWORK = (121, 1231, 1232, 1236)


def definitive_rpc_refusal(exc):
    rpc = str(getattr(exc, "rpc_code", "") or "").upper()
    return rpc in DENIED_RPC or rpc in ABSENT_RPC or rpc in REJECTED_RPC


def classify_failure(exc, *, scope="proof"):
    """Classify an exception or HTTP error status for the sampled resource."""
    if getattr(exc, "code", None) == "cyber_policy":
        return Outcome.REFUSED
    if isinstance(exc, BridgeError) and getattr(exc, "details", {}).get("cleanup_wait") is True:
        return Outcome.TRANSIENT
    if scope == "local" or getattr(exc, "local_rendezvous_store", False) or isinstance(exc, ObservationConflict):
        return Outcome.UNKNOWN
    if getattr(exc, "code", None) == "tailnet_unavailable":
        reason = getattr(exc, "reason", None)
        if reason == "pc_tailscale_not_running":
            return Outcome.TRANSIENT
        if reason in ("api_unreachable", "pc_tailscale_unreadable") and exc.__context__ is not None:
            return classify_failure(exc.__context__, scope=scope)
    if isinstance(exc, InventoryReadError) and exc.__cause__ is not None:
        return classify_failure(exc.__cause__, scope=scope)
    if of_the_moment(exc):  # The list came in part, for example while another machine of the account restarts.
        return Outcome.TRANSIENT
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(exc, int):
        status = exc
    elif isinstance(exc, HTTPError):
        status = exc.code
    rpc = str(getattr(exc, "rpc_code", "") or "").upper()
    code = getattr(exc, "code", None)
    if isinstance(exc, AuthError) and code in {"refresh_busy", "refresh_timeout"} and not status and not rpc:
        return Outcome.TRANSIENT
    if isinstance(exc, (AuthError, CloudEnvExpiredError)) or rpc in DENIED_RPC or status in (401, 403):
        return Outcome.REFUSED
    if scope != "file" and no_way_there(exc, status, rpc):
        return Outcome.TRANSIENT
    if rpc in ABSENT_RPC or status in (404, 410):
        return Outcome.UNKNOWN if scope == "file" else Outcome.REFUSED
    if rpc in REJECTED_RPC:
        return Outcome.REFUSED if scope == "proof" else Outcome.UNKNOWN
    if rpc in {
        "4",
        "8",
        "10",
        "13",
        "14",
        "DEADLINE_EXCEEDED",
        "RESOURCE_EXHAUSTED",
        "ABORTED",
        "INTERNAL",
        "UNAVAILABLE",
    }:
        return Outcome.TRANSIENT
    if code in {
        "timeout_error",
        "cloud_env_connecting",
        "cloud_env_offline",
        "cloud_env_busy",
        "upstream_unavailable",
        "turn_timeout",
    } or getattr(exc, "local_deadline", False):
        return Outcome.TRANSIENT
    if isinstance(status, int):
        if status in (408, 409, 425, 429) or 500 <= status < 600:
            return Outcome.TRANSIENT
        return Outcome.UNKNOWN
    web = sys.modules.get("httpx")  # Nobody can have raised its errors before it was imported, which takes 0.1 s.
    if isinstance(
        exc,
        (
            getattr(web, "TransportError", ()),  # While another thread imports it, it can still be empty.
            TimeoutError,
            ConnectionError,
            BlockingIOError,  # A socket of this PC without buffer space, WinError 10035.
            subprocess.TimeoutExpired,
            URLError,
            http.client.HTTPException,
            socket.gaierror,  # A PC without a network says "unknown name", too.
            InvalidMessage,
            ProxyError,
        ),
    ):
        return Outcome.TRANSIENT
    if isinstance(exc, OSError) and (
        exc.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN, errno.ETIMEDOUT)
        or getattr(exc, "winerror", None) in WINDOWS_NETWORK
    ):
        return Outcome.TRANSIENT
    if isinstance(exc, (AsbRpcError, BackendError)):
        if exc.__cause__ is not None:
            return classify_failure(exc.__cause__, scope=scope)
        return Outcome.UNKNOWN
    if scope == "proof" and (
        isinstance(exc, ConfirmedRefusal)
        or isinstance(exc, BridgeError)
        and code in {"environment_unverified", "environment_replaced", "new_disk", "cloud_env_expired"}
    ):
        return Outcome.REFUSED
    return Outcome.UNKNOWN
