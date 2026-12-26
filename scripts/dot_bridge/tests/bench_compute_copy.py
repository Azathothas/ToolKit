# SPDX-License-Identifier: 0BSD
"""Run from scripts/dot_bridge with the development environment's Python."""

import hashlib
import os
import statistics
import tempfile
import time
from pathlib import Path

from test_compute_copy import relay, run_pair


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def main():
    size = 64 << 20
    with tempfile.TemporaryDirectory(dir=".") as folder:
        root = Path(folder).resolve()
        source = root / "source"
        with source.open("wb") as stream:
            for _ in range(size >> 20):
                stream.write(os.urandom(1 << 20))
        expected = checksum(source)
        for streams in (1, 4, 8, 16):
            times = []
            for _ in range(3):
                destination = root / "copy"
                with relay(0.05) as (_, grant):
                    start = time.monotonic()
                    result = run_pair(source, destination, grant, streams)
                    times.append(time.monotonic() - start)
                assert result["sent"] == size and checksum(destination) == expected
                destination.unlink()
            median = statistics.median(times)
            print(streams, *(round(t, 3) for t in times), round(8 * size / median / 1e6, 1), flush=True)


if __name__ == "__main__":
    main()
