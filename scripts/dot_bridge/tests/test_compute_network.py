# SPDX-License-Identifier: 0BSD
import json

import pytest

from test_compute_fleet import cloud  # noqa: F401

from dot_bridge import cli, compute_fleet_look as look


def test_measure_uses_the_selected_targets_on_the_machine(cloud, monkeypatch):  # noqa: F811
    name = cloud.lease("box")
    targets = ["https://example.org/", "https://example.net/"]
    args = cli._build_parser().parse_args(
        ["compute", "measure", name, "--json", *sum((["--probe-url", url] for url in targets), [])]
    )

    def execute(manager, row, argv, limit):
        assert json.loads(argv[-1]) == targets
        assert "http_connect" in argv[3]
        result = dict(
            rounds=[1, 1],
            cpus=1,
            boot="a",
            probes=[[10, [["503", 5100], ["204", 150]]], [2, [["curl_28", 6000], ["204", 130]]]],
        )
        return {"exit_code": 0, "stdout": json.dumps(result)}

    monkeypatch.setattr(look, "on_machine", execute)
    report, code = look.measure_command(cloud.manager, args)
    assert code == 0
    net = report["machines"][0]["network"]
    assert [net[k] for k in ("asked", "failed", "slow", "worst_ms")] == [4, 2, 2, 6000]
    assert net["codes"] == {"503": 1, "204": 2, "curl_28": 1}
    assert cloud.manager.record(name)["compute"]["speed"]["network"] == net


def test_timer_samples_on_existing_visit_and_skips_quiet_and_save(monkeypatch):
    import time
    from types import SimpleNamespace
    from dot_bridge import compute_machine, compute_maintenance
    from test_machine_report import SEEN

    calls = []

    def execute(env, argv, **kwargs):
        calls.append(argv)
        seen = {**SEEN, "probes": [[240, [["503", 5100], ["200", 15]]]]}
        return {"exit_code": 0, "stdout": json.dumps(seen)}

    manager = SimpleNamespace(service=SimpleNamespace(execute=execute))
    row = {"compute": {}, "environment_id": "env"}
    monkeypatch.setattr(compute_maintenance, "_in_timer", True)
    facts = compute_machine.look(manager, row)
    assert len(calls) == 1 and "http_connect" in calls[0][3]
    assert len(facts["network_rounds"]) == 1
    row["compute"]["quiet_until"] = time.time() + 60
    assert compute_machine.look(manager, row) == {"probe_quiet": True}
    assert len(calls) == 1
    row["compute"]["quiet_until"] = 0
    compute_machine.look(manager, row, read_only=True)
    assert len(calls) == 2 and "http_connect" not in calls[-1][3]


def test_history_merges_concurrent_rounds_and_expires_old_evidence():
    from dot_bridge import compute_network, compute_record
    import time

    now = time.time()

    def one(at):
        return {"at": at, "boot": "a", "targets": {"x": ["200", 1]}}

    old, first, second = (one(now - age) for age in (86401, 20, 10))
    row = compute_record.LeaseRow({"compute": {"network_history": [old]}})
    compute_network.remember(row["compute"], [first], "a", now)
    assert compute_record.reconcile(row, {"compute": {"network_history": [old, second]}})
    assert row["compute"]["network_history"] == [first, second]


def test_remote_visit_collects_last_probe_without_waiting_for_the_next(tmp_path):
    import os
    import subprocess
    import sys
    import time
    import pytest
    from dot_bridge import compute_network as network

    if sys.platform != "linux":
        pytest.skip("lease-side program")
    curl = tmp_path / "curl"
    curl.write_text('#!/bin/sh\nwhile [ ! -f "$HOME/allow" ]; do sleep 0.05; done\nprintf "000 503 0.05"\n')
    curl.chmod(0o755)
    source = (
        network.PROBE.replace("index * spacing", "index * 0.01")
        # This is the idle-lease case. The busy fixture supplies its own cgroup samples.
        + "\ndef cpu_snapshot(): return time.monotonic(), 0.0, 1\n"
        + network.TIMER_PROBE
        + "\nprint(json.dumps(previous_probes))"
    )

    def visit():
        return json.loads(
            subprocess.check_output(
                [sys.executable, "-IB", "-c", source, json.dumps(network.DEFAULT)],
                env={"HOME": str(tmp_path), "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]},
                timeout=3,
            )
        )

    try:
        assert visit() == []
        assert visit() == []  # Probes still running; a second visitor does not launch more.
    finally:
        (tmp_path / "allow").touch()
    deadline = time.monotonic() + 12
    while not (answer := visit()) and time.monotonic() < deadline:
        time.sleep(0.05)
    import fcntl

    with (tmp_path / ".cache/dot-bridge/network-probe").open() as pending:
        fcntl.flock(pending, fcntl.LOCK_EX)  # Wait until the completed guest batch is readable.
    assert sum(len(row[1]) for row in answer) == 60
    assert all([code for code, _ in row[1]] == ["503", "503"] for row in answer)


def member(samples, boot="a"):
    return {
        "machine": {"boot": boot},
        "network_history": [
            {"at": at, "boot": "a", "targets": {str(i): [str(code), 10] for i, code in enumerate(codes)}}
            for at, codes in samples
        ],
    }


def test_verdict_requires_separate_times_and_contemporaneous_controls():
    from dot_bridge import compute_fitness as fitness

    def decide(subject, peers, at):
        return fitness.compare_history(
            subject, fitness.recent(subject, at), [fitness.recent(p, at) for p in peers], at
        )[0]

    rows = [(100, [503, 503]), (107, [503, 200]), (114, [503, 200])]
    bad = member(rows)
    good = member([(at, [200, 200]) for at, _ in rows])
    assert decide(bad, [good, good], 120)["since"] == 100
    assert decide(member(rows[:1]), [good, good], 120) is None
    assert decide(bad, [bad], 120) is None  # global failures on target 0
    assert decide(bad, [good, good], 1200) is None
    assert decide(member(rows, boot="b"), [good, good], 120) is None
    assert decide(member([(100, [503, 200]), (107, [200, 503]), (114, [503, 200])]), [], 120) is None


def test_verdict_combines_cpu_comparison_with_network_and_expires_evidence():
    from dot_bridge import compute_fitness as fitness

    m = member([])
    m["speed"] = {"seconds": 5, "ratio": 2.1, "boot": "a", "at": 80}
    m["network_fault"] = {"since": 100, "until": 130, "failed": 3, "asked": 6, "boot": "a"}
    assert set(fitness.verdict(m, 120)["causes"]) == {"slow", "network"}
    assert set(fitness.verdict(m, 140)["causes"]) == {"slow"}
    m["machine"] = {"boot": "b", "at": 180}
    assert fitness.verdict(m, 200) is None


def test_detection_simulation():
    """Each visit launches two rounds seven seconds apart; their result arrives on the next four-minute visit."""
    import random
    from dot_bridge.compute_fitness import compare_history, WINDOW
    from dot_bridge.compute_network import remember

    rng = random.Random(2215)
    good, bad = ["200", 90], ["503", 5100]

    def visit(stamp, p, rows, witnesses, lease):
        for at in (stamp, stamp + 7):
            rows.append(
                {"at": at, "boot": "a", "targets": {key: bad if rng.random() < p else good for key in ("a", "b")}}
            )
            witnesses.append({"at": at, "boot": "b", "targets": {"a": good, "b": good}})
        now = stamp + 240
        rows[:] = [row for row in rows if now - row["at"] < WINDOW]
        witnesses[:] = [row for row in witnesses if now - row["at"] < WINDOW]
        remember(lease, rows[-2:], "a", now)
        fault, evidence = compare_history(lease, rows, [witnesses, witnesses], now)
        lease["network_evidence"] = evidence
        return fault

    alarms = 0
    months = 36
    rows, witnesses, active = [], [], False
    lease = {"machine": {"boot": "a"}}
    for tick in range(months * 30 * 24 * 15):
        fault = bool(visit(tick * 240, 1 - 0.05 ** (1 / 2700), rows, witnesses, lease))
        alarms += fault and not active
        active = fault
    detected = []
    for _ in range(2000):
        phase = rng.randrange(240)
        rows, witnesses, lease = [], [], {"machine": {"boot": "a"}}
        for stamp in range(phase, 900 - 239, 240):
            if visit(stamp, 2 / 3 if stamp < 600 else 1 / 60, rows, witnesses, lease):
                detected.append(stamp + 240)
                break
    print(
        "2000 incidents:", len(detected), "detected within 15 min; median seconds", sorted(detected)[len(detected) // 2]
    )
    print(months, "healthy machine-months:", alarms, "false alarm transitions")
    assert len(detected) >= 1950 and alarms < months


@pytest.mark.parametrize("offered", [True, False])
def test_status_list_top_check_doctor_and_event_share_the_verdict(cloud, monkeypatch, capsys, offered):  # noqa: F811
    import time
    from dot_bridge import compute_autostart, compute_lifecycle, compute_machine, compute_top, events, mcp_compute

    from dot_bridge import compute_replace_gate

    monkeypatch.setattr(compute_replace_gate, "OFFERED", offered)
    name = cloud.lease("box")
    now = time.time()
    record = cloud.manager.record(name)
    record["create_at"] = now
    cloud.manager._store(name, record)

    def mark(member):
        member["speed"] = {"at": now, "boot": "a", "seconds": 4.5, "ratio": 2.0}

    look.change(cloud.manager, name, mark)
    lease = compute_lifecycle.projection(cloud.home, name, cloud.manager.record(name))
    assert lease["unfit"]["causes"]["slow"]["seconds"] == 4.5
    assert "slow" in compute_machine.lease_row({"name": name, "compute": lease, "state": "running"})
    assert mcp_compute.compact(lease, 0, http=True)["unfit"]["since"] == now
    row = compute_top.machine(cloud.home, "test", name, cloud.manager.record(name), now)
    assert row["unfit"] == lease["unfit"] and "slow" in compute_top.cells(row)
    monkeypatch.setattr(compute_autostart, "leases", lambda home: cloud.manager.records())
    for text in (compute_autostart.timer_health(cloud.home)["unfit"][0], lease["warning"]):
        if offered:
            assert "dot_bridge compute replace box" in text and "compute down" not in text
        else:
            assert "compute down box" in text and "compute replace" not in text
    args = cli._build_parser().parse_args(["compute", "check", "box", "--json"])
    report, code = look.check_command(cloud.manager, args)
    assert code == 1 and report["machines"][0]["unfit"] == lease["unfit"]
    args = ["events", "--codex-home", str(cloud.home), "--json"]
    events._flush(1)
    assert cli.main(args) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    [alarm] = [r for r in rows if r["kind"] == "machine.unfit"]
    assert alarm["slow"] == {"since": now, "at": now, "ratio": 2.0, "seconds": 4.5}
    assert alarm["next_argv"][-2:] == ["replace" if offered else "status", name]
    cli._build_parser().parse_args(alarm["next_argv"][1:])
    assert "machine.unfit" not in [r["kind"] for r in events.read(cloud.home, None)]  # Legacy journal
    look.change(cloud.manager, name, lambda m: m.update(test_field=1))
    assert cli.main([*args, "--since", alarm["cursor"]]) == 0
    assert "machine.unfit" not in capsys.readouterr().out


def test_fleet_leaves_out_the_fast_candidate_with_repeated_proxy_failures(cloud, monkeypatch):  # noqa: F811
    from dot_bridge import compute_fleet

    original = look.on_machine

    def execute(manager, row, argv, limit):
        reply = original(manager, row, argv, limit)
        speed = json.loads(reply["stdout"])
        # The good answers fall in the middle of each failed request, so a delay between the threads changes nothing.
        bad = row["compute"]["alias"] == "batch-1"
        speed["probes"] = [
            [age, [["503", 5000] if bad else ["200", 40]] * 2] for age in ((16, 9, 2) if bad else (14, 7, 0))
        ]
        return {**reply, "stdout": json.dumps(speed)}

    monkeypatch.setattr(look, "on_machine", execute)
    cloud.seconds = {"batch-1": 0.1, "batch-2": 1.0, "batch-3": 1.1}
    report, code = cloud.up("batch", "--count", "1", "--over", "3")
    assert code == 0 and report["given_out"] == ["batch-2"]
    skipped = next(m for m in report["machines"] if m["name"] == "batch-1")
    assert skipped["unfit"]["causes"]["network"]["failed"] == 6
    assert "6 failed" in skipped["detail"] and "batch-1" in compute_fleet.table(report)
    assert cloud.checked == ["batch-2"] and sorted(cloud.ended) == ["batch-1", "batch-3"]


def test_guest_probe_cache_keeps_only_endpoint_digests(tmp_path):
    import os
    import subprocess
    import sys

    import pytest
    from dot_bridge import compute_network as network

    if sys.platform != "linux":
        pytest.skip("lease-side cache")
    import fcntl

    urls = ["https://example.invalid/private-object-marker"]
    source = (
        network.PROBE
        + '\ndef probe_rounds(urls, count): return [(time.monotonic(), [["204", 5]])]\n'
        + network.TIMER_PROBE
        + "\nprint(json.dumps(previous_probes))"
    )
    cache = tmp_path / ".cache/dot-bridge/network-probe"

    def visit():
        answer = subprocess.check_output(
            [sys.executable, "-IB", "-c", source, json.dumps(urls)],
            env={**os.environ, "HOME": str(tmp_path)},
            timeout=3,
        )
        with cache.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        return json.loads(answer)

    assert visit() == []
    assert urls[0] not in cache.read_text()
    assert visit()[0][1] == [["204", 5]]


def test_measure_table_explains_the_network_verdict_and_next_command(cloud, monkeypatch):  # noqa: F811
    names = ["subject", "peer-a", "peer-b"]
    for name in names:
        cloud.lease(name)
    original = look.on_machine

    def execute(manager, row, argv, limit):
        reply = original(manager, row, argv, limit)
        speed = json.loads(reply["stdout"])
        bad = row["compute"]["alias"] == "subject"
        speed["probes"] = [
            [age, [["503", 5000] if bad else ["204", 50]] * 2] for age in ((16, 9, 2) if bad else (14, 7, 0))
        ]
        return {**reply, "stdout": json.dumps(speed)}

    monkeypatch.setattr(look, "on_machine", execute)
    args = cli._build_parser().parse_args(["compute", "measure", *names])
    table, code = look.measure_command(cloud.manager, args)
    assert code == 0 and "Unfit since" in table
    assert "healthy controls" in table and "compute check subject" in table
    from dot_bridge import events

    [alarm] = [row for row in events.read(cloud.home, None, fitness=True) if row["kind"] == "machine.unfit"]
    assert alarm["network"]["failed"] == alarm["network"]["asked"] == 6
    assert alarm["network"]["since"] < alarm["at"]
    assert "boot" not in alarm["network"]


def test_delayed_measure_reply_cannot_corroborate_an_old_outage(cloud, monkeypatch):  # noqa: F811
    from types import SimpleNamespace
    from dot_bridge import compute_fitness

    keys = [cloud.lease(n) for n in ("subject", "peer-a", "peer-b")]
    clock = SimpleNamespace(wall=90000)
    clock.time = clock.monotonic = lambda: clock.wall
    monkeypatch.setattr(look, "time", clock)

    def execute(manager, row, argv, limit):
        bad = row["compute"]["alias"] == "subject"
        if bad:
            clock.wall += 60
        value = ["503", 5000] if bad else ["200", 50]
        speed = dict(
            boot="b", rounds=[1, 1], cpus=1, probes=[[a, [value, value]] for a in (16, 9, 2)], probe_elapsed=19
        )
        return {"exit_code": 0, "stdout": json.dumps(speed)}

    monkeypatch.setattr(look, "on_machine", execute)
    for key in keys:
        look.measure(cloud.manager, key)
    found = compute_fitness.assess(cloud.manager, cloud.manager.records(), now=clock.wall)
    assert found[keys[0]] is None


def test_timer_reply_delay_keeps_counts_without_supplying_a_time_control(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_fitness, compute_machine, compute_maintenance
    from test_machine_report import SEEN

    clock = SimpleNamespace(wall=90000)
    clock.time = clock.monotonic = lambda: clock.wall
    monkeypatch.setattr(compute_machine, "time", clock)
    monkeypatch.setattr(compute_maintenance, "_in_timer", True)

    def execute(env, argv, **options):
        clock.wall += 65
        seen = {**SEEN, "probes": [[7, [["503", 5000], ["200", 50]]]]}
        return {"exit_code": 0, "stdout": json.dumps(seen)}

    manager = SimpleNamespace(service=SimpleNamespace(execute=execute))
    facts = compute_machine.look(manager, {"compute": {}, "environment_id": "env"})
    [row] = facts["network_rounds"]
    target = next(iter(row["targets"]))
    peer = {"at": row["at"], "targets": {target: ["200", 50]}}
    assert not compute_fitness.controls(target, row, [[peer], [peer]])[0]


def test_custom_endpoint_transport_errors_keep_retry_type_and_hide_the_address(cloud, monkeypatch):  # noqa: F811
    from dot_bridge import compute_repeat

    handle = cloud.lease("sample")
    marker = "fixture-private-object"
    url = look.network.DEFAULT[0] + marker
    for flag in ("--probe-url", "--download-url"):
        attempts, notices = [], []

        def fail(*args):
            attempts.append(1)
            raise ConnectionError("transport lost for " + url)

        monkeypatch.setattr(look, "on_machine", fail)
        monkeypatch.setattr(compute_repeat, "WAITS", (0,))
        args = cli._build_parser().parse_args(["compute", "measure", handle, flag, url, "--json"])
        with compute_repeat.telling(notices.append):
            report, code = look.measure_command(cloud.manager, args)
        assert code == 1 and report["machines"][0]["reason"] == "ConnectionError"
        assert len(attempts) == 2 and len(notices) == 1
        assert marker not in json.dumps([report, notices])


def test_event_check_still_identifies_the_same_lease_after_alias_reuse(cloud, capsys):  # noqa: F811
    import time
    from dot_bridge import events
    from dot_bridge.compute_session import resolve_handle

    first = cloud.lease("sample")
    look.change(cloud.manager, first, lambda m: m.update(speed=dict(at=time.time(), boot="b", seconds=5, ratio=2)))
    look.change(cloud.manager, first, lambda m: m.update(alias="renamed"))
    cloud.lease("sample")
    events._flush(1)
    assert cli.main(["events", "--codex-home", str(cloud.home), "--json"]) == 0
    [alarm] = [
        row for line in capsys.readouterr().out.splitlines() if (row := json.loads(line))["kind"] == "machine.unfit"
    ]
    assert alarm["subject"] == "sample"
    assert resolve_handle(cloud.manager, alarm["next_argv"][-1]) == first


def test_staggered_fast_proxy_errors_exclude_the_candidate(cloud, monkeypatch):  # noqa: F811
    original = look.on_machine

    def execute(manager, row, argv, limit):
        reply = original(manager, row, argv, limit)
        speed = json.loads(reply["stdout"])
        bad = row["compute"]["alias"] == "batch-1"
        speed["probes"] = [[age, [["401" if bad else "204", 1]] * 2] for age in ((16, 9, 2) if bad else (14, 7, 0))]
        return {**reply, "stdout": json.dumps(speed)}

    monkeypatch.setattr(look, "on_machine", execute)
    cloud.seconds = {"batch-1": 0.1, "batch-2": 1.0, "batch-3": 1.1}
    report, code = cloud.up("batch", "--count", "1", "--over", "3")
    assert code == 0 and report["given_out"] == ["batch-2"]
    assert report["machines"][0]["unfit"]["causes"]["network"]["failed"] >= 2


def test_seeded_fast_failure_selection_uses_the_measurement_budget(tmp_path, monkeypatch):
    import random
    from types import SimpleNamespace
    from dot_bridge import (
        compute_draft,
        compute_fitness as fitness,
        compute_network as net,
        compute_network_trials as trials,
    )

    # Obtain the actual guest schedule without sleeping or making requests.
    env = {}
    exec(net.PROBE, env)
    stamp = 1000.0

    def wait(until):
        nonlocal stamp
        stamp = max(stamp, until)
        return True

    env.update(
        time=SimpleNamespace(monotonic=lambda: stamp),
        probe_wait=wait,
        cpu_snapshot=lambda: None,
        probe_one=lambda *args: ["204", 1],
        probe_quiet=lambda: False,
        fetch_download=lambda url: None,
        sys=SimpleNamespace(argv=["", "", json.dumps(net.DEFAULT)]),
    )
    exec(look.SPEED[look.SPEED.index("MEASURE_REQUESTS =") :].partition("import hashlib,json")[0], env)
    times = [t for t, *_ in env["probe_rows"]]
    targets = [net.target_id(url) for url in net.DEFAULT]

    def rounds(rng, rate):
        phase = rng.uniform(0, 6)
        return [
            dict(
                at=t + phase,
                timing_error_s=0.25,
                targets={k: ["503" if rng.random() < rate else "204", 1] for k in targets},
            )
            for t in times
        ]

    manager = SimpleNamespace(home=tmp_path)

    def change(manager, key, edit, **options):
        edit(records[key]["compute"])
        return records[key]

    monkeypatch.setattr(fitness, "change", change)
    found = {0: [0, 0], 1000: [0, 0]}
    for seed in range(200):
        rng = random.Random(seed + 94)
        peers = [rounds(rng, trials.HEALTHY) for _ in range(2)]
        for i, rate in enumerate((0.1, trials.HEALTHY)):
            subject = rounds(rng, rate)
            for admitted, counts in found.items():
                records, measured = {}, {}
                for key, rows in enumerate([subject, *peers]):
                    speed = dict(at=1100, boot="b", seconds=1.0, network=net.summary(rows))
                    member = dict(speed=speed, admitted_at=admitted, schema=compute_draft.SCHEMA)
                    net.remember(member, rows, "b", 1100)
                    records[key] = dict(state="running", compute=member)
                    measured[key] = speed
                counts[i] += bool(fitness.assess(manager, records, measured=measured, now=1100)[0])
    print("200 candidates per rate; exclusions for settled and newly admitted leases:", found)
    for bad, healthy in found.values():
        assert bad >= 190 and healthy < 2


def test_account_wide_proxy_refusals_leave_all_candidates_eligible(cloud):  # noqa: F811
    from dot_bridge import compute_fitness as fitness

    # Other accounts are numerous enough to outvote the affected account.
    keys = [cloud.lease("sample-" + str(i)) for i in range(16)]
    records = cloud.manager.records()
    for i, key in enumerate(keys):
        records[key]["account"] = "group-a" if i < 6 else "group-b"
        rows = [
            {"at": 1000 + j + i / 20, "targets": {"a": ["401" if i < 6 and j % 3 == 0 else "204", 2]}}
            for j in range(60)
        ]
        speed = {"boot": "b", "at": 1070, "network": {"rounds": rows}}

        def save(member):
            member["speed"] = speed
            look.network.remember(member, rows, "b", 1070)

        records[key]["compute"] = look.change(cloud.manager, key, save)["compute"]
    assert not any(fitness.assess(cloud.manager, records, now=1070).values())


def test_repeated_measurements_keep_their_evidence_across_calls(cloud):  # noqa: F811
    from dot_bridge import compute_fitness as fitness, compute_network as network

    handles = [cloud.lease(n) for n in ("subject", "first-peer", "second-peer")]
    for visit in range(5):
        start = 10000 + 200 * visit
        for i, key in enumerate(handles):
            rows = [
                dict(at=start + j + i / 4, targets={"target": ["503" if i == 0 and j in (10, 30, 55) else "200", 2]})
                for j in range(80)
            ]

            def save(member):
                member["speed"] = {"at": start + 90, "boot": "b", "network": network.summary(rows)}
                network.remember(member, rows, "b", start + 90)

            look.change(cloud.manager, key, save)
        found = fitness.assess(cloud.manager, cloud.manager.records(), now=start + 90)
    assert found[handles[0]]["causes"]["network"]["failed"] >= 9
    assert not any(found[k] for k in handles[1:])


def test_shared_fast_failures_in_different_rounds_do_not_single_out_a_lease(cloud):  # noqa: F811
    from dot_bridge import compute_fitness as fitness, compute_network as network

    handles = [cloud.lease(name) for name in ("first", "second", "third")]
    for i, handle in enumerate(handles):
        rows = [dict(at=1000 + j + i / 4, targets={"a": ["503" if j % 8 == 2 * i else "200", 1]}) for j in range(80)]

        def save(member):
            member["speed"] = {"at": 1090, "boot": "b", "network": network.summary(rows)}
            network.remember(member, rows, "b", 1090)

        look.change(cloud.manager, handle, save)
    assert not any(fitness.assess(cloud.manager, cloud.manager.records(), now=1090).values())
