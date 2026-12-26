"""A direct host stays reachable whatever its user installs, and the bridge's own programs can be put back."""

import base64
import contextlib
import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from dot_bridge import cloud_worker_env as cwe
from dot_bridge import compute_admission as admission

HANDLE = "env-" + "d" * 32
SHARE = ".local/share/dot-bridge-cloud-worker"
STATE = ".local/state/dot-bridge-cloud-worker"
PAYLOAD = {
    f"{SHARE}/lease-sshd.py": "lease-sshd.py",
    f"{SHARE}/lease-sshd.conf": "lease-sshd.conf",
    f"{SHARE}/isolate.sh": "isolate.sh",
    f"{SHARE}/env.sh": "env.sh",
    f"{SHARE}/pins.tsv": "pins.tsv",
    ".local/bin/rootbox": "rootbox",
    ".local/bin/cw-session-start": "session-start.sh",
}
RELAY = b"the pinned relay"


class Host:
    """A home directory baked by the shipped program. `execute` runs the bridge's exec calls in this process."""

    def __init__(self, home, monkeypatch):
        self.home, self.calls, self.commands = home, [], []
        self.pin = hashlib.sha256(RELAY).hexdigest()
        files = {**cwe.load_sources().files, "dbrelay.sha256": ("644", f"{self.pin}  dbrelay\n")}
        for path, name in PAYLOAD.items():
            self.write(path, files[name][1].encode())
        self.write(".local/bin/dbrelay", RELAY)
        for tool in ("sshd", "ssh-keygen", "ssh-keyscan"):
            self.write(f"system/{tool}", tool.encode())
        # What the previous manifest program also required and recorded.
        active = "a" * 64
        self.write(".dtn/active", active.encode())
        for path in (".dtn-tailbridge", ".dtn/environment.sh", ".dtn/bridge.sh", ".bashrc", ".profile"):
            self.write(path, b"baked")
        for tool in ("tailscale", "tailscaled", "podnet"):
            self.write(f".dtn/releases/{active}/bin/{tool}", b"baked")
        facts = {"setup": {"instructions_path": str(self.write("work/AGENTS.md", b"guide"))}, "skills": []}
        self.write(f"{STATE}/setup.json", json.dumps(facts).encode())
        user = SimpleNamespace(pw_name="agent")
        monkeypatch.setitem(sys.modules, "pwd", SimpleNamespace(getpwuid=lambda _: user))
        monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
        monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
        monkeypatch.setattr(shutil, "which", self.which)
        monkeypatch.setattr(subprocess, "run", self.run)
        for key in list(os.environ):
            if "CERT" in key or key in ("CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE", "GIT_SSL_CAINFO"):
                monkeypatch.delenv(key)
        self.build = lambda folder, path: (folder / "dbrelay").write_bytes(RELAY)
        self.script = "".join(
            f"cw_file {name} {mode} {hashlib.sha256(text.encode()).hexdigest()} "
            f"{base64.b64encode(text.encode()).decode()}\n"
            for name, (mode, text) in files.items()
        )
        self.manifest = cwe.guest_manifest(self, "env", relay_digest=self.pin)

    def write(self, path, data):
        target = self.home / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o755)  # whatever the umask
        return target

    def which(self, name, *, path=None):
        if path:
            return str(self.home / "system" / name)
        own = self.home / ".local/bin" / name
        return str(own if own.is_file() else self.write(f"tools/{name}", b"tool"))

    def run(self, argv, **kw):
        self.commands.append(argv)
        if argv == ["sh", "build-relay.sh"]:
            self.build(Path(kw["cwd"]), kw["env"]["PATH"])
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "curl":
            Path(argv[argv.index("-o") + 1]).write_bytes(b"not the pinned archive")
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        return subprocess.CompletedProcess(argv, 0, "tool 1.0", "")

    def execute(self, environment, argv, **kw):
        self.calls.append(argv)
        program, args = argv[4:5] + argv[5:], None
        if argv[0] != "/bin/sh":
            program = argv[3:]
        program, args = program[0], program[1:]
        out, err, code = io.StringIO(), io.StringIO(), 0
        before, sys.argv = sys.argv, ["-c", *args]
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                exec(compile(program, "guest", "exec"), {"__name__": "__main__"})
        except SystemExit as stop:
            code = 0 if stop.code is None else 1
        except Exception as exc:
            code = 1
            err.write(repr(exc))
        finally:
            sys.argv = before
        return {"exit_code": code, "stdout": out.getvalue(), "stderr": err.getvalue()}

    def verify(self):
        return cwe.guest_manifest(self, "env", expected=self.manifest, relay_digest=self.pin)


@pytest.fixture
def host(tmp_path, monkeypatch):
    return Host(tmp_path, monkeypatch)


USER_CHANGES = {
    "rustup toolchain install": ".rustup/toolchains/1.99-x86_64-unknown-linux-gnu/bin/rustc",
    "rustup default": ".rustup/settings.toml",
    "cargo install": ".cargo/bin/hexyl",
    "git config --global": ".gitconfig",
    "bashrc": ".bashrc",
    "profile": ".profile",
    "npm install -g": ".local/bin/eslint",
    "a release tree": ".local/opt/zig/zig",
    "the tailnet node": ".dtn/environment.sh",
    "a tool replaced": "tools/git",
}


@pytest.mark.parametrize("path", USER_CHANGES.values(), ids=USER_CHANGES)
def test_ordinary_installs_keep_the_host_admitted(host, path):
    host.write(path, b"the user's own")
    assert host.verify() == host.manifest


@pytest.mark.parametrize("path", [".local/bin/dbrelay", *PAYLOAD, "system/sshd", "system/ssh-keygen"])
@pytest.mark.parametrize("change", ["replaced", "removed"])
def test_a_changed_bridge_program_is_refused_and_named(host, path, change):
    if change == "removed":
        (host.home / path).unlink()
    else:
        host.write(path, b"something else")
    with pytest.raises(cwe.CloudEnvConfigError) as refusal:
        host.verify()
    from dot_bridge.compute_session import failure_line

    assert failure_line("proxy", refusal.value, host.home, HANDLE).endswith(f"compute repair {HANDLE}")
    text = str(refusal.value)
    assert "Changed since the bake" in text and Path(path).name in text and "compute repair" in text
    assert ("missing" if change == "removed" else "digest") in text and host.pin not in text


def moved(directory, destination):
    """The user keeps a directory of the home elsewhere and leaves a link."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(directory, destination)
    try:
        directory.symlink_to(destination, target_is_directory=True)
    except OSError:
        pytest.skip("This account may not create links.")


@pytest.mark.parametrize("directory", [".local", ".local/bin", SHARE])
def test_a_linked_directory_keeps_the_host_admitted_and_its_programs_attested(lease, directory):
    moved(lease.home / directory, lease.home / "dotfiles/moved")
    assert lease.verify() == lease.manifest
    changed = ".local/bin/rootbox" if "share" not in directory else f"{SHARE}/isolate.sh"
    lease.write(changed, b"edited")
    with pytest.raises(cwe.CloudEnvConfigError, match=Path(changed).name):
        lease.verify()
    out, code = lease.repair(apply=True)
    assert code == 0 and [item["done"] for item in out["programs"]] == [True], out
    assert (lease.home / directory).is_symlink() and lease.verify() == lease.manifest


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_only_wider_permissions_of_a_program_differ(lease):
    relay = lease.home / ".local/bin/dbrelay"
    for program in (relay, lease.home / SHARE / "lease-sshd.py"):
        program.chmod(program.stat().st_mode & ~0o077)
    assert lease.verify() == lease.manifest
    relay.chmod(0o666)
    with pytest.raises(cwe.CloudEnvConfigError, match="mode"):
        lease.verify()
    assert lease.repair(apply=True)[1] == 0 and lease.verify() == lease.manifest


def test_a_ca_selection_that_is_gone_is_refused(host, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", str(host.write("system/ca.pem", b"ca")))
    host.manifest = cwe.guest_manifest(host, "env", relay_digest=host.pin)
    assert host.verify() == host.manifest
    monkeypatch.delenv("SSL_CERT_FILE")
    with pytest.raises(cwe.CloudEnvConfigError, match=r"SSL_CERT_FILE \(unset\)"):
        host.verify()


def earlier_bake(host):
    """The manifest of a bake before the attestation was narrowed: it also lists the home's installation trees."""
    marker = host.home / SHARE / "compute-manifest.json"
    data = json.loads(marker.read_bytes())
    data.pop("contents", None)
    for path in (".local/opt/go-1/bin/go", ".cargo/bin/cargo", ".bashrc", ".rustup/settings.toml"):
        file = host.write(path, b"baked")
        data["files"][str(file)] = [str(file), "0" * 64, str(file), None, 33188, 1000, 1000]
    raw = json.dumps(data, sort_keys=True).encode()
    marker.write_bytes(raw)
    (host.home / STATE / "compute-manifest.json").unlink(missing_ok=True)
    host.manifest = hashlib.sha256(raw).hexdigest()


def test_an_earlier_bake_opens_with_the_users_additions_in_place(host):
    earlier_bake(host)
    added = host.write(USER_CHANGES["rustup toolchain install"], b"added")
    host.write(".bashrc", b"edited")
    # The same tree listed under its other name (a symlinked directory) made a new lease fail.
    shutil.move(host.home / ".local/opt/go-1", host.home / ".local/opt/go")
    assert host.verify() == host.manifest and added.read_bytes() == b"added"
    host.write(".local/bin/dbrelay", b"another relay")
    with pytest.raises(cwe.CloudEnvConfigError, match="dbrelay"):
        host.verify()


def test_a_direct_host_does_not_attest_the_guest_inputs(host, monkeypatch):
    calls = []
    service = SimpleNamespace(execute=lambda env, argv, **kw: calls.append(argv) or {"exit_code": 1, "stdout": ""})
    from dot_bridge import compute_draft

    for options in ({}, {"guest_options": {}}):
        row = {"environment_id": "env", "compute": {"publication": {"manifest": host.manifest}, **options}}
        with pytest.raises(cwe.CloudEnvConfigError):
            compute_draft.lease_manifest(SimpleNamespace(service=service), row)
    assert [argv[5] for argv in calls] == ["direct", "guest"]


# --- R4 and R5 ----------------------------------------------------------------------------------------------


def tool_checks(monkeypatch, compute, tools):
    monkeypatch.setattr(admission, "remote", lambda *a, **k: json.dumps({"manifest": True, "tools": tools}))
    monkeypatch.setattr(admission.compute_transport, "port_number", lambda row: 2022)
    monkeypatch.setattr(admission, "clock_check", lambda *a, **k: None)
    from dot_bridge import compute_guest

    monkeypatch.setattr(compute_guest, "tool_inventory", lambda *a: {"manifest": True, "tools": tools})
    row = {"compute": {"publication": {"manifest": "1" * 64}, **compute}}
    failed = {"ok": False, "reason": "not part of this test"}
    return admission.guest_checks(
        None, HANDLE, row, "portal", observe_check=lambda fn: failed if fn.__name__ == "tmux" else admission.observe(fn)
    )


def test_a_tool_the_user_upgraded_still_passes(monkeypatch):
    names = admission.R4_TOOLS + admission.R5_TOOLS
    tools = {n: {"attested": True, "ran": True, "version": True} for n in names}
    tools["rg"] = tools["codex"] = {"attested": False, "ran": True, "version": False}
    checks = tool_checks(monkeypatch, {}, tools)
    assert checks["R4"]["ok"] and checks["R5"]["ok"]
    assert checks["R5"]["tools"]["codex"]["attested"] is False  # still reported
    tools["git"] = {"attested": False, "ran": False, "version": False}
    assert not tool_checks(monkeypatch, {}, tools)["R4"]["ok"]
    tools["git"] = {"attested": False, "ran": True, "version": True}
    assert tool_checks(monkeypatch, {"guest_options": {}}, tools)["R4"]["ok"]  # a guest is its user's too


def test_one_unusable_tool_does_not_hide_the_others(host, monkeypatch, capsys):
    def run(argv, **kw):
        if argv[-2].endswith("node"):
            raise OSError("Exec format error")
        if argv[-2].endswith("codex"):
            raise subprocess.TimeoutExpired(argv, 30)
        return subprocess.CompletedProcess(argv, 0, "tool 1.0\n", "")

    monkeypatch.setattr(subprocess, "run", run)
    names = ",".join(admission.R4_TOOLS + admission.R5_TOOLS)
    monkeypatch.setattr(sys, "argv", ["-c", host.manifest, names, "2022", HANDLE])
    exec(admission.TOOLS, {})
    tools = json.loads(capsys.readouterr().out)["tools"]
    assert {n for n, seen in tools.items() if not seen["ran"]} == {"node", "codex"}


# --- compute repair -----------------------------------------------------------------------------------------


@pytest.fixture
def lease(host, monkeypatch):
    from dot_bridge import compute_host

    recipe = hashlib.sha256(host.script.encode()).hexdigest()
    row = {
        "state": "running",
        "environment_id": "env",
        "environment_config_id": "config",
        "compute": {"publication": {"manifest": host.manifest, "recipe": recipe}},
    }
    # The service still has the installer in the machine's own specification, whatever its configuration became.
    asb = SimpleNamespace(unary=lambda method, request, **_: {"spec": {"install_script": host.script}})
    manager = SimpleNamespace(home=host.home, service=host, asb=asb, record=lambda handle: row)
    manager._operation = lambda handle: contextlib.nullcontext(SimpleNamespace())
    monkeypatch.setattr(compute_host, "operation", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(compute_host, "proof", lambda *a, **k: (1, {}))
    monkeypatch.setitem(cwe.BOUND_RECIPES, recipe, ("0" * 16, host.pin))
    host.row = row
    host.repair = lambda **kw: compute_host.repair(manager, HANDLE, **kw)
    return host


def test_repair_shows_then_restores_every_kind_of_program(lease):
    relay, daemon = lease.home / ".local/bin/dbrelay", lease.home / SHARE / "lease-sshd.py"
    original = daemon.read_bytes()
    relay.write_bytes(b"replaced")
    daemon.unlink()
    lease.write(".local/bin/rootbox", b"edited by the user")
    lease.write(USER_CHANGES["cargo install"], b"mine")
    out, code = lease.repair()
    assert (
        code == 1
        and out["reason"] == "lease_repair_available"
        and out["next_argv"][-3:] == ["repair", HANDLE, "--apply"]
    )
    shown = {Path(item["path"]).name: (item["difference"], item["action"]) for item in out["programs"]}
    assert shown == {
        "dbrelay": ("digest", "build"),
        "lease-sshd.py": ("missing", "restore"),
        "rootbox": ("digest", "restore"),
    }
    assert relay.read_bytes() == b"replaced" and not daemon.exists()  # a look changes nothing
    out, code = lease.repair(apply=True)
    assert code == 0 and out["reason"] == "lease_programs_restored", out
    assert relay.read_bytes() == RELAY and daemon.read_bytes() == original
    assert (lease.home / USER_CHANGES["cargo install"]).read_bytes() == b"mine"
    kept = [p.read_bytes() for p in (lease.home / STATE / "replaced").iterdir()]
    assert sorted(kept) == [b"edited by the user", b"replaced"]
    assert lease.verify() == lease.manifest
    assert lease.repair()[0]["reason"] == "lease_programs_intact"


def test_repair_sets_a_directory_link_that_leads_nowhere_aside(lease):
    directory = lease.home / ".local/bin"
    moved(directory, lease.home / "volume/bin")
    shutil.rmtree(lease.home / "volume")
    out, code = lease.repair(apply=True)
    assert code == 0 and len(out["programs"]) == 3, out
    assert not directory.is_symlink() and lease.verify() == lease.manifest
    assert any(path.is_symlink() for path in (lease.home / STATE / "replaced").iterdir())


def test_repair_never_reports_a_program_done_that_still_differs(lease, monkeypatch):
    from dot_bridge import compute_host

    rootbox = lease.write(".local/bin/rootbox", b"edited")
    monkeypatch.setattr(compute_host, "restore", lambda *a: {str(rootbox): None})
    out, code = lease.repair(apply=True)
    assert code == 1 and out["reason"] == "lease_repair_incomplete" and "rootbox" in out["detail"]
    row = out["programs"][0]
    assert "done" not in row and row["action"] is None and "Still differs" in row["detail"]


@pytest.mark.parametrize("damage", ["removed", "changed"])
def test_repair_restores_a_lost_manifest_from_its_copy(lease, damage):
    marker = lease.home / SHARE / "compute-manifest.json"
    marker.unlink() if damage == "removed" else marker.write_bytes(b"{}")
    with pytest.raises(cwe.CloudEnvConfigError, match="compute manifest"):
        lease.verify()
    out, _ = lease.repair()
    assert out["reason"] == "lease_repair_available" and out["programs"][0]["action"] == "restore"
    assert lease.repair(apply=True)[1] == 0 and lease.verify() == lease.manifest


def test_repair_says_what_it_cannot_restore_and_what_to_do(lease):
    lease.write("system/sshd", b"another daemon")
    out, code = lease.repair(apply=True)
    assert code == 1 and out["reason"] == "lease_repair_incomplete" and "checkpoint" in out["detail"]
    assert out["programs"] == [{"path": str(lease.home / "system/sshd"), "difference": "digest", "action": None}]
    assert (lease.home / "system/sshd").read_bytes() == b"another daemon"


def test_repair_never_installs_a_relay_that_misses_its_pin(lease):
    relay = lease.home / ".local/bin/dbrelay"
    relay.write_bytes(b"replaced")
    lease.build = lambda folder, path: (folder / "dbrelay").write_bytes(b"other bytes")
    out, code = lease.repair(apply=True)
    # The local Go gave other bytes, then the downloaded archive missed its own pin.
    assert code == 1 and "does not match its pin" in out["programs"][0]["detail"]
    assert relay.read_bytes() == b"replaced" and any(argv[0] == "curl" for argv in lease.commands)


def test_repair_refuses_another_installer(lease):
    lease.write(".local/bin/rootbox", b"edited")
    lease.script += "# other\n"
    out, code = lease.repair(apply=True)
    assert code == 1 and out["state"] == "refused" and "configuration changed" in out["detail"]
    assert (lease.home / ".local/bin/rootbox").read_bytes() == b"edited"


def test_repair_reads_the_rendered_installer(monkeypatch):
    from dot_bridge import compute_host

    spec = cwe.build_spec()
    recipe = hashlib.sha256(spec.install_script.encode()).hexdigest()
    row = {"environment_id": "env", "compute": {"publication": {"recipe": recipe}}}
    asb = SimpleNamespace(unary=lambda method, request, **_: {"spec": {"install_script": spec.install_script}})
    files = compute_host.installer(SimpleNamespace(asb=asb), row)
    assert set(compute_host.RELAY_SOURCES) <= files.keys()
    assert files["session.go"] == cwe._read_text(cwe.SOURCE_DIR / "relay/session.go")
    request = {"files": [], "relay": {n: files[n] for n in compute_host.RELAY_SOURCES}}
    assert len(base64.b64encode(gzip.compress(json.dumps(request).encode()))) < 100_000  # one argument


# --- status and forwarding ----------------------------------------------------------------------------------


@pytest.mark.parametrize("count,warned", [(200, False), (19_199, False), (19_200, True), (31_800, True)])
def test_status_counts_processes_and_warns_from_sixty_percent(count, warned):
    from dot_bridge import compute_host

    reply = {"exit_code": 0, "stdout": json.dumps({"count": count, "zombies": count - 100})}
    manager = SimpleNamespace(service=SimpleNamespace(execute=lambda *a, **k: reply))
    out = {"warning": "Compute lease ends soon."}
    compute_host.observe_processes(manager, {"environment_id": "env", "compute": {}}, out)
    assert out["processes"]["count"] == count and out["processes"]["limit"] == 32_000
    assert (
        out["warning"].startswith("Compute lease ends soon.") and ("processes are in use" in out["warning"]) == warned
    )


@pytest.mark.parametrize("reaped", [True, False, None])
def test_status_says_when_nothing_reaps_ended_sessions(reaped):
    from dot_bridge import compute_host

    reply = {"exit_code": 0, "stdout": json.dumps({"count": 9, "zombies": 0, "reaped": reaped})}
    manager = SimpleNamespace(service=SimpleNamespace(execute=lambda *a, **k: reply))
    out = {}
    compute_host.observe_processes(manager, {"environment_id": "env", "compute": {}}, out)
    assert (out["processes"].get("reaped") is False) == ("detail" in out["processes"]) == (reaped is False)


def test_a_failed_process_count_keeps_the_status():
    from dot_bridge import compute_host

    manager = SimpleNamespace(service=SimpleNamespace(execute=lambda *a, **k: {"exit_code": 2, "stdout": ""}))
    out = {"state": "ready"}
    compute_host.observe_processes(manager, {"environment_id": "env", "compute": {}}, out)
    assert out["state"] == "ready" and out["processes"]["reason"] == "process_count_unavailable"
    guest = {}
    compute_host.observe_processes(manager, {"compute": {"guest_options": {}}}, guest)
    assert guest == {}


def test_generated_ssh_config_says_how_to_forward_a_port(tmp_path):
    from dot_bridge.compute_session import ssh_config

    text = ssh_config(tmp_path)
    assert "ssh -L 8080:127.0.0.1:80 NAME.dbr" in text and "ClearAllForwardings" not in text


# --- podportal, the relay whose pin can still be open ---------------------------------------------------------


@pytest.fixture
def with_podportal(lease, monkeypatch):
    """The same machine, baked by an installer whose pin of podportal is set."""

    lease.download = b"podportal"
    text = (cwe.SOURCE_DIR / "pins.tsv").read_text(encoding="utf8")
    row = next(line for line in text.splitlines() if line.startswith("podportal\t"))
    digest = hashlib.sha256(lease.download).hexdigest()
    pins = text.replace(
        row, f"podportal\t1.0\thttps://x/1.0/podportal\tPINNED_SHA256={digest}\tbin\t-\talways"
    ).encode()
    lease.write(f"{SHARE}/pins.tsv", pins)
    lines = [line for line in lease.script.splitlines(keepends=True) if not line.startswith("cw_file pins.tsv ")]
    body = base64.b64encode(pins).decode()
    lease.script = "".join([*lines, f"cw_file pins.tsv 644 {hashlib.sha256(pins).hexdigest()} {body}\n"])
    lease.podportal = lease.write(".local/bin/podportal", lease.download)
    lease.manifest = cwe.guest_manifest(lease, "env", relay_digest=lease.pin)
    recipe = hashlib.sha256(lease.script.encode()).hexdigest()
    lease.row["compute"]["publication"].update(manifest=lease.manifest, recipe=recipe)
    monkeypatch.setitem(cwe.BOUND_RECIPES, recipe, ("0" * 16, lease.pin))
    return lease


def test_podportal_is_attested_and_fetched_again(with_podportal, monkeypatch):
    lease, run = with_podportal, subprocess.run

    def fetch(argv, **kw):
        if argv[0] == "curl":
            Path(argv[argv.index("-o") + 1]).write_bytes(lease.download)
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        return run(argv, **kw)

    monkeypatch.setattr(subprocess, "run", fetch)
    assert lease.verify() == lease.manifest
    lease.podportal.write_bytes(b"another one")
    with pytest.raises(cwe.CloudEnvConfigError, match="podportal"):
        lease.verify()
    lease.download = b"not what the pin says"
    out, code = lease.repair(apply=True)
    assert code == 1 and "does not match its pin" in out["programs"][0]["detail"]
    assert lease.podportal.read_bytes() == b"another one"
    lease.download = b"podportal"
    out, code = lease.repair(apply=True)
    assert code == 0 and lease.podportal.read_bytes() == b"podportal" and lease.verify() == lease.manifest


def test_a_podportal_of_the_user_never_refuses_a_machine_baked_without_one(host):
    assert host.verify() == host.manifest
    host.write(".local/bin/podportal", b"the user's own")
    assert host.verify() == host.manifest


@pytest.mark.parametrize("guest,code", [(True, 1), (False, None)])
def test_ssh_manifest_advice_requires_a_confirmed_direct_host_difference(guest, code):
    from unittest.mock import Mock
    from dot_bridge.compute_session import failure_line

    env = Mock()
    difference = {"entries": ["a program"], "reason": "content", "count": 1}
    env.execute.return_value = {
        "stdout": "",
        "stderr": "manifest-difference: " + json.dumps(difference),
        "exit_code": code,
    }
    with pytest.raises(cwe.CloudEnvConfigError) as error:
        cwe.guest_manifest(env, "env", expected="a" * 64, guest=guest, relay_digest="b" * 64)
    assert "compute repair" not in failure_line("proxy", error.value)
