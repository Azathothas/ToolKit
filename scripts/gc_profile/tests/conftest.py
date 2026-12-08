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
