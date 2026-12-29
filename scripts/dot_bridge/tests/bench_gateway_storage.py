# SPDX-License-Identifier: 0BSD
"""Project disk use from a completed local mixed gateway sample.

Use the data directory from bench_gateway_memory and a fresh output directory.
This materializes a steady-state population with the measured row widths and
the release's SQLite indexes. It does not model outages, abandoned intents,
fragmentation or filesystem allocation overhead.
"""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import random
import sqlite3


def database_projection(sample, destination, requests_per_hour):
    rng = random.Random(191)
    # Each wave attempts 39 requests. Fourteen conversations are new every
    # wave, and another six restart every 24 waves to bound client replay size.
    conversations_per_hour = requests_per_hour * (14 + 6 / 24) / 39
    counts = {
        "completed": requests_per_hour,
        "routes": round(conversations_per_hour * 24),
        "windows": round(conversations_per_hour * 24 * 30),
        "visits": round(conversations_per_hour / 4),
    }

    def identity():
        return f"{rng.getrandbits(256):064x}"

    # Keep pending calls attached to their routes and include current routes
    # among the windows. Opaque identifier contents do not affect row width.
    routes = defaultdict(list)
    active = []
    populations = {}
    out = destination / sample.name
    out.touch(exist_ok=False)
    with (
        closing(sqlite3.connect(sample.as_uri() + "?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(out)) as target,
    ):
        target.execute("PRAGMA foreign_keys=ON")
        schema = list(
            source.execute(
                "SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY rowid"
            )
        )
        for kind, _, sql in schema:
            if kind == "table":
                target.execute(sql)

        def populate(name):
            quoted = '"' + name.replace('"', '""') + '"'
            cursor = source.execute(f"SELECT * FROM {quoted}")
            columns = [desc[0] for desc in cursor.description]
            examples = cursor.fetchall()
            if not examples:
                return
            marks = ",".join("?" for _ in columns)

            def rows():
                if name == "pending":
                    for original in examples:
                        record = dict(zip(columns, original, strict=True))
                        for conversation in routes[(record["scope"], record["conversation"])]:
                            yield tuple(conversation if col == "conversation" else record[col] for col in columns)
                    return
                for index in range(counts.get(name, len(examples))):
                    record = dict(zip(columns, examples[index % len(examples)], strict=True))
                    if name == "routes":
                        key = identity()
                        routes[(record["scope"], record["conversation"])].append(key)
                        record["conversation"] = key
                        active.append((record["scope"], key))
                    elif name == "windows" and index < len(active):
                        record["scope"], record["conversation"] = active[index]
                    elif "conversation" in record:
                        record["conversation"] = identity()
                    if "fingerprint" in record:
                        record["fingerprint"] = identity()
                    yield tuple(record.values())

            target.executemany(f"INSERT INTO {quoted} VALUES ({marks})", rows())
            populations[name] = target.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0]

        for kind, name, _ in schema:
            if kind == "table":
                populate(name)
        for kind, _, sql in schema:
            if kind == "index":
                target.execute(sql)
        target.commit()
        assert not target.execute("PRAGMA foreign_key_check").fetchone()
        assert target.execute("PRAGMA quick_check").fetchone() == ("ok",)
    return {"estimated_bytes": out.stat().st_size, "rows": populations}


def measure(root, destination, requests_per_hour):
    destination.mkdir(parents=True, exist_ok=True)
    sample_log = root / "access.jsonl"
    with sample_log.open() as log:
        requests = sum(
            row.get("path") == "/v1/responses" and "status" in row and not row.get("event")
            for row in map(json.loads, log)
        )
    if not requests:
        raise ValueError("The sample contains no generation requests.")
    files = {}
    for category, pattern in {
        "custom_access_log": "access.jsonl",
        "analytics": "analytics*.jsonl",
        "receipts": "replay/*.json",
        "detached": "detached/*",
        "bindings": "bindings/*.json",
        "links": "bindings/links/*.json",
        "worker_acquisition_locks": "*.acquire.lock",
    }.items():
        sizes = [path.stat().st_size for path in root.rglob(pattern) if path.is_file()]
        files[category] = {"files": len(sizes), "bytes": sum(sizes)}
        if category in ("custom_access_log", "analytics"):
            files[category]["linear_30_day_bytes"] = round(sum(sizes) * requests_per_hour * 24 * 30 / requests)
    states = Counter()
    for receipt in root.rglob("replay/*.json"):
        states[json.loads(receipt.read_bytes()).get("state", "unknown")] += 1
    databases = {p.name: database_projection(p, destination, requests_per_hour) for p in root.rglob("*.sqlite3")}
    return dict(requests=requests, files=files, receipt_states=states, databases=databases)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sample", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--requests-per-hour", type=int, default=5500)
    args = parser.parse_args()
    print(json.dumps(measure(args.sample.resolve(), args.destination, args.requests_per_hour), indent=2))
