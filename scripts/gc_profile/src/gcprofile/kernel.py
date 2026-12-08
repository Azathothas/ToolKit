"""Run code on a runtime's Jupyter kernel, in-process, without a history log.

The official `colab exec` appends every executed cell (code and outputs) to
~/.config/colab-cli/history/<session>.jsonl. That is wrong for gc_profile's
own traffic: measurement uploads would bloat it and a Tailscale key would
persist in plain text. This module drives the same `ColabRuntime` directly,
streams output as it arrives, and returns the exit code the same way.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from .config import Profile
from .errors import GcError

PRELUDE = ("import os, warnings; warnings.filterwarnings('ignore', message='To exit: use'); "
           "os.makedirs('/content', exist_ok=True); os.chdir('/content')")
REFRESH_MARGIN = timedelta(minutes=5)


@dataclass
class ExecResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    outputs: list = field(default_factory=list)


def _fresh_state(profile: Profile, name: str):
    from .colab import ColabApi
    from .oauth import load_credentials
    from .runtimes import _store

    store = _store(profile)
    state = store.get(name)
    if state is None:
        raise GcError("session_not_found", f"No runtime named '{name}' in profile '{profile.name}'.")
    expires = state.token_expires_at
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if not state.token or expires is None or expires - datetime.now(timezone.utc) <= REFRESH_MARGIN:
        with ColabApi(load_credentials(profile)) as api:
            live = api.refresh_proxy(state.endpoint)
        if live is None:
            store.remove(name)
            raise GcError("runtime_gone", f"Runtime '{name}' ({state.endpoint}) is gone from the server.",
                          hint="Start a new one: gc_profile up")
        state.token = live.token or state.token
        state.url = live.url or state.url
        if live.token_expires_in:
            state.token_expires_at = datetime.now(timezone.utc) + timedelta(seconds=live.token_expires_in)
        store.add(state)
    return store, state


def _runtime_class():
    from colab_cli.runtime import ColabRuntime

    class Runtime(ColabRuntime):
        """ColabRuntime whose executions can stay out of the kernel's history.

        `store_history=False` keeps a cell out of IPython's In/_ih and the
        history database, which matters for cells that carry a key.
        """

        store_history = True

        def _execute_streaming(self, code, output_hook, timeout):
            client = self.kernel_client._manager.client
            original = client.execute
            client.execute = lambda c, allow_stdin=False: original(c, allow_stdin=allow_stdin,
                                                                     store_history=self.store_history)
            try:
                return super()._execute_streaming(code, output_hook, timeout)
            finally:
                del client.execute

    return Runtime


def _status(error: Exception) -> int | None:
    from colab_cli.utils import get_status_code

    return get_status_code(error)


def execute(profile: Profile, name: str, code: str, *, timeout: float = 0,
            on_stdout: Callable[[str], None] | None = None,
            on_stderr: Callable[[str], None] | None = None,
            prelude: bool = True, history: bool = True) -> ExecResult:
    """Execute `code`; stream text through the callbacks; return exit code and captured text.

    `timeout` is an idle limit in seconds (no message for that long fails); 0 waits forever.
    `prelude` changes into /content first (as `colab exec` does); `history=False`
    keeps the cell out of the kernel's input history.
    """
    from colab_cli.commands.execution import _exit_code_from_outputs, _is_systemexit

    store, state = _fresh_state(profile, name)

    def on_kernel(kernel_id):
        state.kernel_id = kernel_id
        store.add(state)

    def on_session(session_id):
        state.session_id = session_id
        store.add(state)

    runtime = _runtime_class()(state.url, state.token, kernel_id=state.kernel_id, session_id=state.session_id,
                               on_kernel_started=on_kernel, on_session_started=on_session)
    runtime.store_history = history
    result = ExecResult(exit_code=0)
    out_parts: list[str] = []
    err_parts: list[str] = []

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

    try:
        try:
            # The prelude doubles as the connection check (it starts the kernel).
            runtime.execute_code(PRELUDE if prelude else "pass", timeout=120)
        except Exception as error:
            if _status(error) in (401, 404) and _gone(profile, state.endpoint):
                store.remove(name)
                raise GcError("runtime_gone", f"Runtime '{name}' is gone from the server.",
                              hint="Start a new one: gc_profile up") from None
            raise GcError("kernel_unreachable", f"Could not reach the kernel of '{name}': {error}") from None
        state.running = "gc_profile exec"
        store.add(state)
        try:
            outputs = runtime.execute_code(code, output_hook=hook, timeout=timeout or None)
        except TimeoutError as error:
            raise GcError("exec_idle_timeout", str(error), hint="Raise --timeout, or 0 for no limit.") from None
        except RuntimeError as error:
            raise GcError("kernel_lost", f"The kernel went away mid-run: {error}") from None
        result.outputs = outputs
        result.exit_code = _exit_code_from_outputs(outputs)
    finally:
        state.running = None
        try:
            store.add(state)
        finally:
            runtime.stop()
    result.stdout = "".join(out_parts)
    result.stderr = "".join(err_parts)
    return result


def _gone(profile: Profile, endpoint: str) -> bool:
    """Confirm with the server before forgetting a session: a 404 from the
    kernel proxy alone can be transient."""
    from .colab import ColabApi
    from .oauth import load_credentials

    try:
        with ColabApi(load_credentials(profile)) as api:
            return api.refresh_proxy(endpoint) is None
    except GcError:
        return False


def _strip_ansi(text: str) -> str:
    import re

    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)


def stream_to_console(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()


def stream_to_stderr(text: str) -> None:
    sys.stderr.write(text)
    sys.stderr.flush()
