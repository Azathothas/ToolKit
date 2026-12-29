# SPDX-License-Identifier: 0BSD
from dot_bridge.cli import _build_parser


def test_implicit_and_explicit_start_targets():
    parse = _build_parser().parse_args
    for target in ([], ["target"]):
        job = parse(["compute", "job", "start", *target, "--name", "build", "--", "sh", "-e", "build.sh"])
        worker = parse(["machine", "run", *target, "review", "prompt.md"])
        assert job.lease == worker.name == next(iter(target), None)
        assert job.argv == ["sh", "-e", "build.sh"]
        assert worker.worker == "review"

    for tail in ([], ["-x"]):
        job = parse(["compute", "job", "start", "target", "printf", "--", *tail])
        assert job.lease == "target" and job.argv == ["printf", *tail]


def test_two_concurrent_placements_spread_jobs(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    from dot_bridge import work_placement as routing

    rows = {str(i): {"state": "running", "compute": {}} for i in range(2)}
    jobs = {key: [] for key in rows}
    manager = SimpleNamespace(home=tmp_path, records=lambda: rows)
    monkeypatch.setattr(routing.compute_job, "ask", lambda manager, key, verb: ({"jobs": jobs[key]}, 0))
    monkeypatch.setattr(routing.compute_machine, "condition", lambda row: "running")
    monkeypatch.setattr(routing, "other_build", lambda row: False)
    for row in rows.values():
        row["compute"]["class"] = "dot_draft"
    start = threading.Barrier(2)

    def submit(i):
        start.wait()
        with routing.placement(manager) as choice:
            jobs[choice["machine"]].append({"state": "running"})
            return choice["machine"]

    with ThreadPoolExecutor(2) as pool:
        assert set(pool.map(submit, range(2))) == set(rows)


def test_wait_for_job_returns_while_another_machine_is_blocked(monkeypatch):
    import threading
    from dot_bridge import machine_work

    release = threading.Event()

    def read(group):
        if group == ("job", "first"):
            assert release.wait(5)
        return [
            {
                "kind": "job",
                "machine": group[1],
                "name": "work",
                "state": "ended",
                "why": "exit 0",
                "last_line": "saved",
            }
        ]

    try:
        found, code = machine_work.wait({"job/first/work", "job/second/work"}, read, timeout=1)
        assert code == 0 and found["machine"] == "second"
        assert "saved" in machine_work.table([found])
    finally:
        release.set()


def test_batch_up_runs_setup_in_parallel_and_keeps_partial_results(tmp_path, monkeypatch, capsys):
    from conftest import write_auth_json

    write_auth_json(tmp_path)
    import json
    import threading
    from dot_bridge import cli, compute_admission, compute_job
    from dot_bridge.errors import ValidationError

    script = tmp_path / "setup.sh"
    script.write_bytes(b"echo ready\r\n")
    both = threading.Barrier(2)
    calls = []

    def launch(manager, args):
        both.wait(timeout=3)
        if args.lease_name == "second":
            raise ValidationError("fixture refusal")
        return {"state": "ready", "handle": args.lease_name}, 0

    def setup(manager, handle, filename, data, show):
        calls.append((handle, filename, data))
        return {"state": "ended", "exit_code": 0}

    monkeypatch.setattr(compute_admission, "launch", launch)
    monkeypatch.setattr(compute_job, "setup", setup)
    code = cli.main(
        ["--codex-home", str(tmp_path), "compute", "up", "first", "second", "--setup", str(script), "--json"]
    )
    assert code == 1
    result = json.loads(capsys.readouterr().out)
    assert [m["name"] for m in result["machines"]] == ["first", "second"]
    assert result["machines"][0]["setup"]["exit_code"] == 0
    assert "fixture refusal" in result["machines"][1]["detail"]
    assert calls == [("first", "setup.sh", b"echo ready\n")]
