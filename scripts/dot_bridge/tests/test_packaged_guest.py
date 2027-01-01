"""Offline checks for the shipped installer and snapshot inputs."""

import codecs
import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
from types import SimpleNamespace

import pytest

from dot_bridge import compute_guest_bake as bake
from dot_bridge.errors import BridgeError
from dot_bridge.guest_kit import release_cache, verify


def digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("verb", ["update", "verify"])
@pytest.mark.parametrize("name", ["dot-bridge compute", "dot-bridge compute 2"])
def test_current_packaged_inputs(verb, name):
    args = SimpleNamespace(configuration_action=verb, config_name=name)
    with bake.requested(args):
        assert bake.desired_digest()
        assert bake.inbox_args() == []
    assert bake.desired_digest() is None
    for file, label in (("setup.sh", "SETUP_SH"), ("kit.pin", "KIT_PIN")):
        assert digest(bake.inputs()[file]) == verify.read_pins()["PIN_" + label]


def test_explicit_override_and_previous_pins(tmp_path, monkeypatch):
    pins = verify.read_pins()
    pem = "-----BEGIN CERTIFICATE-----\nYQ==\n-----END CERTIFICATE-----"
    (tmp_path / "proxy-ca.pem").write_text(pem)
    (tmp_path / "proxy-ca.sha256").write_text(digest(ssl.PEM_cert_to_DER_cert(pem)))
    for name in ("resize2fs", "debugfs", "e2fsck"):
        data = name.encode()
        pins["PIN_" + name.upper()] = digest(data)
        (tmp_path / name).write_bytes(data)
    monkeypatch.setattr(bake, "read_pins", lambda: pins)
    assert bake.inputs(tmp_path)["kit.pin"] == bake.inputs()["kit.pin"]
    previous = b"previous installer"
    pins["PIN_SETUP_SH_PREVIOUS"] = digest(previous)
    (tmp_path / "setup.sh").write_bytes(previous)
    assert bake.inputs(tmp_path)["setup.sh"] == previous
    (tmp_path / "setup.sh").write_bytes(b"unlisted")
    with pytest.raises(BridgeError, match="digest mismatch"):
        bake.inputs(tmp_path)


@pytest.mark.skipif(os.name != "posix" or not shutil.which("bash"), reason="requires Linux shell tools")
def test_offline_check(tmp_path):
    kit, root, state = (tmp_path / name for name in ("kit", "root", "state"))
    kit.mkdir()
    script = kit / "setup.sh"
    shutil.copyfile(bake.VM / "setup.bash", script)
    curl = kit / "curl"
    curl.write_text('#!/bin/sh\ntouch "$FETCH_CALLED"\nexit 1\n')
    curl.chmod(0o755)
    env = dict(os.environ, PATH=str(kit) + os.pathsep + os.environ["PATH"], FETCH_CALLED=str(tmp_path / "fetch"))

    def check(*, options=None, **variables):
        if options is None:
            options = ["--root", root, "--state-dir", state]
        return subprocess.run(
            ["bash", script, *options, "check"],
            env={**env, **variables},
            capture_output=True,
            text=True,
            timeout=10,
        )

    first = check()
    assert first.returncode == 1 and first.stdout.strip() == "drift not installed"
    assert not root.exists()
    vm = root / "dot-bridge-guest"
    (vm / "bin").mkdir(parents=True)
    (vm / "conf").touch()
    (state / vm.name).mkdir(parents=True)
    (state / vm.name / "off").touch()
    shutil.copyfile(script, vm / vm.name)
    rows = []
    for name in ("linux", "passt"):
        (vm / "bin" / name).write_bytes(name.encode())
        rows.append(f"file={name} {digest(name.encode())} -")
    (kit / "kit.pin").write_text("\n".join(rows) + "\n")
    stopped = check()
    assert stopped.returncode == 1 and "switched off" in stopped.stdout and "another one" not in stopped.stdout
    checked = check(options=["--state-dir", state], DOT_BRIDGE_GUEST_HOME=str(vm))
    assert checked.returncode == 1 and "switched off" in checked.stdout
    (vm / "bin/linux").write_bytes(b"changed")
    assert "linux is another one" in check().stdout
    (vm / "bin/linux").write_bytes(b"linux")
    (state / vm.name / "off").unlink()
    for name, command in (("ssh", "exit 0"), ("pgrep", "echo 2")):
        shim = kit / name
        shim.write_text("#!/bin/sh\n" + command + "\n")
        shim.chmod(0o755)
    # The supervisor probe checks both the PID and its command line, which is the installed program and `_run`.
    program = vm / vm.name
    program.write_text("#!/usr/bin/env bash\necho ready\nread -r\n")
    program.chmod(0o755)
    with subprocess.Popen([program, "_run"], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as supervisor:
        try:
            assert supervisor.stdout.readline() == b"ready\n"
            shutil.copyfile(script, kit / "installed")
            os.replace(kit / "installed", program)
            (state / vm.name / "super.pid").write_text(str(supervisor.pid))
            healthy = check()
            assert healthy.returncode == 0 and healthy.stdout.startswith("ok ")
        finally:
            supervisor.terminate()
    assert not (tmp_path / "fetch").exists()


def test_vm_tree_contains_no_operator_identity():
    banned = re.compile(
        codecs.decode("pbyno|icf-frghc|pbqngnyno", "rot13") + r"|[\w-]+\.ts\.net\b|[\w-]+\.(?:internal|lan)\b|"
        r"/home/[a-z][a-z0-9_-]*/|/Users/|[a-z]:\\Users\\|/mnt/[a-z]/Users/|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
        r"ssh-(?:ed25519|rsa)\s+[A-Za-z0-9+/]{40,}|tskey-[a-z]+-[A-Za-z0-9]{8,}|"
        r"\b(?:AKIA[A-Z0-9]{16}|\d{12})\b",
        re.I,
    )
    ip = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
    for file in bake.VM.rglob("*"):
        if file.is_file():
            source = file.read_text()
            assert not banned.search(str(file.relative_to(bake.VM)) + "\n" + source), file.name
            if file.name == "packages.txt":
                # This is dpkg-query output. Exclude the version column only.
                source = "\n".join(line.split()[0] for line in source.splitlines() if line)
            assert not ip.search(source), file.name


def test_default_bake_refuses_corrupt_tool(tmp_path, monkeypatch):
    monkeypatch.setattr(release_cache, "download", lambda url, path: path.write_bytes(b"changed"))
    with pytest.raises(ValueError, match="digest mismatch"):
        release_cache.default_inputs(tmp_path, {"debugfs": digest(b"expected")})


def test_default_bake_materializes_snapshot_inputs(tmp_path, monkeypatch):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("OpenSSL unavailable")
    # A minimal config of our own: some distributed openssl.cnf files carry options their openssl rejects.
    conf = tmp_path / "openssl.cnf"
    conf.write_text("[req]\ndistinguished_name = dn\n[dn]\n", encoding="ascii")
    conf_env = {**os.environ, "OPENSSL_CONF": str(conf)}
    ca = tmp_path / "fixture.pem"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=Fixture",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-keyout",
            os.devnull,
            "-out",
            ca,
        ],
        capture_output=True,
        check=True,
        env=conf_env,
    )
    (tmp_path / "proxy-ca.pem").write_bytes(ca.read_bytes())
    (tmp_path / "proxy-ca.sha256").write_text(digest(ssl.PEM_cert_to_DER_cert(ca.read_text())))
    monkeypatch.setenv("SSL_CERT_FILE", str(ca))
    pins = {name: digest(name.encode()) for name in ("debugfs", "resize2fs", "e2fsck")}

    def download(url, path):
        assert url.endswith("/" + path.name + "-x86_64-Linux-full")
        path.write_bytes(path.name.encode())

    monkeypatch.setattr(release_cache, "download", download)
    release_cache.default_inputs(tmp_path, pins)
    assert (tmp_path / "proxy-ca.pem").read_bytes() == ca.read_bytes()
    fingerprint = digest(ssl.PEM_cert_to_DER_cert(ca.read_text()))
    assert (tmp_path / "proxy-ca.sha256").read_text().strip() == fingerprint
    (tmp_path / "proxy-ca.pem").unlink()
    (tmp_path / "proxy-ca.pem").write_bytes(ca.read_bytes() * 2)
    with pytest.raises(ValueError, match="select one"):
        release_cache.default_inputs(tmp_path, pins)


def test_partial_inbox_uses_pinned_release_tools_and_names_missing_ca(tmp_path):
    assert bake.inputs(tmp_path) == bake.inputs()
    (tmp_path / "proxy-ca.sha256").write_text("0" * 64)
    with pytest.raises(BridgeError, match=r"Missing proxy-ca.pem.*public CA"):
        bake.inputs(tmp_path)


def test_bake_names_missing_packaged_helper(tmp_path, monkeypatch):
    monkeypatch.setattr(bake, "CACHE_PROGRAM", tmp_path / "release_cache.py")
    with pytest.raises(BridgeError, match=r"Missing release_cache\.py.*Reinstall"):
        bake.inputs()


def test_bake_names_unavailable_pinned_asset(tmp_path, monkeypatch):
    def unavailable(url, destination):
        raise subprocess.CalledProcessError(22, "curl")

    monkeypatch.setattr(release_cache, "download", unavailable)
    with pytest.raises(ValueError, match=r"debugfs-x86_64-Linux-full .*22.*pinned release and retry"):
        release_cache.default_inputs(tmp_path, {})


def test_stock_inventory_binds_executables_to_unbooted_image():
    import json

    data = bake.inputs()
    stock = json.loads((bake.VM.parent / "stock-tools.json").read_text().replace("PINNED_SHA256=", ""))
    assert stock["image_sha256"] in data["kit.pin"].decode()
    declared = json.loads(data["guest-tools.json"])
    assert declared["node"] == {
        "sha256": "33a44002e9325102d5c6b62ded489d780fa5de598991538bc3c83187718ce48f",  # PinnedSha256
        "version": "v24.24.0",
    }
    assert set(declared) == {"git", "jq", "curl", "python3", "tmux", "rsync", "nc", "node"}


def test_guest_home_setting_has_no_legacy_alias():
    legacy = codecs.decode("PBYNO_IZ_UBZR", "rot13")
    for file in (bake.VM / "setup.bash", bake.VM.parent / "ssh_client.py", bake.VM.parent / "guest_up.py"):
        assert legacy not in file.read_text()


# Standalone installer fixtures never use a tailnet credential or an SSH connection.
@pytest.mark.parametrize(
    "returned",
    [
        {"tags": ["tag:test"], "reusable": True},
        {"tags": [], "reusable": False},
        {"tags": ["tag:test"], "reusable": False},
    ],
)
def test_installer_checks_issued_policy_before_guest_delivery(tmp_path, monkeypatch, returned):
    import http.client
    from unittest.mock import Mock

    script = (bake.VM / "setup.bash").read_text()
    program = script.split("<<'PY_ENROLL'\n", 1)[1].split("\nPY_ENROLL\n", 1)[0]
    module = {}
    exec(program[: program.rindex("\ntry:")], module)
    api = Mock()
    issued = dict(id="fixture-id", key="tskey-auth-" + "fixture", capabilities={"devices": {"create": returned}})
    api.getresponse.side_effect = [
        Mock(status=200, read=lambda _: json.dumps(issued).encode()),
        Mock(status=204, read=lambda _: b""),
    ]
    monkeypatch.setattr(http.client, "HTTPSConnection", lambda *a, **kw: api)
    ssh = Mock()
    monkeypatch.setattr(subprocess, "run", ssh)
    path = tmp_path / "token"
    path.write_text("test-only")
    if returned == {"tags": ["tag:test"], "reusable": False}:
        module["enroll"](path, "tag:test", "guest", ["ssh"])
        assert ssh.call_args.kwargs["input"] == issued["key"].encode()
        assert issued["key"] not in str(ssh.call_args.args)
    else:
        with pytest.raises(ValueError):
            module["enroll"](path, "tag:test", "guest", ["ssh"])
        ssh.assert_not_called()
    assert api.request.call_args_list[-1].args[:2] == ("DELETE", "/api/v2/tailnet/-/keys/fixture-id")


def test_installer_refuses_opaque_keys_and_hides_seed_address():
    script = (bake.VM / "setup.bash").read_text()
    assert re.search(r"--ts-key\) result failed ", script)
    note = next(line for line in script.splitlines() if line.startswith("note()"))
    assert "cat " not in note and "tailnet-ip" in note
    bash = shutil.which("bash")
    if bash:
        scrub = next(line for line in script.splitlines() if line.startswith("scrub_console()"))
        addresses = "fixture 100.80.9.8 and fd7a:115c:a1e0::7 timed out"
        result = subprocess.run(
            [bash, "-c", scrub + "\nscrub_console"], input=addresses, text=True, capture_output=True, check=True
        )
        assert result.stdout.strip() == "fixture [redacted] and [redacted] timed out"
    firstboot = (bake.VM / "image/dot-bridge-guest-firstboot").read_text()
    assert "tailscale up --auth-key=" not in firstboot
