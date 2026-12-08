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

    return ColabRuntime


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

def state_store(path: str):
    from colab_cli.state import StateStore

    return StateStore(path)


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
    except Exception as error:  # noqa: BLE001 (report, never crash)
        problems.append(f"{type(error).__name__}: {error}")
    return problems


def upstream_version() -> str | None:
    try:
        from importlib.metadata import version

        return version("google-colab-cli")
    except Exception:  # noqa: BLE001
        return None
