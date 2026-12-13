# SPDX-License-Identifier: 0BSD
"""Report a JSON array of public DelegationManager.status() snapshots offline.

    python -m dot_bridge.team_report < snapshots.json

Supply one snapshot per delegation. Blank stdin is equivalent to []. No worker
or storage access is needed. Public text and error strings are not redacted.

SPDX-License-Identifier: 0BSD
"""

import json
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any


def _preview(value: object, limit: int) -> str:
    if not isinstance(value, str) or not limit:
        return ""
    line = " ".join(value.split())
    return line if len(line) <= limit else line[: limit - 1] + "\u2026"


def team_report(records: Iterable[Mapping[str, Any]], *, preview_limit: int = 160) -> dict[str, Any]:
    """Count original states and sort workers by ID. Limit previews in Unicode code points.

    Only completed text is a final answer. Prefer a public error over partial text.
    """
    if preview_limit < 0:
        raise ValueError("preview_limit must be nonnegative")
    workers = []
    for record in records:
        if not isinstance(record, Mapping):
            raise ValueError("expected delegation records")
        worker_id, status = record.get("id"), record.get("status")
        if not isinstance(worker_id, str) or not worker_id or not isinstance(status, str) or not status:
            raise ValueError("each record requires a string id and status")
        worker = {"id": worker_id, "status": status}
        if error := _preview(record.get("error"), preview_limit):
            worker["error_preview"] = error
        elif status == "completed" and (answer := _preview(record.get("text"), preview_limit)):
            worker["text_preview"] = answer
        workers.append(worker)
    workers.sort(key=lambda worker: worker["id"])
    counts = Counter(worker["status"] for worker in workers)
    return {"total": len(workers), "counts": dict(sorted(counts.items())), "workers": workers}


def main() -> int:
    raw = sys.stdin.read()
    try:
        records = json.loads(raw) if raw.strip() else []
        if not isinstance(records, list):
            raise ValueError("expected a JSON array")
        report = team_report(records)
    except ValueError as exc:
        print(f"team_report: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
