# SPDX-License-Identifier: 0BSD
"""Compare two package source directories with the real sender, receiver, verification and fsync."""

import argparse
import hashlib
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def sample(package, source, target):
    sys.path.insert(0, str(package))
    from test_copy_space import transfer

    paths = [p for p in source.rglob("*") if p.is_file()]
    results = []
    for case in ("new", "metadata", "changed"):
        if case == "metadata":
            for p in paths:
                dest = target / p.relative_to(source)
                dest.chmod(0o600)
                os.utime(dest, ns=(1_600_000_000_000_000_000,) * 2)
        elif case == "changed":
            for p in paths:
                with (target / p.relative_to(source)).open("r+b") as f:
                    offset = p.stat().st_size * 3 // 7
                    f.seek(offset)
                    old = f.read(1)[0]
                    f.seek(offset)
                    f.write(bytes([old ^ 1]))
        start = time.perf_counter()
        report = transfer(source, target)
        elapsed = time.perf_counter() - start
        if case == "metadata":
            assert report["sent"] == 0
        assert report["published"]
        results.append(elapsed)
    for p in paths:
        with p.open("rb") as src, (target / p.relative_to(source)).open("rb") as dst:
            assert hashlib.file_digest(src, "sha256").digest() == hashlib.file_digest(dst, "sha256").digest()
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("scratch", type=Path)
    parser.add_argument("--pairs", type=int, default=9)
    parser.add_argument("--workload", choices=("small", "large", "both"), default="both")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(dir=args.scratch) as name:
        work = Path(name)
        small, large = work / "small", work / "large"
        small.mkdir()
        large.mkdir()
        block = os.urandom(1 << 20)
        for i in range(100):
            folder = small / str(i)
            folder.mkdir()
            for j in range(100):
                p = folder / str(j)
                p.write_bytes(block[j : j + 1024])
                p.chmod(0o640)
        size = 1_000_000_000
        with (large / "data").open("wb") as out:
            for _ in range(size // len(block)):
                out.write(block)
            out.write(block[: size % len(block)])
        for source in (small, large):
            if args.workload not in ("both", source.name):
                continue
            records = {"base": [], "candidate": []}
            for pair in range(args.pairs):
                order = list(records) if pair % 2 == 0 else list(reversed(records))
                for label in order:
                    dst = work / "destination"
                    command = [sys.executable, "-B", __file__, "--sample", getattr(args, label).resolve(), source, dst]
                    values = json.loads(subprocess.check_output(command, text=True))
                    records[label].append(values)
                    print(source.name, pair + 1, label, *(round(v, 4) for v in values), flush=True)
                    shutil.rmtree(dst)
            for label, values in records.items():
                print(source.name, "median", label, *(round(statistics.median(v), 4) for v in zip(*values)), flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--sample"]:
        print(json.dumps(sample(*map(Path, sys.argv[2:]))))
    else:
        main()
