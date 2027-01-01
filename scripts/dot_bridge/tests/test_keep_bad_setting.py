# SPDX-License-Identifier: 0BSD
"""A wrong keep_lead in config.toml must never cost a kept lease its renewals."""

import time
from collections import defaultdict
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_repair import running  # noqa: F401

from dot_bridge import compute_admission, compute_autostart, compute_draft, compute_top, events, runtime_env
from dot_bridge import compute_lifecycle as life
from dot_bridge import compute_maintenance as timer
from dot_bridge.env_access import Environments

# TOML literal and how the warning names it.
BAD = {
    "decimal": ('"5.5h"', "5.5h"),
    "whole-grant": ('"6h"', "6h"),
    "two-units": ('"5h30m"', "5h30m"),
    "five": ("5", "5"),
}


def write_setting(home, literal):
    (home / "config.toml").write_text(f"[dot_bridge.compute]\nkeep_lead = {literal}\n", encoding="utf-8")


@pytest.mark.parametrize("bad", BAD)
def test_every_kept_lease_is_renewed_over_seven_hours(tmp_path, monkeypatch, bad):
    write_setting(tmp_path, BAD[bad][0])
    hour, start = 3600, 1_800_000_000
    now = [start]
    mono = time.monotonic()
    pc = SimpleNamespace(time=lambda: now[0], monotonic=lambda: mono + now[0] - start)
    for module in (compute_draft, life, timer, events):
        monkeypatch.setattr(module, "time", pc)
    monkeypatch.setattr(runtime_env, "time", pc)
    runtime_env.note_clock_offset(0, "date_header")

    class Task:
        def __init__(self, *, target, args, **options):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

        def is_alive(self):
            return False

    monkeypatch.setattr(timer, "threading", SimpleNamespace(Thread=Task))
    monkeypatch.setattr(timer.Renewal, "start", timer.Renewal.run)
    monkeypatch.setattr(timer.Renewal, "join", lambda self: None)
    monkeypatch.setattr(timer, "_in_timer", True)
    grants = {f"env-{n:032x}": start + 6 * hour for n in range(3)}
    own = list(grants)[-1]
    rows = {
        w: dict(
            mode="draft",
            state="running",
            environment_id=w,
            create_at=start,
            compute=dict(
                schema=compute_draft.SCHEMA,
                admission="admitted",
                alias=f"unit-{n}",
                grant=grant,
                keep={"set_at": start, **({"lead_seconds": 5 * hour} if w == own else {})},
                ttl_seconds=hour,
            ),
        )
        for n, (w, grant) in enumerate(grants.items())
    }
    renewed = defaultdict(int)

    def resume(method, request, **options):
        worker = request["environment_id"]
        assert now[0] < grants[worker]
        grants[worker] = now[0] + 6 * hour
        renewed[worker] += 1
        runtime_env.note_clock_offset(0, "date_header")
        return {}

    manager = Environments(tmp_path, None, SimpleNamespace(unary=resume))
    monkeypatch.setattr(manager, "_read_lease_map", lambda: rows.copy())
    monkeypatch.setattr(manager, "record", lambda w: manager._validate_record(w, deepcopy(rows[w])))
    monkeypatch.setattr(manager, "records", lambda **options: rows.copy())
    monkeypatch.setattr(manager, "_save", lambda updated: rows.update(deepcopy(dict(updated))))
    monkeypatch.setattr(manager, "_check_lease", lambda *args, **options: None)
    for module in (life, compute_admission):
        monkeypatch.setattr(module, "local", lambda *args: None)
    monkeypatch.setattr(compute_admission, "authority_check", lambda *args: nullcontext())
    monkeypatch.setattr(life, "proof", lambda *args, **options: None)
    monkeypatch.setattr(life, "grant_deadline", lambda m, row: grants[row["environment_id"]])
    visits = timer.Visits(lambda: manager)
    lowest = dict.fromkeys(grants, 6 * hour)
    for elapsed in range(0, 7 * hour + 1, timer.PASS_S):
        now[0] = start + elapsed
        for worker, grant in grants.items():
            lowest[worker] = min(lowest[worker], grant - now[0])
        visits.look()
    for worker in grants:
        lead = 5 * hour if worker == own else life.KEEP_LEAD_S
        assert renewed[worker], (worker, lowest)
        assert lead - life.KEEP_QUEUE_S <= lowest[worker], (worker, lowest)


@pytest.mark.parametrize("bad", BAD)
def test_a_bad_setting_warns_and_takes_the_default(running, monkeypatch, bad):  # noqa: F811
    manager, (literal, shown) = running.m, BAD[bad]
    write_setting(manager.home, literal)
    monkeypatch.setattr(compute_top, "homes", lambda home: {home: "current"})
    report, code = life.keep(manager, HANDLE)
    assert code == 0, report
    assert life.keep_request()["until"] is None
    row = manager.record(HANDLE)
    status = life.projection(manager.home, HANDLE, row)
    monkeypatch.setattr(life, "_command", lambda *args: (dict(status), 0))
    top = compute_top.look(manager.home)
    assert [m["handle"] for m in top["machines"]] == [HANDLE] and not top["errors"]
    info = compute_autostart.timer_health(manager.home)
    texts = (
        life.command(manager, "status", HANDLE)[0]["warning"],
        compute_top.table(top),
        " ".join(info["setting_warnings"]),
    )
    for text in texts:
        for word in ("config.toml", "keep_lead", shown, "30m to 330m"):
            assert word in text, (word, text)
    assert life.renewal_due(row, 10_000 + life.KEEP_LEAD_S, 10_000, home=manager.home)


def test_a_bad_value_that_was_given_is_still_refused(running):  # noqa: F811
    write_setting(running.m.home, '"4h"')
    report, code = life.keep(running.m, HANDLE, renew_below="5h30m")
    assert code and "30m to 330m" in report["detail"]
