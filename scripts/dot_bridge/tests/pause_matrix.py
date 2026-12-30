"""Run full candidate files under seeded Linux pauses. Print one JSON record per completed run."""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class Trial:
    file: str
    round: int
    seed: int
    mask: int


def trials(files, repeats, seed):
    for number in range(1, repeats + 1):
        for file in files:
            yield Trial(file, number, seed, 0o022 if number % 2 else 0o077)
            seed += 1


def candidates():
    from timing_cases import cases
    from timing_inventory import ROOT, inventory

    files = {row.path for row in inventory() if Path(row.path).name.startswith("test_")}
    files.update(node.split("::")[0] for node, *_ in cases())
    return sorted(str((ROOT / file).relative_to(ROOT.parent)) for file in files)


def run(trial):
    command = [sys.executable, str(Path(__file__).with_name("pause_pytest.py")), "--seed", str(trial.seed), trial.file]
    failed = []
    pauses = None
    with subprocess.Popen(
        command, umask=trial.mask, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"
    ) as proc:
        for line in proc.stdout:
            if match := re.match(r"^(?:FAILED|ERROR) (.+?::[\w:]+)(?:\[|\s|$)", line):
                failed.append(match[1])
            if match := re.fullmatch(r"seed=-?\d+ pauses=(\d+) exit=-?\d+\s*", line):
                pauses = int(match[1])
    return {
        **asdict(trial),
        "mask": format(trial.mask, "03o"),
        "exit": proc.returncode,
        "pauses": pauses,
        "failed": failed,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*", help="test files (default: the timing inventory and its fixture consumers)")
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=4)
    parser.add_argument("--repeat", type=int, default=20)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()
    if not hasattr(signal, "SIGSTOP"):
        parser.error("Run the pause matrix on POSIX.")
    if args.repeat < 1:
        parser.error("Pass a positive repetition count.")
    root = Path(__file__).resolve().parent
    os.chdir(root.parent)
    files = sorted(set(args.files or candidates()))
    for file in files:
        p = Path(file).resolve()
        if not p.is_relative_to(root) or not p.is_file() or not p.match("test_*.py"):
            parser.error(f"Expected a test file below tests: {file}")
    jobs = iter(trials(files, args.repeat, args.seed))
    status = 0
    with ThreadPoolExecutor(args.jobs) as pool:
        active = set()
        while True:
            while len(active) < args.jobs and (job := next(jobs, None)) is not None:
                active.add(pool.submit(run, job))
            if not active:
                break
            done, active = wait(active, return_when=FIRST_COMPLETED)
            for task in done:
                result = task.result()
                print(json.dumps(result, sort_keys=True), flush=True)
                if result["exit"] != 0:
                    status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
