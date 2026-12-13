# SPDX-License-Identifier: 0BSD
"""tests/test_super_store.py

Requested command: python -m pytest -q tests/test_super_store.py
Execution unavailable due to the reported tool transport failure.
"""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from pathlib import Path

import pytest

# Locate the existing package.
_REPO = Path(__file__).resolve().parents[1]
_MODULE = "dot_bridge.supervise_store"
checkpoint = import_module(_MODULE).checkpoint

RUN = dict(action="run", job_id="job_1", objective="Implement and verify", project_ids=["alpha", "beta"])
RESUME = dict(action="resume", job_id="job_1")
STATUS = dict(action="status", job_id="job_1")
T1 = dict(id=1, project_id="alpha", prompt="Implement the change")
T2 = dict(id=2, project_id="alpha", prompt="Add regression tests")
R1 = dict(**T1, round=0, ok=False, summary="One failure", tests="pytest failed")


@pytest.fixture
def paths(tmp_path):
    home, root = tmp_path / "profile", tmp_path / "workspaces"
    home.mkdir()
    for pid in RUN["project_ids"]:
        (root / pid).mkdir(parents=True)
    return home, root


def snapshot(home):
    return home / "supervise" / "job_1.json"


def read(home):
    return json.loads(snapshot(home).read_text(encoding="utf-8"))


def symlink(link, target):
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlinks unavailable: {exc}")


def test_restart_partial_round_and_stable_retry_ids(paths):
    home, root = paths
    with checkpoint(home, root, RUN) as (s, save):
        assert (
            read(home)
            == s
            == dict(
                v=1,
                job_id="job_1",
                root=str(root.resolve()),
                objective=RUN["objective"],
                project_ids=["alpha", "beta"],
                phase="plan",
                round=0,
                pending=[],
                results=[],
                usage={},
                report="",
            )
        )
        if os.name == "posix":
            assert snapshot(home).stat().st_mode & 0o077 == 0
            assert snapshot(home).parent.stat().st_mode & 0o077 == 0
        s.update(phase="work", pending=[T1, T2])
        save()
        s["pending"].pop(0)
        s["results"].append(R1)
        s["usage"].update(input_tokens=12, output_tokens=3, total_tokens=15, missing=0)
        save()
        committed = read(home)
    with pytest.raises(ValueError):
        save()

    with checkpoint(home, root, RESUME) as (s, save):
        assert s == committed
        assert s["pending"] == [T2] and s["results"] == [R1]
        s["results"].append(dict(**s["pending"].pop(), round=0, ok=True, summary="Tests added", tests="pytest passed"))
        save()  # Last worker finished before the review transition.
        s["phase"] = "review"
        save()

    for number in (1, 2):
        with checkpoint(home, root, RESUME) as (s, save):
            assert s["phase"] == "review"
            s.update(phase="work", round=number, pending=[T1])
            save()
        with checkpoint(home, root, RESUME) as (s, save):
            assert s["pending"] == [T1]
            s["results"].append(
                dict(**s["pending"].pop(), round=number, ok=number == 2, summary="Retry", tests="pytest")
            )
            s["phase"] = "review"
            save()

    with checkpoint(home, root, RESUME) as (s, save):
        assert [r["round"] for r in s["results"]] == [0, 0, 1, 2]
        assert s["usage"] == committed["usage"]
        s.update(phase="done", report="Verified")
        save()
    with checkpoint(home, root, STATUS) as (s, save):
        assert s == read(home) and s["report"] == "Verified"
        with pytest.raises(ValueError):
            save()


def test_profiles_duplicate_and_unknown_jobs(paths, tmp_path):
    home, root = paths
    for args in (RESUME, STATUS):
        with pytest.raises(ValueError), checkpoint(home, root, args):
            pass
    assert not (home / "supervise").exists()
    other = tmp_path / "other"
    other.mkdir()
    with checkpoint(home, root, RUN), checkpoint(other, root, dict(RUN, objective="Independent")):
        assert read(other)["objective"] == "Independent"
    original = read(home)
    with pytest.raises(ValueError), checkpoint(home, root, RUN):
        pass
    assert read(home) == original
    with pytest.raises(ValueError), checkpoint(home, root, dict(RESUME, job_id="unknown")):
        pass


def test_contention_status_and_exception_unlock(paths):
    home, root = paths

    def compete():
        with checkpoint(home, root, RESUME):
            pass

    with pytest.raises(RuntimeError, match="interrupted"), checkpoint(home, root, RUN) as (s, save):
        with pytest.raises(BlockingIOError):
            compete()
        with ThreadPoolExecutor(max_workers=1) as pool, pytest.raises(BlockingIOError):
            pool.submit(compete).result(timeout=5)
        s["usage"]["missing"] = 1
        with checkpoint(home, root, STATUS) as (view, readonly):
            assert view["usage"] == {}
            with pytest.raises(ValueError):
                readonly()
        save()
        with checkpoint(home, root, STATUS) as (view, _):
            assert view["usage"] == {"missing": 1}
        raise RuntimeError("interrupted")
    with checkpoint(home, root, RESUME) as (s, _):
        assert s["usage"] == {"missing": 1}


def test_process_contention_and_crash_release(paths):
    home, root = paths
    code = f"""
import os
from pathlib import Path
from importlib import import_module
checkpoint = import_module({_MODULE!r}).checkpoint
try:
    with checkpoint(Path({str(home)!r}), Path({str(root)!r}), {RESUME!r}):
        os._exit(0)
except BlockingIOError:
    os._exit(73)
"""

    def probe():
        return subprocess.run(
            [sys.executable, "-c", code],
            cwd=_REPO / "src",
            timeout=15,
            check=False,
        ).returncode

    with checkpoint(home, root, RUN):
        assert probe() == 73
    assert probe() == 0
    with checkpoint(home, root, RESUME):
        pass


def test_failed_replace_preserves_snapshot_and_cleans_temp(paths, monkeypatch):
    home, root = paths

    def fail(*args, **kwargs):
        raise OSError("replace failed")

    with checkpoint(home, root, RUN) as (s, save):
        path = snapshot(home)
        before, files = path.read_bytes(), set(path.parent.iterdir())
        s["usage"]["missing"] = 1
        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", fail)
            with pytest.raises(OSError, match="replace failed"):
                save()
        assert path.read_bytes() == before
        assert set(path.parent.iterdir()) == files
    with checkpoint(home, root, RESUME) as (s, _):
        assert s["usage"] == {}


@pytest.mark.parametrize(
    "change",
    [
        {"job_id": ""},
        {"job_id": "../bad"},
        {"job_id": "a/b"},
        {"job_id": "a" * 49},
        {"job_id": "a\n"},
        {"job_id": 1},
        {"action": "delete"},
        {"profile": "other"},
        {"objective": "  "},
        {"objective": "a" * 16001},
        {"objective": None},
        {"project_ids": []},
        {"project_ids": ("alpha",)},
        {"project_ids": ["alpha", "alpha"]},
        {"project_ids": ["../alpha"]},
        {"project_ids": ["svlead-x"]},
        {"project_ids": [None]},
        {"project_ids": ["alpha", "beta", "c", "d", "e"]},
    ],
)
def test_invalid_arguments(paths, change):
    home, root = paths
    for pid in ("svlead-x", "c", "d", "e"):
        (root / pid).mkdir()
    with pytest.raises(ValueError), checkpoint(home, root, dict(RUN, **change)):
        pass
    assert not (home / "supervise").exists()


def test_exact_keys_and_immutable_identity(paths):
    home, root = paths
    with pytest.raises(ValueError), checkpoint(home, root, dict(action="run", job_id="job_1")):
        pass
    with checkpoint(home, root, RUN) as (s, save):
        original = read(home)
        for key, value in (
            ("objective", "Replacement"),
            ("project_ids", ["beta"]),
            ("profile", "other"),
            ("client", object()),
        ):
            s[key] = value
            with pytest.raises(ValueError):
                save()
            s.clear()
            s.update(original)
        assert read(home) == original
    for args in (RESUME, STATUS):
        for extra in ({"objective": "Replacement"}, {"project_ids": ["alpha"]}, {"profile": "other"}):
            with pytest.raises(ValueError), checkpoint(home, root, dict(args, **extra)):
                pass


@pytest.mark.parametrize(
    "change",
    [
        {"v": 2},
        {"v": True},
        {"job_id": "other"},
        {"root": "/wrong"},
        {"phase": "invalid"},
        {"round": 3},
        {"round": True},
        {"round": -1},
        {"objective": ""},
        {"project_ids": ["alpha", "alpha"]},
        {"usage": {"missing": -1}},
        {"usage": {"input_tokens": True}},
        {"usage": {"extra": 1}},
        {"profile": "other"},
        {"pending": [dict(T2, id="2")]},
        {"pending": [dict(T2, id=True)]},
        {"pending": [dict(T2, project_id="unlisted")]},
        {"pending": [dict(T2, prompt="")]},
        {"pending": [T1]},
        {"results": [dict(R1, round=1)]},
        {"results": [dict(R1, ok=1)]},
        {"results": [dict(R1, summary=[])]},
        {"results": [dict(R1, tests=["pytest"])]},
        {"results": [dict(R1, trace="unexpected")]},
    ],
)
def test_invalid_snapshots_are_never_overwritten(paths, change):
    home, root = paths
    with checkpoint(home, root, RUN):
        pass
    state = read(home)
    state.update(phase="work", pending=[T2], results=[R1])
    state.update(change)
    path = snapshot(home)
    path.write_text(json.dumps(state), encoding="utf-8")
    before = path.read_bytes()
    for args in (RESUME, STATUS):
        with pytest.raises(ValueError), checkpoint(home, root, args):
            pass
        assert path.read_bytes() == before


@pytest.mark.parametrize("raw", [b"{broken", b"null", b"[]", b"{}", b"\xff"])
def test_corrupt_json(paths, raw):
    home, root = paths
    with checkpoint(home, root, RUN):
        pass
    snapshot(home).write_bytes(raw)
    with pytest.raises(ValueError), checkpoint(home, root, RESUME):
        pass
    assert snapshot(home).read_bytes() == raw


def test_root_and_workspace_revalidation(paths, tmp_path):
    home, root = paths
    for invalid in (None, Path("."), tmp_path / "absent"):
        with pytest.raises(ValueError), checkpoint(home, invalid, RUN):
            pass
    with pytest.raises(ValueError), checkpoint(root / "alpha", root, RUN):
        pass
    assert not (root / "alpha" / "supervise").exists()
    with checkpoint(home, root, RUN):
        pass
    changed = tmp_path / "changed"
    for pid in RUN["project_ids"]:
        (changed / pid).mkdir(parents=True)
    with pytest.raises(ValueError), checkpoint(home, changed, RESUME):
        pass
    (root / "beta").rmdir()
    for args in (RESUME, dict(RUN, job_id="new")):
        with pytest.raises(ValueError), checkpoint(home, root, args):
            pass
    assert not (root / "beta").exists()


@pytest.mark.parametrize("escape", [False, True])
def test_workspace_symlink_rejected(paths, tmp_path, escape):
    home, root = paths
    with checkpoint(home, root, RUN):
        pass
    (root / "beta").rmdir()
    symlink(root / "beta", tmp_path if escape else root / "alpha")
    with pytest.raises(ValueError), checkpoint(home, root, RESUME):
        pass


@pytest.mark.parametrize("kind", ["directory", "snapshot", "lock"])
def test_storage_symlink_rejected(paths, tmp_path, kind):
    home, root = paths
    with checkpoint(home, root, RUN):
        pass
    path = snapshot(home)
    target = tmp_path / "outside"
    if kind == "directory":
        link = path.parent
        link.rename(target)
    elif kind == "snapshot":
        link = path
        link.rename(target)
    else:
        link = path.with_suffix(".lock")
        link.unlink(missing_ok=True)
        target.write_bytes(b"preserve")
    symlink(link, target)
    with pytest.raises(ValueError), checkpoint(home, root, RESUME):
        pass
    if kind == "lock":
        assert target.read_bytes() == b"preserve"
