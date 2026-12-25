# SPDX-License-Identifier: 0BSD
"""Two builds of one version can hold different code. `--version` and doctor name the commit."""

import json
import subprocess

import pytest

from dot_bridge import __version__, build_info, distribution
from dot_bridge.cli import main

COMMIT = "b7ed1382" * 5


@pytest.fixture
def tool(monkeypatch, tmp_path):
    """An installed package. The test fills in where it came from."""
    monkeypatch.setattr(distribution, "resource", lambda name: tmp_path / name)

    monkeypatch.setattr(distribution, "CHECKOUT", {})

    def install(direct):
        monkeypatch.setattr(distribution.DIST, "read_text", lambda _: json.dumps(direct))

    install({"url": tmp_path.as_uri(), "dir_info": {}})
    return install


@pytest.mark.parametrize("source", ["git", "build"])
def test_version_names_the_commit(tool, tmp_path, capsys, source):
    if source == "git":
        tool({"url": "https://example.org/x", "vcs_info": {"requested_revision": "main", "commit_id": COMMIT}})
    else:
        (tmp_path / "build.json").write_text(json.dumps({"commit": COMMIT}))
    assert main(["--version"]) == 0
    assert capsys.readouterr().out.startswith(f"{__version__} (commit {COMMIT[:12]}, tool, ")
    assert main(["version", "--json"]) == 0
    row = json.loads(capsys.readouterr().out)
    assert (row["version"], row["commit"]) == (__version__, COMMIT)


@pytest.mark.parametrize("commit", [COMMIT, None])
def test_doctor_names_the_commit(tmp_path, capsys, monkeypatch, commit):
    monkeypatch.setattr(distribution, "source_commit", lambda *_: commit)
    main(["--codex-home", str(tmp_path), "doctor", "--local-only", "--json"])
    row = json.loads(capsys.readouterr().out)
    assert (row["version"], row.get("commit")) == (__version__, commit)


def test_release_shows_only_its_version(tool, capsys):
    tag = f"dot-bridge-v{__version__}"
    tool({"url": "https://example.org/x", "vcs_info": {"requested_revision": tag, "commit_id": COMMIT}})
    assert main(["--version"]) == 0
    assert capsys.readouterr().out == f"{__version__} (tool, {tag})\n"


def test_source_folder(tmp_path):
    def git(*args):
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "core.hooksPath=none"]
        subprocess.run(["git", "-C", str(tmp_path), *identity, *args], check=True, capture_output=True)

    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text("")
    git("init", "-q")
    assert build_info.source_commit(project, "1.0.0") is None  # A copy inside another repository.
    git("add", ".")
    git("commit", "-qm", "x")
    commit = build_info.source_commit(project, "1.0.0")
    assert len(commit) == 40
    git("tag", "-a", "dot-bridge-v1.0.0", "-m", "x")
    assert build_info.source_commit(project, "1.0.0") is None
    assert build_info.source_commit(project, "1.0.1") == commit
    (project / "pyproject.toml").write_text("changed")
    assert build_info.source_commit(project, "1.0.0") == commit + "+changes"
