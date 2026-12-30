"""The bridge's own programs and the process count on a lease, over the exec channel (it works while SSH refuses)."""

import base64
import gzip
import hashlib
import json
import re

from filelock import Timeout

from .compute_exchange import host_command
from .compute_draft import FAILURES, field, lease_manifest, manifest_options, operation, proof, require
from .compute_errors import NO_ACTIVE_RECORD, classify_failure
from .compute_record import describe
from .errors import BridgeError, redact_text

# Measured: hosts stopped starting processes at 31,396 to 31,827, although pid_max reads 4,194,304 and pids.max
# reads max. Ended processes that nobody reaped count too.
PROCESS_LIMIT = 32_000
PROCESS_WARN_PERCENT = 60
PROCESSES = """
import json,os
from pathlib import Path
count=zombies=0
for name in os.listdir("/proc"):
    if not name.isdigit(): continue
    try:
        with open("/proc/"+name+"/stat") as f: state=f.read().rsplit(")",1)[1].split()[0]
    except (OSError,IndexError): continue
    count+=1
    zombies+=state=="Z"
reaped=None
def stat(pid): return Path("/proc",str(pid),"stat").read_text()
for file in (Path.home()/".local/state/dot-bridge-cloud-worker/leases").glob("*/listener.json"):
    try:
        record=json.loads(file.read_text())
        fields=stat(record["pid"]).rsplit(")",1)[1].split()
        if fields[19]==record["birth"]: reaped=reaped is not False and "(dbr-reaper)" in stat(fields[1])
    except (OSError,ValueError,KeyError,IndexError): continue
print(json.dumps({"count":count,"zombies":zombies,"reaped":reaped}))
"""
RELAY_SOURCES = ("main.go", "session.go", "ws_dial.go", "go.mod", "build-relay.sh", "dbrelay.sha256", "pins.tsv")
# Attested program: (its name in the installer, the mode it is installed with).
PROGRAMS = {
    **{name: (name, 0o644) for name in ("lease-sshd.py", "lease-sshd.conf", "isolate.sh", "env.sh", "pins.tsv")},
    "rootbox": ("rootbox", 0o755),
    "cw-session-start": ("session-start.sh", 0o755),
    "dbrelay": (None, 0o755),
    "podportal": (None, 0o755),
}


def observe_processes(manager, row, out):
    """Add the process count of a direct host to a status report. A failed count never fails the status."""
    from .compute_session import shell

    if "guest_options" in row["compute"]:
        return
    try:
        seen = json.loads(shell(manager, row, ["/usr/bin/python3", "-IB", "-c", PROCESSES]))
        count, zombies = int(seen["count"]), int(seen["zombies"])
    except Exception:
        out["processes"] = {"reason": "process_count_unavailable", "limit": PROCESS_LIMIT}
        return
    from .compute_machine import PROCESSES_HIGH

    # This count is newer than the one that the timer stored.
    out["warning"] = PROCESSES_HIGH.sub("", out.get("warning") or "").strip() or None
    percent = 100 * count // PROCESS_LIMIT
    out["processes"] = {"count": count, "zombies": zombies, "limit": PROCESS_LIMIT, "percent": percent}
    if seen.get("reaped") is False:
        out["processes"].update(
            reaped=False,
            detail="Nothing on this host reaps ended sessions, so the count only grows. A new host does.",
        )
    if percent >= PROCESS_WARN_PERCENT:
        warning = (
            f"{count} of about {PROCESS_LIMIT} processes are in use ({zombies} ended, not reaped). At the limit the "
            "host starts no command and its files cannot be saved. Run compute checkpoint now, then replace the host."
        )
        out["warning"] = " ".join(filter(None, (out.get("warning"), warning)))


def installer(manager, row):
    """The files embedded in the exact installer that this machine was made with: {name: text}."""
    from .compute_lifecycle import machine_spec

    script = field(machine_spec(manager, row), "install_script")
    files = {}
    for name, digest, body in re.findall(r"^cw_file (\S+) [0-7]+ ([0-9a-f]{64}) (\S+)$", script, re.M):
        data = base64.b64decode(body.removeprefix("gz:"))
        data = gzip.decompress(data) if body.startswith("gz:") else data
        require(hashlib.sha256(data).hexdigest() == digest, "The lease's installer is damaged.")
        files[name] = data.decode()
    return files


def inspect(manager, row):
    from .cloud_worker_env import manifest_argv

    argv = [
        *manifest_argv("inspect", **manifest_options(row["compute"])),
        row["compute"]["publication"]["manifest"],
    ]
    reply = host_command(manager, row, argv, cwd="/workspace", timeout_ms=180_000)
    require(reply.get("exit_code") == 0, "The host did not report its programs.")
    return json.loads(reply["stdout"])


def plan(found, files):
    """(rows for the report, files the host program can write)."""
    rows, writes = [], []
    for item in found["differences"]:
        expected, key = item["expected"], item["key"]
        name, mode = PROGRAMS.get(re.split(r"[\\/]", key)[-1], (None, 0o644))
        text, action = None, None
        if expected and key == "dbrelay" and all(source in files for source in RELAY_SOURCES):
            action = "build"
        elif expected and key == "podportal" and "pins.tsv" in files:
            action = "fetch"
        elif expected and item["path"] in found["contents"]:
            action, text = "restore", found["contents"][item["path"]]
        elif expected and name in files:
            action, text = "restore", files[name]
        rows.append({"path": item["path"], "difference": item["how"], "action": action})
        if action:
            path, (target, digest, _, link, recorded) = item["path"], expected[:5]
            # The bake recorded the mode of the link itself when it had root and moved the program.
            mode = recorded & 0o777 if link is None else mode
            item = {"path": path, "target": target, "link": link, "digest": digest, "mode": mode, "text": text}
            writes.append({**item, "fetch": key} if action == "fetch" else item)
    return rows, writes


def settle(rows, failures, found):
    """What the host reports after the restore decides each row, never the restore alone."""
    left = {item["path"]: item["how"] for item in found["differences"]}
    if found["manifest"] != "ok":
        left["compute-manifest.json"] = found["manifest"]
    for item in rows:
        how = left.pop(item["path"], None)
        if how is None:
            item["done"] = True
        elif item["action"]:
            detail = failures.get(item["path"]) or f"Still differs after the restore: {how}."
            item.update(difference=how, action=None, detail=redact_text(detail)[:300])
    rows += [{"path": path, "difference": how, "action": None} for path, how in left.items()]


def restore(manager, row, writes, files):
    from .cloud_worker_env import SOURCE_DIR, _read_text, manifest_argv

    relay = {name: files[name] for name in RELAY_SOURCES} if any(w["text"] is None for w in writes) else {}
    request = json.dumps({"files": writes, "relay": relay}).encode()
    publication = row["compute"]["publication"]
    pin = manifest_argv("inspect", **manifest_options(row["compute"]))[-1]
    payload = base64.b64encode(gzip.compress(request, mtime=0)).decode()
    program = _read_text(SOURCE_DIR / "compute-repair.py")
    argv = ["/usr/bin/python3", "-IB", "-c", program, publication["manifest"], pin, payload]
    reply = host_command(manager, row, argv, cwd="/workspace", timeout_ms=600_000)
    require(reply.get("exit_code") == 0, "The repair program failed on the host. Run compute repair again.")
    return json.loads(reply["stdout"])


def repair(manager, handle, *, apply=False, restart=False):
    """`compute repair LEASE [--apply]`: compare the bridge's own programs with the bake and put them back. A machine
    that lost its internet with its direct tailnet road gets it back only with `restart`, which ends its programs."""
    from .compute_draft import compute_receipt
    from .compute_admission import prefix
    from .compute_lifecycle import LEASE_BUSY_RETRY_S, quiet_notice, result
    from .compute_session import require_same_disk, resolve_handle

    out = result(manager.home, handle, state="refused", reason="environment_unverified")
    try:
        worker = resolve_handle(manager, handle)
        out["handle"] = worker
        with operation(manager, worker, action="program repair"):
            row = manager.record(worker)
            if row is None:
                raise BridgeError("No active compute lease.", code=NO_ACTIVE_RECORD)
            if notice := quiet_notice(row):
                out.update(reason="lease_quiet", detail=notice)
                return out, 1
            require(row.get("state") == "running", "Repair needs a running lease.")
            require_same_disk(compute_receipt(row))  # Nothing of ours goes onto a new disk by itself.
            # The same ownership and environment identity as every other operation. Only the files may differ.
            proof(manager, worker, row, running=True)
            found = inspect(manager, row)
            files = installer(manager, row)
            rows, writes = plan(found, files)
            lost = found["manifest"] != "ok"
            if lost:
                action = "restore" if found["copy"] == "ok" else None
                rows.insert(0, {"path": "compute-manifest.json", "difference": found["manifest"], "action": action})
            if apply and any(item["action"] for item in rows):
                failures = restore(manager, row, writes, files)
                settle(rows, failures, inspect(manager, row))
            offline = False
            if (row["compute"].get("direct_tailnet") or {}).get("vpn"):
                from .direct_tailnet import NO_INTERNET, heal, look_from

                offline = look_from(manager, row)[0] == "lost" and not (
                    restart and heal(manager, worker, row, force=True)
                )
        out["programs"] = rows
        blocked = [item["path"] for item in rows if not item["action"] and not item.get("done")]
        again = [*prefix(manager), "repair", worker, "--apply"]
        if not rows:
            out.update(state="observed", reason="lease_programs_intact")
        elif blocked:
            out.update(
                state="degraded",
                reason="lease_repair_incomplete" if apply else "lease_repair_blocked",
                detail="The bridge cannot restore " + ", ".join(blocked) + ". Undo that change on the host, or save "
                "the outputs with compute checkpoint and replace the host.",
                next_argv=[*prefix(manager), "checkpoint", worker],
            )
        elif not apply:
            out.update(state="degraded", reason="lease_repair_available", next_argv=again)
        else:
            lease_manifest(manager, row)
            out.update(state="observed", reason="lease_programs_restored")
        if restart and not offline:
            looked = "direct_tailnet" in row["compute"]
            out["detail"] = "The container has its internet." if looked else "This lease has no --direct-tailnet."
        if offline and out["reason"] != "lease_repair_available":
            out.update(state="degraded", reason="lease_no_internet", detail=NO_INTERNET)
            out["next_argv"] = [*prefix(manager), "repair", worker, "--restart"]
        elif offline:
            out["detail"] = NO_INTERNET
        if out["state"] == "observed":
            out["next_argv"] = [*prefix(manager), "status", worker]
        return out, int(out["state"] != "observed")
    except Timeout as exc:
        out.update(
            state="pending",
            reason="lease_busy",
            detail=f"The lease is busy: {describe(getattr(exc, 'work', None))}. Retry shortly.",
            error_class="transient",
            retry_after_s=LEASE_BUSY_RETRY_S,
        )
    except (*FAILURES, KeyError, TypeError) as exc:
        out.update(
            reason=getattr(exc, "code", "environment_unverified"),
            detail=redact_text(str(exc))[:400],
            error_class=classify_failure(exc).value,
        )
    return out, 1
