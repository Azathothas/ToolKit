"""tools/kit_pins.py: one command moves one pin, and what ran before stays accepted."""

import hashlib
import importlib.util
import json
import re
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pytest

from dot_bridge import compute_guest
from dot_bridge.guest_kit import release_cache, verify

HERE = Path(verify.__file__).parents[3]
NEXT = {
    "podnet": "a1" * 32,
    "linux": "b2" * 32,
    "passt": "c3" * 32,
    "disk": "d4" * 32,
    "podportal": "e5" * 32,
    "smp": "a7" * 32,
    "one": "b8" * 32,
}


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """A copy of the files of the pins with a history, and a release for each program."""
    if not shutil.which("git"):
        pytest.skip("needs git")
    shutil.copytree(
        HERE / "src/dot_bridge/guest_kit", tmp_path / "src/dot_bridge/guest_kit", ignore=lambda d, names: ["vm"]
    )
    for name in ("src/dot_bridge/compute_guest.py", "cloud_worker/pins.tsv", "tools/kit_pins.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(HERE / name, tmp_path / name)
    (tmp_path / "src/dot_bridge/guest_kit/vm").mkdir()
    for name in ("kit.pin", "alt.pin", "setup.bash"):
        shutil.copy(HERE / "src/dot_bridge/guest_kit/vm" / name, tmp_path / "src/dot_bridge/guest_kit/vm" / name)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false"]
    for words in (["init", "-q"], ["add", "-A"], ["commit", "-q", "--no-verify", "-m", "before"]):
        subprocess.run([*git, *words], cwd=tmp_path, check=True)
    spec = importlib.util.spec_from_file_location("kit_pins", tmp_path / "tools/kit_pins.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    disk = {name: "f6" * 32 for name in tool.DISK.values()}
    disk.update(zip(tool.DISK.values(), (NEXT["linux"], NEXT["passt"], NEXT["disk"]), strict=False))
    files = {
        "podnet": {tool.ROUTER: NEXT["podnet"]},
        "podcrates": {tool.RELAY: NEXT["podportal"]},
        "podos": {**disk, "uml-smp-linux": NEXT["smp"], "uml-linux": NEXT["one"]},
    }
    routes = {
        f"{tool.GITHUB}/{project}/releases/download/NEXT/SHA256SUMS": "".join(
            f"{digest}  {name}\n" for name, digest in assets.items()
        )
        for project, assets in files.items()
    }
    owner = urlsplit(tool.GITHUB).path
    routes[f"https://api.github.com/repos{owner}/podnet/releases/tags/NEXT"] = json.dumps(
        {"assets": [{"id": 77, "name": tool.ROUTER}]}
    )

    def fetch(url):
        if url not in routes:
            raise HTTPError(url, 404, "Not Found", {}, None)
        return routes[url]

    monkeypatch.setattr(tool, "fetch", fetch)
    pins = tmp_path / "src/dot_bridge/guest_kit/pins.env"

    def read():
        rows = (line.split()[0] for line in pins.read_text().splitlines() if not line.startswith("#"))
        return dict(row.split("=", 1) for row in rows)

    tool.pins_now = read
    return tool


@pytest.mark.parametrize(
    "url",
    [
        "https://api.github.com/unpublished",
        "https://example.invalid/project/releases/download/NEXT/SHA256SUMS",
    ],
)
def test_release_fixture_refuses_unknown_addresses(tree, url):
    with pytest.raises(HTTPError) as error:
        tree.fetch(url)
    assert error.value.code == 404


def test_the_committed_pins_are_those_of_the_committed_files(tree):
    before, guest = tree.pins_now(), tree.GUEST.read_text(encoding="utf-8")
    tree.settle()
    assert tree.pins_now() == before == verify.read_pins()
    assert tree.GUEST.read_text(encoding="utf-8") == guest


def test_the_kit_before_stays_known_as_a_whole(tree):
    before = compute_guest.KIT_DIGEST
    tree.podnet("NEXT")
    for _ in range(2):  # Again before a commit: nothing piles up.
        tree.settle()
    text = tree.GUEST.read_text(encoding="utf-8")
    now = re.search('(?m)^KIT_DIGEST = "([0-9a-f]{64})"', text)[1]
    files = {name: hashlib.sha256((tree.KIT / name).read_bytes()).hexdigest() for name in compute_guest.FILES}
    assert now == compute_guest.kit_digest(files) != before
    assert (
        text.split("PREVIOUS_KITS = (\n")[1].startswith(f'    "{before}",  # PinnedSha256, ')
        and text.count(before) == 1
    )


def test_a_new_router_is_one_command_and_the_one_before_is_the_fallback(tree):
    before = tree.pins_now()
    tree.podnet("NEXT")
    tree.settle()
    tree.settle()  # Again before a commit: nothing piles up.
    now, manifest = tree.pins_now(), tree.KIT_PIN.read_text()
    current, _, previous, _ = sources = release_cache.router_sources(manifest)
    assert current[0] == now["PIN_PODNET"] == NEXT["podnet"] and "/NEXT/" in current[1]
    assert previous[0] == now["PIN_PODNET_PREVIOUS"] == before["PIN_PODNET"] and len(sources) == 4
    assert verify.accepted(now, "PODNET") == {NEXT["podnet"]} | verify.accepted(before, "PODNET")
    assert verify.accepted(now, "KIT_PIN") > verify.accepted(before, "KIT_PIN")
    assert len(now) == len(before) + 2 and "NEXT" in tree.PINS.read_text()
    tree.podnet("NEXT")
    tree.settle()
    assert tree.pins_now() == now


def test_an_open_pin_builds_nothing_and_the_same_command_closes_it(tree, monkeypatch):
    """A release that is not out yet: everything has moved, and a dash stands for each fact of the release."""
    files = (tree.PINS, tree.KIT_PIN, tree.ALT_PIN, tree.GUEST)
    unsettled = tree.PINS.read_text(encoding="utf-8"), tree.GUEST.read_text(encoding="utf-8")
    tree.podnet("NEXT")
    moved = tree.PINS.read_text(encoding="utf-8")
    tree.settle()
    closed = [path.read_text(encoding="utf-8") for path in files]
    assert moved != unsettled[0]
    tree.write(tree.PINS, moved.replace(f"PIN_PODNET={NEXT['podnet']}{tree.MARK}", "PIN_PODNET=-"))
    tree.write(tree.GUEST, unsettled[1])
    for path in (tree.KIT_PIN, tree.ALT_PIN):
        text = path.read_text(encoding="utf-8").replace(f"podnet={NEXT['podnet']} ", "podnet=- ")
        tree.write(path, re.sub(r"(?m)^podnet-alt=.*$", "podnet-alt=-", text))
        with pytest.raises(ValueError, match="invalid podnet manifest entry"):
            release_cache.router_sources(path.read_text(encoding="utf-8"))
    monkeypatch.setattr(verify, "__file__", str(tree.KIT / "verify.py"))
    with pytest.raises(ValueError, match="invalid pin file"):
        verify.read_pins()
    hook = SimpleNamespace(BuildHookInterface=object)
    monkeypatch.setitem(sys.modules, "hatchling.builders.hooks.plugin.interface", hook)
    refuse = runpy.run_path(str(HERE / "hatch_build.py"))["refuse_open_pins"]
    with pytest.raises(ValueError, match="Open pin in guest_kit/pins.env: PIN_PODNET=-"):
        refuse(tree.KIT)
    tree.podnet("NEXT")
    tree.settle()
    assert [path.read_text(encoding="utf-8") for path in files] == closed
    refuse(tree.KIT)


def test_a_new_disk_and_a_new_relay(tree):
    before = tree.pins_now()
    tree.podos("NEXT")
    tree.settle()
    now = tree.pins_now()
    for name, key in (("LINUX", "linux"), ("PASST", "passt")):
        assert now["PIN_" + name] == NEXT[key] and now[f"PIN_{name}_PREVIOUS"] == before["PIN_" + name]
        assert verify.accepted(now, name) == {NEXT[key]} | verify.accepted(before, name)
    assert f"file=root.ext4.zst {NEXT['disk']} ubuntu-vm-amd64.ext4.zst PinnedSha256" in tree.KIT_PIN.read_text()
    tree.engines("NEXT")
    for path in (tree.KIT_PIN, tree.ALT_PIN):
        rows = [line.split() for line in path.read_text().splitlines() if line.startswith("alt=")]
        found = {name.partition("=")[2]: (digest, url) for name, file, digest, url, _ in rows if file == "linux"}
        assert found["smp"] == (NEXT["smp"], f"{tree.GITHUB}/podos/releases/download/NEXT/uml-smp-linux")
        assert found["one"][0] == NEXT["one"] and len(rows) == 5
    tree.podportal("NEXT")
    row = next(line for line in tree.TOOLS.read_text().splitlines() if line.startswith("podportal\t")).split("\t")
    assert row[3] == "PINNED_SHA256=" + NEXT["podportal"] and row[4:] == ["bin", "-", "always"]


def test_a_release_without_the_file_changes_nothing(tree, monkeypatch):
    monkeypatch.setattr(tree, "fetch", lambda url: "a" * 64 + "  another\n")
    before = tree.pins_now()
    with pytest.raises(SystemExit, match="has no podnet"):
        tree.podnet("NEXT")
    assert tree.pins_now() == before


def test_the_relay_copy_and_guest_use_the_verified_beta32_router():
    from dot_bridge import compute_copy

    previous_digest = "2ced99e815f37d497493b190b97b1d80e97ce39df6603ae3139603f50d8830ea"  # PinnedSha256
    digest = "d3484c736c9ff2290d19e213bf6f30ebea6c84fa6c93fcfa1d341c8a8cfae448"  # PinnedSha256
    with compute_copy.over_relay() as grant:
        assert grant["podnet"]["sha256"] == verify.read_pins()["PIN_PODNET"] == digest
        assert "/v0.4.0-beta.32/" in grant["podnet"]["sources"][0]
    for manifest in ("kit.pin", "alt.pin"):
        text = (compute_guest.KIT / "vm" / manifest).read_text(encoding="utf8")
        current, _, previous, _ = release_cache.router_sources(text)
        assert current[0] == digest and previous[0] == previous_digest == verify.read_pins()["PIN_PODNET_PREVIOUS"]
