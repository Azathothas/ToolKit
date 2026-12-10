"""Run code on a runtime's Jupyter kernel, in-process, without a history log.

The official `colab exec` appends every executed cell (code and outputs) to
~/.config/colab-cli/history/<session>.jsonl. That is wrong for gc_profile's
own traffic: measurement uploads would bloat it and a Tailscale key would
persist in plain text. This module drives the same `ColabRuntime` directly,
streams output as it arrives, and returns the exit code the same way.
"""

from __future__ import annotations

import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from .config import Profile
from .errors import GcError

PRELUDE = ("import os, warnings; warnings.filterwarnings('ignore', message='To exit: use'); "
           "os.makedirs('/content', exist_ok=True); os.chdir('/content')")
REFRESH_MARGIN = timedelta(minutes=5)
CONNECT_TIMEOUT = 120
# Partial output kept in an error's details (JSON mode has no other copy).
PARTIAL_CHARS = 256 * 1024
# While our cell runs, the kernel is busy, which is activity: noted this often (seconds).
ACTIVITY_BEAT = 60.0
# A first connection to a fresh runtime's kernel can fail at the websocket before any status code (seen
# 2026-12-10 on a runtime seconds old: websocket-client's "'NoneType' object has no attribute 'sock'"). Such a
# failure, with no HTTP status, is retried this many more times, this many seconds apart (times the attempt).
CONNECT_RETRIES = 2
CONNECT_RETRY_SECONDS = 3.0
# The activity files' lock (a note against a take-back) is given up after this long: they only refine an estimate.
ACTIVITY_LOCK_SECONDS = 5.0


@dataclass
class ExecResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    outputs: list = field(default_factory=list)


def _fresh_state(profile: Profile, name: str, endpoint: str | None = None, *, defer_unminted: bool = False):
    """NAME's session with a fresh proxy token; `endpoint`: refuse unless NAME still names that runtime.

    The token is refreshed from Colab's listing when it is within REFRESH_MARGIN of expiry, or when its
    expiry is unknown (the public backend's sessions, a listing that gave none). When that refresh cannot
    be done (an OAuth refresh or listing error, a listing without the runtime that nothing confirms is
    gone) but the stored token has not expired yet - or its expiry is unknown - the stored one is used:
    it is good for up to an hour, and the kernel itself answers whether it still works. Only a runtime
    two signals agree is gone (`runtime_gone`) ends it here.
    """
    from .colab import api_for
    from .runtimes import UNCONFIRMED, _liveness, _store, judge_gone, no_second_signal

    store = _store(profile)
    state = store.get(name)
    if state is None:
        raise GcError("session_not_found", f"No runtime named '{name}' in profile '{profile.name}'.")
    if endpoint and state.endpoint != endpoint:
        raise GcError("session_replaced", f"'{name}' is now {state.endpoint}, not {endpoint}.")
    expires = state.token_expires_at
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    if state.token and expires is not None and expires - now > REFRESH_MARGIN:
        return store, state
    # Unknown expiry: the stored token may well still work; the kernel answers whether it does.
    still_valid = bool(state.token) and (expires is None or expires > now)
    try:
        with api_for(profile) as api:
            live = api.refresh_proxy(state.endpoint, url=state.url)
            if live is None:
                # Forget a session only when a second signal agrees it is gone (the meter: at two checks).
                gone = judge_gone(api, profile, _liveness(state))
                if gone == UNCONFIRMED:
                    raise _unconfirmed(name, state.endpoint)
                if gone:
                    raise GcError("runtime_gone", f"Runtime '{name}' ({state.endpoint}) is gone from the server.",
                                  hint="Start a new one: gc_profile up",
                                  details=_forget_gone(profile, name, state.endpoint, defer_unminted))
                if gone is None:
                    raise GcError("meter_unavailable", f"'{name}' is missing from Colab's listing and nothing can "
                                  f"confirm whether it is gone ({no_second_signal(api)}).",
                                  hint="Retry in a minute; nothing was pruned.")
                raise GcError("listing_inconsistent", f"'{name}' is missing from Colab's listing but still answers.",
                              hint="Retry in a minute; nothing was pruned.")
    except GcError as error:
        if error.reason == "runtime_gone" or not still_valid:
            raise
        return store, state  # the refresh failed, the token it would replace still works for a while
    updated = _update(store, name, endpoint=state.endpoint, token=live.token or state.token,
                      url=live.url or state.url, token_expires_at=_new_expiry(state, live))
    if updated is None:
        # A `down` or a later `up` came between the read and this write: never go on with what is no longer
        # NAME's session.
        now_state = store.get(name)
        if now_state is None:
            raise GcError("session_not_found", f"No runtime named '{name}' in profile '{profile.name}' any more.")
        raise GcError("session_replaced", f"'{name}' is now {now_state.endpoint}, not {state.endpoint}.")
    return store, updated


def _new_expiry(state, live):
    """The refreshed token's expiry: from the listing's tokenExpiresInSeconds; without one, the stored expiry
    only while it is still ahead and the token is the same (an old token's expiry, or a past one, is unknown)."""
    if live.token_expires_in:
        return datetime.now(timezone.utc) + timedelta(seconds=live.token_expires_in)
    expires = state.token_expires_at
    if expires is None or (live.token and live.token != state.token):
        return None
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires if expires > datetime.now(timezone.utc) else None


def remember_proxy(store, name: str, state, item):
    """Keep NAME's session's proxy URL, token and expiry as fresh as the listing `item` (the runtime it names):
    a session that runs no exec (SSH only, a ping keep-alive) still has a token for the proxy check once a
    later listing misses the runtime. Written only when the token or URL changed, or the stored token is
    within REFRESH_MARGIN of its expiry (or its expiry is unknown) and the listing moves it; best effort.
    Returns the session as it now stands (`state` when nothing was written)."""
    if item is None or not item.token or state is None:
        return state
    fields = {"token": item.token, "url": item.url or state.url, "token_expires_at": _new_expiry(state, item)}
    expires = state.token_expires_at
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    near = expires is None or expires - datetime.now(timezone.utc) <= REFRESH_MARGIN
    if (item.token == state.token and fields["url"] == state.url
            and not (near and fields["token_expires_at"] not in (None, expires))):
        return state
    try:
        return store.update_if(name, state.endpoint, **fields) or state
    except (GcError, OSError):
        return state  # a lock or an unreadable file: the next listing tries again


def _update(store, name: str, endpoint: str | None = None, **fields):
    """Update one session in one step under the store's lock, so concurrent processes don't undo each other;
    with `endpoint`, only while NAME still names that runtime (a down, or a later up, may have come between
    the read and this write: a stale write never brings a released runtime back nor lands on another)."""
    return store.update_if(name, endpoint, **fields)


def _runtime_class():
    from .compat import colab_runtime_class

    ColabRuntime = colab_runtime_class()

    class Runtime(ColabRuntime):
        """ColabRuntime whose executions can stay out of the kernel's history,
        and which knows whether the kernel has begun running its cell.

        `store_history=False` keeps a cell out of IPython's In/_ih and the
        history database, which matters for cells that carry a key. `started`
        turns true with the first message about our cell: until then it is
        queued behind someone else's, and interrupting would stop theirs.
        """

        store_history = True
        started = False

        def _execute_streaming(self, code, output_hook, timeout):
            from .compat import ws_client

            client = ws_client(self.kernel_client)
            original = client.execute
            client.execute = lambda c, **kwargs: original(c, **{**kwargs, "store_history": self.store_history})
            self.started = False

            def watch(msg):
                self.started = True
                output_hook(msg)

            try:
                return super()._execute_streaming(code, watch, timeout)
            finally:
                del client.execute

    return Runtime


def _connect(runtime, code: str) -> None:
    """Run the first cell, retrying a connection that failed before any HTTP status (a websocket that never
    opened). A status (401, 404, ...) or a timeout (a busy kernel) is the caller's to judge, at once."""
    import time

    attempt = 0
    while True:
        try:
            runtime.execute_code(code, timeout=CONNECT_TIMEOUT)
            return
        except TimeoutError:
            raise
        except KeyboardInterrupt:
            raise
        except Exception as error:
            if attempt >= CONNECT_RETRIES or _status(error) is not None:
                raise
            attempt += 1
            print(f"warn: connecting to the kernel failed ({type(error).__name__}: {error}); retry {attempt} of "
                  f"{CONNECT_RETRIES}", file=sys.stderr)
            _reset(runtime)
            time.sleep(CONNECT_RETRY_SECONDS * attempt)


def _reset(runtime) -> None:
    """Drop a half-open kernel client so the next attempt connects afresh (best effort)."""
    try:
        runtime.stop()
    except Exception:  # noqa: BLE001
        pass
    try:
        runtime._kernel_client = None
    except Exception:  # noqa: BLE001
        pass


def _status(error: Exception) -> int | None:
    from .compat import status_code

    return status_code(error)


def execute(profile: Profile, name: str, code: str, *, timeout: float = 0,
            on_stdout: Callable[[str], None] | None = None,
            on_stderr: Callable[[str], None] | None = None,
            prelude: bool = True, history: bool = True, endpoint: str | None = None,
            defer_unminted: bool = False, colab_request_hook: Callable | None = None) -> ExecResult:
    """Execute `code`; stream text through the callbacks; return exit code and captured text.

    `timeout` is an idle limit in seconds (no message for that long fails); 0 waits forever.
    `prelude` changes into /content first (as `colab exec` does); `history=False`
    keeps the cell out of the kernel's input history. `endpoint` refuses
    (`session_replaced`) unless NAME still names that runtime. `defer_unminted` (the keep-alive, whose output
    nobody reads): a runtime found gone leaves a join whose key gc_profile did not mint open, for ps to close and
    warn about (tailscale.close_gone_join). `colab_request_hook(message, wsclient) -> bool` answers the kernel's
    `colab_request` messages (Drive's authorization: drive.mount), as the official CLI's automations do.
    """
    from .compat import exit_code_helpers

    _exit_code_from_outputs, _is_systemexit = exit_code_helpers()
    store, state = _fresh_state(profile, name, endpoint, defer_unminted=defer_unminted)

    def on_kernel(kernel_id):
        # Best effort: the next exec finds the kernel again (or starts one); never this exec's result.
        try:
            _update(store, name, endpoint=state.endpoint, kernel_id=kernel_id)
        except Exception as error:  # noqa: BLE001
            print(f"warn: could not record the kernel id of '{name}': {getattr(error, 'message', error)}",
                  file=sys.stderr)

    # Same kernel, but a websocket session id of our own: Jupyter closes an
    # older connection that reuses a session id, so a shared one would let a
    # keep-alive tick (or a second exec) cut off a long-running command.
    runtime = _runtime_class()(state.url, state.token, kernel_id=state.kernel_id, session_id=None,
                               on_kernel_started=on_kernel, on_session_started=None)
    runtime.store_history = history
    if colab_request_hook is not None:
        runtime.colab_request_hook = colab_request_hook
    result = ExecResult(exit_code=0)
    out_parts: list[str] = []
    err_parts: list[str] = []
    ran = False

    def hook(output: dict) -> None:
        kind = output.get("output_type")
        if kind == "stream":
            text = output.get("text", "")
            if output.get("name") == "stderr":
                err_parts.append(text)
                if on_stderr:
                    on_stderr(text)
            else:
                out_parts.append(text)
                if on_stdout:
                    on_stdout(text)
        elif kind in ("execute_result", "display_data"):
            text = (output.get("data") or {}).get("text/plain", "")
            if text:
                text = text if text.endswith("\n") else text + "\n"
                out_parts.append(text)
                if on_stdout:
                    on_stdout(text)
        elif kind == "error" and not _is_systemexit(output):
            text = "\n".join(output.get("traceback") or [f"{output.get('ename')}: {output.get('evalue')}"]) + "\n"
            text = _strip_ansi(text)
            err_parts.append(text)
            if on_stderr:
                on_stderr(text)

    def partial() -> dict:
        details = {}
        for key, parts in (("stdout", out_parts), ("stderr", err_parts)):
            text = "".join(parts)
            details[key] = text[-PARTIAL_CHARS:]
            if len(text) > PARTIAL_CHARS:
                details[f"{key}Truncated"] = True
        return details

    done = threading.Event()

    def beat() -> None:
        # A long cell keeps the kernel busy: activity a later `ps` should see, not "reclaim due".
        while not done.wait(ACTIVITY_BEAT):
            note_activity(profile, state.endpoint, refresh=True)

    try:
        try:
            # The prelude doubles as the connection check (it starts the kernel).
            _connect(runtime, PRELUDE if prelude else "pass")
        except TimeoutError:
            # Connected, but our cell never started: the kernel is running another one.
            raise GcError("kernel_busy", f"The kernel of '{name}' is busy with another cell "
                          f"(nothing started within {CONNECT_TIMEOUT} s).",
                          hint="Wait for the other execution (an earlier exec/sh still running?) to finish. "
                               "The check stays queued and runs when the kernel is free.") from None
        except Exception as error:
            from .runtimes import UNCONFIRMED

            verdict = None
            if _status(error) in (401, 404):
                verdict = _gone(profile, state.endpoint, state.url, state.token)
            if verdict is True:
                raise GcError("runtime_gone", f"Runtime '{name}' is gone from the server.",
                              hint="Start a new one: gc_profile up",
                              details=_forget_gone(profile, name, state.endpoint, defer_unminted)) from None
            if verdict == UNCONFIRMED:
                raise _unconfirmed(name, state.endpoint) from None
            raise GcError("kernel_unreachable", f"Could not reach the kernel of '{name}': {error}") from None
        ran = True  # the kernel ran our first cell: that is activity, and so is everything until we leave
        note_activity(profile, state.endpoint)
        threading.Thread(target=beat, daemon=True).start()
        try:
            outputs = runtime.execute_code(code, output_hook=hook, timeout=timeout or None)
        except TimeoutError as error:
            stopped = _interrupt(runtime)
            raise GcError("exec_idle_timeout", str(error),
                          hint="Raise --timeout, or 0 for no limit." + ("" if stopped else
                               " The cell was still queued or could not be interrupted; it may run later."),
                          details={**partial(), "interrupted": stopped}) from None
        except KeyboardInterrupt:
            stopped = _interrupt(runtime)
            raise GcError("interrupted", "Interrupted." + (" The cell was interrupted on the kernel." if stopped
                                                          else " The cell may still run on the kernel."),
                          exit_code=130, details={**partial(), "interrupted": stopped}) from None
        except RuntimeError as error:
            raise GcError("kernel_lost", f"The kernel went away mid-run: {error}",
                          details=partial()) from None
        result.outputs = outputs
        result.exit_code = _exit_code_from_outputs(outputs)
    finally:
        done.set()
        try:
            if ran:
                note_activity(profile, state.endpoint, refresh=True)
        finally:
            runtime.stop()
    result.stdout = "".join(out_parts)
    result.stderr = "".join(err_parts)
    return result


# What the runtime's Jupyter API says about its kernels (_first_kernel's first value).
KERNEL_FOUND = "found"      # it runs one: the id comes with it
KERNEL_NONE = "none"        # it answered with an empty list: it runs none
KERNEL_UNKNOWN = "unknown"  # no answer to go by (a timeout, an error status, not a JSON list)


def _first_kernel(url: str, token: str) -> tuple[str, str | None]:
    """(KERNEL_FOUND, id) of the runtime's (first) running kernel, (KERNEL_NONE, None) when its Jupyter API
    lists none, (KERNEL_UNKNOWN, None) when the listing cannot be had or read."""
    import requests

    from .colab import CLIENT_AGENT

    try:
        response = requests.get(url.rstrip("/") + "/api/kernels",
                                params={"authuser": "0", "colab-runtime-proxy-token": token},
                                headers={"X-Colab-Runtime-Proxy-Token": token, "X-Colab-Client-Agent": CLIENT_AGENT},
                                timeout=(10, 20), allow_redirects=False)
        if response.status_code != 200:
            return KERNEL_UNKNOWN, None
        kernels = response.json()
    except (requests.RequestException, ValueError):
        return KERNEL_UNKNOWN, None
    if not isinstance(kernels, list):
        return KERNEL_UNKNOWN, None
    ids = [k.get("id") for k in kernels if isinstance(k, dict) and k.get("id")]
    if ids:
        return KERNEL_FOUND, ids[0]
    return (KERNEL_NONE, None) if not kernels else (KERNEL_UNKNOWN, None)


def execute_direct(url: str, token: str, code: str, *, timeout: float = 120) -> ExecResult:
    """Run `code` on a runtime known only by its proxy URL and token (from Colab's listing), with no local
    session: kept out of the kernel's history, no prelude, on the kernel the runtime already runs. A new
    kernel is started only when the runtime's kernel listing positively shows none (it then is the
    runtime's kernel, and the next call finds and reuses it); when the listing cannot be had or read,
    nothing runs (`kernel_unknown`): connecting without an id starts a kernel that nothing would ever
    delete, one more each time. For the cases a session cannot be read or never existed: the keep-alive's
    no-op while sessions.json is unreadable, the tailnet leave of a runtime `down --all` found by the
    ledger alone. The caller records activity; this neither reads nor writes sessions.
    """
    from .compat import exit_code_helpers

    if not url or not token:
        raise GcError("kernel_unreachable", "No proxy URL and token to reach the kernel with.")
    _exit_code_from_outputs, _is_systemexit = exit_code_helpers()
    listed, kernel_id = _first_kernel(url, token)
    if listed == KERNEL_UNKNOWN:
        raise GcError("kernel_unknown", "The runtime's kernel listing could not be read; nothing was run (a new "
                      "kernel would be started beside the one it may well run).", hint="Retry in a minute.")
    runtime = _runtime_class()(url, token, kernel_id=kernel_id, session_id=None,
                               on_kernel_started=None, on_session_started=None)
    runtime.store_history = False
    out_parts: list[str] = []
    err_parts: list[str] = []

    def hook(output: dict) -> None:
        if output.get("output_type") == "stream":
            (err_parts if output.get("name") == "stderr" else out_parts).append(output.get("text", ""))
        elif output.get("output_type") == "error" and not _is_systemexit(output):
            err_parts.append(_strip_ansi("\n".join(output.get("traceback") or [str(output.get("evalue"))])) + "\n")

    try:
        try:
            outputs = runtime.execute_code(code, output_hook=hook, timeout=timeout or None)
        except TimeoutError:
            raise GcError("kernel_busy", f"The kernel did not run the cell within {timeout:g} s.") from None
        except GcError:
            raise
        except Exception as error:  # noqa: BLE001 (requests/websocket errors quote the URL; GcError redacts)
            raise GcError("kernel_unreachable", f"Could not reach the kernel: {error}") from None
    finally:
        runtime.stop()
    return ExecResult(exit_code=_exit_code_from_outputs(outputs), stdout="".join(out_parts),
                      stderr="".join(err_parts), outputs=outputs)


def _interrupt(runtime) -> bool:
    """Stop our cell on the kernel so later executions do not queue behind it.

    Only once the kernel has started our cell: before that, the running cell
    is someone else's. True when the interrupt was sent.
    """
    from .compat import interrupt_kernel

    if not runtime.started:
        return False
    try:
        interrupt_kernel(runtime.kernel_client)
        return True
    except Exception:  # noqa: BLE001 (best effort; the timeout is what gets reported)
        return False


def interrupt(profile: Profile, name: str) -> bool:
    """Interrupt whatever cell NAME's kernel is running (someone else's too). Best effort; True when sent.

    For `down`, whose runtime is about to go anyway: its last exec (the
    tailnet leave) must not queue behind a cell that never ends. A runtime
    found gone (`runtime_gone`) is raised, not swallowed: its join was closed
    then, and the error's details carry the one-time tailnetWarning (the
    leave puts it on `down`'s row). Not deferred: `down` has an answer.
    """
    from .compat import interrupt_kernel

    try:
        _store_, state = _fresh_state(profile, name)
        if not state.kernel_id:
            return False  # no kernel recorded: connecting would start a new, idle one
        runtime = _runtime_class()(state.url, state.token, kernel_id=state.kernel_id, session_id=None,
                                   on_kernel_started=None, on_session_started=None)
        try:
            interrupt_kernel(runtime.kernel_client)
            return True
        finally:
            runtime.stop()
    except GcError as error:
        if error.reason == "runtime_gone":
            raise
        return False
    except Exception:  # noqa: BLE001 (best effort: the leave's retry reports what happens next)
        return False


def _gone(profile: Profile, endpoint: str, url: str | None = None, token: str | None = None):
    """Two signals before forgetting a session: a 404 from the kernel proxy alone can be transient. judge_gone's
    verdict (True, UNCONFIRMED, False or None); None when Colab cannot be asked."""
    from .colab import api_for
    from .runtimes import judge_gone

    try:
        with api_for(profile) as api:
            return judge_gone(api, profile, {"endpoint": endpoint, "url": url, "token": token})
    except GcError:
        return None


def _unconfirmed(name: str, endpoint: str) -> GcError:
    return GcError("gone_unconfirmed", f"'{name}' ({endpoint}) is missing (unconfirmed): not listed and the meter "
                   "agrees, but its proxy cannot be asked, and one check is not enough.",
                   hint="Retry in 3 min (a second miss confirms it gone); nothing was pruned.")


def _forget_gone(profile: Profile, name: str, endpoint: str, defer_unminted: bool = False) -> dict | None:
    """forget_gone; a warning about its tailnet node goes to stderr, and back as the runtime_gone error's
    details (`tailnetWarning`); none with `defer_unminted` (the join stays open for ps: close_gone_join)."""
    from .runtimes import forget_gone

    tailnet = forget_gone(profile, name, endpoint, note="confirmed gone at exec", defer_unminted=defer_unminted)
    if tailnet:
        print(f"warn: '{name}' ({endpoint}): {tailnet}", file=sys.stderr)
        return {"tailnetWarning": tailnet}
    return None


def _activity_path(profile: Profile, endpoint: str):
    import re

    from .config import profile_dir

    if not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", endpoint or "") or endpoint.startswith("."):
        return None
    return profile_dir(profile.name) / "activity" / endpoint


# What a runtime's activity file says the last activity was: the kernel ran something (exec, sh, an exec
# keep-alive cycle), or a `gc_profile ssh` or `proxy` session went through Colab's proxy.
ACTIVITY_SOURCES = ("kernel", "ssh", "proxy")


def note_activity(profile: Profile, endpoint: str, *, refresh: bool = False, source: str = "kernel",
                  nonce: bool = False) -> str | None:
    """Remember that the runtime saw activity now, and from what (ACTIVITY_SOURCES): Colab reclaims one idle
    for about 3 h. Returns what the file now holds (None when nothing was written).

    `refresh`: only update a file that exists. A cell still running when another process released the
    runtime (and dropped its file) must not leave a new one behind. `nonce`: end the text with a word of its
    own, for a note that may be taken back (take_back_activity): another session's note in the same second
    then differs from it, and is never taken back with it.
    """
    import uuid

    from .fsutil import atomic_write, iso, locked

    path = _activity_path(profile, endpoint)
    if path is None:
        return None
    text = f"{iso()} {source}" + (f" {uuid.uuid4().hex[:8]}" if nonce else "")
    try:
        with locked(path.with_name(".lock"), timeout=ACTIVITY_LOCK_SECONDS):
            # Checked under the lock forget_activity deletes under: a refresh never recreates a dropped file.
            if refresh and not path.exists():
                return None
            atomic_write(path, text.encode("ascii"))
    except (OSError, GcError):
        return None  # best effort: it only refines an estimate
    return text


def take_back_activity(profile: Profile, endpoint: str, noted: str | None, previous: str | None) -> None:
    """Undo a note_activity that turned out not to be activity (an SSH session that never connected): the file
    goes back to `previous` (its raw text, or no file), unless something else noted activity since: compared and
    written under the lock note_activity writes under, so a note made in between is never undone."""
    import contextlib

    from .fsutil import atomic_write, locked

    path = _activity_path(profile, endpoint)
    if path is None or noted is None:
        return
    with contextlib.suppress(OSError, GcError), locked(path.with_name(".lock"), timeout=ACTIVITY_LOCK_SECONDS):
        if _raw_activity(profile, endpoint) != noted:
            return
        if previous is None:
            path.unlink()
        else:
            atomic_write(path, previous.encode("ascii"))


def forget_activity(profile: Profile, endpoint: str) -> None:
    """Drop a runtime's activity file once it is released or confirmed gone, under the lock note_activity
    writes under (a refresh note checks for the file there). Without the lock (held too long), still dropped."""
    import contextlib

    from .fsutil import locked

    path = _activity_path(profile, endpoint)
    if path is None or not path.exists():
        return
    try:
        with locked(path.with_name(".lock"), timeout=ACTIVITY_LOCK_SECONDS):
            path.unlink(missing_ok=True)
    except (OSError, GcError):
        with contextlib.suppress(OSError):
            path.unlink()


def _raw_activity(profile: Profile, endpoint: str) -> str | None:
    path = _activity_path(profile, endpoint)
    if path is None:
        return None
    try:
        return path.read_text(encoding="ascii").strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def activity(profile: Profile, endpoint: str) -> tuple[str | None, str | None]:
    """(when, source): the runtime's last activity gc_profile saw, and what it was (ACTIVITY_SOURCES; None for
    a file written before sources were recorded), or (None, None)."""
    when, _, rest = (_raw_activity(profile, endpoint) or "").partition(" ")
    source = rest.split(" ", 1)[0]  # a note that may be taken back ends with a nonce (note_activity)
    return (when or None), (source if when and source in ACTIVITY_SOURCES else None)


def last_activity(profile: Profile, endpoint: str) -> str | None:
    """When gc_profile last saw activity on the runtime (activity), or None."""
    return activity(profile, endpoint)[0]


def _strip_ansi(text: str) -> str:
    import re

    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)


def stream_to_console(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()


def stream_to_stderr(text: str) -> None:
    sys.stderr.write(text)
    sys.stderr.flush()
