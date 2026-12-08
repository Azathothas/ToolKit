import json
import os
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "src"))
OFFLINE = TESTS / "offline"
sys.path.insert(0, str(OFFLINE))

import gcp_offline_guard  # noqa: E402

# Every Python a test starts (a launcher's child, a stand-in, the `colab` pass-through, a supervisor) imports
# tests/offline/sitecustomize.py first: the same offline guard as this process's. Set for the whole session
# (each child inherits it); a test that builds an environment of its own puts OFFLINE first on its PYTHONPATH.
os.environ["PYTHONPATH"] = os.pathsep.join([str(OFFLINE), *[p for p in [os.environ.get("PYTHONPATH")] if p]])

# Real WMI process creation (spawn.py's last way out of a job object) only when asked for: a process WMI
# creates runs outside every job of the tests, so it would outlive them if anything went wrong.
WMI_OPT_IN = "GC_PROFILE_TEST_WMI"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Every test gets its own profiles file and data dir; the real ~ is never touched."""
    config = tmp_path / "gc_profiles.json"
    monkeypatch.setenv("GC_PROFILES_CONFIG", str(config))
    monkeypatch.delenv("GC_PROFILE", raising=False)
    monkeypatch.delenv("GC_PROFILE_JSON", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    # cli.main sets this for its whole process on Windows (round 16, R3): each test ends with this one's own.
    name = "NoDefaultCurrentDirectoryInExePath"
    if name in os.environ:
        monkeypatch.setenv(name, os.environ[name])
    else:
        monkeypatch.setenv(name, "1")
        monkeypatch.delenv(name)  # undone in reverse: set, then removed again
    return config


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Nothing in the tests may resolve or reach a host that is not this machine: name lookups
    (getaddrinfo, gethostbyname[_ex]) and connections (socket.connect[_ex], create_connection) to anything
    but loopback fail here, never as a lookup or a request to Google, Colab or Tailscale. Child Pythons get
    the same guard through tests/offline/sitecustomize.py (PYTHONPATH, above)."""
    for (owner, name), function in gcp_offline_guard.replacements().items():
        monkeypatch.setattr(owner, name, function)


@pytest.fixture(autouse=True)
def no_wmi_processes(monkeypatch):
    """No test creates a process through WMI unless GC_PROFILE_TEST_WMI=1 (such a process runs outside
    every job, so it would outlive the tests): in this process spawn._wmi_spawn refuses, and a child process
    that runs the real spawn path (tests/test_round10.py, K6) installs the same refusal itself; the one test
    that needs WMI is skipped without the opt-in."""
    from gcprofile import spawn

    def refused(*args, **kwargs):
        raise OSError("tests do not create processes through WMI")

    monkeypatch.setattr(spawn, "_wmi_spawn", refused)
    # As if this process were in no job: a test's fake Popen then stands for the one plain start (the
    # pytest process itself may well run in a job, which spawn.py would otherwise try to leave).
    monkeypatch.setattr(spawn, "in_job", lambda: False)


@pytest.fixture(scope="session", autouse=True)
def no_processes_outlive_the_tests(tmp_path_factory):
    """After the last test: no process whose command line names this session's temporary directory (with
    its descendants) may still run. Any that do are ended, and the session fails, naming them."""
    yield
    import procutil

    left = procutil.leftovers(tmp_path_factory.getbasetemp(), grace=15)
    if left:
        pytest.fail("processes started by the tests outlived them (ended now):\n"
                    + "\n".join(f"  pid {pid} (parent {parent}): {line[:300]}" for pid, parent, line in left),
                    pytrace=False)


@pytest.fixture
def run_cli(capsys):
    from gcprofile.cli import main

    def run(*argv, json_out=False):
        code = main(list(argv) + (["--json"] if json_out else []))
        captured = capsys.readouterr()
        payload = json.loads(captured.out) if json_out else None
        return code, captured.out, captured.err, payload

    return run


@pytest.fixture
def two_profiles(isolated):
    data = {
        "version": 1,
        "default": "alpha",
        "settings": {},
        "profiles": {
            "alpha": {"email": "alpha@example.com", "aliases": ["a-pro"]},
            "beta": {"email": "beta@example.com", "aliases": ["b"], "custom": {"kept": True}},
        },
    }
    isolated.write_text(json.dumps(data), encoding="utf-8")
    return isolated
