# SPDX-License-Identifier: 0BSD
import json
import time

import pytest

from dot_bridge import cli, compute_lifecycle as life, runtime_env


def test_extend_only_kept_leases_in_own_profiles(tmp_path, monkeypatch, capsys):
    runtime_env.note_clock_offset(0, "date_header")
    handles = [f"env-{i:032x}" for i in range(4)]
    profiles = {n: {"codexHomeDir": str(tmp_path / n)} for n in ("first", "second")}
    config = tmp_path / "cg_profiles.json"
    config.write_text(json.dumps({"profiles": profiles}))
    for n in profiles:
        home = tmp_path / n
        path = home / ".dot_bridge/env/leases.json"
        path.parent.mkdir(parents=True)
        records = {}
        for i, worker in enumerate(handles):
            member = dict(schema=2, admission="admitted", grant=time.time() + 3600, ttl_seconds=3600, alias=f"dev{i}")
            member.update(
                {"class": "dot_draft", "keep": [{"set_at": 1}, {"off": True}, {"until": 1}, {"set_at": 1}][i]}
            )
            records[worker] = dict(mode="draft", state="running", compute=member)
        path.write_text(json.dumps(records))
    calls, timers = [], []
    monkeypatch.setattr("dot_bridge.compute_maintenance.spawn", lambda home: timers.append(home.name) or object())

    def extend(manager, handle, ttl=None):
        assert manager.asb.auth.codex_home == manager.home
        calls.append((manager.home.name, handle))
        failed = manager.home.name == "first" and handle == handles[0]
        return dict(service_expires_at=life.utc(21600), reason="renewal_refused" if failed else "lease_extended"), int(
            failed
        )

    monkeypatch.setattr(life, "compute_extend", extend)
    rc = cli.main(["--codex-home", str(tmp_path / "first"), "--json", "compute", "extend", "--all", "--to-most"])
    report = json.loads(capsys.readouterr().out)
    assert rc == 1 and len(report["machines"]) == 4
    assert sorted(timers) == sorted(profiles)
    assert sorted(calls) == sorted((n, h) for n in profiles for h in handles[::3])
    assert sum(r["exit_code"] for r in report["machines"]) == 1


@pytest.mark.parametrize("words", [["--all", "--ttl", "1h"], ["dev", "--all", "--to-most"], ["--to-most"]])
def test_invalid_selection_is_refused_before_work(words, tmp_path, capsys):
    assert cli.main(["--codex-home", str(tmp_path), "--json", "compute", "extend", *words]) == 2
