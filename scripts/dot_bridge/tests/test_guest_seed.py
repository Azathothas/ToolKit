"""What the kit tells an image through its seed, and what it reads there (podos vm/SEED.md)."""

import base64
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from dot_bridge.guest_kit import endpoint, guest_up, ssh_client, verify

VM = Path(guest_up.__file__).with_name("vm")
KEY = b"ssh-ed25519 " + base64.b64encode(
    bytes.fromhex("0000000b") + b"ssh-ed25519" + bytes.fromhex("00000020") + b"k" * 32
)


@pytest.fixture
def folders(tmp_path, monkeypatch):
    for name, folder in (("VM", "vm"), ("INBOX", "in"), ("LEASE", "")):
        (tmp_path / folder).mkdir(exist_ok=True)
        monkeypatch.setattr(guest_up, name, tmp_path / folder)
    return SimpleNamespace(vm=tmp_path / "vm", inbox=tmp_path / "in")


def test_the_kernel_the_disk_and_the_lists_of_the_kit_are_of_one_release():
    rows = [line[5:].split() for line in (VM / "kit.pin").read_text().splitlines() if line.startswith("file=")]
    assert {name: source for name, _, source, *_ in rows} == {
        "linux": "uml-inproc-linux",
        "passt": "passt-linux-amd64",
        "root.ext4.zst": "ubuntu-vm-amd64.ext4.zst",
        # They say what is built into this one kernel.
        "linux.modules.builtin": "uml-inproc-modules.builtin",
        "linux.modules.builtin.modinfo": "uml-inproc-modules.builtin.modinfo",
    }
    digests, pins = dict(row[:2] for row in rows), verify.read_pins()
    assert digests["passt"] == pins["PIN_PASST"] and digests["linux"] == pins["PIN_LINUX"]


@pytest.mark.parametrize(
    "baked, words", [("now", ""), ("same kernel", ""), ("the kernel before", ""), ("before", "uml_patch=0")]
)
def test_only_a_container_that_was_baked_before_gets_the_word_for_the_old_kernel(folders, baked, words):
    data = (VM / "kit.pin").read_bytes()
    if baked == "same kernel":
        data = data.replace(b" PinnedSha256", b"")  # A manifest that differs elsewhere, as after a new router pin.
    elif baked != "now":
        digest = "1" * 64 if baked == "before" else verify.read_pins()["PIN_LINUX_PREVIOUS"]
        data = re.sub(rb"(?m)^file=linux \w+", b"file=linux " + digest.encode(), data)
    (folders.inbox / "kit.pin").write_bytes(data)
    assert guest_up.kernel_arguments() == words


def test_the_host_key_comes_from_the_seed_and_from_the_disk_only_where_the_seed_has_none(folders, monkeypatch):
    monkeypatch.setattr(guest_up.ssh_client, "host_key", lambda debugfs, disk: b"from the disk")
    assert guest_up.disk_host_key(progress=lambda: 1) == b"from the disk"
    told = folders.vm / "seed/rw/ssh-host-keys"
    told.parent.mkdir(parents=True)
    told.write_bytes(b"ecdsa-sha2-nistp256 AAAA root@x\n" + KEY + b" root@x\nssh-rsa AAAA root@x\n")
    assert guest_up.disk_host_key(progress=lambda: 1) == KEY


@pytest.mark.parametrize("text", [b"", b"ssh-rsa AAAA x\n", b"ssh-ed25519 AAAA x\n", b"ssh-ed25519\n"])
def test_a_wrong_host_key_in_the_seed_is_refused(tmp_path, text):
    (tmp_path / "keys").write_bytes(text)
    with pytest.raises(ValueError):
        ssh_client.told_key(tmp_path / "keys")


def test_the_certificate_of_the_proxy_is_there_before_the_first_boot(folders, monkeypatch):
    import sys

    from dot_bridge.guest_kit import trust

    monkeypatch.setitem(sys.modules, "trust", trust)
    monkeypatch.setattr(trust, "anchor", lambda bundle, digest: b"PEM of " + digest.encode())
    monkeypatch.setattr(guest_up.podnet, "atomic_data", lambda parent, name, data: (parent / name).write_bytes(data))
    (folders.inbox / "proxy-ca.pem").write_bytes(b"bundle")
    guest_up.seed_ca({"ca_sha256": "ab"})
    # The installer makes seed/ a link to this folder, and it takes a folder that is there already.
    assert (folders.vm / "share/seed/ca/compute-proxy.crt").read_bytes() == b"PEM of ab"


def test_a_guest_of_the_release_before_keeps_its_network_program():
    pins = verify.read_pins()
    older = {value for name, value in pins.items() if name.startswith("PIN_PASST_")}
    assert endpoint.passt_digests(pins) == {pins["PIN_PASST"]} | older == verify.accepted(pins, "PASST")
    assert "176b2aa3b46f7ff801189a9f696b416983bd09c132fd81b26e7e05593b977f1a" in older  # PinnedSha256
    assert endpoint.passt_digests({"PIN_PASST": "a"}) == {"a"}  # The pins of a kit that has no older one.


def test_the_inventory_of_the_disk_is_the_one_of_the_pinned_disk():
    stock = json.loads(VM.with_name("stock-tools.json").read_text().replace("PINNED_SHA256=", ""))
    assert f"file=root.ext4.zst {stock['image_sha256']} " in (VM / "kit.pin").read_text()
