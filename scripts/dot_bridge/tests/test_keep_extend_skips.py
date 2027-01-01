# SPDX-License-Identifier: 0BSD
"""`compute extend --all` leaves alone what is ending, and says about a dead lease that it skipped it."""

import json
import time

import pytest

from dot_bridge import cli
from dot_bridge import compute_lifecycle as life

HANDLE = "env-" + "0" * 32


def run(tmp_path, monkeypatch, capsys, answer, *, stop=False, grant=3600, words=("--json",), **fields):
    home = tmp_path / "first"
    path = home / ".dot_bridge/env/leases.json"
    path.parent.mkdir(parents=True)
    member = dict(schema=2, admission="admitted", grant=time.time() + grant, ttl_seconds=3600, alias="dev")
    member.update({"class": "dot_draft", "keep": {"set_at": 1}})
    row = dict(mode="draft", state="running", compute=member)
    for key, value in fields.items():
        (row if key == "release_pending" else member)[key] = value
    path.write_text(json.dumps({HANDLE: row}))
    if stop:
        (path.parent / (HANDLE + ".stop")).write_text("")
    (tmp_path / "cg_profiles.json").write_text(json.dumps({"profiles": {"first": {"codexHomeDir": str(home)}}}))
    calls = []

    def extend(manager, handle, ttl=None):
        calls.append(handle)
        return dict(answer), int(answer["reason"] != "lease_extended")

    monkeypatch.setattr(life, "compute_extend", extend)
    code = cli.main(["--codex-home", str(home), *words, "compute", "extend", "--all", "--to-most"])
    return code, calls, capsys.readouterr().out


EXTENDED = {"reason": "lease_extended"}


@pytest.mark.parametrize(
    "begun",
    [
        {"stop": True},
        {"release_pending": True},
        {"replacement_old": {"id": "r1"}},
        {"replacement_retire": "r1"},
    ],
    ids=["stop", "release", "old", "retire"],
)
def test_a_lease_whose_end_has_begun_is_left_alone(tmp_path, monkeypatch, capsys, begun):
    code, calls, out = run(tmp_path, monkeypatch, capsys, EXTENDED, **begun)
    (row,) = json.loads(out)["machines"]
    assert code == 0 and not calls
    assert row["skipped"] and row["exit_code"] == 0 and "has begun" in row["detail"]
