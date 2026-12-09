"""Every symbol gc_profile takes from the official CLI, in one place.

gc_profile drives google-colab-cli's internals (pinned in uv.lock), some of
them private. Importing them here, with fallbacks where a value can be
known independently, means a pin bump touches one file, and
`tests/test_upstream_contract.py` fails loudly (offline) on any drift.

Pin-bump procedure (docs/internals.md has the long form):
  1. uv lock --upgrade-package google-colab-cli
  2. uv run --frozen pytest   (the contract test must stay green)
  3. diff upstream runtime.py, state.py, contents.py, client.py, auth.py, history.py, common.py,
     commands/ssh.py, commands/session.py
  4. live smoke: up, sh, put/get, ssh, keepalive one interval, down; ledger --open empty
  5. update docs/internals.md
"""

from __future__ import annotations

import json
import os
from importlib import resources

# Values that also exist outside the package, so a moved constant degrades
# to a working default instead of an ImportError at start-up.
_DEFAULT_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/colaboratory",
    "https://www.googleapis.com/auth/drive.file",
]
_DEFAULT_REMOTE_REDIRECT = "https://sdk.cloud.google.com/applicationdefaultauthcode.html"

try:
    from colab_cli import auth as _auth
except Exception:  # noqa: BLE001 (a broken upstream must not break sign-in)
    _auth = None

SCOPES: list[str] = list(getattr(_auth, "PUBLIC_SCOPES", _DEFAULT_SCOPES))
REMOTE_REDIRECT_URI: str = getattr(_auth, "REMOTE_REDIRECT_URI", _DEFAULT_REMOTE_REDIRECT)
KEYRING_SLOT = (getattr(_auth, "KEYRING_SERVICE_NAME", "google-colab-cli"),
                getattr(_auth, "KEYRING_USERNAME", "oauth_token"))

OAUTH_CLIENT_ENV = "GC_PROFILE_OAUTH_CLIENT"


# ---- the official CLI's history log ------------------------------------------------------------------
# A session the official CLI drops gets a `session_terminated` event in its history log (HistoryLogger,
# under ~ as profile_env sets it), with the reason: user_requested (its stop: commands/session.py _stopOne,
# after the unassign) or pruned (one listing missed it: common.py State.prune_session). upstream.SessionsGuard
# reads it to tell a `colab stop` from a prune.

try:
    from colab_cli.history import HistoryLogger as _HistoryLogger
except Exception:  # noqa: BLE001 (a moved logger degrades to the pinned folder)
    _HistoryLogger = None


_PINNED_HISTORY_DIR = "~/.config/colab-cli/history"


def _history_default():
    """HistoryLogger's default log_dir as upstream has it (None when it cannot be read)."""
    import inspect

    try:
        return inspect.signature(_HistoryLogger.__init__).parameters["log_dir"].default
    except Exception:  # noqa: BLE001
        return None


def _under_home(default) -> bool:
    return isinstance(default, str) and default.startswith("~/")


def _history_dir() -> str:
    """HistoryLogger's default log_dir (under ~), else the pinned one (history_problems reports that)."""
    default = _history_default()
    return default if _under_home(default) else _PINNED_HISTORY_DIR


HISTORY_DIR: tuple[str, ...] = tuple(_history_dir()[2:].split("/"))  # under ~, e.g. (".config", "colab-cli", "history")
HISTORY_TERMINATED = "session_terminated"
HISTORY_STOPPED = "user_requested"
HISTORY_PRUNED = "pruned"


def oauth_client_config() -> dict:
    """The OAuth client: GC_PROFILE_OAUTH_CLIENT (a client JSON you own), else the official CLI's.

    Your own Desktop-type client keeps working if Google ever blocks the
    borrowed one; it must be "In production" (a "Testing" client's refresh
    tokens expire after 7 days), and only loopback sign-in works with it.
    """
    override = os.environ.get(OAUTH_CLIENT_ENV)
    if override:
        with open(os.path.expanduser(override), encoding="utf-8") as handle:
            return json.load(handle)
    with resources.files("colab_cli").joinpath("oauth_config.json").open("r", encoding="utf-8") as handle:
        return json.load(handle)


def using_own_client() -> bool:
    return bool(os.environ.get(OAUTH_CLIENT_ENV))


# ---- runtime / kernel ------------------------------------------------------------------------

def colab_runtime_class():
    from colab_cli.runtime import ColabRuntime

    harden_kernel_client()
    return ColabRuntime


def harden_kernel_client() -> None:
    """Make a half-constructed kernel client safe to garbage-collect.

    ColabRuntime builds a jupyter_kernel_client client whose constructor
    fetches the kernel when it is given an id; when that fails (a stale
    kernel id, an expired proxy token), the half-built object has no
    `_manager`, and its `__del__` -> `stop()` logs an AttributeError
    traceback (seen at the end of keep-alive logs). A class-level
    `_manager = None` makes `stop()` a no-op for such an object (it already
    checks `if self._manager`); a fully built client sets its own.
    """
    import jupyter_kernel_client

    for name in ("ColabKernelClient", "KernelClient", "JupyterKernelClient"):
        cls = getattr(jupyter_kernel_client, name, None)
        if isinstance(cls, type) and "_manager" not in vars(cls):
            cls._manager = None


def ws_client(kernel_client):
    """The websocket client behind a jupyter_kernel_client KernelClient (private `_manager.client`)."""
    return kernel_client._manager.client


def interrupt_kernel(kernel_client, timeout: float = 15) -> None:
    """POST /api/kernels/<id>/interrupt: stop the running cell, keep the kernel."""
    kernel_client.interrupt(timeout=timeout)


def kernel_client_class():
    """The class ColabRuntime instantiates (the name differs between jupyter-kernel-client builds)."""
    import jupyter_kernel_client

    for name in ("ColabKernelClient", "KernelClient", "JupyterKernelClient"):
        if hasattr(jupyter_kernel_client, name):
            return getattr(jupyter_kernel_client, name)
    raise ImportError("jupyter_kernel_client has no known kernel client class")


def exit_code_helpers():
    from colab_cli.commands.execution import _exit_code_from_outputs, _is_systemexit

    return _exit_code_from_outputs, _is_systemexit


def status_code(error: Exception) -> int | None:
    try:
        from colab_cli.utils import get_status_code

        return get_status_code(error)
    except Exception:  # noqa: BLE001
        response = getattr(error, "response", None)
        return getattr(response, "status_code", None) or getattr(error, "status_code", None)


# ---- the official CLI's command line ----------------------------------------------------------------

def _command_group():
    """The official CLI's click group (typer builds it from colab_cli.cli.app)."""
    import typer
    from colab_cli.cli import app

    return typer.main.get_command(app)


def parse_command_line(words: list[str]) -> tuple[str | None, set[str], dict]:
    """WORDS as the official CLI's own parser reads them: (its command, by the first name its function is
    registered under, so an alias such as `start` reads as `new`; None when there is none or it is unknown,
    {the global options given on the command line, by parameter name}, {the command's own options given on
    the command line: their values}); `help` is among either for a -h/--help there. Nothing runs: no
    callback, no help."""
    import inspect

    group = _command_group()
    ctx = group.make_context("colab", list(words), resilient_parsing=True)
    given = set(_given(ctx, group))
    rest = [*getattr(ctx, "_protected_args", ()), *ctx.args]
    if not rest:
        return None, given, {}
    name, command, args = group.resolve_command(ctx, rest)
    if command is None:
        return None, given, {}
    options = _given(command.make_context(name, args, parent=ctx, resilient_parsing=True), command)
    target = inspect.unwrap(command.callback)
    return (next(name for name, other in group.commands.items() if inspect.unwrap(other.callback) is target),
            given, options)


def _given(ctx, command) -> dict:
    """The options of `command` given on the command line `ctx` parsed: their values (help: True)."""
    # By name: typer carries a click of its own, whose ParameterSource is another enum than click's.
    return {param.name: ctx.params.get(param.name, True) for param in command.get_params(ctx)
            if getattr(ctx.get_parameter_source(param.name), "name", None) == "COMMANDLINE"}


# ---- state / contents --------------------------------------------------------------------------

def _safe_store_class():
    """colab_cli's StateStore on gc_profile's own copy of the sessions (gcprofile/sessionstore.py).

    Upstream rewrites sessions.json in place (truncate, then write) and reads any damage as "no sessions".
    gc_profile keeps its own copy beside it (sessions.gc.json, written atomically), mirrors it into
    sessions.json for the official CLI, and takes only additions and fresher tokens back from it; see that
    module's docstring for the rules.
    """
    from .sessionstore import store_class

    return store_class()


def state_store(path: str):
    return _safe_store_class()(path)


def read_sessions(store) -> dict | None:
    """A store's sessions: {} when there are none yet, None when no copy parses (unknown, not "no sessions")."""
    return store.sessions_or_none()


def session_state(**fields):
    from colab_cli.state import SessionState

    return SessionState(**fields)


def contents_client(state):
    from colab_cli.contents import ContentsClient

    return ContentsClient(state)


def contract_problems() -> list[str]:
    """What is missing or changed among the upstream internals above; [] when all is as pinned.

    Offline. Used by `doctor` ("upstream contract") and the contract test.
    """
    import inspect

    problems = []
    try:
        runtime = colab_runtime_class()
        if list(inspect.signature(runtime._execute_streaming).parameters) != ["self", "code", "output_hook", "timeout"]:
            problems.append("ColabRuntime._execute_streaming signature changed")
        exit_code_helpers()
        client = kernel_client_class()
        if not callable(getattr(client, "interrupt", None)):
            problems.append(f"{client.__name__}.interrupt is gone")
        if "self._manager" not in inspect.getsource(client.__init__):
            problems.append(f"{client.__name__} no longer keeps its manager in _manager")
        if "if self._manager" not in inspect.getsource(client.stop):
            problems.append(f"{client.__name__}.stop no longer checks _manager (see harden_kernel_client)")
        from colab_cli.contents import ContentsClient
        from colab_cli.state import SessionState, StateStore

        if list(inspect.signature(ContentsClient._request).parameters)[:3] != ["self", "method", "path"]:
            problems.append("ContentsClient._request signature changed")
        required = {n for n, f in SessionState.model_fields.items() if f.is_required()}
        if not required <= {"name", "token", "url", "endpoint"}:
            problems.append(f"SessionState requires new fields {sorted(required)}")
        for method in ("add", "get", "remove", "list"):
            if not callable(getattr(StateStore, method, None)):
                problems.append(f"StateStore.{method} is gone")
        # The store shares the official CLI's lock (a reader/writer lock on sessions.json.lock), and mirrors
        # sessions.json in the official CLI's own format.
        init = inspect.getsource(StateStore.__mro__[1].__init__)
        if "self._rwlock" not in init or "ReadWriteLock" not in init:
            problems.append("StateStore no longer keeps a ReadWriteLock in _rwlock")
        save = inspect.getsource(StateStore._save_raw)
        if "json.dumps(" not in save or "indent=2" not in save:
            problems.append("StateStore no longer writes sessions.json as json.dumps(indent=2)")
        # Pass-throughs are read with the official CLI's own parser (upstream.command_word): the options it
        # refuses and the commands that may assign must still be there.
        group = _command_group()
        options = {param.name: [*param.opts, *param.secondary_opts] for param in group.params}
        for name, flags in (("config", ["--config"]), ("client_oauth_config", ["-c", "--client-oauth-config"]),
                            ("public_api", ["--public-api", "--no-public-api"]), ("auth", ["--auth"])):
            if options.get(name) != flags:
                problems.append(f"the official CLI's global option {name} is now {options.get(name)}")
        if not {"new", "start", "run", "ssh", "exec", "stop", "update"} <= set(group.commands):
            problems.append(f"the official CLI's commands changed: {sorted(group.commands)}")
        if parse_command_line(["--auth", "adc", "start", "-s", "x"]) != ("new", {"auth"}, {"session": "x"}):
            problems.append("the official CLI's command line no longer parses as gc_profile reads it")
        problems += history_problems()
    except Exception as error:  # noqa: BLE001 (report, never crash)
        problems.append(f"{type(error).__name__}: {error}")
    return problems


def history_problems() -> list[str]:
    """What changed in the official CLI's history log as SessionsGuard reads it (offline, from its source):
    HistoryLogger's default folder (a path under ~, the pinned one), State's logger made with that default (no
    arguments), and the events and reasons its stop and prune log."""
    import inspect
    import re

    from colab_cli.commands.session import _stopOne
    from colab_cli.common import State

    problems = []
    default = _history_default()
    if not _under_home(default):
        problems.append(f"the official CLI's HistoryLogger default log_dir is {default!r}, not a path under ~")
    elif HISTORY_DIR != tuple(_PINNED_HISTORY_DIR[2:].split("/")):
        problems.append(f"the official CLI's history log moved to ~/{'/'.join(HISTORY_DIR)}")
    calls = re.findall(r"HistoryLogger\(([^)]*)\)", inspect.getsource(State))
    if not calls or any(call.strip() for call in calls):
        problems.append("common.py State no longer makes its HistoryLogger() with the default folder")
    for where, function, reason in (("commands/session.py _stopOne", _stopOne, HISTORY_STOPPED),
                                    ("common.py State.prune_session", State.prune_session, HISTORY_PRUNED)):
        source = inspect.getsource(function)
        if f'"{HISTORY_TERMINATED}"' not in source or f'"reason": "{reason}"' not in source:
            problems.append(f"{where} no longer logs {HISTORY_TERMINATED} with reason {reason}")
    if "unassign(" not in inspect.getsource(_stopOne).split(HISTORY_TERMINATED)[0]:
        problems.append("commands/session.py _stopOne no longer unassigns before it logs user_requested")
    return problems


def upstream_version() -> str | None:
    try:
        from importlib.metadata import version

        return version("google-colab-cli")
    except Exception:  # noqa: BLE001
        return None
