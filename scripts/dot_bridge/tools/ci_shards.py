# SPDX-License-Identifier: 0BSD
"""Run the tests in shards of about the same length. One command for each step of the workflow:

    python tools/ci_shards.py list --shard 1 --of 4
    python tools/ci_shards.py run --shard 1 --of 4 --out DIR
    python tools/ci_shards.py report DIR ubuntu:6 windows:6

`run` takes the Python of the environment that has pytest. The seconds of each file are in ci_seconds_linux.txt and
ci_seconds_windows.txt; a file without a line counts 3 s. Each run writes times.txt in the same form.
"""

import argparse
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1]
NEW_FILE_SECONDS = 3.0
# For the first pass and the second one together. The job has 45 minutes, and the rest is for the setup and the upload.
BUDGET_S = 2400
RERUN_FLOOR_S = 60
INTERRUPT_S = 30
WINDOWS = os.name == "nt"
SYSTEM = "windows" if WINDOWS else "ubuntu"


def seconds(windows: bool = WINDOWS) -> dict[str, float]:
    """The kept seconds of each file. On Windows its own times win over the Linux ones."""
    known: dict[str, float] = {}
    for name in ("linux", "windows") if windows else ("linux",):
        for line in (PACKAGE / f"tools/ci_seconds_{name}.txt").read_text(encoding="utf8").splitlines():
            if line.strip():
                file, value = line.split()
                known[file] = float(value)
    return known


def split(files: list[str], known: dict[str, float], of: int) -> list[list[str]]:
    """Longest file first, each to the shard that is shortest so far. The same input gives the same shards."""
    cost = {file: known.get(file, NEW_FILE_SECONDS) for file in files}
    sums, shards = [0.0] * of, [[] for _ in range(of)]
    for file in sorted(files, key=lambda file: (-cost[file], file)):
        index = sums.index(min(sums))
        sums[index] += cost[file]
        shards[index].append(file)
    return shards


def test_files() -> list[str]:
    return sorted(f"tests/{path.name}" for path in (PACKAGE / "tests").glob("test_*.py"))


def environment(folder: Path) -> dict[str, str]:
    """The environment of one pass: its own homes, and on Linux nothing else of the runner."""
    home = folder / "h"
    temporary = folder / "t"
    home.mkdir(parents=True, exist_ok=True)
    temporary.mkdir(exist_ok=True)
    if WINDOWS:
        kept = {
            k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "RUNNER_", "ACTIONS_")) and k != "CI"
        }
        return {**kept, "CODEX_HOME": str(home)}
    user = os.environ.get("USER") or "runner"
    env = {"HOME": str(home), "TMPDIR": str(temporary), "LANG": "C.UTF-8", "USER": user, "LOGNAME": user}
    env["SHELL"] = "/bin/bash"
    env["PATH"] = os.environ["PATH"]
    env.update({k: v for k, v in os.environ.items() if k.startswith(("UV_", "DOT_BRIDGE_TEST_"))})
    return env


def end_tree(process: subprocess.Popen) -> None:
    if WINDOWS:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False)
    else:
        with contextlib.suppress(ProcessLookupError):  # An interrupted pytest has ended by itself, with its group.
            os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def stop(process: subprocess.Popen) -> None:
    """A pass over its limit. On Linux pytest is interrupted first, so that it still writes its report."""
    if not WINDOWS:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGINT)
        try:
            process.wait(timeout=INTERRUPT_S)
        except subprocess.TimeoutExpired:
            pass
    end_tree(process)


def failing(text: str) -> list[str]:
    """The ids in the log: the lines of `-v`, which a killed run has too, and the lines of the summary."""
    found = re.findall(r"^(tests/\S+?::\S+?(?:\[.*?\])?) (?:FAILED|ERROR) ", text, re.MULTILINE)
    found += re.findall(r"^(?:FAILED|ERROR) (tests/\S+?(?:\[.*?\])?)(?: - .*)?\r?$", text, re.MULTILINE)
    return list(dict.fromkeys(found))


def one_pass(name: str, selected: list[str], out: Path, work: Path, limit: float) -> dict:
    """One pytest over `selected`. Gives the counts, the failing ids, the seconds of each file and what broke."""
    report, log = out / f"{name}.xml", out / f"{name}.log"
    argv = [sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-rfE", f"--junitxml={report}"]
    argv += ["-o", "addopts=", "-v"]  # One line for each test: the log of a killed run says how far it came.
    argv += ["-o", "junit_family=xunit1"]
    if WINDOWS:  # A short folder, because of the limit of path lengths.
        argv += ["--basetemp", str(work / name / "b")]
    env = environment(work / name)
    with log.open("wb") as sink:
        process = subprocess.Popen(
            [*argv, *selected],
            cwd=PACKAGE,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=sink,
            start_new_session=not WINDOWS,
        )
        try:
            code = process.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            stop(process)
            code = None
    text = log.read_text(encoding="utf8", errors="replace")
    sys.stdout.buffer.write(text.encode("utf8", errors="replace"))
    sys.stdout.flush()
    result = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0, "failed": [], "times": {}, "broken": ""}
    result["failed"] = failing(text)
    try:
        root = ET.parse(report).getroot()
        for suite in root.iter("testsuite"):
            for key in ("tests", "failures", "errors", "skipped"):
                result[key] += int(suite.get(key, 0))
        for case in root.iter("testcase"):
            if file := case.get("file"):
                file = file.replace("\\", "/")
                result["times"][file] = result["times"].get(file, 0.0) + float(case.get("time", 0))
    except (OSError, ET.ParseError):
        result["broken"] = "wrote no junit report"
    if code is None:
        result["broken"] = f"did not end within {limit:.0f} s"
    elif not result["tests"]:
        result["broken"] = result["broken"] or f"ran no test (exit {code})"
    elif code and not result["failed"]:
        result["broken"] = result["broken"] or f"exit {code} without a failing test"
    return result


def run(shard: int, of: int, out: Path, work: Path | None = None, budget: float = BUDGET_S) -> int:
    started = time.monotonic()
    if not WINDOWS:
        # A shell's background job ignores Ctrl+C, and each child takes that over. The tests send it.
        signal.signal(signal.SIGINT, signal.default_int_handler)
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    work = (work or Path(PACKAGE.anchor if WINDOWS else "/tmp") / "dbt").resolve() / str(shard)
    files = split(test_files(), seconds(), of)[shard - 1]
    first = one_pass("first", files, out, work, budget)
    alone = None
    if first["failed"]:
        print(f"-- second run of {len(first['failed'])} failing test(s) alone", flush=True)
        left = max(RERUN_FLOOR_S, budget - (time.monotonic() - started))
        alone = one_pass("alone", first["failed"], out, work, left)
    red = bool(first["failed"] or first["broken"] or first["failures"] or first["errors"])
    again = [] if alone is None else alone["failed"] if not alone["broken"] else first["failed"]
    summary = {
        "system": SYSTEM,
        "shard": shard,
        "of": of,
        "status": "red" if red else "green",
        "files": len(files),
        **{key: first[key] for key in ("tests", "failures", "errors", "skipped", "broken")},
        "green_alone": [name for name in first["failed"] if name not in again],
        "red_alone": [name for name in first["failed"] if name in again],
        "seconds": round(time.monotonic() - started),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf8")
    lines = "".join(f"{file} {value:.1f}\n" for file, value in sorted(first["times"].items()))
    (out / "times.txt").write_text(lines, encoding="utf8")
    for line in told(summary):
        print(line)
    return 1 if red else 0


def told(summary: dict) -> list[str]:
    name = f"{summary['system']} {summary['shard']}/{summary['of']}"
    lines = [
        f"{name}: {summary['status']}, {summary['files']} files, {summary['tests']} tests, "
        f"{summary['failures']} failed, {summary['errors']} errors, "
        f"{summary['skipped']} skipped, {summary['seconds']} s"
    ]
    if summary["broken"]:
        lines.append(f"{name}: the run {summary['broken']}")
    lines += [f"{name}: failed in the run, green alone: {test}" for test in summary["green_alone"]]
    lines += [f"{name}: failed in the run and alone: {test}" for test in summary["red_alone"]]
    return lines


def report(folder: Path, expected: list[str]) -> int:
    """Red when a shard is red or did not report."""
    found = {}
    for path in folder.rglob("summary.json"):
        summary = json.loads(path.read_text(encoding="utf8"))
        found[summary["system"], summary["shard"], summary["of"]] = summary
    lines, bad = [], not expected
    for entry in expected:
        system, of = entry.split(":")
        for shard in range(1, int(of) + 1):
            if summary := found.get((system, shard, int(of))):
                lines += told(summary)
                bad = bad or summary["status"] != "green"
            else:
                lines.append(f"{system} {shard}/{of}: did not report")
                bad = True
    lines.append(f"RESULT {'NOT GREEN' if bad else 'GREEN'}")
    text = "\n".join(lines) + "\n"
    print(text, end="")
    if page := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(page, "a", encoding="utf8") as sink:
            sink.write(f"```\n{text}```\n")
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("list", "run"):
        sub = commands.add_parser(name)
        sub.add_argument("--shard", type=int, required=True)
        sub.add_argument("--of", type=int, required=True)
    commands.choices["run"].add_argument("--out", type=Path, required=True)
    commands.choices["run"].add_argument("--work", type=Path, help="Short folder for the homes of the tests")
    commands.choices["run"].add_argument("--budget", type=float, default=BUDGET_S, help="Seconds for both passes")
    sub = commands.add_parser("report")
    sub.add_argument("folder", type=Path)
    sub.add_argument("expected", nargs="+", metavar="SYSTEM:SHARDS")
    args = parser.parse_args(argv)
    if args.command == "report":
        return report(args.folder, args.expected)
    if not 1 <= args.shard <= args.of:
        parser.error("--shard is 1 to --of")
    if args.command == "list":
        print("\n".join(split(test_files(), seconds(), args.of)[args.shard - 1]))
        return 0
    return run(args.shard, args.of, args.out, args.work, args.budget)


if __name__ == "__main__":
    sys.exit(main())
