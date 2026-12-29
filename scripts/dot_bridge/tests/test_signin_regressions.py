# SPDX-License-Identifier: 0BSD
import json


from dot_bridge import cli, runtime_env


def test_local_doctor_reads_once(tmp_path, monkeypatch, capsys):
    from pathlib import Path

    reads = []
    real = Path.is_file

    def count(path):
        if path == tmp_path / "auth.json":
            reads.append(path)
        return real(path)

    monkeypatch.setattr(Path, "is_file", count)
    probes = []
    monkeypatch.setattr(runtime_env, "codex_candidates", lambda *a, **k: probes.append(1) or [])
    assert cli.main(["--codex-home", str(tmp_path), "doctor", "--local-only", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert "post-install" in report["auth"]["error"]
    assert len(reads) == len(probes) == 1


def test_local_scope_does_not_probe_for_login(tmp_path, monkeypatch):
    from dot_bridge import dot_limits

    def unexpected():
        raise AssertionError("discarded errors must not start a process")

    monkeypatch.setattr(runtime_env, "find_codex_binary", unexpected)
    assert dot_limits.scope(tmp_path) is None


def test_contract_stdout_is_a_report(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runtime_env, "find_codex_binary", lambda: None)
    assert cli.main(["--codex-home", str(tmp_path), "contract"]) == 1
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert report["next_command"] in err
