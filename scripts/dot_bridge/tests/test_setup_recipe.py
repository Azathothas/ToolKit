# SPDX-License-Identifier: 0BSD
"""The setup of the cloud configurations over all releases (GitHub issue 192).

A configuration keeps the setup of the release that made it. Only an update of the default configuration changes it,
and no command changes the others. So a release has to accept the setups of all releases before it.
"""

import gzip
import io
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
import zlib
from pathlib import Path

import pytest
from test_cloud_worker_env import ready_config
from test_config_listing import config
from test_config_listing import isolate as isolate
from test_draft_slot_refusal import Listed
from test_fix22_g7 import snapshot as snapshot
from test_w3_c import FakeBackend

from dot_bridge import __version__
from dot_bridge import cloud_worker_env as cloud
from dot_bridge import env_access as env
from dot_bridge.errors import BridgeError
from dot_bridge.guest_kit import release_cache, verify

PACKAGE = Path(__file__).resolve().parents[1]
BUILD_CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "uv"
TAG = "dot-bridge-v"
HELP = """
The setup of the cloud configurations is not the one of the last release.
It consists of cloud_worker/install.sh, start-skill.md, each file in PAYLOAD_FILES (AGENTS.md is one of them)
and ID_HELPER in tailnet_worker.py. One changed word makes a new setup. The releases before this one then refuse
each configuration that gets it.
1. Better: take the change back. Put a fact for people in cloud_worker/README.md or the manual, not in the setup.
   A new version still needs its line in RELEASE_FINGERPRINTS, with the setup of the last release:
   "dot-bridge-v{version}": "{last}",
2. Only if containers need the change: set SETUP_CHANGE in cloud_worker_env.py to ("{version}", "the reason") and use
   "dot-bridge-v{version}": "{present}",
Never change or remove the line of a release that has a tag. If {version} has one, raise __version__ first."""


def number(tag):
    return [int(part) for part in tag.removeprefix(TAG).split(".")]


def fault(table, version, present, change):
    """What is wrong with the setup of this version, or None."""
    last = max((tag for tag in table if number(tag) < number(TAG + version)), key=number)
    text = HELP.format(version=version, present=present, last=table[last])
    if table.get(TAG + version) != present:
        return f"RELEASE_FINGERPRINTS has {table.get(TAG + version)} for {version}, the files give {present}." + text
    if table[last] != present and not (change and change[0] == version and change[1].strip()):
        return f"{last} has the setup {table[last]}, the files give {present}. SETUP_CHANGE does not name it." + text
    return None


def test_the_setup_changes_only_on_purpose():
    problem = fault(cloud.RELEASE_FINGERPRINTS, __version__, cloud.build_spec().fingerprint, cloud.SETUP_CHANGE)
    assert not problem, problem


def convert(folder, end):
    """Give every text file below the folder this line end."""
    for path in folder.rglob("*"):
        if path.is_file() and b"\0" not in (data := path.read_bytes()):
            path.write_bytes(data.replace(b"\r\n", b"\n").replace(b"\n", end))


@pytest.mark.parametrize("end", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_every_computer_makes_the_same_setup(tmp_path, monkeypatch, end):
    """Two builds of zlib pack one text into different bytes, and a setup with other bytes is refused as unknown."""

    def another_zlib(*args, **options):
        pytest.fail("The setup is packed on this computer, so its bytes depend on the zlib of this Python.")

    source = tmp_path / "cloud_worker"
    shutil.copytree(cloud.SOURCE_DIR, source)
    convert(source, end)
    for module, name in ((gzip, "compress"), (gzip, "GzipFile"), (zlib, "compress"), (zlib, "compressobj")):
        monkeypatch.setattr(module, name, another_zlib)
    monkeypatch.setattr(gzip, "decompress", lambda data: zlib.decompress(data, 31))
    spec = cloud.build_spec(source)
    assert spec.fingerprint == cloud.RELEASE_FINGERPRINTS[TAG + __version__]
    assert (spec.install_script, spec.start_skill) == (
        cloud.build_spec().install_script,
        cloud.build_spec().start_skill,
    )


def test_a_packed_file_that_does_not_hold_its_source_is_refused(tmp_path):
    source = tmp_path / "cloud_worker"
    shutil.copytree(cloud.SOURCE_DIR, source)
    with (source / "relay/session.go").open("a", newline="\n") as stream:
        stream.write("// one more line\n")
    with pytest.raises(cloud.CloudEnvConfigError, match="Run tools/pack_payload.py"):
        cloud.build_spec(source)


def test_a_wheel_and_an_sdist_of_windows_files_have_the_same_setup(tmp_path):
    """What a build from a checkout with Windows line ends installs."""
    copy = tmp_path / "scripts/dot_bridge"
    skip = shutil.ignore_patterns(".venv", "tests", "naming", "__pycache__", ".*_cache", ".home*", ".tmp*")
    shutil.copytree(PACKAGE, copy, ignore=skip)
    shutil.copytree(PACKAGE.parent / "cg_profile", tmp_path / "scripts/cg_profile", ignore=skip)
    shutil.copytree(PACKAGE.parents[1] / "skills", tmp_path / "skills")
    convert(tmp_path, b"\r\n")
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME")}
    if os.name == "posix":  # The fixture for profiles replaces HOME. Keep the existing offline cache.
        env.setdefault("UV_CACHE_DIR", str(BUILD_CACHE))
    argv = ["uv", "build", str(copy), "--out-dir", str(tmp_path / "out"), "--python", sys.executable]
    built = subprocess.run(argv, env=env | {"UV_OFFLINE": "1"}, capture_output=True, encoding="utf-8", timeout=120)
    assert built.returncode == 0, built.stderr[-2000:]
    code = """import sys; sys.path.insert(0, sys.argv[1])
from pathlib import Path
from dot_bridge import cloud_worker_env as c
print(c.build_spec(Path(sys.argv[2])).fingerprint)"""
    (wheel,), (sdist,) = (tmp_path / "out").glob("*.whl"), (tmp_path / "out").glob("*.tar.gz")
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(tmp_path / "wheel")
    with tarfile.open(sdist) as archive:
        archive.extractall(tmp_path / "sdist", filter="data")
    found = {}
    for root in (tmp_path / "wheel", next((tmp_path / "sdist").iterdir()) / "src"):
        data = root / "dot_bridge/data/cloud_worker"
        assert (data / "relay/session.go.gz.b64").is_file()
        argv = [sys.executable, "-IB", "-c", code, str(root), str(data)]
        found[root.parent.name] = subprocess.check_output(argv, text=True).strip()
    assert set(found.values()) == {cloud.RELEASE_FINGERPRINTS[TAG + __version__]}, found


@pytest.mark.parametrize(
    "table, present, change, wrong",
    [
        ({"0.1.1": "a", "0.1.2": "a"}, "a", None, False),
        # A changed sentence, then the same with an entry only, a reason for another version and an empty reason.
        ({"0.1.1": "a", "0.1.2": "a"}, "b", None, True),
        ({"0.1.1": "a", "0.1.2": "b"}, "b", None, True),
        ({"0.1.1": "a", "0.1.2": "b"}, "b", ("0.1.1", "why"), True),
        ({"0.1.1": "a", "0.1.2": "b"}, "b", ("0.1.2", " "), True),
        ({"0.1.1": "a", "0.1.2": "b"}, "b", ("0.1.2", "why"), False),
        ({"0.1.1": "a"}, "a", None, True),
        ({"0.1.1": "a"}, "b", ("0.1.2", "why"), True),
        # The newest release before this one counts, not the last line.
        ({"0.1.0": "b", "0.1.1": "a", "0.1.2": "b"}, "b", None, True),
    ],
)
def test_the_rule(table, present, change, wrong):
    problem = fault({TAG + version: value for version, value in table.items()}, "0.1.2", present, change)
    assert bool(problem) == wrong
    if wrong:
        kept, changed = problem.split("\n1. ")[1].split("\n2. ")
        assert f'"dot-bridge-v0.1.2": "{table["0.1.1"]}",' in kept
        assert '("0.1.2", "the reason")' in changed and f'"dot-bridge-v0.1.2": "{present}",' in changed


def tags():
    if not shutil.which("git"):
        return []
    found = subprocess.run(["git", "tag", "-l", TAG + "*"], cwd=PACKAGE, capture_output=True, text=True).stdout.split()
    return sorted((tag for tag in found if re.fullmatch(TAG + r"\d+\.\d+\.\d+", tag)), key=number)


def test_each_release_has_its_entry():
    assert list(cloud.RELEASE_FINGERPRINTS) == sorted(cloud.RELEASE_FINGERPRINTS, key=number)
    published = tags()
    if not published:
        pytest.skip("release tags unavailable")
    assert not set(published) - set(cloud.RELEASE_FINGERPRINTS)


def run_release(folder, ref, code, *args, stdin=""):
    """Run code with the package of a published release, taken from its commit."""
    data = subprocess.check_output(
        ["git", "archive", "--format=tar", ref, "src/dot_bridge", "cloud_worker"], cwd=PACKAGE
    )
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(folder, filter="data")
    head = """import json,sys
from pathlib import Path
sys.path.insert(0, str(Path("src").resolve()))
from dot_bridge import cloud_worker_env as c
"""
    argv = [sys.executable, "-IB", "-c", head + code, *args]
    return json.loads(subprocess.check_output(argv, cwd=folder, input=stdin, text=True, encoding="utf8"))


def setup_of(folder, tag):
    code = """s=c.build_spec(Path("cloud_worker"))
print(json.dumps([s.install_script,s.start_skill,s.cwd]))"""
    return run_release(folder, tag, code)


@pytest.mark.parametrize("tag", cloud.RELEASE_FINGERPRINTS)
def test_published_fingerprint_from_git(tmp_path, tag):
    if tag not in tags():
        pytest.skip("release tag unavailable")
    assert cloud.content_fingerprint(*setup_of(tmp_path, tag)) == cloud.RELEASE_FINGERPRINTS[tag]


CHOICES = """c.SOURCE_DIR = Path("cloud_worker").resolve()
out=[]
for configs in json.load(sys.stdin):
    try: out.append(c.ConfigService(None).draft_candidates(None, configs))
    except c.BridgeError as exc: out.append(type(exc).__name__)
print(json.dumps(out))"""


def test_the_release_before_chooses_the_same_slot_from_the_same_list(tmp_path):
    """0.1.19 and 0.2.0 on one account: the same list, the same order, also of what neither of them takes."""
    published = tags()
    before = f"{TAG}0.1.19"
    ref = before if before in published else "7dca8a8713"
    if (
        not {f"{TAG}0.1.5", f"{TAG}0.1.17", f"{TAG}0.1.18"} <= set(published)
        or subprocess.run(["git", "cat-file", "-e", ref], cwd=PACKAGE, capture_output=True).returncode
    ):
        pytest.skip("release history unavailable")
    setups = {}
    for release in ("0.1.5", "0.1.17", "0.1.18"):
        (tmp_path / release).mkdir()
        script, skill, _ = setup_of(tmp_path / release, TAG + release)
        setups[release] = {"install_script": script, "start_skill": skill}
    slots = [
        [
            config(cloud.CONFIG_NAME, "main", **setups[main]),
            config("dot-bridge vm-pool 2", "two", **setups[two]),
            config("dot-bridge vm-pool 10", "ten", **setups[ten]),
            config("vm-pool 3", "three", **{**setups["0.1.17"], **odd}),
        ]
        for main, two, ten in itertools.product(setups, repeat=3)
        for odd in ({}, {"draft": {"id": "one"}}, {"start_skill": "mine"}, {"status": "building"}, {"is_owner": False})
    ]
    slots += [[], [config(cloud.CONFIG_NAME, "main", draft={"id": "one"}, **setups["0.1.17"])]]
    old = tmp_path / "before"
    old.mkdir()
    theirs = run_release(old, ref, CHOICES, stdin=json.dumps(slots))
    ours = []
    for configs in slots:
        try:
            ours.append(cloud.ConfigService(None).draft_candidates(None, configs))
        except BridgeError as exc:
            ours.append(type(exc).__name__)
    assert ours == theirs and theirs[0][0] == "asenvcfg_three" and "CloudEnvBusyError" in theirs


@pytest.fixture
def releases(monkeypatch):
    """The setups "older" and "later" belong to releases before and after the first one with the present setup."""
    older, later = ({"start_skill": name} for name in ("older", "later"))
    prints = [cloud.config_view(ready_config(**over))["fingerprint"] for over in (older, later)]
    table = {"older": prints[0], **cloud.RELEASE_FINGERPRINTS, "later": prints[1]}
    monkeypatch.setattr(cloud, "RELEASE_FINGERPRINTS", table)
    return {"older": older, "later": later}


@pytest.mark.parametrize("release", ["older", "later"])
@pytest.mark.parametrize("name", [cloud.CONFIG_NAME, "dot-bridge vm-pool 2"])
def test_each_released_setup_is_usable(tmp_path, releases, release, name):
    cfg = config(name, "one", **releases[release])
    asb = Listed(cfg)
    assert cloud.resolve(asb, tmp_path, environ={cloud.ENV_OVERRIDE: name}, use_cache=False).config_id == cfg["id"]
    assert cloud.ConfigService(asb).draft_candidates(tmp_path) == [cfg["id"]]
    manager = env.Environments(tmp_path, FakeBackend(), asb)
    manager.start(draft=True)
    assert [row["environment_config_id"] for row in manager.records().values()] == [cfg["id"]]


def test_the_present_setup_comes_first(tmp_path, releases):
    asb = Listed(
        config(cloud.CONFIG_NAME, "main", **releases["older"]),
        config("dot-bridge vm-pool 2", "two", **releases["later"]),
        config("dot-bridge vm-pool 3", "three"),
    )
    assert cloud.ConfigService(asb).draft_candidates(tmp_path) == ["asenvcfg_three", "asenvcfg_main", "asenvcfg_two"]


@pytest.mark.parametrize(
    "over, reason",
    [
        ({"share_settings": "public"}, "changed access, network or secret settings"),
        ({"network_policy": {"disabled": {}}}, "changed access, network or secret settings"),
        ({"secrets": {"values": ["one"]}}, "changed access, network or secret settings"),
        ({"status": "building"}, "not ready"),
        ({"cwd": "/other"}, "setup of an unknown version"),
        ({"start_skill": "mine"}, "setup of an unknown version"),
    ],
)
def test_every_other_check_stays(tmp_path, releases, over, reason):
    cfg = config("dot-bridge vm-pool 2", "two", **(releases["older"] | over))
    with pytest.raises(cloud.CloudEnvConfigError) as error:
        cloud.ConfigService(Listed(cfg)).draft_candidates(tmp_path)
    assert f"({reason}: 'dot-bridge vm-pool 2')" in str(error.value)
    with pytest.raises(cloud.CloudEnvConfigError):
        cloud.resolve(Listed(cfg), tmp_path, environ={cloud.ENV_OVERRIDE: cfg["name"]}, use_cache=False)


def test_a_configuration_of_someone_else_is_never_a_candidate(tmp_path, releases):
    asb = Listed(config("dot-bridge vm-pool 2", "two", is_owner=False, **releases["older"]))
    with pytest.raises(cloud.CloudEnvConfigError, match="No worker configuration on this account"):
        cloud.ConfigService(asb).draft_candidates(tmp_path)


def test_the_refusal_names_the_reason_and_stays_short(tmp_path):
    pool = [config(f"dot-bridge vm-pool {n}", f"pool{n}", start_skill="mine") for n in range(2, 40)]
    with pytest.raises(cloud.CloudEnvConfigError) as error:
        cloud.ConfigService(Listed(*pool)).draft_candidates(tmp_path)
    text = str(error.value)
    assert "setup of an unknown version: 'dot-bridge vm-pool 10', " in text and " and 33 more)" in text
    assert text.endswith("Run dot_bridge configuration create for a new one.") and len(text) < 400


def test_an_unknown_pool_setup_is_not_sent_to_a_command_that_cannot_change_it(tmp_path):
    cfg = config("dot-bridge vm-pool 2", "two", start_skill="mine")
    cloud.write_selection(tmp_path, cfg["name"])
    with pytest.raises(cloud.CloudEnvConfigError) as error:
        cloud.resolve(Listed(cfg), tmp_path, use_cache=False)
    assert "Setup of an unknown version: 'dot-bridge vm-pool 2'" in str(
        error.value
    ) and "configuration update" not in str(error.value)
    assert error.value.details["next_call"] == "dot_bridge configuration select default"


@pytest.mark.parametrize("release, offered", [("older", True), ("later", False)])
def test_verify_offers_an_update_and_never_asks_for_it(tmp_path, releases, release, offered):
    asb = Listed(config(cloud.CONFIG_NAME, "main", **releases[release]))
    report, code = cloud.cloudenv_command(asb, tmp_path, "verify")
    assert code == 0 and report["ok"] and report["resolves_to"]["source"] == "default:named"
    assert report["checks"]["content_known"] and not report["checks"]["content_current"]
    assert "status" not in report and "next_call" not in report and "action" not in report
    assert report.get("upgrade_available", False) == offered == ("Optional" in report.get("upgrade_note", ""))


def test_a_build_of_another_setup_names_the_update(tmp_path, releases):
    asb = Listed(config(cloud.CONFIG_NAME, "main", **releases["later"]))
    with pytest.raises(
        cloud.CloudEnvConfigError, match="setup of another release. Run dot_bridge configuration update"
    ):
        cloud.cloudenv_command(asb, tmp_path, "build")
    assert not asb.drafts


def test_an_approval_that_another_release_began_is_finished(snapshot, releases, monkeypatch):  # noqa: F811
    """The approval was sent, then the program was replaced. The build that it paid for is taken over."""
    asb, home = snapshot.asb, snapshot.home
    present = cloud.build_spec
    old = cloud.ConfigSpec(install_script=present().install_script, start_skill="later")
    asb.configs[0].update(releases["later"])
    with monkeypatch.context() as patch:
        patch.setattr(cloud, "build_spec", lambda *a: old)
        patch.setattr(cloud.ConfigService, "wait_operation", lambda *a, **kw: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            cloud.cloudenv_command(asb, home, "update")
    record = json.loads(cloud._snapshot_pending(home).read_text())
    assert record["operation"] and record["fingerprint"] == cloud.RELEASE_FINGERPRINTS["later"]
    out, code = cloud.cloudenv_command(asb, home, "update")
    assert code == 0 and out["published"] and not cloud._snapshot_pending(home).exists()
    assert asb.names().count("BeginOnboardingDraftApproval") == 1


@pytest.mark.parametrize("setup, accepted", [("later", True), ("unknown", False)])
def test_a_create_that_another_release_did_not_start(tmp_path, releases, setup, accepted):
    pending = cloud._snapshot_pending(tmp_path)
    pending.parent.mkdir(parents=True)
    pending.write_text(json.dumps({"fingerprint": cloud.RELEASE_FINGERPRINTS.get(setup, "f" * 16)}))
    if accepted:
        cloud._bind_pending(pending, cloud.build_spec(), None)
        assert json.loads(pending.read_text()) == {"fingerprint": cloud.build_spec().fingerprint}
    else:
        with pytest.raises(cloud.CloudEnvConfigError):
            cloud._bind_pending(pending, cloud.build_spec(), None)


def test_no_program_of_a_release_has_an_open_pin():
    """0.2.0 almost went out without its relay: a row of dashes is allowed while a program has no release yet."""
    rows = cloud.parse_pins((cloud.SOURCE_DIR / "pins.tsv").read_text(encoding="utf-8"))
    downloads = [row for row in rows if row["kind"] not in ("toolchain", "image")]
    assert len(downloads) > 10 and [row["name"] for row in downloads if "-" in (row["url"], row["sha256"])] == []
    assert len(verify.read_pins()) > 20  # It refuses a dash (tools/kit_pins.py).
    for name in ("kit.pin", "alt.pin"):
        manifest = (Path(verify.__file__).with_name("vm") / name).read_text(encoding="utf-8")
        assert len(release_cache.router_sources(manifest)) == 4
