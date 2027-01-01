# SPDX-License-Identifier: 0BSD
"""Upload one self-contained Python program and follow its compute job."""

import hashlib
import json
from pathlib import Path

from . import compute_job
from .errors import BridgeError, redact_text


def parts(saved):
    spec = saved["spec"]
    names = ["options"] if spec.get("machine") else []
    names.extend(key for key in ("packages", "limits") if spec.get("system", {}).get(key))
    if spec.get("git"):
        names.append("git")
    for group, field in (("repo", "path"), ("file", "to"), ("step", "name")):
        names.extend(group + " " + row[field] for row in spec.get(group, []))
    return [*names, "README"]


def run(manager, lease, saved, *, only=None, dry=False, progress=None):
    # Only the guest fields and declared files cross this boundary.
    spec = {k: v for k, v in saved["spec"].items() if k not in ("version", "machine")}
    if saved["spec"].get("machine"):
        spec["machine"] = True
    if "file" in spec:
        spec["file"] = [{k: v for k, v in row.items() if k not in ("from", "base64")} for row in spec["file"]]
    snapshot = dict(spec=spec, files=saved["files"])
    marker = "dot-bridge-part:" + saved["sha256"] + ":"
    payload = json.dumps(snapshot, ensure_ascii=True)
    tail = f"\nraise SystemExit(main(json.loads({payload!r}), only={only!r}, dry={dry!r}, marker={marker!r}, clean=redact_text))\n"
    shared = Path(__file__).with_name("errors.py").read_bytes()
    guest = Path(__file__).with_name("compute_spec_guest.py").read_bytes()
    program = b"#!/usr/bin/env python3\n" + (shared + b"\n" + guest).replace(b"\r\n", b"\n") + tail.encode()
    digest = hashlib.sha256(program).hexdigest()
    name = "machine-file-" + digest[:20]
    rows = []
    expected = parts(saved)
    pending = b""
    lost = False

    def receive(data, dropped):
        nonlocal pending, lost
        if dropped:
            lost = True
        *lines, pending = (pending + data).split(b"\n")
        if len(pending) > compute_job.compute_calls.MAX_OUTPUT_CAP:
            pending = b""
        for line in lines:
            if not line.startswith(marker.encode()):
                continue
            item = json.loads(line[len(marker) :])
            if (
                not isinstance(item, dict)
                or item.get("part") not in [*expected, "lock"]
                or type(item.get("seconds")) not in (float, int)
                or item["seconds"] < 0
                or item.get("state") not in ("right", "done", "failed", "skipped")
            ):
                raise ValueError("Invalid machine-file job result")
            if item.get("detail"):
                item["detail"] = redact_text(str(item["detail"]))
            rows.append(item)
            if progress:
                progress(f"{item['part']}  {item['state']}  {item['seconds']}s")

    def failed(detail):
        return dict(parts=rows, detail=redact_text(str(detail)), job=name), 1

    try:
        try:
            start, status = compute_job.ask(
                manager,
                lease,
                "start",
                name=name,
                argv=["python3", "-IB", "-"],
                input_sha256=digest,
                stdin_bytes=program,
            )
            if status or "started" not in start:
                return failed(start.get("detail") or start.get("reason"))
            job_id = start["id"]
        except BridgeError as exc:
            if exc.code != "job_runs":
                raise
            job_id = None  # Follow the same immutable program from the beginning.
        end, status = compute_job.follow(manager, lease, name, receive, job_id=job_id)
        if status or not end:
            return failed("Job result unavailable")
        if compute_job.code_of(end) or any(r["state"] == "failed" for r in rows):
            return failed("Machine-file job failed")
        if lost or [r["part"] for r in rows] != expected:
            return failed("Part results missing from the job log")
    except (BridgeError, OSError, ValueError) as exc:
        return failed(exc)
    return dict(parts=rows, job=name), 0
