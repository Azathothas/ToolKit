# SPDX-License-Identifier: 0BSD
"""Live Windows acceptance. Run directly with the checkout interpreter."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from dot_bridge import upgrade_install

TAG = "dot-bridge-v0.1.13"
SOURCE = "git+https://github.com/Azathothas/ToolKit@" + TAG + "#subdirectory=scripts/dot_bridge"


def run_live():
    project = Path(__file__).resolve().parents[1]
    scratch = Path(tempfile.mkdtemp(prefix="h6b-"))
    user = scratch / "user"
    home = user / ".codex"
    home.mkdir(parents=True)
    tools, bins = scratch / "tools", scratch / "bin"
    old = tools / "dot-bridge"
    exe = bins / "dot_bridge.exe"
    env = dict(
        os.environ,
        UV_TOOL_DIR=str(tools),
        UV_TOOL_BIN_DIR=str(bins),
        UV_LINK_MODE="copy",
        USERPROFILE=str(user),
        HOME=str(user),
        CODEX_HOME=str(home),
        CG_PROFILES_CONFIG=str(scratch / "cg.json"),
        PATH=str(bins) + os.pathsep + os.environ["PATH"],
    )
    env.pop("PYTHONPATH", None)
    print("scratch", scratch, flush=True)

    def run(argv, *, expected=(0,), **kwargs):
        p = subprocess.run(argv, env=env, text=True, capture_output=True, timeout=180, **kwargs)
        assert p.returncode in expected, (argv, p.returncode, p.stdout[-1800:], p.stderr[-1800:])
        return p

    def version(path=exe):
        return json.loads(run([path, "version", "--json"]).stdout)["version"]

    def listing():
        msg = json.dumps(dict(jsonrpc="2.0", id=1, method="tools/list", params={})) + "\n"
        p = run([exe, "mcp", "--tool-set", "workers"], input=msg)
        rows = json.loads(p.stdout)["result"]["tools"]
        return len(rows), hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()

    run(["uv", "tool", "install", "--python", "3.13", SOURCE])
    assert version() == "0.1.13"
    before = listing()
    installer = ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", project / "install.ps1", "-Yes"]
    stage = tools / ".dot-bridge-rollback"
    stage.mkdir()
    (stage / "owner.json").touch()
    with (old / "Lib/site-packages/dot_bridge/__init__.py").open("rb"):
        held = run(installer, expected=(1, 12))
        assert "Close clients" in held.stderr or "is in use" in held.stdout
        assert version() == "0.1.13"
    print("held file before installation: old launcher passed", flush=True)

    def mcp_reader(name):
        return subprocess.Popen(
            [bins / name, "mcp", "--tool-set", "workers"],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )

    def tool_count(child):
        child.stdin.write('{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}\n')
        child.stdin.flush()
        return len(json.loads(child.stdout.readline())["result"]["tools"])

    first = mcp_reader("dot_bridge.exe")
    try:
        assert tool_count(first) == before[0]
        with ThreadPoolExecutor(max_workers=1) as pool:
            publication = pool.submit(run, installer, expected=(1,))
            deadline = time.monotonic() + 100
            alias = bins / "dot-bridge.exe"
            while not any(not alias.samefile(p) for p in bins.glob(".dot-bridge-aside-*/dot-bridge.exe")):
                assert time.monotonic() < deadline and not publication.done()
                time.sleep(0.02)
            # An open handle makes the rollback denial deterministic, even on
            # Windows builds that let the second trampoline release its image.
            with alias.open("rb"):
                second = mcp_reader(alias.name)
                try:
                    assert tool_count(second) == before[0]
                    result = publication.result()
                    assert upgrade_install.RETRY_MESSAGE in result.stderr
                    store = upgrade_install.store(old)
                    record = json.loads((store / ".dot-bridge-rollback/pending.json").read_bytes())
                    assert record["status"] == "publication_deferred"
                    for name, child in ((exe.name, first), (alias.name, second)):
                        assert child.pid in record["blocked"][name]
                        info = json.loads(run([bins / name, "version", "--json"]).stdout)
                        assert info["publication_state"] == "mixed" and info["version"] == "0.1.13"
                        assert tool_count(child) == before[0]
                    assert "mixed" in run([bins / "cg_profile.exe", "help"]).stderr
                finally:
                    second.communicate(timeout=20)
    finally:
        first.communicate(timeout=20)
    assert json.loads(run([exe, "update", "--json"]).stdout)["status"] == "rolled_back"
    assert not (store / ".dot-bridge-rollback").exists() and version() == "0.1.13"
    print("two live MCP readers: mixed aliases reported, old selection served, public update rolled back", flush=True)

    children = []

    def partial(candidate, private_bin):
        run([sys.executable, "-m", "venv", "--without-pip", candidate])
        child = subprocess.Popen(
            [
                candidate / "Scripts/python.exe",
                "-c",
                "import pathlib,sys; f=(pathlib.Path(sys.prefix)/'Lib/site-packages/partial.pyd').open('wb'); "
                "print('ready',flush=True);sys.stdin.read()",
            ],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        children.append(child)
        assert child.stdout.readline().strip() == b"ready"
        assert version() == "0.1.13"
        raise RuntimeError("injected failure")

    try:
        try:
            upgrade_install.replace(old, bins, partial, lambda *_: None)
        except RuntimeError as exc:
            assert str(exc) == "injected failure"
        else:
            raise AssertionError("failure injection was skipped")
        upgrade_install.recover(old, bins)
        upgrade_install.retire(old, bins)
        assert version() == "0.1.13"
    finally:
        for child in children:
            child.communicate(timeout=10)
    print("held partial candidate through rollback and recovery: old launcher passed", flush=True)

    done = threading.Event()

    def launches(name):
        values = []
        while not done.is_set() or not values:
            values.append(version(bins / name))
        return values

    def profiles():
        calls = 0
        while not done.is_set() or calls == 0:
            run([bins / "cg_profile.exe", "help"])
            calls += 1
        return calls

    with ThreadPoolExecutor(max_workers=4) as pool:
        profile_calls = pool.submit(profiles)
        readers = [pool.submit(launches, name) for name in ("dot_bridge.exe", "dot-bridge.exe")]
        apply = pool.submit(run, installer, expected=(0, 10))
        deadline = time.monotonic() + 120
        try:
            while not (store / ".dot-bridge-rollback/plan.json").exists():
                if apply.done():
                    apply.result()
                    raise AssertionError("Did not overlap staging")
                assert time.monotonic() < deadline
                time.sleep(0.01)
            # A late public opener reads through staging. A package handle outlives publication.
            reader = subprocess.Popen(
                [exe, "mcp", "--tool-set", "workers"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
            )

            try:
                assert tool_count(reader) == before[0]
                with (old / "Lib/site-packages/dot_bridge/__init__.py").open("rb"):
                    while not list(bins.glob(".dot-bridge-aside-*/new-dot_bridge.exe")) and not apply.done():
                        assert time.monotonic() < deadline
                        time.sleep(0.01)
                    assert tool_count(reader) == before[0]
                    reader.communicate(timeout=30)
                    apply.result()
                    assert version() == "0.1.14" and old.is_dir()
            finally:
                if reader.poll() is None:
                    reader.communicate(timeout=30)
        finally:
            done.set()
        counts = [r.result() for r in readers]
        assert set(sum(counts, [])) == {"0.1.13", "0.1.14"}
        print("concurrent version launches", [len(c) for c in counts], "failures 0", flush=True)
        print("cg_profile help launches", profile_calls.result(), "failures 0", flush=True)
    assert version() == "0.1.14" and old.is_dir()
    child = subprocess.Popen(
        [
            old / "Scripts/python.exe",
            "-IB",
            "-c",
            "import dot_bridge,sys; print('ready',flush=True); sys.stdin.readline(); import dot_bridge.distribution",
        ],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert child.stdout.readline().strip() == b"ready"
        for marker in store.glob(".dot-bridge-retire-*/inactive-since"):
            marker.write_text("1")  # Exercise post-grace collection without a day-long test.
        assert version() == "0.1.14" and old.is_dir()
    finally:
        child.communicate(b"\n", timeout=20)
    assert child.returncode == 0
    assert version() == "0.1.14" and not old.exists()
    assert listing() == before
    print("agents tools/list", before, flush=True)
    active = upgrade_install.current(old)[1]
    with (active / "Lib/site-packages/dot_bridge/__init__.py").open("rb"):
        refused = run([exe, "update", "--to", TAG, "--unattended", "--json"], expected=(1,))
        assert "Close clients" in refused.stdout, refused.stdout
    from dot_bridge import user_scheduler

    def enroll():
        # Install the same standalone helper/receipt as a previously enrolled profile,
        # without configuring or starting a gateway on the live test machine.
        code = """import json,sys
from pathlib import Path
from dot_bridge import user_scheduler as s
spec=s.settings(*map(Path,sys.argv[1:]))
helper=Path(spec['helper'])
s.atomic(helper,s.__loader__.get_data(s.__file__))
s.atomic(helper.with_name('receipt.json'),json.dumps(spec).encode())
s.enable(spec,False)
print(json.dumps(spec))
"""
        return json.loads(run([active / "Scripts/python.exe", "-IB", "-c", code, home, exe]).stdout)

    spec = enroll()
    try:
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        create.restype = wintypes.HANDLE
        handle = create(str(exe), 0x80000000, 0, None, 3, 0, None)
        assert handle != wintypes.HANDLE(-1).value, ctypes.get_last_error()
        try:
            check = run(user_scheduler.arguments(spec), expected=(1,))
            assert "WinError 32" in check.stderr
        finally:
            kernel.CloseHandle(wintypes.HANDLE(handle))
        assert user_scheduler.task_xml(spec["name"]) is not None
        assert Path(spec["helper"]).is_file() and version() == "0.1.14"
        print("temporary exclusive lock: scheduled task survived and launcher recovered", flush=True)
        versions = active / ".bridge-versions"
        with ThreadPoolExecutor(max_workers=1) as pool:
            pin = pool.submit(run, [exe, "update", "--to", TAG, "--unattended", "--json"])
            while not (versions / TAG).exists() and not pin.done():
                time.sleep(0.01)
            overlapping = subprocess.Popen(
                [exe, "mcp", "--tool-set", "workers"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
            )
            try:
                pin.result()
                msg = '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}\n'
                out, _ = overlapping.communicate(msg, timeout=30)
                assert len(json.loads(out)["result"]["tools"]) == before[0]
            finally:
                if overlapping.poll() is None:
                    overlapping.communicate(timeout=30)
        assert version() == "0.1.13"
        status = json.loads(run([exe, "gateway", "autostart", "status", "--json"]).stdout)
        assert status["registered"] and not status["drift"], status
        check = json.loads(run([exe, "gateway", "autostart", "check", "--json"], expected=(0, 1)).stdout)
        assert check.get("refused") and "pinned" in check["reason"], check
        status = json.loads(run([exe, "gateway", "autostart", "disable", "--json"]).stdout)
        assert not status["registered"]
    finally:
        if user_scheduler.task_xml(spec["name"]) is not None:
            run([exe, "gateway", "autostart", "disable", "--json"])

    for opts in (["--dry-run"], []):
        run([exe, "post-install", "--yes", "--json", *opts], expected=(0, 10))
    config = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    assert Path(config["mcp_servers"]["dot_bridge"]["command"]) == exe
    reader = subprocess.Popen(
        [exe, "mcp", "--tool-set", "workers"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    try:
        assert tool_count(reader) == before[0]
        (versions / "previous").write_text("")
        assert version() == "0.1.14" and (versions / TAG).is_dir()
        assert tool_count(reader) == before[0]
    finally:
        reader.communicate(timeout=30)
    assert version() == "0.1.14" and (versions / TAG).is_dir()
    (versions / TAG / "inactive-since").write_text("1")
    assert version() == "0.1.14" and not (versions / TAG).exists()
    assert exe.is_file()
    print("pin post-install and autostart passed; old MCP reader survived recovery", flush=True)
    spec = enroll()
    relocated = active.with_name("relocated")
    try:
        active.rename(relocated)
        check = [spec["python"], "-IB", spec["helper"], home, exe]
        result = run(check, expected=(1,))
        helper = Path(spec["helper"])
        assert "reinstall" in result.stderr and helper.exists()
        run(check, expected=(1,))
        history = helper.with_name("failures.json")
        sample = json.loads(history.read_bytes())
        assert sample["count"] == 2 and user_scheduler.task_xml(spec["name"]) is not None
        history.write_text(json.dumps(dict(sample, first=time.time() - 1801)))
        run(check, expected=(1,))
        assert not helper.exists()
    finally:
        if relocated.exists():
            relocated.rename(active)
        if user_scheduler.task_xml(spec["name"]) is not None:
            run([exe, "gateway", "autostart", "disable", "--json"])
    assert user_scheduler.task_xml(spec["name"]) is None
    print("moved installation reported and removed task", spec["name"], flush=True)


if __name__ == "__main__":
    run_live()
