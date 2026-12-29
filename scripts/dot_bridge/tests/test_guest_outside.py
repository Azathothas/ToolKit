# SPDX-License-Identifier: 0BSD
"""What the setup of a guest puts outside of the home is no work of its user.

The tree is made by the real steps: the guest image takes the certificate from the seed, and trust.py installs its files.
A new file of either below a place that a save looks at makes the first test fail here, and not on a live machine."""

import hashlib
import os
import shutil
import ssl
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_save import begin_lease
from test_compute_save import machine as machine
from test_lease_locks import live  # noqa: F401

from dot_bridge.guest_kit import save_rules, trust

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs the programs of the machine")
STEP = Path(__file__).with_name("fixtures") / "podos-vm-seed-authorities.bash"


def certificate(folder, name):
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "9"]
        + ["-subj", f"/CN={name}", "-keyout", folder / f"{name}.key", "-out", folder / f"{name}.pem"]
        + ["-addext", "basicConstraints=critical,CA:TRUE"],
        check=True,
        capture_output=True,
    )
    pem = (folder / f"{name}.pem").read_text()
    return pem, hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


@pytest.fixture
def guest(machine, live, tmp_path, monkeypatch):  # noqa: F811
    """A guest after its first start, below a folder of its own."""
    if not shutil.which("openssl"):
        pytest.skip("openssl")
    tree = tmp_path / "tree"
    pem, fingerprint = certificate(tmp_path, "proxy")
    for name in ("etc/ssl/certs", "usr/local/share/ca-certificates", "root/.ssh", "srv", "opt", "sys/block/ubda"):
        (tree / name).mkdir(parents=True)
    (tree / "etc/ssl/certs/ca-certificates.crt").touch()
    machine.places[:] = [str(tree / name) for name in ("srv", "opt", "root", "usr/local", "home", "var/www")]
    begin_lease(machine)
    # The image, before the network starts.
    seed = tmp_path / "seed/ca"
    seed.mkdir(parents=True)
    (seed / "compute-proxy.crt").write_text(pem)
    step = STEP.read_text().replace("to=/usr/local", f"to={tree}/usr/local")
    script = (
        f'update-ca-certificates() {{ true; }}; problem() {{ echo "$*" >&2; exit 9; }}; {step}\nauthorities {seed.parent}'
    )
    subprocess.run(["bash", "-c", script], check=True)
    (tree / "root/.ssh/authorized_keys").write_text("ssh-ed25519 AAAAgiven dot-bridge-guest\n")
    # Then the setup of the bridge.
    real = subprocess.run

    def run(argv, **options):
        if argv[0] == "openssl" and argv[1] == "x509":
            return real(argv, **options)
        if argv[0] == "update-ca-certificates":
            (tree / "etc/ssl/certs/ca-certificates.crt").write_text(pem)
        return SimpleNamespace(stdout="", returncode=0)

    def placed(*parts):
        path = Path(*parts)
        return path if not path.is_absolute() or path.is_relative_to(tmp_path) else tree / path.relative_to("/")

    with monkeypatch.context() as patch:
        patch.setattr(trust, "Path", placed)
        patch.setattr(trust.subprocess, "run", run)
        patch.setattr(trust.os, "getuid", lambda: 0)
        patch.setattr(trust.os, "sync", lambda: None)
        patch.setattr(trust, "rejoins", lambda *kernel: False)  # An older kernel gets one file more.
        patch.setattr(sys, "argv", ["trust.py", fingerprint, "podnet", "inproc"])
        patch.setattr(sys, "stdin", SimpleNamespace(buffer=SimpleNamespace(read=pem.encode)))
        trust.main()
    row = live.m.record(HANDLE)
    row["compute"]["guest_ca_sha256"] = fingerprint
    live.m._store(HANDLE, row)
    machine.instrument.program = f"TREE = {str(tree)!r}"
    certificates = tree / "usr/local/share/ca-certificates"
    named = certificates / f"podos-vm-seed-{fingerprint[-32:].upper()}.crt"
    return SimpleNamespace(
        tree=tree, certificates=certificates, seed=named, link=tree / "usr/local/lib/dot-bridge-link"
    )


def lost(receipt):
    return {row["path"] for row in receipt["excluded"] if row["partial"]}


def test_a_fresh_guest_has_nothing_of_its_user(machine, guest):
    made = [path for path in guest.tree.rglob("*") if path.is_file() and path.relative_to(guest.tree).parts[0] != "etc"]
    assert {guest.certificates / "compute-proxy.crt", guest.seed, guest.link} <= set(made)
    code, receipt = machine.save()
    assert code == 0, receipt
    ours = {row["path"] for row in receipt["excluded"] if row["reason"] == "platform state"}
    assert set(map(str, made)) <= ours  # Each one by its own name.


@pytest.mark.parametrize("which", ["compute-proxy.crt", "seed"])
def test_another_certificate_in_our_place_is_the_users(machine, guest, tmp_path, which):
    path = guest.seed if which == "seed" else guest.certificates / which
    path.write_text(certificate(tmp_path, "own")[0])
    code, receipt = machine.save()
    assert code == 2 and lost(receipt) == {str(path)}, receipt


def test_a_file_beside_ours_or_a_changed_program_is_the_users(machine, guest):
    guest.link.write_text("#!/bin/sh\n")
    guest.link.with_name("dot-bridge-own").write_text("mine")
    (guest.certificates / "company.crt").write_text(guest.seed.read_text())
    (guest.certificates / f"podos-vm-seed-{'0' * 32}.crt").write_text(guest.seed.read_text())
    code, receipt = machine.save()
    names = {guest.link, guest.link.with_name("dot-bridge-own"), guest.certificates / "company.crt"}
    assert code == 2 and lost(receipt) == {*map(str, names), str(guest.certificates / f"podos-vm-seed-{'0' * 32}.crt")}


def test_without_a_known_fingerprint_a_certificate_is_named(machine, guest, live):  # noqa: F811
    row = live.m.record(HANDLE)
    del row["compute"]["guest_ca_sha256"]
    live.m._store(HANDLE, row)
    code, receipt = machine.save()
    assert code == 2 and lost(receipt) == {str(guest.seed), str(guest.certificates / "compute-proxy.crt")}


def test_a_certificate_that_changes_during_the_save_keeps_the_machine(machine, guest, monkeypatch):
    from dot_bridge import compute_save

    check = compute_save.verify_repos
    path = guest.certificates / "compute-proxy.crt"
    monkeypatch.setattr(compute_save, "verify_repos", lambda *a: (path.write_text("other"), check(*a)))
    code, receipt = machine.save()
    assert code == 2 and str(path) in lost(receipt)


def test_the_places_of_the_test_are_those_of_the_save():
    assert {"/srv", "/opt", "/root", "/usr/local", "/var/www"} <= set(save_rules.PLACES)
    assert os.access(STEP, os.R_OK)
