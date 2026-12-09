"""Contract test sketch: every colab_cli / jupyter_kernel_client symbol gc_profile relies on.

Offline. Run from the project:  uv run --frozen pytest -q <this file>
A pin bump must keep this green (or the shim in gcprofile/compat.py must change with it).
"""

import inspect
import json
from importlib import resources

import pytest


def params(fn):
    return list(inspect.signature(fn).parameters)


def test_auth_constants():
    from colab_cli import auth

    assert set(auth.PUBLIC_SCOPES) >= {
        "https://www.googleapis.com/auth/colaboratory",
        "https://www.googleapis.com/auth/userinfo.email",
    }
    assert auth.REMOTE_REDIRECT_URI.startswith("https://")
    assert (auth.KEYRING_SERVICE_NAME, auth.KEYRING_USERNAME) == ("google-colab-cli", "oauth_token")


def test_bundled_oauth_client_shape():
    cfg = json.loads(resources.files("colab_cli").joinpath("oauth_config.json").read_text("utf-8"))
    installed = cfg["installed"]
    for key in ("client_id", "client_secret", "auth_uri", "token_uri"):
        assert installed.get(key), key


def test_state_store_and_session_fields():
    from colab_cli.state import SessionState, StateStore

    fields = set(SessionState.model_fields)
    assert {"name", "token", "url", "endpoint", "token_expires_at", "variant", "accelerator",
            "machine_shape", "kernel_id", "session_id", "running"} <= fields
    required = {n for n, f in SessionState.model_fields.items() if f.is_required()}
    assert required <= {"name", "token", "url", "endpoint"}, f"new required fields: {required}"
    for method in ("add", "get", "remove", "list"):
        assert callable(getattr(StateStore, method))
    assert params(StateStore.__init__)[:2] == ["self", "path"]


def test_settings_update_switch():
    from colab_cli.state import Settings

    assert "enable_update_check" in Settings.model_fields


def test_runtime_internals_used_by_kernel_py():
    from colab_cli.runtime import ColabRuntime

    init = params(ColabRuntime.__init__)
    for name in ("url", "token", "kernel_id", "session_id", "on_kernel_started", "on_session_started"):
        assert name in init
    assert params(ColabRuntime._execute_streaming) == ["self", "code", "output_hook", "timeout"]
    assert {"output_hook", "timeout"} <= set(params(ColabRuntime.execute_code))
    assert callable(ColabRuntime.stop)


def test_ws_client_execute_accepts_store_history():
    from jupyter_kernel_client import wsclient

    sig = inspect.signature(wsclient.KernelWebSocketClient.execute)
    assert {"allow_stdin", "store_history"} <= set(sig.parameters)


def test_execution_helpers():
    from colab_cli.commands.execution import _exit_code_from_outputs, _is_systemexit
    from colab_cli.utils import get_status_code

    assert _exit_code_from_outputs([{"output_type": "error", "ename": "SystemExit", "evalue": "3"}]) == 3
    assert _is_systemexit({"output_type": "error", "ename": "SystemExit"})
    assert get_status_code(Exception()) is None


def test_contents_private_request():
    from colab_cli.contents import ContentsClient

    assert params(ContentsClient._request)[:5] == ["self", "method", "path", "params", "json_data"]


def test_nbh_encoding_matches():
    import uuid

    from colab_cli.client import uuid_to_web_safe_base64
    from gcprofile.colab import notebook_hash

    u = uuid.uuid4()
    assert notebook_hash(u) == uuid_to_web_safe_base64(u)


def test_cli_flags_gc_profile_passes(capsys):
    from typer.testing import CliRunner

    from colab_cli.cli import app

    out = CliRunner().invoke(app, ["ssh", "--help"]).output
    for flag in ("--proxy-mode", "--force", "-s", "-i"):
        assert flag in out, flag


def test_compat_contract_holds():
    # The same check `doctor` runs; it covers the kernel client's interrupt() and _manager.
    from gcprofile.compat import contract_problems, kernel_client_class

    assert contract_problems() == []
    assert callable(kernel_client_class().interrupt)


def test_the_command_line_parses_as_gc_profile_reads_it():
    """upstream.command_word reads pass-throughs with the official CLI's own parser (compat.parse_command_line):
    a pin bump that renames a global option, an alias or a command gc_profile holds to its rules fails here."""
    from gcprofile.compat import parse_command_line

    assert parse_command_line(["--auth", "adc", "--logtostderr", "start", "-s", "x"]) == (
        "new", {"auth", "logtostderr"}, {"session": "x"})
    assert parse_command_line(["-c", "x.json", "run", "job.py"])[:2] == ("run", {"client_oauth_config"})
    assert parse_command_line(["--client-oauth-config=x.json", "ssh", "dev"])[:2] == ("ssh", {"client_oauth_config"})
    assert parse_command_line(["--config", "s.json", "exec"])[:2] == ("exec", {"config"})
    assert parse_command_line(["--public-api", "new"]) == ("new", {"public_api"}, {})
    assert parse_command_line(["--no-public-api", "stop", "--all"]) == ("stop", {"public_api"}, {"allSessions": True})
    assert parse_command_line(["ssh", "dev", "--", "ls", "-c", "x"])[:2] == ("ssh", set())
    assert parse_command_line(["--logtostderr", "update"]) == ("update", {"logtostderr"}, {})
    assert parse_command_line(["README"]) == ("readme", set(), {})
    assert parse_command_line([]) == (None, set(), {}) and parse_command_line(["nonesuch"]) == (None, set(), {})
    # Round 15: the command's own options (the session a new runtime is named, a help word) by its parser.
    assert parse_command_line(["run", "job.py", "-s", "w", "--", "-h"])[2] == {"script": "job.py", "session": "w",
                                                                               "script_args": ["-h"]}
    assert parse_command_line(["new", "--session=w", "-h"])[2] == {"session": "w", "help": True}
    assert parse_command_line(["-h", "new"])[1] == {"help"}
    assert parse_command_line(["ssh", "dev", "-h"])[2] == {"cmd": ["dev", "-h"]}  # ssh's command, not help


def test_the_history_log_is_where_and_as_gc_profile_reads_it():
    """upstream.SessionsGuard tells a `colab stop` from a prune by the official CLI's history log (round 26, AB2):
    its folder, event and reasons are in compat; a pin bump that moves or renames any of them fails here."""
    from colab_cli.history import HistoryLogger

    from gcprofile import compat

    default = inspect.signature(HistoryLogger.__init__).parameters["log_dir"].default
    assert default == "~/.config/colab-cli/history" and compat.HISTORY_DIR == (".config", "colab-cli", "history")
    assert (compat.HISTORY_TERMINATED, compat.HISTORY_STOPPED, compat.HISTORY_PRUNED) == (
        "session_terminated", "user_requested", "pruned")
    assert compat.history_problems() == []


def _logged(folder):
    from colab_cli.history import HistoryLogger

    return HistoryLogger(str(folder)).get_history("dev")


def test_stop_logs_user_requested_after_its_unassign(tmp_path, monkeypatch):
    """commands/session.py _stopOne, run with stand-ins (offline): it unassigns, then logs user_requested."""
    from types import SimpleNamespace

    from colab_cli.commands import session
    from colab_cli.common import state
    from colab_cli.history import HistoryLogger

    from gcprofile import compat

    order = []

    class Runtime:
        def __init__(self, *a, **k):
            pass

        def stop(self, **k):
            pass

    monkeypatch.setattr(session, "ColabRuntime", Runtime)
    monkeypatch.setattr(state, "_client", SimpleNamespace(unassign=lambda endpoint: order.append(("unassign",
                                                                                                    endpoint))))
    monkeypatch.setattr(state, "_store", SimpleNamespace(remove=lambda name: order.append(("remove", name))))
    monkeypatch.setattr(state, "_history", HistoryLogger(str(tmp_path)))
    session._stopOne("dev", SimpleNamespace(url="u", token="t", kernel_id=None, endpoint="m-s-1"))
    assert order == [("unassign", "m-s-1"), ("remove", "dev")]
    assert [(e["event_type"], e["reason"]) for e in _logged(tmp_path)] == [
        (compat.HISTORY_TERMINATED, compat.HISTORY_STOPPED)]


def test_a_prune_logs_pruned(tmp_path, monkeypatch):
    """common.py State.prune_session, run with stand-ins (offline): it logs pruned."""
    from types import SimpleNamespace

    from colab_cli.common import State
    from colab_cli.history import HistoryLogger

    from gcprofile import compat

    state = State()
    state._store = SimpleNamespace(remove=lambda name: None)
    state._history = HistoryLogger(str(tmp_path))
    state.prune_session("dev")
    assert [(e["event_type"], e["reason"]) for e in _logged(tmp_path)] == [
        (compat.HISTORY_TERMINATED, compat.HISTORY_PRUNED)]
