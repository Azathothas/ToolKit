import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from dot_bridge import asb, wire
from dot_bridge.compute_lifecycle import grant_deadline
from unittest.mock import Mock
import hashlib


def test_keeper_generation_and_manager_share_override(tmp_path, monkeypatch):
    overrides = {
        "version": wire.WIRE_VERSION,
        "asb": {
            "methods": {
                "READ_ENVIRONMENT_SPEC": "LeaseService/Get",
                "RESUME_MANAGED_ENVIRONMENT": "LeaseService/Extend",
            },
            "lease_running_phase": "READY",
            "lease_state_path": "lifecycle.phase",
            "lease_end_path": "grant.until",
            "headers": {"originator": "X-Origin"},
        },
    }
    path = tmp_path / "wire.json"
    path.write_text(json.dumps(overrides))
    monkeypatch.setenv("DOT_BRIDGE_WIRE_FILE", str(path))
    following, current = asb.keeper_tables("client")
    assert current["state_path"] == ["spec", "phase"]
    assert current["running_phase"] == "PHASE_RUNNING"
    assert following["state_path"] == ["spec", "lifecycle", "phase"]
    assert following["running_phase"] == "READY"
    assert current["read"].endswith("/ReadEnvironmentSpec")
    assert following["read"] == "LeaseService/Get"
    assert following["resume"] == "LeaseService/Extend"
    assert following["headers"]["X-Origin"] == wire.value("asb.originator")
    manager = Mock()
    manager.asb.unary.return_value = {"spec": {"installScript": "", "grant": {"until": {"seconds": "123"}}}}
    row = {"environment_id": "one", "compute": {"publication": {"recipe": hashlib.sha256(b"").hexdigest()}}}
    assert grant_deadline(manager, row) == 123
    manager.asb.unary.assert_called_once_with("LeaseService/Get", {"environment_id": "one"}, timeout=20)
    assert following["end_path"] == ["spec", "grant", "until"]


def test_keeper_compiled_domains_match_wire():
    from pathlib import Path

    domains = Path(__file__).resolve().parents[1] / "cloud_worker/keeper/domains.txt"
    assert set(domains.read_text().splitlines()) == wire.TRUSTED_HOSTS
    assert {"." + host for host in wire.TRUSTED_HOSTS} == set(wire.TRUSTED_HOST_SUFFIXES)


def test_deleted_phase_cannot_be_configured_as_running():
    with pytest.raises(wire.WireError, match="distinct from PHASE_DELETED"):
        wire.parse_wire({"version": wire.WIRE_VERSION, "asb": {"lease_running_phase": "PHASE_DELETED"}})


def test_keeper_receipt_requires_message_key():
    from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
    import base64
    from dot_bridge.keeper_seal import seal

    public = x25519.X25519PrivateKey.generate().public_key().public_bytes_raw()
    start = {"start": hashlib.sha256(public).hexdigest(), "public": base64.b64encode(public)}
    start.update(boot="boot", birth="101", pid=42)
    inspection = {**start, "event": "keeper_empty", "live": True}
    key = ed25519.Ed25519PrivateKey.generate()
    update = {"op": "wipe", "at": 2}
    with pytest.raises(ValueError, match="start"):
        seal(key, start, update, inspection={**inspection, "birth": "102"})
    message, confirm = seal(key, start, update, inspection=inspection)
    assert set(message) == {"cmd", "eph", "box", "sig"}
    with pytest.raises(ValueError, match="unconfirmed"):
        confirm({"ok": True, "wiped": True})


KEEPER = Path(__file__).resolve().parents[1] / "cloud_worker/keeper"


def test_the_fixed_message_is_the_one_that_the_go_side_opens(monkeypatch):
    """TestFixedSeal in sealing_test.go opens this message and answers with this receipt. Neither side changes alone."""
    import base64

    from cryptography.hazmat.primitives.asymmetric import ed25519, x25519

    from dot_bridge import keeper_seal

    fixed = json.loads((KEEPER / "testdata/seal.json").read_text(encoding="utf8"))
    private = x25519.X25519PrivateKey.from_private_bytes(base64.b64decode(fixed["ephemeral"]))
    made = Mock(X25519PublicKey=x25519.X25519PublicKey)
    made.X25519PrivateKey.generate.return_value = private
    monkeypatch.setattr(keeper_seal, "x25519", made)
    start = fixed["start"]
    public = x25519.X25519PrivateKey.from_private_bytes(base64.b64decode(fixed["machine"])).public_key()
    assert base64.b64decode(start["public"]) == public.public_bytes_raw()
    key = ed25519.Ed25519PrivateKey.from_private_bytes(base64.b64decode(fixed["signing"]))
    inspection = {**start, "event": "keeper_empty", "live": True}
    message, confirm = keeper_seal.seal(key, start, fixed["update"], inspection=inspection)
    assert message == fixed["message"]
    assert confirm(fixed["reply"])["listed"] == ["environment-id"]
    with pytest.raises(ValueError, match="unconfirmed"):
        confirm({**fixed["reply"], "receipt": base64.b64encode(b"{}").decode()})


def go_for_the_keeper():
    """The Go language in the version of go.mod or a later one. Another program can have the same name."""
    need = re.search(r"^go (\d+)\.(\d+)\.(\d+)$", (KEEPER / "go.mod").read_text(), re.M)
    go = shutil.which("go")
    if go is None:
        return None
    env = {**os.environ, "GOTOOLCHAIN": "local"}
    said = subprocess.run([go, "version"], cwd=KEEPER.parent, env=env, capture_output=True, text=True, check=False)
    have = re.match(r"go version go(\d+)\.(\d+)(?:\.(\d+))?", said.stdout)
    return go if have and [int(n or 0) for n in have.groups()] >= [int(n) for n in need.groups()] else None


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="The keeper runs on Linux only.")
def test_both_sides_exchange_a_new_message(tmp_path):
    """The same with keys of this moment. The Go job has no Python for it and skips its part."""
    go = go_for_the_keeper()
    if go is None:
        pytest.skip("No Go in the version of keeper/go.mod. The fixed message covers both sides.")
    env = {**os.environ, "GOTOOLCHAIN": "local", "GOFLAGS": "-mod=readonly", "KEEPER_TEST_PYTHON": sys.executable}
    env |= {"GOCACHE": str(tmp_path / "cache"), "PYTHONPATH": str(KEEPER.parents[1] / "src")}
    argv = [go, "test", "-count=1", "-v", "-run", "^(TestPythonSeal|TestFixedSeal)$", "."]
    done = subprocess.run(argv, cwd=KEEPER, env=env, capture_output=True, text=True, timeout=600, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "--- PASS: TestPythonSeal" in done.stdout and "--- PASS: TestFixedSeal" in done.stdout, done.stdout


def test_status_alone_cannot_select_sealing_recipient():
    import base64
    from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
    from dot_bridge.keeper_seal import seal

    public = x25519.X25519PrivateKey.generate().public_key().public_bytes_raw()
    hello = {"public": base64.b64encode(public), "start": hashlib.sha256(public).hexdigest()}
    with pytest.raises(ValueError, match="start"):
        seal(ed25519.Ed25519PrivateKey.generate(), hello, {"op": "wipe", "at": 2})


def test_nothing_starts_or_offers_a_keeper_yet():
    """Its side on the PC is not written. Until then no command and no manual may sound as if it could be used."""
    from dot_bridge import compute_guest

    root = Path(__file__).resolve().parents[1]
    own = {"keeper_seal.py", "keeper.py"}
    code = [path for path in (root / "src/dot_bridge").rglob("*.py") if path.name not in own]
    manuals = [root / "README.md", root / "NOTES-new.md", *(root.parents[1] / "skills").glob("*/SKILL.md")]
    assert len(code) > 100 and len(manuals) > 5 and "keeper.py" not in compute_guest.FILES
    words = re.compile(r"keeper_seal|guest_kit[./ \"]+keeper|compute keeper|lease keeper|\[keeper\]")
    assert not [path.name for path in (*code, *manuals) if words.search(path.read_text(encoding="utf8"))]
