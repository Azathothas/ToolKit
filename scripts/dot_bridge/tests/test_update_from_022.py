# SPDX-License-Identifier: 0BSD
"""Installed upgrade from the public 0.2.2 release to the candidate wheel."""

import hashlib
import json
import os
import shutil
import subprocess
import sysconfig
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from conftest import write_auth_json
from ports import free_port
from dot_bridge.errors import redact_text
import home_021
import pytest

FIXTURES = Path(__file__).parent / "fixtures/update_022"
WHEEL = os.environ.get("DOT_BRIDGE_TEST_WHEEL")
PREVIOUS = os.environ.get("DOT_BRIDGE_TEST_PREVIOUS_WHEEL")
SOURCE = os.environ.get("DOT_BRIDGE_TEST_PREVIOUS_PROJECT")
pytestmark = pytest.mark.skipif(
    not (WHEEL and PREVIOUS and SOURCE), reason="requires both release wheels and 0.2.2 tests"
)
TAG = "dot-bridge-v0.2.6"


@pytest.fixture
def pc(tmp_path_factory, request):
    # Keep the nested Windows wheel libraries within the native launcher's path limit.
    tmp_path = tmp_path_factory.mktemp("pc")
    home = tmp_path / "home/user"
    home.mkdir(parents=True)
    bins, tools = tmp_path / "bin", tmp_path / "tools"
    exe = ".exe" if os.name == "nt" else ""
    launcher = bins / ("dot_bridge" + exe)
    root = tools / "dot-bridge"
    # A release test needs the OS runtime and its package mirror. Give the child only those inputs.
    inputs = {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "OS",  # install.ps1 refuses a system that does not name itself Windows.
        "TEMP",
        "TMP",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "PYTHONUTF8",
        "PYTHONDONTWRITEBYTECODE",
        "UV_CACHE_DIR",
        "UV_PYTHON_INSTALL_DIR",
        "UV_PYTHON_PREFERENCE",
        "UV_CONFIG_FILE",
        "UV_FIND_LINKS",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in inputs}
    env.setdefault("UV_CACHE_DIR", str(tmp_path / "uv"))  # Else uv makes the data folder that one profile lacks.
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        LOCALAPPDATA=str(home / "Local"),
        APPDATA=str(home / "Roaming"),
        CODEX_HOME=str(home / ".codex"),
        CG_PROFILES_CONFIG=str(home / "profiles.json"),
        XDG_DATA_HOME=str(home / "data"),
        XDG_CACHE_HOME=str(home / "cache"),
        XDG_CONFIG_HOME=str(home / "config"),
        UV_TOOL_DIR=str(tools),
        UV_TOOL_BIN_DIR=str(bins),
        PATH=os.pathsep.join([str(bins), os.environ["PATH"]]),
        UPGRADE_TEST_ROOT=str(tmp_path),
        UPGRADE_TEST_CANDIDATE=str(Path(WHEEL).resolve()),
        UPGRADE_TEST_PREVIOUS=str(Path(PREVIOUS).resolve()),
        PYTHONPATH=str(FIXTURES),
        GIT_ALLOW_PROTOCOL="file",
        DOT_BRIDGE_BASE_URL="http://127.0.0.1:1",
        DOT_BRIDGE_ASB_URL="http://127.0.0.1:1",
    )
    profile = getattr(request, "param", None)
    missing_appdata = profile == "legacy-missing-appdata"
    Path(env["CODEX_HOME"]).mkdir()
    if not missing_appdata:
        for name in ("LOCALAPPDATA", "APPDATA"):
            Path(env[name]).mkdir()

    def run(*args, expected=0, stdin="", extra=None):
        done = subprocess.run(
            args, cwd=tmp_path, env=env | (extra or {}), input=stdin, capture_output=True, encoding="utf-8", timeout=150
        )
        if expected is not None and done.returncode != expected:
            # Never dump JSON records, credentials or gateway command output in a failed assertion.
            try:
                reason = json.loads(done.stdout).get("error")
            except (ValueError, AttributeError):
                reason = None
            pytest.fail(
                f"{Path(args[0]).name} returned {done.returncode} (expected {expected}): "
                f"{redact_text(str(reason or done.stderr))[-1200:]}",
                pytrace=False,
            )
        return done

    legacy = profile in ("legacy", "legacy-missing-appdata")
    origin = os.environ.get("DOT_BRIDGE_TEST_ORIGIN_WHEEL")
    if legacy and not origin:
        pytest.skip("requires the 0.1.15 wheel to create the original installation")
    run("uv", "tool", "install", "--python", "3.13", str(Path(origin if legacy else PREVIOUS).resolve()))
    run(
        root / ("Scripts/python.exe" if os.name == "nt" else "bin/python"),
        "-c",
        "import sys; from pathlib import Path; from installed_guard import protect; protect(Path(sys.prefix))",
    )
    if legacy:
        assert json.loads(run(launcher, "version", "--json").stdout)["version"] == "0.1.15"
        run(launcher, "gateway", "configure", "--mode", "worker", "--port", "18124")
        run(launcher, "update", "--to", "dot-bridge-v0.2.2", "--json")
    assert json.loads(run(launcher, "version", "--json").stdout)["version"] == "0.2.2"
    return SimpleNamespace(
        run=run,
        root=root,
        launcher=launcher,
        missing_appdata=missing_appdata,
        env=env,
        home=home,
        tmp=tmp_path,
        python=Path("Scripts/python.exe" if os.name == "nt" else "bin/python"),
    )


def make_home(pc, *, seed="seed.py", name="made"):
    # The installed wheel writes the profile. Borrow pytest from the test environment.
    release = Path(SOURCE).resolve()
    tests = pc.tmp / (name + "-tests")
    tests.mkdir()
    shutil.copy2(release / "tests/conftest.py", tests)
    (tests / "seed_fleet.py").write_text(home_021.MAKER, encoding="utf-8")
    shutil.copyfile(FIXTURES / seed, tests / "test_seed.py")
    base = pc.tmp / name
    paths = (release / "tests", release / "tests/offline")
    result = pc.run(
        pc.root / pc.python,
        "-c",
        "import sys; sys.path.append(sys.argv.pop(1)); import pytest; raise SystemExit(pytest.main(sys.argv[1:]))",
        sysconfig.get_path("purelib"),
        "-p",
        "no:cacheprovider",
        "-o",
        "addopts=",
        "-q",
        "--tb=short",
        "--basetemp",
        base,
        tests / "test_seed.py",
        extra={
            "PYTHONPATH": os.pathsep.join(map(str, paths)),
            "UPGRADE_TEST_USER_HOME": str(pc.home),
            "UPGRADE_TEST_PROFILE": name,
        },
        expected=None,
    )
    assert result.returncode == 0, result.stdout[-2200:]
    (made,) = {p.parent.resolve() for p in base.glob("*/made.json")}
    return made


@contextmanager
def services(pc, home):
    cli = pc.launcher
    port = free_port()
    members = {n: pc.home / n for n in ("left", "right")}
    for name, path in members.items():
        write_auth_json(path, account_id="workspace", user_id=name)
    config = {"profiles": {n: {"codexHomeDir": str(h)} for n, h in members.items()}}
    Path(pc.env["CG_PROFILES_CONFIG"]).write_text(json.dumps(config), encoding="utf-8")
    pc.run(cli, "pool", "create", "team", "--members", "left,right", "--same-workspace", "--share-history")
    pc.run(pc.root / pc.python, "-IB", FIXTURES / "managed_conversation.py", "start", home)
    pc.run(
        cli, "gateway", "configure", "--mode", "worker", "--port", str(port), "--dot-pool", "team", "--no-idle-refresh"
    )
    pc.run(
        pc.root / pc.python,
        "-IB",
        "-c",
        "import sys; from pathlib import Path; from dot_bridge.install_mcp import update_codex_provider_config; "
        "update_codex_provider_config(Path(sys.argv[1]), base_url=sys.argv[2], set_default=True)",
        home,
        f"http://127.0.0.1:{port}/v1",
    )
    with subprocess.Popen(
        [pc.root / pc.python, "-IB", "-m", "dot_bridge.compute_maintenance", home],
        env=pc.env,
        cwd=pc.tmp,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as timer:
        try:
            wait_for_visit(home, "0.2.2")
            pc.run(cli, "gateway", "start")
            time.sleep(5.5)  # The updater requires five idle seconds before it can restart an owned gateway.
            yield timer
        finally:
            pc.run(cli, "gateway", "stop", expected=None)
            pc.run(cli, "compute", "autostart", "stop", expected=None)
            if timer.poll() is None:
                timer.terminate()


def wait_for_visit(home, version):
    log = home / "timer-visits"
    end = time.monotonic() + 45
    while time.monotonic() < end:
        if log.exists() and any(
            line.startswith(version + " ") and line.endswith(" 3") for line in log.read_text().splitlines()
        ):
            return
        time.sleep(0.1)
    pytest.fail(f"The {version} timer did not visit the three leases")


def test_installed_upgrade_preserves_released_home(pc):
    home = make_home(pc)
    pc.env["CODEX_HOME"] = str(home)
    cli = pc.launcher
    registry = home / ".dot_bridge/env/leases.json"
    saved = [registry, home / "auth.json"]
    pc.run(cli, "compute", "ssh-config", "--output", home / "saved.conf")
    saved.append(home / "saved.conf")
    before = [hashlib.sha256(p.read_bytes()).digest() for p in saved]
    with services(pc, home) as timer:
        report = json.loads(pc.run(cli, "update", "--json").stdout)
        gateway = report["gateways"][str(home)]
        assert gateway["healthy"] and gateway["running_version"].startswith("0.2.6")
        status = json.loads(pc.run(cli, "gateway", "status", "--json").stdout)
        assert status["healthy"] and status["settings"]["dot_pool"] == "team"
        wait_for_visit(home, "0.2.6")
        assert timer.wait(15) == 0
    assert report["install_required"] and report["path_version"] == "0.2.6" and not report["profile_errors"]
    assert (home / "mirror-used").exists()
    assert json.loads(pc.run(cli, "version", "--json").stdout)["version"] == "0.2.6"
    assert [hashlib.sha256(p.read_bytes()).digest() for p in saved] == before
    inventory = json.loads(pc.run(cli, "compute", "list", "--offline", "--json").stdout)
    assert not inventory["errors"]
    assert {r["name"] for r in inventory["resources"] if r["kind"] == "lease"} == json.loads(
        registry.read_bytes()
    ).keys()
    python = pc.root / ".bridge-versions" / TAG / "tools/dot-bridge" / pc.python
    pc.run(python, "-IB", FIXTURES / "read_home.py", home)
    pc.run(python, "-IB", FIXTURES / "managed_conversation.py", "resume", home)


def settled_update(pc, *args):
    """Update as a person does who just installed 0.2.2 over 0.1.15 on Windows. 0.2.2 refuses a second update while its
    helper still replaces the first installation, and says to repeat it. Other commands keep working."""
    deadline = time.monotonic() + 90
    while True:
        done = pc.run(pc.launcher, "update", *args, "--json", expected=None)
        report = json.loads(done.stdout)
        if os.name != "nt" or "still replaces the first installation" not in report.get("error", ""):
            return done.returncode, report
        assert time.monotonic() < deadline, report["error"]
        assert json.loads(pc.run(pc.launcher, "version", "--json").stdout)["version"] == "0.2.2"
        time.sleep(1)


@pytest.mark.parametrize("pc", ["legacy", "legacy-missing-appdata"], indirect=True)
def test_installation_started_at_0115(pc):
    cli = pc.launcher
    for name in ("LOCALAPPDATA", "APPDATA"):
        assert Path(pc.env[name]).is_dir() == (not pc.missing_appdata)
    # 0.2.2 publishes the selected release before trying to replace the first installation.
    expected = 13 if pc.missing_appdata and os.name == "nt" else 0
    code, report = settled_update(pc, "--to", TAG)
    assert code == expected, redact_text(str(report.get("error")))
    if expected == 13:
        assert report["first_installation"]["status"] == "manual" and report["retry"]
        assert "WinError 2" in report["error"] and Path(pc.env["LOCALAPPDATA"]).name in report["error"]
    assert report["previous_version"] == "dot-bridge-v0.2.2" and report["path_version"] == "0.2.6"
    assert json.loads(pc.run(cli, "version", "--json").stdout)["version"] == "0.2.6"
    settings = json.loads((Path(pc.env["CODEX_HOME"]) / ".dot_bridge/gateway-settings.json").read_bytes())
    assert settings["port"] == 18124 and settings["mode"] == "worker"


@pytest.mark.parametrize("open_app", [False, True])
def test_first_copy_and_both_tasks(pc, open_app):
    from contextlib import nullcontext
    from test_open_clients_022 import connected
    import xml.etree.ElementTree as ET
    from dot_bridge import user_scheduler

    pc.env["UPGRADE_TEST_TASKS"] = str(pc.tmp)
    cli = pc.launcher
    home = Path(pc.env["CODEX_HOME"])
    pc.run(cli, "gateway", "configure", "--mode", "worker", "--port", "18124")
    settings = home / ".dot_bridge/gateway-settings.json"
    before = settings.read_bytes()
    pc.run(
        pc.root / pc.python,
        "-IB",
        "-c",
        """
from pathlib import Path
from dot_bridge import user_scheduler as s
import json, sys
for kind in (s.GATEWAY, s.LEASES):
    spec = s.settings(Path(sys.argv[1]), Path(sys.argv[2]), kind)
    helper = Path(spec['helper'])
    s.atomic(helper, Path(s.__file__).read_bytes())
    s.atomic(helper.with_name('receipt.json'), json.dumps(spec).encode())
    s.enable(spec, False)
""",
        home,
        cli,
    )
    with connected(pc, "upgrade", "0.2.2") if open_app else nullcontext() as app:
        report = json.loads(pc.run(cli, "update", "--to", TAG, "--json").stdout)
        assert report["path_version"] == "0.2.6"
        deadline = time.monotonic() + 60
        while True:
            info = json.loads(pc.run(cli, "version", "--json").stdout)
            assert info["version"] == "0.2.6"
            state = info.get("first_installation")
            if not state:
                break
            assert state["status"] == "pending" and time.monotonic() < deadline, state
        if app:
            app.request("ping")
            if os.name == "nt":
                assert info["publication_state"] == "publication_deferred"
        for command in ("gateway", "compute"):
            row = json.loads(pc.run(cli, command, "autostart", "status", "--json").stdout)
            assert row["registered"] and not row["drift"]
            xml = ET.fromstring((pc.tmp / row["name"]).read_bytes())
            assert Path(user_scheduler.fields(xml)[1]).name == "pythonw.exe"
            assert Path(row["helper"]).read_bytes() == Path(user_scheduler.__file__).read_bytes()
    assert settings.read_bytes() == before
    if os.name == "nt":
        deadline = time.monotonic() + 90
        while json.loads(pc.run(cli, "version", "--json").stdout).get("publication_state") == "publication_deferred":
            assert time.monotonic() < deadline
    previous = "dot-bridge-v0.2.2"
    assert json.loads(pc.run(cli, "update", "--to", previous, "--json").stdout)["path_version"] == "0.2.2"
    assert json.loads(pc.run(cli, "version", "--json").stdout)["version"] == "0.2.2"
