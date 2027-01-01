"""Every reason that keeps `compute proxy` from the machine, with its exit code.

75: the lease timer, the platform or a command that runs now ends it. 77 and 78: somebody has to do something. The
reasons are read from the source, so a new one fails here until it is in the list."""

import ast
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import write_auth_json
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import auth, compute_errors, errors
from dot_bridge import compute_admission as admission
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_session as session
from dot_bridge.cloud_worker_env import CloudEnvConfigError
from dot_bridge.compute_draft import OTHER_BUILD, DispatchAuthorityChanged, LeaseRowChanged

SOURCE = Path(session.__file__).parent
# The functions between the start of a login and its connection.
WHERE = {
    "auth.py": "load_auth_file _credentials",
    "cloud_worker_env.py": "guest_manifest",
    "compute_admission.py": "_authorize authorize lease_busy replaced_error live_proof commit_read apply enough_time "
    "current_observation for_session host_observation",
    "compute_draft.py": "context compute_receipt check_row local check_dispatch identities check_binding field proof "
    "environment_status start_publication lease_manifest",
    "compute_guest.py": "execute control seen direct",
    "compute_keys.py": "directory read_pins fingerprint",
    "compute_lifecycle.py": "grant_deadline machine_spec timestamp",
    "compute_machine.py": "observe",
    "compute_platform.py": "server_argv _unopened opening connect dialed race last_try",
    "compute_portal.py": "host_key_pin session_cookie",
    "compute_switch.py": "refuse",
    "compute_session.py": "handle_of resolve_handle guest_aliases shell read_identity identity same_machine origin "
    "portal_token proxy dial known_host listener_ended",
    "env_access.py": "_verified_computers",
}
PASSES = {
    "upstream_unavailable": "{}",  # A guest without fallback: its router or the timer tries again.
    "lease_restarted": """
        The machine restarted and its portal is not open again yet. The lease timer admits it again.
        The machine restarted with its environment and host key. Its programs ended. *
        The guest restarted. Its name, machine id and host key are unchanged; its programs ended. *
        The lease's SSH server ended. *""",
    "lease_busy": "*",
    "environment_unverified": """
        Compute lease changed.
        Container lease changed.
        Compute generation changed.
        Compute admission changed.
        Compute lease changed during observation.""",
    "cloud_env_busy": """
        The UML guest is busy and did not answer in time. *
        The lease is busy and did not answer in time. *""",
    "guest_unavailable": "Guest kit operation failed. *",
    "container_stopped": "Compute draft is unavailable: the service reports the machine as *",
    "lease_starting": "Compute lease is unavailable.",
    "renewal_due": "Lease is nearing expiry*",
    "check_unfinished": """
        Lease guest operation refused.
        Snapshot executable or manifest verification failed.*""",
    "portal_unavailable": """
        Incomplete portal inventory.
        Expected one lease HTTP portal.""",
    "inventory_ambiguous": "Computer inventory is ambiguous. *",
    "platform_key_unreadable": "Invalid portal SSH host key.",
    "connections_off": "The connections of this profile are switched off. *",
    "platform_crowded": "Too many logins to this machine start at the same time over the platform's tunnel.",
    "unreadable_answer": """
        Malformed draft receipt.
        Conflicting draft receipt aliases.
        Invalid draft revision.
        Invalid service lease deadline.
        Invalid guest kit response.
        Invalid guest identity.
        Guest listener unverified.""",
}
NEEDS_SOMEBODY = {
    "guest_network_offline": "{}",  # Its first start found no network, and nothing repeats that.
    "conflict": "The copy destination is no longer reserved. See both leases in dot_bridge compute list.",
    "environment_replaced": """
        The lease machine or its SSH daemon was replaced.

        The UML guest identity changed.
        The UML guest tailnet identity changed.""",
    "lease_ended": """
        Compute lease is unavailable.
        The lease has ended and is being retired.""",
    "admission_incomplete": "Compute lease is unavailable.",
    "machine_deleted": """
        Compute draft is unavailable: the service reports the machine as *
        The service is deleting the machine of this lease.
        The service deleted the machine of this lease.""",
    "lease_ending": "Lease is nearing expiry*",
    "guest_kit_changed": "Guest kit operation failed. *",
    "guest_kit_older": "Guest kit operation failed. *",
    "guest_kit_of_another_version": "Guest kit operation failed. *",  # An older program asked. Update it.
    "guest_kit_unconfirmed": "Guest kit operation failed. *",  # `up --resume` of the version that began.
    "guest_capacity_changed": "Recorded guest CPU, memory or task affinity changed. *",
    "cloud_env_config_error": """
        Snapshot executable or manifest verification failed.*
        Invalid operator manifest digest.""",
    "auth_error": """
        No ChatGPT login in *
        Could not read *
        Invalid auth.json format in *
        No ChatGPT access_token in *
        Inconsistent Dot login. Reconnect with the selected account.
        No account_id found in *""",
    "validation_error": """
        Invalid portal SSH host key.
        Invalid Ed25519 host key.
        Invalid portal SSH public key encoding.
        Invalid owner portal origin.
        Missing portal bearer.""",
    "platform_refused": "HTTP {}: the platform's tunnel refused this account or does not know this machine.",
    "environment_unverified": """
        Invalid environment id.
        Portal SSH host key changed.
        Portal changed.
        Expected a private owner portal.
        Lease SSH listener isolation is unverified.
        Compute profile changed.
        Unverified compute principal.
        Conflicting compute account.
        Compute lease principal, generation or reservation changed.
        Compute reservation changed.
        This environment has no compute receipt. Run dot_bridge compute list to see its management command.
        Invalid compute create request.
        Incomplete or threaded compute create response.
        Create response differs from lease identities.
        Conflicting draft identity.
        Invalid compute publication.
        This build does not know the setup of this lease.
        Draft owner or sharing changed.
        Draft matches an account computer.
        Draft allocation changed.
        Lease changed.
        Lease configuration changed.
        Invalid or ambiguous compute alias.
        Ambiguous guest name.
        Missing original environment phase.
        The configuration still references the original guest draft.
        Invalid portal token.
        Local SSH pin differs from lease.
        Invalid lease host key.
        Invalid lease Ed25519 key.
        Invalid known_hosts size.
        Invalid host alias.
        Invalid compute handle.
        Only the current layout is created.
        Cannot protect the lease identity directory {} in the selected profile. Give this folder owner-only permissions and retry.
        Invalid guest operation.
        No container route.
        Unknown proxy transport.
        Container plane has no certified listener.
        No verified export portal.
        Host session ticket expired or was revoked.
        Host listener changed.
        Host lease changed.""",
}
THIS_PC = {
    "no_active_record": """
        Unknown guest name.
        No lease of this profile is named *""",
    "invalid_input": "Invalid compute host. Use a handle from dot_bridge compute list.",
    "tunnel_program_missing": "The platform route needs the Codex program *",
    OTHER_BUILD: "Another build of dot_bridge created this lease, *",
}


def written(node):
    if isinstance(node, ast.Constant):
        return str(node.value)
    if isinstance(node, ast.JoinedStr):
        return "".join(map(written, node.values))
    if isinstance(node, ast.BinOp):
        return written(node.left) + written(node.right)
    return "{}"


def words(node):
    """The reasons that this expression can be."""
    if isinstance(node, ast.IfExp):
        return words(node.body) + words(node.orelse)
    if isinstance(node, ast.Dict):
        found = [value for key, value in zip(node.keys, node.values, strict=True) if written(key) == "reason"]
        return words(found[0]) if found else [None]
    if isinstance(node, ast.Name):
        for module in (compute_errors, admission, session, lifecycle):
            if isinstance(value := getattr(module, node.id, None), str):
                return [value]
        from dot_bridge import compute_draft

        return [getattr(compute_draft, node.id)]
    return [node.value] if isinstance(node, ast.Constant) else [None]


KINDS = {
    **{name: getattr(errors, name) for name in ("BridgeError", "ValidationError", "AuthError")},
    **{"CloudEnvConfigError": CloudEnvConfigError, "ConfirmedRefusal": compute_errors.ConfirmedRefusal},
    **{"LeaseRowChanged": LeaseRowChanged, "AdmissionChanged": admission.AdmissionChanged},
    **{"Replaced": session.Replaced, "Restarted": session.Restarted, "require": errors.BridgeError},
    "DispatchAuthorityChanged": DispatchAuthorityChanged,
    "ListenerEnded": session.ListenerEnded,
}


def raised():
    for file, names in WHERE.items():
        tree = ast.parse((SOURCE / file).read_text(encoding="utf8"))
        present = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
        assert set(names.split()) <= present, (file, set(names.split()) - present)
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef) or function.name not in names.split():
                continue
            for node in ast.walk(function):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "id", getattr(node.func, "attr", ""))
                if name != "require" and not name.endswith(
                    ("Error", "Refusal", "Replaced", "Restarted", "Changed", "Ended")
                ):
                    continue
                if name in ("TimeoutError", "OSError"):
                    continue
                options = {keyword.arg: keyword.value for keyword in node.keywords}
                text = written(node.args[1] if name == "require" else node.args[0]) if node.args else "{}"
                if name == "_LoginError":
                    name, text = "AuthError", written(node.args[1])
                elif name == "_AccountChanged":
                    name, text = "AuthError", str(auth._AccountChanged())
                elif name == "DispatchAuthorityChanged" and text == "{}":
                    text = "Compute profile changed."
                elif file == "compute_switch.py" and isinstance(node.args[0], ast.Name) and node.args[0].id == "TEXT":
                    from dot_bridge.compute_switch import TEXT

                    text = TEXT
                code = options.get("code")
                code = "environment_unverified" if name == "require" else words(code)[0] if code else None
                why = node.args[2] if name == "require" and len(node.args) > 2 else options.get("details")
                for reason in words(why) if why else [None]:
                    yield pytest.param(name, text, code, reason, id=f"{function.name}: {text[:50]} [{reason or ''}]")


def listed(text, word):
    found = set()
    for table, ending in ((PASSES, 75), (NEEDS_SOMEBODY, 77), (THIS_PC, 78)):
        for line in table.get(word, "").splitlines():
            line = line.strip()
            if line and (line == text or line.endswith("*") and text.startswith(line[:-1])):
                found.add(ending)
    assert len(found) <= 1, "listed twice"
    return found.pop() if found else None


@pytest.mark.parametrize("kind, text, code, reason", list(raised()))
def test_each_reason_says_whether_another_try_can_help(kind, text, code, reason):
    if text == "Portal session refused (HTTP {}).":
        assert kind == "ValidationError"
        for status, expected in ((403, 77), (429, 75), (502, 75)):
            exc = errors.ValidationError(text.format(status))
            exc.status_code = status
            assert session.failure(exc)[2] == expected
        return
    kind = KINDS[kind]
    exc = kind(text, **({"code": code} if code else {}), details={"reason": reason} if reason else None)
    word, _, ending = session.failure(exc)
    expected = listed(text, word)
    assert expected is not None, f"{word}: {text!r} is in no list. Who ends this state: the timer, or a person?"
    assert ending == expected
    assert ("Try again." in session.failure_line("proxy", exc)) == (ending == 75)


@pytest.mark.parametrize(
    "age, works, ending", [(5, False, 75), (3600, True, 75), (3600, False, 77), (86400, False, 77)]
)
def test_a_start_that_was_killed_does_not_say_try_again_for_ever(lease, monkeypatch, age, works, ending):  # noqa: F811
    lease.m._store(HANDLE, {**lease.row, "state": "starting", "created": time.time() - age})
    since = {"action": "create", "since": 1.0, "pid": 7} if works else None
    monkeypatch.setattr(lease.m, "work_holder", lambda worker: since)
    with pytest.raises(errors.BridgeError) as refused:
        admission.authorize(lease.m, HANDLE, purpose="proxy")
    word = "lease_starting" if ending == 75 else "admission_incomplete"
    assert session.failure(refused.value)[::2] == (word, ending)


def test_a_damaged_sign_in_is_read_again_once_and_then_needs_somebody(tmp_path, monkeypatch):
    path = write_auth_json(tmp_path)
    good, waits = path.read_bytes(), []
    path.write_bytes(good[:40])
    monkeypatch.setattr(auth.time, "sleep", waits.append)
    with pytest.raises(errors.AuthError) as refused:
        auth.load_auth_file(tmp_path)
    assert len(waits) == 1 and session.failure(refused.value)[::2] == ("auth_error", 77)
    # Another program was only writing it.
    monkeypatch.setattr(auth.time, "sleep", lambda seconds: path.write_bytes(good))
    assert auth.load_auth_file(tmp_path).account_id


def member(**changed):
    checks = {"R1": {"ok": True}, "R2": {"ok": False, "reason": "route_unverified"}}
    return {"admission": "incomplete", "admitted_at": 1.0, "checks": checks, **changed}


@pytest.mark.parametrize(
    "state, work, word, ending",
    [
        # The timer admits it again: a guest that rebooted, a container that restarted, a pass that waits for its end.
        (member(admission="certifying", guest_repair_pending=True), None, "lease_restarted", 75),
        (member(admission="certifying", restart={"at": 1.0}), None, "lease_restarted", 75),
        (member(admission="incomplete", restart={"at": 1.0, "incomplete": 3}), None, "lease_restarted", 75),
        (member(admission="certifying", recovery_certifying=True), None, "lease_restarted", 75),
        # `compute up` runs now.
        (member(admission="certifying", admitted_at=None), lifecycle.ADMISSION_WORK, "admission_running", 75),
        # Nobody works on these.
        (member(admission="certifying", admitted_at=None), None, "admission_incomplete", 77),
        (member(admission="certifying", admitted_at=None), lifecycle.CHECK_WORK, "admission_incomplete", 77),
        (member(), None, "admission_incomplete", 77),
        (member(guest_stopped=True, restart={"at": 1.0}), None, "guest_stopped", 77),
        (member(guest_stopped=True, guest_repair_pending=True), lifecycle.CHECK_WORK, "guest_stopped", 77),
    ],
)
def test_a_lease_that_is_not_admitted_says_who_ends_that(state, work, word, ending):
    since = {"action": work, "since": 1.0, "pid": 7} if work else None
    manager = SimpleNamespace(work_holder=lambda worker: since)
    exc = admission.not_admitted(manager, "env-x", state)
    assert session.failure(exc)[::2] == (word, ending)
    again = "incomplete" in state.get("restart", {})
    assert ("Not passed: R2." in str(exc)) == (word == "admission_incomplete" or again)
