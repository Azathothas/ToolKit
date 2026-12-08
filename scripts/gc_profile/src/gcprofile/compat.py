"""Every symbol gc_profile takes from the official CLI, in one place.

gc_profile drives google-colab-cli's internals (pinned in uv.lock), some of
them private. Importing them here, with fallbacks where a value can be
known independently, means a pin bump touches one file, and
`tests/test_upstream_contract.py` fails loudly (offline) on any drift.

Pin-bump procedure (docs/internals.md has the long form):
  1. uv lock --upgrade-package google-colab-cli
  2. uv run --frozen pytest   (the contract test must stay green)
  3. diff upstream runtime.py, state.py, contents.py, client.py, auth.py, commands/ssh.py
  4. live smoke: up, sh, put/get, ssh, keepalive one interval, down; ledger --open empty
  5. update docs/internals.md
"""

from __future__ import annotations

import json
import os
from importlib import resources
from pathlib import Path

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


# ---- state / contents --------------------------------------------------------------------------

_SAFE_STORE: list = []


def _safe_store_class():
    """colab_cli's StateStore, made safe against a sessions.json cut short mid-write.

    Upstream rewrites the file in place (truncate, then write) and reads any
    file that does not parse as "no sessions": one torn write would make every
    session look removed, and the next add() would write that emptiness back.
    Here every write first leaves a complete copy of what it is about to write
    in `sessions.json.bak` (atomically: a rename onto the open, locked
    sessions.json itself is refused on Windows), then writes the main file, so
    a complete main file is never older than the backup it was written with.
    A read takes the backup instead when the main file is torn or invalid,
    empty or blank (a forced kill between upstream's truncate and its write);
    when the backup parses, differs from the main file and is newer than it
    (a write killed between the backup and the main file: the main file is
    complete but older, and the next write, built on it, would drop what the
    backup has); or when the main file is `{}` while the backup still holds
    sessions (an emptied file nothing explains). The official CLI's own writes
    are not taken for damage: gc_profile runs it between `heal()` and
    `refresh_backup(after_writer=True)`, which copies whatever it left that
    parses, `{}` included (its removal of the last session), to the backup.
    A file of which neither copy parses is never written over
    (`sessions_unreadable`). It still reads as {} through the upstream API
    (`unreadable` says why); `read_sessions()` tells the two apart.

    Backup rule: the backup is replaced only by content that is about to be
    written deliberately (a write through this store, built from what the read
    above returned) or by a main file that parses (`refresh_backup`, after the
    official CLI ran: one that is `{}` only when gc_profile saw the official
    CLI write it). A torn, empty or blank main file never reaches it, so the
    last good copy survives until something replaces it on purpose.
    """
    if _SAFE_STORE:
        return _SAFE_STORE[0]
    from colab_cli.state import SessionState, StateStore

    from .errors import GcError
    from .fsutil import atomic_write

    class SafeStateStore(StateStore):
        unreadable = False

        @staticmethod
        def _parse(content: str) -> dict:
            """The sessions in a complete file; raises on a torn, invalid or empty one."""
            if not content or content.isspace():
                raise ValueError("empty")
            data = json.loads(content)
            if not isinstance(data, dict):
                raise ValueError("not an object")
            return {key: SessionState(**value) for key, value in data.items()}

        def _backup(self) -> dict | None:
            """The backup's sessions; None when there is none or it does not parse."""
            try:
                with open(self.path + ".bak", encoding="utf-8") as backup:
                    return self._parse(backup.read())
            except Exception:  # noqa: BLE001 (missing, torn, invalid)
                return None

        def _backup_newer(self) -> bool:
            """The backup was written after the main file (a write of this store's cut short between them)."""
            try:
                return os.stat(self.path + ".bak").st_mtime_ns > os.stat(self.path).st_mtime_ns
            except OSError:
                return False

        def _choose(self, content: str) -> tuple[dict | None, str]:
            """(sessions, where from): "file", "backup", "empty" (a new or blank file with no backup) or
            "none" (neither copy parses: unknown, not "no sessions")."""
            try:
                sessions = self._parse(content)
            except Exception:  # noqa: BLE001 (torn, invalid, empty, or entries upstream refuses)
                sessions = None
            backup = self._backup()
            if sessions is not None and backup is not None and backup != sessions and self._backup_newer():
                return backup, "backup"  # killed between the backup and the main file: finish that write
            if sessions:
                return sessions, "file"
            if backup:
                return backup, "backup"  # torn or blank, or {} while the backup still has sessions
            if sessions is not None:
                return sessions, "file"  # {} (and the backup has none either): really none
            if backup is not None:
                return backup, "backup"  # torn or blank while writing {}: the backup holds that {}
            if (not content or content.isspace()) and not os.path.exists(self.path + ".bak"):
                return {}, "empty"  # a file just created (upstream opens it a+ before the first write)
            return None, "none"

        def _load_checked(self, f) -> dict | None:
            """The sessions, from the file or else its backup; None when neither parses."""
            f.seek(0)
            return self._choose(f.read())[0]

        def _load_raw(self, f):
            sessions = self._load_checked(f)
            self.unreadable = sessions is None
            return sessions or {}

        def _save_raw(self, f, sessions):
            if self.unreadable:
                raise GcError("sessions_unreadable", f"{self.path} (and its backup) does not parse; refusing to "
                              "write over the sessions it may still hold.",
                              hint="Fix or remove the file (gc_profile ps --repair rebuilds sessions from the "
                                   "listing and the ledger), then retry.")
            content = json.dumps({key: value.model_dump(mode="json") for key, value in sessions.items()}, indent=2)
            atomic_write(Path(self.path + ".bak"), content.encode("utf-8"), private=True)
            self._write_data(f, content)

        def readable(self) -> bool:
            """The sessions can be read (from the file or its backup); no file at all counts."""
            if not os.path.exists(self.path):
                return True
            with self._lock_shared() as f:
                return f is None or self._load_checked(f) is not None

        def heal(self) -> str | None:
            """Before a writer that knows no backup (the official CLI) opens the file: put the backup's
            sessions back into a main file that is torn, blank, older than a differing backup, or `{}` while
            the backup has sessions. "restored" when it did, None otherwise (nothing to heal, or no good copy
            to heal from)."""
            if not os.path.exists(self.path):
                return None
            with self._lock_exclusive() as f:
                f.seek(0)
                content = f.read()
                sessions, source = self._choose(content)
                if source != "backup":
                    return None
                with open(self.path + ".bak", encoding="utf-8") as backup:
                    self._write_data(f, backup.read())
                return "restored"

        def refresh_backup(self, *, after_writer: bool = False) -> bool:
            """After such a writer: copy a main file that parses (and is not blank) to the backup. A torn or
            blank one is left alone. `after_writer`: the file was readable before the writer ran, and the
            caller watched it run, so what it left is its own deliberate write: copied when it parses, `{}`
            (the last session removed) included. Without it, `{}` while the backup has sessions is left alone
            (nothing explains it). True when the backup was replaced."""
            if not os.path.exists(self.path):
                return False
            with self._lock_exclusive() as f:
                f.seek(0)
                content = f.read()
                if after_writer:
                    try:
                        self._parse(content)
                    except Exception:  # noqa: BLE001 (torn, blank or invalid: never the backup)
                        return False
                else:
                    sessions, source = self._choose(content)
                    if source != "file":
                        return False
                atomic_write(Path(self.path + ".bak"), content.encode("utf-8"), private=True)
                return True

    _SAFE_STORE.append(SafeStateStore)
    return SafeStateStore


def state_store(path: str):
    return _safe_store_class()(path)


def read_sessions(store) -> dict | None:
    """A store's sessions as they are on disk: {} when there is no file, None when neither the file nor its
    backup parses (unknown, not "no sessions")."""
    with store._lock_shared() as f:
        if f is None:
            return {}
        return store._load_checked(f)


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
        for method in ("add", "get", "remove", "list", "_lock_shared", "_load_raw", "_save_raw", "_write_data"):
            if not callable(getattr(StateStore, method, None)):
                problems.append(f"StateStore.{method} is gone")
        if list(inspect.signature(StateStore._save_raw).parameters) != ["self", "f", "sessions"]:
            problems.append("StateStore._save_raw signature changed")
    except Exception as error:  # noqa: BLE001 (report, never crash)
        problems.append(f"{type(error).__name__}: {error}")
    return problems


def upstream_version() -> str | None:
    try:
        from importlib.metadata import version

        return version("google-colab-cli")
    except Exception:  # noqa: BLE001
        return None
