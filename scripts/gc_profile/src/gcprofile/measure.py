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

import base64
import json
import os
import time
import uuid
from importlib import resources
from pathlib import Path

from .config import Config, Profile, data_dir
from .errors import GcError, UsageError, redact
from .fsutil import append_jsonl as _append_jsonl
from .fsutil import iso, read_json, stamp
from .fsutil import write_json as _write_json
from .output import Output, rows_error, table

GUEST_DIR = "/content/gc_profile"
GUEST_FILES = ("probe.py", "bench.py", "microbench.c", "podutils.py")
STEPS = ("probe", "bench", "podutils")
RESULT_MARK = "GCP_RESULT "
# lifetime records a runtime reclaimed only when a check at least this long after the first that found it gone
# still does (about the proxy's measured linger after an unassign, 404 from about 2.3 min).
GONE_CONFIRM_SECONDS = 180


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


def write_json(path: Path, value) -> None:
    """A manifest or result file, with every token or key scrubbed (they are kept and shared)."""
    _write_json(path, redact(value))


def append_jsonl(path: Path, record: dict) -> None:
    """A meter, poll or step row, scrubbed like write_json."""
    _append_jsonl(path, redact(record))


def _out_root(value: str | None) -> Path:
    root = Path(value).expanduser() if value else data_dir() / "measurements"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _new_run_dir(root: Path, label: str) -> tuple[str, Path]:
    """A fresh run directory and its ID: unique even for runs started in the same second."""
    for _ in range(8):
        run_id = f"{stamp()}-{label}-{uuid.uuid4().hex[:4]}"
        try:
            (root / run_id).mkdir(parents=True)
        except FileExistsError:
            continue
        return run_id, root / run_id
    raise GcError("run_dir_exists", f"Could not create a new run directory under {root}.")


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
    """Kernel code that runs a guest script as a child process and streams its output.

    As with `sh` (runtimes.child_cell), an interrupted cell (the idle timeout,
    Ctrl-C) kills the script's whole process group rather than leave it
    running on the kernel, and a background job it leaves cannot hold the cell.
    """
    from .runtimes import child_cell

    return child_cell(["python3", f"{GUEST_DIR}/{script}", *args], cwd="/content", merge_stderr=True,
                      epilogue="print(f'GCP_EXIT {_rc}', flush=True)\n")


def _exec(profile: Profile, name: str, code: str, *, log: Path | None = None,
          idle_timeout: float = 1800) -> tuple[int, str]:
    """Run kernel code, mirroring its output into `log` as it streams."""
    from . import kernel

    handle = open(log, "w", encoding="utf-8") if log else None
    try:
        def sink(text: str) -> None:
            if handle:
                handle.write(redact(text))
                handle.flush()

        result = kernel.execute(profile, name, code, timeout=idle_timeout, on_stdout=sink, on_stderr=sink)
    finally:
        if handle:
            handle.close()
    return result.exit_code, result.stdout + (("\n[stderr]\n" + result.stderr) if result.stderr else "")


def parse_exit(text: str) -> int | None:
    """The guest script's own exit status (the kernel cell itself exits 0)."""
    for line in reversed(text.splitlines()):
        if line.startswith("GCP_EXIT "):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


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


def _steps(value: str) -> list[str]:
    steps = [s.strip() for s in value.split(",") if s.strip()]
    for step in steps:
        if step not in STEPS:
            raise UsageError(f"Unknown step '{step}'. Use: {', '.join(STEPS)}")
    return steps


def _measure_one(profile: Profile, shape: str, steps: list[str], args, out: Output, root: Path, index: int) -> dict:
    from . import ledger
    from .colab import api_for
    from .runtimes import _local_sessions, _store, _write_session, assign_tracked, release_tracked

    # Sign in first: a run that cannot start leaves no directory and no open ledger item.
    api = api_for(profile)
    try:
        run_id, run_dir = _new_run_dir(root, f"{profile.name}-{shape}-{index}")
    except BaseException:
        api.close()
        raise
    manifest: dict = {"schema": 1, "kind": "measure", "run": run_id, "profile": profile.name, "email": profile.email,
                      "shape": shape, "steps": steps, "repeats": args.repeats, "quick": args.quick,
                      "startedAt": iso(), "timings": {}, "results": {}}
    ledger.record("measure.start", profile=profile.name, run=run_id, key=run_id, shape=shape, steps=",".join(steps))
    name = args.reuse or f"m{uuid.uuid4().hex[:5]}"
    created = False
    try:
        manifest["meterBefore"] = _meter(api, run_dir, "before", profile)
        if args.reuse:
            state = _local_sessions(profile).get(name)
            if state is None:
                raise GcError("session_not_found", f"No session '{name}' to reuse.")
            manifest["endpoint"] = state.endpoint
        else:
            out.info(f"[{run_id}] assigning a {shape} runtime...")
            response, _nbh, seconds = assign_tracked(api, profile, shape=shape, name=name, purpose="measure",
                                                     run=run_id)
            created = True
            manifest["timings"]["assignSeconds"] = seconds
            manifest["endpoint"] = response["endpoint"]
            manifest["runtimeId"] = response.get("runtimeId")
            manifest["backend"] = api.backend
            manifest["serverShape"] = response.get("machineShape")
            _write_session(profile, name, response, shape)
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
            if step == "podutils":
                # Pin overrides travel as arguments: GC_PROFILE_PODVM_URL/_SHA256/_IMAGE.
                for flag, env in (("--url", "GC_PROFILE_PODVM_URL"), ("--sha256", "GC_PROFILE_PODVM_SHA256"),
                                  ("--image", "GC_PROFILE_PODVM_IMAGE")):
                    if os.environ.get(env):
                        script_args += [flag, os.environ[env]]
            out.info(f"[{run_id}] {step}...")
            t0 = time.monotonic()
            code, text = _exec(profile, name, _run_code(f"{step}.py", script_args), log=run_dir / f"{step}.log")
            seconds = round(time.monotonic() - t0, 2)
            result = parse_result(text)
            guest_exit = parse_exit(text)
            manifest["timings"][f"{step}Seconds"] = seconds
            manifest["results"][step] = {"ok": result is not None and guest_exit == 0, "kernelExit": code,
                                         "guestExit": guest_exit}
            if result is not None:
                write_json(run_dir / f"{step}.json", result)
            else:
                out.warn(f"[{run_id}] {step} produced no result (guest exit {guest_exit}); "
                         f"see {run_dir / (step + '.log')}")
            _meter(api, run_dir, f"after-{step}", profile)
        manifest["meterEnd"] = _meter(api, run_dir, "end", profile)
    except GcError as error:
        manifest["error"] = error.as_dict()
        out.warn(f"[{run_id}] {error.message}")
    except BaseException as error:  # Ctrl+C or a bug: still release below, then re-raise
        manifest["error"] = {"reason": type(error).__name__, "message": redact(str(error))}
        raise
    finally:
        if created and not args.keep:
            out.info(f"[{run_id}] releasing {manifest.get('endpoint')}...")
            released = release_tracked(api, profile, manifest["endpoint"], name=name, run=run_id,
                                       state=_local_sessions(profile).get(name),
                                       runtime_id=manifest.get("runtimeId"))
            if released["error"] is None:
                _store(profile).remove_if(name, manifest["endpoint"])
            else:
                out.warn(f"[{run_id}] RELEASE FAILED for {manifest['endpoint']}: {released['error']['message']} "
                         f"(retry: gc_profile -p {profile.name} down {manifest['endpoint']})")
            if released.get("tailnetWarning"):
                out.warn(f"[{run_id}] {manifest['endpoint']}: {released['tailnetWarning']}")
            manifest["released"] = {"at": iso(), **released}
        manifest["meterAfter"] = _meter(api, run_dir, "after", profile)
        api.close()
        manifest["finishedAt"] = iso()
        release_ok = not created or args.keep or ((manifest.get("released") or {}).get("error") is None
                                                  and (manifest.get("released") or {}).get("verifiedGone") is not False)
        steps_ok = all((manifest["results"].get(step) or {}).get("ok") for step in steps)
        manifest["ok"] = "error" not in manifest and release_ok and steps_ok
        write_json(run_dir / "manifest.json", manifest)
        ledger.record("measure.finish", profile=profile.name, run=run_id, key=run_id, ok=manifest["ok"],
                      dir=str(run_dir))
    return {"run": run_id, "dir": str(run_dir), "ok": manifest["ok"], "endpoint": manifest.get("endpoint"),
            "session": name if args.keep or args.reuse else None,
            "ratePerHour": (manifest.get("meterUp") or {}).get("consumptionRateHourly"),
            "error": manifest.get("error")}


def cmd_run(args, out: Output):
    from .runtimes import _local_sessions, require_sessions

    steps = _steps(args.only)
    profile = Config.load().resolve(getattr(args, "profile", None))
    require_sessions(profile)  # before any assign: a runtime whose session cannot be saved bills without a name
    shapes = _shapes(args.shape)
    if args.reuse:
        state = _local_sessions(profile).get(args.reuse)
        if state is None:
            raise GcError("session_not_found", f"No session '{args.reuse}' to reuse.")
        shapes = ["highmem" if state.machine_shape == "HIGH_RAM" else "standard"]
    root = _out_root(args.out)
    runs = []
    for shape in shapes:
        for index in range(1, (1 if args.reuse else max(1, args.count)) + 1):
            try:
                runs.append(_measure_one(profile, shape, steps, args, out, root, index))
            except GcError as error:  # e.g. sign-in: keep the runs already done in the answer
                runs.append({"run": None, "shape": shape, "ok": False, "error": error.as_dict()})
            except Exception as error:  # a bug in one run: still report the others (and release: see finally)
                runs.append({"run": None, "shape": shape, "ok": False,
                             "error": {"reason": "internal", "message": f"{type(error).__name__}: {error}"}})
    out.result({"profile": profile.name, "runs": runs},
               lambda d: print(table([[r["run"], "ok" if r["ok"] else "FAILED", r.get("endpoint"), r.get("ratePerHour"),
                                       (r.get("error") or {}).get("message", "")]
                                      for r in d["runs"]], ["RUN", "STATE", "ENDPOINT", "CU/h", "ERROR"])),
               error=rows_error([r for r in runs if not r["ok"]], total=len(runs), what="runs"))


# ---- summarize ------------------------------------------------------------------------------------

def _run_dirs(paths: list[str]) -> list[Path]:
    roots = [Path(p) for p in paths] if paths else [data_dir() / "measurements"]
    found: list[Path] = []
    for root in roots:
        if (root / "manifest.json").exists():
            found.append(root)
        elif root.is_dir():
            found.extend(sorted(p.parent for p in root.glob("*/manifest.json")))
    # Lifetime and concurrency experiments have their own shape; keep them out.
    return [p for p in found if (read_json(p / "manifest.json", default={}) or {}).get("kind", "measure") == "measure"]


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


def _minutes(start: str | None, end: str | None) -> float | None:
    from datetime import datetime as _dt

    try:
        first = _dt.strptime(start, "%Y-%m-%dT%H:%M:%SZ")
        last = _dt.strptime(end, "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None
    return round((last - first).total_seconds() / 60, 1)


def _rate_delta(manifest: dict) -> float | None:
    up = _get(manifest, "meterUp", "consumptionRateHourly")
    before = _get(manifest, "meterBefore", "consumptionRateHourly")
    if isinstance(up, (int, float)) and isinstance(before, (int, float)):
        return round(up - before, 4)
    return up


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
    before = _get(manifest, "meterBefore", "currentBalance")
    after = _get(manifest, "meterAfter", "currentBalance")
    minutes = _minutes(manifest.get("startedAt"), manifest.get("finishedAt"))
    return {
        "run": manifest.get("run", path.name),
        "shape": manifest.get("shape"),
        "ok": "error" not in manifest,
        # The meter is account-wide: this runtime's own rate is the step it added.
        "ratePerHour": _rate_delta(manifest),
        "accountRatePerHour": _get(manifest, "meterUp", "consumptionRateHourly"),
        "minutes": minutes,
        "cuSpent": round(before - after, 4) if isinstance(before, (int, float)) and isinstance(after, (int, float)) else None,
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


SUMMARY_COLUMNS = [("run", "RUN"), ("shape", "SHAPE"), ("ratePerHour", "CU/h"), ("minutes", "MIN"),
                   ("cuSpent", "ACCOUNT CU SPENT"), ("cpuModel", "CPU"),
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
    from .colab import api_for
    from .kernel import remember_proxy
    from .runtimes import (_check_interval, _exec_capture, _liveness, _local_sessions, _store, _write_session,
                           assign_tracked, forget_gone, release_tracked, require_sessions)

    if args.keepalive != "none":
        _check_interval(args.interval)
    if not 0 < args.poll <= 120 or not 0 < args.max_hours <= 168:
        raise UsageError("--poll must be 0-120 minutes and --max-hours 0-168.")
    profile = Config.load().resolve(getattr(args, "profile", None))
    require_sessions(profile)  # before the assign: a runtime whose session cannot be saved bills without a name
    shape = _shapes(args.shape)[0]
    root = _out_root(args.out)
    # Sign in first: an experiment that cannot start leaves no directory and no open ledger item.
    assign_api = api_for(profile)
    try:
        run_id, run_dir = _new_run_dir(root, f"{profile.name}-lifetime-{shape}-{args.keepalive}")
    except BaseException:
        assign_api.close()
        raise
    name = f"life{uuid.uuid4().hex[:4]}"
    manifest = {"schema": 1, "kind": "lifetime", "run": run_id, "profile": profile.name, "shape": shape,
                "keepalive": args.keepalive, "intervalMinutes": args.interval, "pollMinutes": args.poll,
                "warmup": args.warmup, "maxHours": args.max_hours, "startedAt": iso()}
    ledger.record("measure.start", profile=profile.name, run=run_id, key=run_id, shape=shape, kind="lifetime")
    endpoint = None
    gone_at = None
    start = time.monotonic()
    try:
        with assign_api as api:
            response, _nbh, _seconds = assign_tracked(api, profile, shape=shape, name=name, purpose="lifetime",
                                                      run=run_id)
        endpoint = response["endpoint"]
        _write_session(profile, name, response, shape)
        manifest.update(endpoint=endpoint, session=name, assignedAt=iso())
        write_json(run_dir / "manifest.json", manifest)
        if args.warmup:
            manifest["warmupExit"] = _exec_capture(profile, name, "print('warm')", 600).exit_code
        if args.keepalive != "none":
            keepalive.start(profile, name, interval_minutes=args.interval, mode=args.keepalive,
                            max_hours=args.max_hours, experiment=run_id)
        out.info(f"[{run_id}] holding {endpoint}; polling every {args.poll:g} min (keep-alive: {args.keepalive}).")
        start = time.monotonic()
        deadline = start + args.max_hours * 3600
        state = _local_sessions(profile).get(name)
        first_miss = None  # (monotonic, minutes, iso) of the first poll that found it gone, until confirmed
        while time.monotonic() < deadline:
            time.sleep(args.poll * 60)
            try:
                with api_for(profile) as api:
                    # The session as it now stands (its keep-alive may have refreshed the token), else the last.
                    now_state = _local_sessions(profile).get(name)
                    state = now_state if now_state is not None and now_state.endpoint == endpoint else state
                    live = api.refresh_proxy(endpoint)
                    present = live is not None
                    if present:
                        state = remember_proxy(_store(profile), name, state, live)  # fresh for the proxy check
                    elif not api.confirm_gone(**(_liveness(state) if state is not None else {"endpoint": endpoint})):
                        present = True  # not listed, but its proxy answers (or nothing confirms it is gone)
                    meter = api.ccu_info()
            except GcError as error:
                append_jsonl(run_dir / "polls.jsonl", {"at": iso(), "error": error.reason})
                continue
            elapsed = round((time.monotonic() - start) / 60, 1)
            if present:
                first_miss = None
            elif first_miss is None:
                first_miss = (time.monotonic(), elapsed, iso())
            poll = {"at": iso(), "minutes": elapsed, "present": present, "balance": meter.get("currentBalance"),
                    "rate": meter.get("consumptionRateHourly"),
                    "keepalive": keepalive.status(profile, name).get("state")}
            if first_miss is not None:
                poll["firstMissAt"] = first_miss[2]
            append_jsonl(run_dir / "polls.jsonl", poll)
            # Gone only when a second check, GONE_CONFIRM_SECONDS later, still finds it gone: one glitch of the listing
            # and the meter (one Colab service) must not end the run while the runtime bills on untracked.
            if first_miss is not None and time.monotonic() - first_miss[0] >= GONE_CONFIRM_SECONDS:
                gone_at = first_miss[1]
                break
    except BaseException as error:
        manifest["error"] = (error.as_dict() if isinstance(error, GcError)
                             else {"reason": type(error).__name__, "message": redact(str(error))})
        if not isinstance(error, GcError):
            raise
    finally:
        manifest["finishedAt"] = iso()
        manifest["survivedMinutes"] = gone_at if gone_at is not None else round((time.monotonic() - start) / 60, 1)
        manifest["reclaimed"] = gone_at is not None
        keepalive.stop(profile, name, reason=keepalive.MEASUREMENT_FINISHED)
        if endpoint is not None:
            if gone_at is None:
                try:
                    with api_for(profile) as api:
                        manifest["released"] = release_tracked(api, profile, endpoint, name=name, run=run_id,
                                                               state=_local_sessions(profile).get(name))
                    if manifest["released"].get("tailnetWarning"):
                        out.warn(f"[{run_id}] {endpoint}: {manifest['released']['tailnetWarning']}")
                except GcError as error:  # e.g. signed out meanwhile: still write the manifest below
                    manifest["released"] = {"endpoint": endpoint, "released": False, "verifiedGone": None,
                                            "error": error.as_dict()}
            else:
                # As every other confirmed-gone path: also its activity, first miss and tailnet join (its
                # warning goes into the manifest, and so the answer, too).
                tailnet = forget_gone(profile, name, endpoint, note=f"reclaimed after {gone_at} min", run=run_id)
                if tailnet:
                    manifest["tailnetWarning"] = tailnet
                    out.warn(f"[{run_id}] {endpoint}: {tailnet}")
        release_error = (manifest.get("released") or {}).get("error")
        if release_error is None:
            # A runtime that may still bill keeps its name, for `down`; NAME is dropped only while it names it.
            if endpoint is not None:
                _store(profile).remove_if(name, endpoint)
        write_json(run_dir / "manifest.json", manifest)
        ledger.record("measure.finish", profile=profile.name, run=run_id, key=run_id,
                      ok="error" not in manifest and release_error is None, dir=str(run_dir))
    error = manifest.get("error") or release_error
    out.result({k: v for k, v in manifest.items() if k != "error"},
               lambda d: print(f"{run_id}: {'reclaimed after' if d['reclaimed'] else 'still up after'} "
                               f"{d['survivedMinutes']} min"), error=error)


# ---- concurrency ----------------------------------------------------------------------------------

def cmd_concurrency(args, out: Output):
    from . import ledger
    from .colab import api_for
    from .runtimes import assign_tracked, release_tracked

    profile = Config.load().resolve(getattr(args, "profile", None))
    shape = _shapes(args.shape)[0]
    root = _out_root(args.out)
    held: list[str] = []
    refusal = None
    releases: list[dict] = []
    completed = False
    # Sign in first: an experiment that cannot start leaves no directory and no open ledger item.
    with api_for(profile, retries=1) as api:
        run_id, run_dir = _new_run_dir(root, f"{profile.name}-concurrency-{shape}")
        ledger.record("measure.start", profile=profile.name, run=run_id, key=run_id, kind="concurrency")
        try:
            for index in range(args.max):
                try:
                    response, _nbh, _s = assign_tracked(api, profile, shape=shape, name=None, purpose="concurrency",
                                                        run=run_id, force=True)
                except GcError as error:
                    refusal = {"after": index, **error.as_dict()}
                    break
                held.append(response["endpoint"])
                try:
                    meter = api.ccu_info()
                except GcError:
                    meter = {}
                append_jsonl(run_dir / "steps.jsonl", {"at": iso(), "held": len(held),
                                                       "rate": meter.get("consumptionRateHourly"),
                                                       "assignments": meter.get("assignmentsCount")})
                out.info(f"[{run_id}] holding {len(held)} (account rate {meter.get('consumptionRateHourly')} CU/h)")
            completed = True
        finally:
            # Even when interrupted: release what is held, then close the run in the ledger.
            for endpoint in held:
                releases.append(release_tracked(api, profile, endpoint, name=None, run=run_id))
            failed = [r for r in releases if r["error"] is not None or r["verifiedGone"] is False]
            result = {"kind": "concurrency", "run": run_id, "shape": shape, "maxHeld": len(held), "refusal": refusal,
                      "limitReached": bool(refusal and refusal.get("reason") == "too_many_assignments"),
                      "releases": releases, "releaseFailures": len(failed)}
            write_json(run_dir / "manifest.json", result)
            ledger.record("measure.finish", profile=profile.name, run=run_id, key=run_id,
                          ok=completed and not failed, dir=str(run_dir))

    def human(d):
        print(f"held {d['maxHeld']} {shape} runtime(s) at once; "
              + (f"then refused: {d['refusal']['reason']} ({d['refusal']['message']})" if d["refusal"]
                 else "no refusal up to --max"))
        for r in failed:
            print(f"RELEASE FAILED: {r['endpoint']} - retry with gc_profile down {r['endpoint']}")

    out.result(result, human, error=rows_error(failed, total=len(releases), what="releases"))


def register():
    from .cli import HANDLERS

    def dispatch(args, out):
        return {"run": cmd_run, "summarize": cmd_summarize, "lifetime": cmd_lifetime,
                "concurrency": cmd_concurrency}[args.measure_action](args, out)

    HANDLERS["measure"] = dispatch


register()
