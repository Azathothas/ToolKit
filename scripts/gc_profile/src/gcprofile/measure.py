"""Measurement harness: allocate, probe, benchmark, meter, release, record.

A run directory holds everything needed to audit it later:
    manifest.json   what was asked, what was assigned, timings, meter samples
    probe.json      host inventory (CPU, cgroups, kernel, KVM, perf, tools, ...)
    bench.json      repeated benchmarks with median/min/max
    podutils.json   PodUtils podvm results (optional)
    *.log           the raw guest output each JSON was parsed from

Experiments that observe Colab itself:
    measure lifetime     how long a runtime survives with a given keep-alive
    measure concurrency  how many CPU runtimes one account may hold at once
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import time
import uuid
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path

from .config import Config, Profile, data_dir
from .errors import GcError, UsageError
from .fsutil import append_jsonl, iso, read_json, stamp, write_json
from .output import Output, table

GUEST_DIR = "/content/gc_profile"
GUEST_FILES = ("probe.py", "bench.py", "microbench.c", "podutils.py")
STEPS = ("probe", "bench", "podutils")
RESULT_MARK = "GCP_RESULT "


def add_commands(add) -> None:
    p = add("measure", "probe and benchmark runtimes; record compute-unit cost")
    sub = p.add_subparsers(dest="measure_action", metavar="ACTION", parser_class=type(p))
    sub.required = True

    def child(name: str, text: str):
        from .cli import _globals

        c = sub.add_parser(name, help=text, description=text)
        _globals(c, root=False)
        return c

    run = child("run", "allocate runtime(s), run probe/bench/podutils, release, write a run directory")
    run.add_argument("--shape", default="standard", help="standard | highmem | all (default standard)")
    run.add_argument("--count", type=int, default=1, help="allocations per shape (fresh runtime each)")
    run.add_argument("--repeats", type=int, default=3)
    run.add_argument("--quick", action="store_true", help="small sizes (about a minute of benchmarks)")
    run.add_argument("--only", default="probe,bench", help="comma list of: probe,bench,podutils (default probe,bench)")
    run.add_argument("--keep", action="store_true", help="leave the runtime up afterwards")
    run.add_argument("--reuse", metavar="NAME", help="measure an existing session instead of allocating")
    run.add_argument("--out", help="parent directory for run directories (default ~/.gc_profiles.d/measurements)")

    summary = child("summarize", "compare run directories as a table (or --markdown FILE)")
    summary.add_argument("dirs", nargs="*", help="run directories or parents (default: the measurements dir)")
    summary.add_argument("--markdown", help="also write a Markdown report here")

    life = child("lifetime", "hold a runtime and record when Colab reclaims it")
    life.add_argument("--shape", default="standard")
    life.add_argument("--keepalive", choices=("none", "ping", "exec", "both"), default="none")
    life.add_argument("--interval", type=float, default=20.0, help="keep-alive minutes (default 20)")
    life.add_argument("--poll", type=float, default=5.0, help="minutes between server checks (default 5)")
    life.add_argument("--max-hours", type=float, default=26.0)
    life.add_argument("--warmup", action="store_true", help="run one kernel execution first, then go idle")
    life.add_argument("--out", help="parent directory (default ~/.gc_profiles.d/measurements)")

    conc = child("concurrency", "assign CPU runtimes until Colab refuses, then release them all")
    conc.add_argument("--shape", default="standard")
    conc.add_argument("--max", type=int, default=6, help="stop after this many (default 6)")
    conc.add_argument("--out", help="parent directory (default ~/.gc_profiles.d/measurements)")


def _out_root(value: str | None) -> Path:
    root = Path(value).expanduser() if value else data_dir() / "measurements"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _shapes(value: str) -> list[str]:
    from .runtimes import SHAPE_ALIASES

    if value == "all":
        return ["standard", "highmem"]
    shapes = []
    for item in value.split(","):
        shape = SHAPE_ALIASES.get(item.strip().lower())
        if not shape:
            raise UsageError(f"Unknown shape '{item}'.")
        shapes.append(shape)
    return shapes


# ---- guest transport ----------------------------------------------------------------------------

def guest_source(name: str) -> bytes:
    return resources.files("gcprofile").joinpath("guest", name).read_bytes()


def _upload_code(files: dict[str, bytes]) -> str:
    """Python that writes the guest files: sent as kernel code, so no upload API is needed."""
    payload = {name: base64.b64encode(data).decode("ascii") for name, data in files.items()}
    return ("import base64, json, os\n"
            f"os.makedirs({GUEST_DIR!r}, exist_ok=True)\n"
            f"_files = json.loads({json.dumps(json.dumps(payload))})\n"
            "for _n, _b in _files.items():\n"
            f"    open(os.path.join({GUEST_DIR!r}, _n), 'wb').write(base64.b64decode(_b))\n"
            "print('uploaded', sorted(_files))\n")


def _run_code(script: str, args: list[str]) -> str:
    """Kernel code that runs a guest script as a child process and streams its output."""
    argv = ["python3", f"{GUEST_DIR}/{script}", *args]
    return ("import subprocess, sys\n"
            f"_p = subprocess.Popen({argv!r}, cwd='/content', stdout=subprocess.PIPE, "
            "stderr=subprocess.STDOUT, text=True, bufsize=1)\n"
            "for _line in _p.stdout:\n"
            "    print(_line, end='', flush=True)\n"
            "_p.wait()\n"
            "print(f'GCP_EXIT {_p.returncode}', flush=True)\n")


def _exec(profile: Profile, name: str, code: str, *, log: Path | None = None,
          idle_timeout: float = 1800) -> tuple[int, str]:
    """Run kernel code, mirroring its output into `log` as it streams."""
    from . import kernel

    handle = open(log, "w", encoding="utf-8") if log else None
    try:
        def sink(text: str) -> None:
            if handle:
                handle.write(text)
                handle.flush()

        result = kernel.execute(profile, name, code, timeout=idle_timeout, on_stdout=sink, on_stderr=sink)
    finally:
        if handle:
            handle.close()
    return result.exit_code, result.stdout + (("\n[stderr]\n" + result.stderr) if result.stderr else "")


def parse_result(text: str) -> dict | None:
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith(RESULT_MARK):
            try:
                value = json.loads(line[len(RESULT_MARK):])
            except json.JSONDecodeError:
                return None
            return value if isinstance(value, dict) else None
    return None


# ---- run ------------------------------------------------------------------------------------------

def _meter(api, run_dir: Path | None, label: str, profile: Profile) -> dict | None:
    from . import ledger

    try:
        info = api.ccu_info()
    except GcError as error:
        info = {"error": error.reason}
    sample = {"at": iso(), "label": label, **info}
    if run_dir is not None:
        append_jsonl(run_dir / "meter.jsonl", sample)
    if "error" not in info:
        ledger.usage_sample(profile.name, info, source=f"measure:{label}")
    return info


def _measure_one(profile: Profile, shape: str, args, out: Output, root: Path, index: int) -> dict:
    from . import ledger
    from .colab import ColabApi
    from .oauth import load_credentials
    from .runtimes import _local_sessions, _store, _write_session

    run_id = f"{stamp()}-{profile.name}-{shape}-{index}"
    run_dir = root / run_id
    run_dir.mkdir(parents=True)
    steps = [s.strip() for s in args.only.split(",") if s.strip()]
    for step in steps:
        if step not in STEPS:
            raise UsageError(f"Unknown step '{step}'. Use: {', '.join(STEPS)}")
    manifest: dict = {"schema": 1, "run": run_id, "profile": profile.name, "email": profile.email,
                      "shape": shape, "steps": steps, "repeats": args.repeats, "quick": args.quick,
                      "startedAt": iso(), "timings": {}, "results": {}}
    ledger.record("measure.start", profile=profile.name, run=run_id, key=run_id, shape=shape, steps=",".join(steps))
    name = args.reuse or f"m{uuid.uuid4().hex[:5]}"
    created = False
    api = ColabApi(load_credentials(profile), quota_project=profile.quota_project)
    try:
        manifest["meterBefore"] = _meter(api, run_dir, "before", profile)
        if args.reuse:
            state = _local_sessions(profile).get(name)
            if state is None:
                raise GcError("session_not_found", f"No session '{name}' to reuse.")
            manifest["endpoint"] = state.endpoint
        else:
            out.info(f"[{run_id}] assigning a {shape} runtime...")
            t0 = time.monotonic()
            try:
                response, nbh = api.assign(shape=shape)
            except GcError as error:
                ledger.record("runtime.create_failed", profile=profile.name, name=name, shape=shape,
                              reason=error.reason, status=error.details.get("status"), run=run_id)
                raise
            manifest["timings"]["assignSeconds"] = round(time.monotonic() - t0, 2)
            endpoint = response["endpoint"]
            manifest["endpoint"] = endpoint
            manifest["serverShape"] = response.get("machineShape")
            _write_session(profile, name, response, shape)
            created = True
            ledger.record("runtime.create", profile=profile.name, email=profile.email, name=name, endpoint=endpoint,
                          key=endpoint, shape=shape, nbh=nbh, run=run_id, purpose="measure")
        manifest["session"] = name
        manifest["meterUp"] = _meter(api, run_dir, "up", profile)

        out.info(f"[{run_id}] starting the kernel and uploading guest scripts...")
        t0 = time.monotonic()
        files = {f: guest_source(f) for f in GUEST_FILES}
        code, text = _exec(profile, name, _upload_code(files), log=run_dir / "upload.log", idle_timeout=600)
        manifest["timings"]["kernelAndUploadSeconds"] = round(time.monotonic() - t0, 2)
        if code != 0:
            raise GcError("guest_upload_failed", f"Uploading guest scripts failed (exit {code}).",
                          details={"tail": text[-800:]})

        for step in steps:
            script_args = []
            if step == "bench":
                script_args = ["--repeats", str(args.repeats)] + (["--quick"] if args.quick else [])
            out.info(f"[{run_id}] {step}...")
            t0 = time.monotonic()
            code, text = _exec(profile, name, _run_code(f"{step}.py", script_args), log=run_dir / f"{step}.log")
            seconds = round(time.monotonic() - t0, 2)
            result = parse_result(text)
            manifest["timings"][f"{step}Seconds"] = seconds
            manifest["results"][step] = {"ok": result is not None, "exitCode": code}
            if result is not None:
                write_json(run_dir / f"{step}.json", result)
            else:
                out.warn(f"[{run_id}] {step} produced no result (exit {code}); see {run_dir / (step + '.log')}")
            _meter(api, run_dir, f"after-{step}", profile)
        manifest["meterEnd"] = _meter(api, run_dir, "end", profile)
    except GcError as error:
        manifest["error"] = error.as_dict()
        out.warn(f"[{run_id}] {error.message}")
    finally:
        if created and not args.keep:
            try:
                out.info(f"[{run_id}] releasing {manifest.get('endpoint')}...")
                api.unassign(manifest["endpoint"])
                gone = not any(a.endpoint == manifest["endpoint"] for a in api.assignments())
                _store(profile).remove(name)
                ledger.record("runtime.release", profile=profile.name, name=name, endpoint=manifest["endpoint"],
                              key=manifest["endpoint"], verifiedGone=gone, run=run_id)
                manifest["released"] = {"at": iso(), "verifiedGone": gone}
            except GcError as error:
                manifest["released"] = {"error": error.as_dict()}
                out.warn(f"[{run_id}] RELEASE FAILED for {manifest.get('endpoint')}: {error.message} "
                         f"(run: gc_profile -p {profile.name} down --all)")
        manifest["meterAfter"] = _meter(api, run_dir, "after", profile)
        api.close()
        manifest["finishedAt"] = iso()
        write_json(run_dir / "manifest.json", manifest)
        ledger.record("measure.finish", profile=profile.name, run=run_id, key=run_id,
                      ok="error" not in manifest, dir=str(run_dir))
    return {"run": run_id, "dir": str(run_dir), "ok": "error" not in manifest, "endpoint": manifest.get("endpoint"),
            "ratePerHour": (manifest.get("meterUp") or {}).get("consumptionRateHourly")}


def cmd_run(args, out: Output):
    profile = Config.load().resolve(getattr(args, "profile", None))
    root = _out_root(args.out)
    runs = []
    for shape in _shapes(args.shape):
        for index in range(1, max(1, args.count) + 1):
            runs.append(_measure_one(profile, shape, args, out, root, index))
    out.result({"profile": profile.name, "runs": runs},
               lambda d: print(table([[r["run"], "ok" if r["ok"] else "FAILED", r["endpoint"], r["ratePerHour"]]
                                      for r in d["runs"]], ["RUN", "STATE", "ENDPOINT", "CU/h"])))
    return 0 if all(r["ok"] for r in runs) else 1


# ---- summarize ------------------------------------------------------------------------------------

def _run_dirs(paths: list[str]) -> list[Path]:
    roots = [Path(p) for p in paths] if paths else [data_dir() / "measurements"]
    found: list[Path] = []
    for root in roots:
        if (root / "manifest.json").exists():
            found.append(root)
        elif root.is_dir():
            found.extend(sorted(p.parent for p in root.glob("*/manifest.json")))
    return found


def _get(data: dict | None, *path, default=None):
    for key in path:
        if not isinstance(data, dict):
            return default
        data = data.get(key)
    return default if data is None else data


def _median(test: dict | None, *keys):
    value = _get(test, *keys)
    if isinstance(value, dict):
        return value.get("median")
    return value


def summarize_run(path: Path) -> dict:
    manifest = read_json(path / "manifest.json", default={}) or {}
    probe = read_json(path / "probe.json", default=None) if (path / "probe.json").exists() else None
    bench = read_json(path / "bench.json", default=None) if (path / "bench.json").exists() else None
    tests = _get(bench, "tests", default={}) or {}
    mem = _get(probe, "memory", "meminfo", "MemTotal")
    gce = _get(probe, "gce", "values", default={}) or {}

    def metadata(key: str):
        entry = gce.get(key) or {}
        value = entry.get("value") if entry.get("ok") else None
        return value.rsplit("/", 1)[-1] if isinstance(value, str) else None

    scaling = _get(tests, "python_cpu", "scaling", default=[]) or []
    kvm = _get(probe, "kvm", "apiVersion")
    return {
        "run": manifest.get("run", path.name),
        "shape": manifest.get("shape"),
        "ok": "error" not in manifest,
        "ratePerHour": _get(manifest, "meterUp", "consumptionRateHourly"),
        "assignSeconds": _get(manifest, "timings", "assignSeconds"),
        "cpuModel": _get(probe, "cpu", "cpuinfo", "modelName"),
        "vcpus": _get(probe, "cpu", "osCpuCount"),
        "effectiveCpus": _get(probe, "cgroup", "effectiveCpus"),
        "memGiB": round(mem / 2**30, 1) if isinstance(mem, (int, float)) else None,
        "kernel": _get(probe, "os", "kernelRelease"),
        "virt": _get(probe, "virt", "systemdDetectVirt"),
        "kvm": kvm if isinstance(kvm, int) else ("no /dev/kvm" if _get(probe, "kvm", "exists") is False else None),
        "zone": metadata("instance/zone"),
        "machineType": metadata("instance/machine-type"),
        "cpuPlatform": metadata("instance/cpu-platform"),
        "sha256_1": _median(tests, "openssl", "sha256", "single"),
        "sha256_all": _median(tests, "openssl", "sha256", "multi"),
        "aes_1": _median(tests, "openssl", "aes-256-gcm", "single"),
        "pyScaling": scaling[-1].get("efficiency") if scaling and isinstance(scaling[-1], dict) else None,
        "memcpyGBs": _median(tests, "memory", "memcpyBandwidth"),
        "diskWrite": _median(tests, "disk", "seqWrite"),
        "diskRead": _median(tests, "disk", "seqRead"),
        "netMbps": _median(tests, "network", "downloadMbps"),
        "getppidNs": _median(tests, "syscalls", "syscall_getppid"),
        "forkExecUs": _median(tests, "syscalls", "fork_exec"),
        "steal": _get(bench, "steal", "stealPercent"),
        "dir": str(path),
    }


SUMMARY_COLUMNS = [("run", "RUN"), ("shape", "SHAPE"), ("ratePerHour", "CU/h"), ("cpuModel", "CPU"),
                   ("machineType", "GCE TYPE"), ("zone", "ZONE"), ("vcpus", "vCPU"), ("memGiB", "RAM GiB"),
                   ("kernel", "KERNEL"), ("virt", "VIRT"), ("kvm", "KVM"), ("sha256_1", "SHA256 1c MB/s"),
                   ("sha256_all", "SHA256 all MB/s"), ("pyScaling", "PY SCALE EFF"), ("memcpyGBs", "MEMCPY GB/s"),
                   ("diskWrite", "DISK W MB/s"), ("diskRead", "DISK R MB/s"), ("netMbps", "NET Mbps"),
                   ("getppidNs", "getppid ns"), ("forkExecUs", "fork+exec us"), ("steal", "STEAL %")]


def cmd_summarize(args, out: Output):
    rows = [summarize_run(p) for p in _run_dirs(args.dirs)]
    if args.markdown:
        lines = ["| " + " | ".join(h for _, h in SUMMARY_COLUMNS) + " |",
                 "|" + "|".join("---" for _ in SUMMARY_COLUMNS) + "|"]
        for row in rows:
            lines.append("| " + " | ".join("" if row.get(k) is None else str(row.get(k)) for k, _ in SUMMARY_COLUMNS) + " |")
        Path(args.markdown).write_text("\n".join(lines) + "\n", encoding="utf-8")
    out.result({"runs": rows, "markdown": args.markdown},
               lambda d: print(table([[r.get(k) for k, _ in SUMMARY_COLUMNS] for r in d["runs"]],
                                     [h for _, h in SUMMARY_COLUMNS]) if d["runs"] else "No runs found."))


# ---- lifetime -------------------------------------------------------------------------------------

def cmd_lifetime(args, out: Output):
    from . import keepalive, ledger
    from .colab import ColabApi
    from .oauth import load_credentials
    from .runtimes import _exec_capture, _store, _write_session

    profile = Config.load().resolve(getattr(args, "profile", None))
    shape = _shapes(args.shape)[0]
    root = _out_root(args.out)
    run_id = f"{stamp()}-{profile.name}-lifetime-{shape}-{args.keepalive}"
    run_dir = root / run_id
    run_dir.mkdir(parents=True)
    name = f"life{uuid.uuid4().hex[:4]}"
    manifest = {"schema": 1, "kind": "lifetime", "run": run_id, "profile": profile.name, "shape": shape,
                "keepalive": args.keepalive, "intervalMinutes": args.interval, "pollMinutes": args.poll,
                "warmup": args.warmup, "startedAt": iso()}
    ledger.record("measure.start", profile=profile.name, run=run_id, key=run_id, shape=shape, kind="lifetime")
    with ColabApi(load_credentials(profile)) as api:
        response, nbh = api.assign(shape=shape)
        endpoint = response["endpoint"]
        _write_session(profile, name, response, shape)
        ledger.record("runtime.create", profile=profile.name, name=name, endpoint=endpoint, key=endpoint,
                      shape=shape, nbh=nbh, run=run_id, purpose="lifetime")
        manifest.update(endpoint=endpoint, session=name, assignedAt=iso())
        write_json(run_dir / "manifest.json", manifest)
    if args.warmup:
        result = _exec_capture(profile, name, "print('warm')", 600)
        manifest["warmupExit"] = result.exit_code
    if args.keepalive != "none":
        keepalive.start(profile, name, interval_minutes=args.interval, mode=args.keepalive, max_hours=args.max_hours)
    out.info(f"[{run_id}] holding {endpoint}; polling every {args.poll:g} min (keep-alive: {args.keepalive}).")
    start = time.monotonic()
    deadline = start + args.max_hours * 3600
    gone_at = None
    while time.monotonic() < deadline:
        time.sleep(args.poll * 60)
        try:
            with ColabApi(load_credentials(profile)) as api:
                present = any(a.endpoint == endpoint for a in api.assignments())
                meter = api.ccu_info()
        except GcError as error:
            append_jsonl(run_dir / "polls.jsonl", {"at": iso(), "error": error.reason})
            continue
        elapsed = round((time.monotonic() - start) / 60, 1)
        append_jsonl(run_dir / "polls.jsonl", {"at": iso(), "minutes": elapsed, "present": present,
                                               "balance": meter.get("currentBalance"),
                                               "rate": meter.get("consumptionRateHourly")})
        if not present:
            gone_at = elapsed
            break
    manifest["finishedAt"] = iso()
    manifest["survivedMinutes"] = gone_at if gone_at is not None else round((time.monotonic() - start) / 60, 1)
    manifest["reclaimed"] = gone_at is not None
    if gone_at is None:
        with ColabApi(load_credentials(profile)) as api:
            api.unassign(endpoint)
        ledger.record("runtime.release", profile=profile.name, name=name, endpoint=endpoint, key=endpoint, run=run_id)
    else:
        ledger.record("runtime.gone", profile=profile.name, name=name, endpoint=endpoint, key=endpoint, run=run_id,
                      note=f"reclaimed after {gone_at} min")
    keepalive.stop(profile, name, quiet=True)
    _store(profile).remove(name)
    write_json(run_dir / "manifest.json", manifest)
    ledger.record("measure.finish", profile=profile.name, run=run_id, key=run_id, ok=True, dir=str(run_dir))
    out.result(manifest, lambda d: print(f"{run_id}: {'reclaimed after' if d['reclaimed'] else 'still up after'} "
                                         f"{d['survivedMinutes']} min"))


# ---- concurrency ----------------------------------------------------------------------------------

def cmd_concurrency(args, out: Output):
    from . import ledger
    from .colab import ColabApi
    from .oauth import load_credentials

    profile = Config.load().resolve(getattr(args, "profile", None))
    shape = _shapes(args.shape)[0]
    run_id = f"{stamp()}-{profile.name}-concurrency-{shape}"
    run_dir = _out_root(args.out) / run_id
    run_dir.mkdir(parents=True)
    ledger.record("measure.start", profile=profile.name, run=run_id, key=run_id, kind="concurrency")
    held: list[str] = []
    refusal = None
    with ColabApi(load_credentials(profile), retries=0) as api:
        try:
            for index in range(args.max):
                try:
                    response, nbh = api.assign(shape=shape)
                except GcError as error:
                    refusal = {"after": index, **error.as_dict()}
                    break
                held.append(response["endpoint"])
                ledger.record("runtime.create", profile=profile.name, name=None, endpoint=response["endpoint"],
                              key=response["endpoint"], shape=shape, nbh=nbh, run=run_id, purpose="concurrency")
                meter = api.ccu_info()
                append_jsonl(run_dir / "steps.jsonl", {"at": iso(), "held": len(held),
                                                       "rate": meter.get("consumptionRateHourly")})
                out.info(f"[{run_id}] holding {len(held)} (rate {meter.get('consumptionRateHourly')} CU/h)")
        finally:
            for endpoint in held:
                try:
                    api.unassign(endpoint)
                    ledger.record("runtime.release", profile=profile.name, endpoint=endpoint, key=endpoint, run=run_id)
                except GcError as error:
                    out.warn(f"release of {endpoint} failed: {error.message}")
    result = {"run": run_id, "shape": shape, "maxHeld": len(held), "refusal": refusal, "limitReached": refusal is not None}
    write_json(run_dir / "manifest.json", result)
    ledger.record("measure.finish", profile=profile.name, run=run_id, key=run_id, ok=True, dir=str(run_dir))
    out.result(result, lambda d: print(f"held {d['maxHeld']} {shape} runtimes at once; "
                                       + (f"refused with {d['refusal']['reason']}" if d["refusal"] else "no refusal")))


def register():
    from .cli import HANDLERS

    def dispatch(args, out):
        return {"run": cmd_run, "summarize": cmd_summarize, "lifetime": cmd_lifetime,
                "concurrency": cmd_concurrency}[args.measure_action](args, out)

    HANDLERS["measure"] = dispatch


register()
