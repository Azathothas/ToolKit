import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Every test gets its own profiles file and data dir; the real ~ is never touched."""
    config = tmp_path / "gc_profiles.json"
    monkeypatch.setenv("GC_PROFILES_CONFIG", str(config))
    monkeypatch.delenv("GC_PROFILE", raising=False)
    monkeypatch.delenv("GC_PROFILE_JSON", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    return config


LOOPBACK = {None, "", "localhost", "127.0.0.1", "::1"}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Nothing in the tests may resolve or reach a host that is not this machine: a code path a test forgot
    to fake fails with a connection error here, never as a lookup or a request to Google or Colab."""
    import socket

    real = socket.getaddrinfo

    def guarded(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name not in LOOPBACK:
            raise socket.gaierror(f"tests are offline: {name!r} is not resolved")
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", guarded)


@pytest.fixture(autouse=True)
def no_wmi_processes(monkeypatch):
    """No test process creates a process through WMI (it would run outside every job, so outlive the tests):
    the one test that checks that path does it in a child process of its own, with a stand-in."""
    from gcprofile import spawn

    def refused(*args, **kwargs):
        raise OSError("tests do not create processes through WMI")

    monkeypatch.setattr(spawn, "_wmi_spawn", refused)
    # As if this process were in no job: a test's fake Popen then stands for the one plain start (the
    # pytest process itself may well run in a job, which spawn.py would otherwise try to leave).
    monkeypatch.setattr(spawn, "in_job", lambda: False)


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
