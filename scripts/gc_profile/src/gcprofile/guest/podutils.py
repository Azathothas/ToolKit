#!/usr/bin/env python3
"""Exercise the PodUtils podvm runtime (and, through it, podos) in a guest.

Usage (inside the guest)::

    python3 podutils.py [--tiers machine,runsc|none] [--image alpine:latest]
                        [--base DIR] [--deadline SECONDS]

Steps: download the pinned podvm release binary over HTTPS, verify its
SHA-256 (refuse to run anything on a mismatch), install it into a fresh
temporary directory (never a system path), then run and record:

* ``podvm --version`` and ``podvm version --verbose``
* ``podvm probe --json`` (findings) and ``podvm probe`` (the selected rung)
* ``podvm doctor`` and ``podvm doctor store_exec``
* ``podvm system info --format ...`` (rung that would be / is entered)
* ``podvm run --rm --verbose --report F alpine:latest /bin/echo hello``
  (the quick-start of the podvm README), on the default ladder and then
  once per ``--tiers`` entry with ``--podvm-tier=T``. The machine tier boots
  a guest on podvm's pinned podos kernel and static QEMU (KVM where
  /dev/kvm opens, else TCG); runsc is the gVisor tier.

Everything podvm writes goes to the temporary directory: PODVM_STORE,
XDG_* and TMPDIR point there. At the end ``container prune`` and
``image prune -a`` run, leftover processes that reference the directory are
killed and the directory is removed, also on SIGTERM/SIGINT/SIGHUP.

Progress goes to stderr; the last stdout line is ``GCP_RESULT {json}``.
Standard library only; importing this module has no side effects.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

# --------------------------------------------------------------------------
# Pin: podvm nightly prerelease v0.2.0-beta.43 (published 2026-12-05).
# SHA-256 from the release's SHA256SUMS and podvm-x86_64.sha256, and checked
# against a fresh download of the asset.
# --------------------------------------------------------------------------
PODVM_TAG = "v0.2.0-beta.43"
PODVM_ASSET = "podvm-x86_64"
PODVM_URL = "https://github.com/PodUtils/podvm/releases/download/v0.2.0-beta.43/podvm-x86_64"
PODVM_SHA256 = "0e639148ca80298af1a70c354c644bfd314d2bf36b33cf27cca3e0777bd50efe"
PODVM_SIZE = 9706136

SCHEMA = 1
KIND = "podutils"
VERSION = "1"
RESULT_PREFIX = "GCP_RESULT "
USER_AGENT = "gc-profile-podutils/1"
SUPPORTED_MACHINES = ("x86_64", "amd64")
DEFAULT_IMAGE = "alpine:latest"
TEST_COMMAND = ("/bin/echo", "hello")
DEFAULT_TIERS = "machine,runsc"
KNOWN_TIERS = ("machine", "runsc", "pvm", "emulate", "syscall", "incus")
TAIL_LIMIT = 4096
MAX_RUN_TIMEOUT = 300.0
SYSTEM_INFO_FORMAT = "{{.Version}} {{.Rung}} {{.EnteredRung}} {{.Platform}} {{.Kernel}}"
SYSTEM_INFO_FIELDS = ("version", "rung", "enteredRung", "platform", "kernel")


class Interrupted(BaseException):
    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


def _raise_interrupted(signum, _frame):
    raise Interrupted(signum)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def utc_now():
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def log(message):
    sys.stderr.write(message + "\n")
    sys.stderr.flush()


def describe_exception(exc, limit=300):
    return "{}: {}".format(type(exc).__name__, exc)[:limit]


def tail(text, limit=TAIL_LIMIT):
    if not text:
        return None
    return text[-limit:] if len(text) > limit else text


def json_safe(value):
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [json_safe(item) for item in sorted(value, key=str)]
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def format_result_line(payload):
    body = json.dumps(json_safe(payload), separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return RESULT_PREFIX + body


def parse_json_output(text):
    """The JSON document in ``text``: whole text, else from the first ``{``."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        pass
    start = text.find("{")
    if start < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(text[start:])[0]
    except ValueError:
        return None


def find_rung_fields(document, max_depth=3):
    """Scalar values under keys naming a rung, tier or selection, by key path."""
    found = {}

    def walk(node, path, depth):
        if depth > max_depth:
            return
        if isinstance(node, dict):
            for key, value in node.items():
                child = "{}.{}".format(path, key) if path else str(key)
                lowered = str(key).lower()
                if any(word in lowered for word in ("rung", "tier", "selected")) and \
                        (value is None or isinstance(value, (str, int, float, bool))):
                    found[child] = value
                walk(value, child, depth + 1)

    walk(document, "", 0)
    return found


def parse_system_info(text):
    """Split the ``system info --format`` line into named fields."""
    line = next((item.strip() for item in (text or "").splitlines() if item.strip()), "")
    parts = line.split(None, len(SYSTEM_INFO_FIELDS) - 1)
    if len(parts) != len(SYSTEM_INFO_FIELDS):
        return {"raw": line or None}
    fields = dict(zip(SYSTEM_INFO_FIELDS, parts))
    fields["raw"] = line
    return fields


def parse_tiers(text):
    """``"machine,runsc"`` -> list; ``"none"`` or empty -> []."""
    items = [item.strip() for item in (text or "").split(",") if item.strip()]
    if items == ["none"]:
        return []
    unknown = [item for item in items if item not in KNOWN_TIERS]
    if unknown:
        raise ValueError("unknown tier(s): {}".format(", ".join(unknown)))
    return items


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_verified(url, destination, expected_sha256, expected_size, timeout=60.0):
    """Stream ``url`` to ``destination`` and keep it only if the SHA-256 matches."""
    record = {"url": url, "expectedSha256": expected_sha256, "expectedBytes": expected_size}
    partial = destination + ".part"
    digest = hashlib.sha256()
    total = 0
    began = time.perf_counter()
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, open(partial, "wb") as out:
            record["status"] = response.status
            record["finalUrlHost"] = urllib.parse.urlparse(response.geturl()).hostname
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if expected_size is not None and total > expected_size + (1 << 20):
                    raise ValueError("download exceeds the pinned size of {} bytes".format(expected_size))
                digest.update(chunk)
                out.write(chunk)
    except Exception as exc:
        record["verified"] = False
        record["error"] = describe_exception(exc)
        if os.path.exists(partial):
            os.unlink(partial)
        return record
    record["seconds"] = round(time.perf_counter() - began, 3)
    record["bytes"] = total
    record["sha256"] = digest.hexdigest()
    if record["sha256"] != expected_sha256 or (expected_size is not None and total != expected_size):
        os.unlink(partial)
        record["verified"] = False
        record["error"] = "sha256/size mismatch: refusing to run the download"
        return record
    os.chmod(partial, 0o755)
    os.replace(partial, destination)
    record["verified"] = True
    return record


def _kill_process_group(proc):
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def run_step(argv, timeout, env, cwd, display_argv=None):
    """Run one podvm command in its own session and record the outcome."""
    record = {"argv": list(display_argv or argv), "rc": None}
    began = time.monotonic()
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=env, cwd=cwd, start_new_session=True)
    except OSError as exc:
        record["error"] = describe_exception(exc)
        record["seconds"] = round(time.monotonic() - began, 3)
        return record, "", ""
    try:
        out, err = proc.communicate(timeout=timeout)
        record["rc"] = proc.returncode
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        record["timedOut"] = True
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out, err = b"", b""
    except BaseException:
        _kill_process_group(proc)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        raise
    record["seconds"] = round(time.monotonic() - began, 3)
    stdout = (out or b"").decode("utf-8", "replace")
    stderr = (err or b"").decode("utf-8", "replace")
    if stdout:
        record["stdoutTail"] = tail(stdout)
    if stderr:
        record["stderrTail"] = tail(stderr)
    return record, stdout, stderr


def processes_referencing(path):
    """PIDs (other than ours) whose executable, cwd or argv mention ``path``."""
    found = []
    if not os.path.isdir("/proc"):
        return found
    own = os.getpid()
    for name in os.listdir("/proc"):
        if not name.isdigit() or int(name) == own:
            continue
        base = os.path.join("/proc", name)
        hit = False
        for link in ("exe", "cwd"):
            try:
                if os.readlink(os.path.join(base, link)).startswith(path):
                    hit = True
            except OSError:
                pass
        if not hit:
            try:
                with open(os.path.join(base, "cmdline"), "rb") as handle:
                    hit = path.encode() in handle.read(65536)
            except OSError:
                pass
        if hit:
            found.append(int(name))
    return found


def unmount_under(path):
    """Lazily unmount whatever podvm left mounted below ``path`` (deepest first)."""
    targets = []
    try:
        with open("/proc/self/mountinfo") as handle:
            for line in handle:
                fields = line.split()
                if len(fields) > 4:
                    point = fields[4].replace("\\040", " ")
                    if point == path or point.startswith(path.rstrip("/") + "/"):
                        targets.append(point)
    except OSError:
        return []
    for target in sorted(set(targets), key=len, reverse=True):
        try:
            subprocess.run(["umount", "-l", target], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass
    return sorted(set(targets))


def sample_leftovers(path, limit=8):
    """A few paths that survived removal, with why (for the report, not for retrying)."""
    found = []
    for root, dirs, files in os.walk(path):
        for name in files + dirs:
            full = os.path.join(root, name)
            try:
                info = os.lstat(full)
                found.append({"path": full[len(path):] or "/", "mode": oct(info.st_mode)})
            except OSError as exc:
                found.append({"path": full[len(path):], "error": describe_exception(exc, 80)})
            if len(found) >= limit:
                return found
    return found


def remove_tree(path):
    """rmtree that first makes read-only directories (extracted rootfs) writable."""
    def retry(function, target, _error):
        try:
            os.chmod(os.path.dirname(target), 0o700)
        except OSError:
            pass
        try:
            if function in (os.unlink, os.remove, os.rmdir):
                function(target)
            elif os.path.isdir(target) and not os.path.islink(target):
                os.chmod(target, 0o700)  # an unlistable directory: open it up, then retry
                shutil.rmtree(target, ignore_errors=True)
        except OSError:
            pass

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)
    return not os.path.exists(path)


# --------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------


class PodvmSession(object):
    def __init__(self, workdir, deadline):
        self.workdir = workdir
        self.deadline = deadline
        self.bin_dir = os.path.join(workdir, "bin")
        self.binary = os.path.join(self.bin_dir, "podvm")
        self.store = os.path.join(workdir, "store")
        self.reports = os.path.join(workdir, "reports")
        for directory in (self.bin_dir, self.store, self.reports):
            os.makedirs(directory, mode=0o700, exist_ok=True)
        env = dict(os.environ)
        for variable, sub in (("XDG_DATA_HOME", "xdg/data"), ("XDG_CACHE_HOME", "xdg/cache"),
                              ("XDG_CONFIG_HOME", "xdg/config"), ("XDG_STATE_HOME", "xdg/state"),
                              ("XDG_RUNTIME_DIR", "xdg/run"), ("TMPDIR", "tmp")):
            directory = os.path.join(workdir, sub)
            os.makedirs(directory, mode=0o700, exist_ok=True)
            env[variable] = directory
        env["PODVM_STORE"] = self.store
        env["NO_COLOR"] = "1"
        env["PATH"] = self.bin_dir + os.pathsep + env.get("PATH", "")
        self.env = env

    def remaining(self):
        return self.deadline - time.monotonic()

    def step(self, args, timeout, ignore_deadline=False):
        """Run ``podvm ARGS``; returns (record, stdout, stderr)."""
        if not ignore_deadline:
            left = self.remaining()
            if left < 10:
                return {"argv": ["podvm"] + list(args), "skipped": "overall deadline reached"}, "", ""
            timeout = min(timeout, left)
        log("podutils: podvm {}".format(" ".join(args)))
        return run_step([self.binary] + list(args), timeout, self.env, self.workdir, ["podvm"] + list(args))

    def run_payload(self, image, tier=None):
        label = tier or "default"
        report_path = os.path.join(self.reports, "run-{}.json".format(label))
        args = ["run", "--rm", "--verbose", "--report", report_path]
        if tier:
            args.append("--podvm-tier=" + tier)
        args += [image] + list(TEST_COMMAND)
        record, stdout, _ = self.step(args, MAX_RUN_TIMEOUT)
        record["ok"] = record.get("rc") == 0 and "hello" in stdout.split()
        if os.path.exists(report_path):
            try:
                with open(report_path, "r", encoding="utf-8", errors="replace") as handle:
                    report = json.loads(handle.read(1 << 20))
                record["report"] = report
                record["reportRungFields"] = find_rung_fields(report)
            except ValueError as exc:
                record["reportError"] = describe_exception(exc)
        return record


def default_store_path():
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(data_home, "podvm")


def exercise(session, image, tiers, result):
    """All podvm steps after a verified install; fills ``result`` in place."""
    steps = result["steps"]
    record, stdout, _ = session.step(["--version"], 30)
    steps["version"] = record
    result["podvmVersion"] = next((line.strip() for line in stdout.splitlines() if line.strip()), None)
    steps["versionVerbose"] = session.step(["version", "--verbose"], 30)[0]

    record, stdout, _ = session.step(["probe", "--json"], 180)
    document = parse_json_output(stdout)
    if document is not None:
        record["json"] = document
        record["rungFields"] = find_rung_fields(document)
        record.pop("stdoutTail", None)
    steps["probeJson"] = record
    record, stdout, _ = session.step(["probe"], 180)
    steps["probe"] = record
    result["selectedRung"] = next((line.strip() for line in stdout.splitlines() if line.strip()), None)

    steps["doctor"] = session.step(["doctor"], 180)[0]
    steps["doctorStoreExec"] = session.step(["doctor", "store_exec"], 60)[0]
    record, stdout, _ = session.step(["system", "info", "--format", SYSTEM_INFO_FORMAT], 60)
    steps["systemInfo"] = record
    result["systemInfo"] = parse_system_info(stdout)

    result["run"] = session.run_payload(image)
    result["tiers"] = {}
    for tier in tiers:
        result["tiers"][tier] = session.run_payload(image, tier)
    steps["systemDf"] = session.step(["system", "df"], 60)[0]


def cleanup(session, workdir, default_store_existed):
    record = {}
    if session is not None and os.path.exists(session.binary):
        record["containerPrune"] = session.step(["container", "prune", "-f"], 60, ignore_deadline=True)[0]
        record["imagePrune"] = session.step(["image", "prune", "-a", "-f"], 120, ignore_deadline=True)[0]
    leftovers = processes_referencing(workdir)
    for pid in leftovers:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    record["killedProcesses"] = leftovers
    if leftovers:
        time.sleep(1.0)
    record["unmounted"] = unmount_under(workdir)
    record["workdirRemoved"] = remove_tree(workdir) if os.path.exists(workdir) else True
    if not record["workdirRemoved"]:
        record["leftovers"] = sample_leftovers(workdir)
    store = default_store_path()
    record["defaultStore"] = {"path": store, "existedBefore": default_store_existed, "existsAfter": os.path.exists(store)}
    if not default_store_existed and os.path.exists(store):
        record["defaultStore"]["removed"] = remove_tree(store)
    return record


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Exercise the pinned PodUtils podvm release in this guest")
    parser.add_argument("--tiers", default=DEFAULT_TIERS,
                        help="extra --podvm-tier runs after the default ladder ({}; 'none' for none)".format(
                            ",".join(KNOWN_TIERS)))
    parser.add_argument("--image", default=DEFAULT_IMAGE, help="image for the quick-start run")
    parser.add_argument("--url", default=PODVM_URL, help="podvm binary URL (a mirror of the pinned release)")
    parser.add_argument("--sha256", default=PODVM_SHA256, help="expected SHA-256 of the binary at --url")
    parser.add_argument("--size", type=int, default=None,
                        help="expected size in bytes (default: the pinned size, or unchecked with a custom --sha256)")
    parser.add_argument("--base", default=None, help="parent of the temporary work directory (default: system temp)")
    parser.add_argument("--deadline", type=float, default=1500.0,
                        help="overall seconds after which remaining podvm steps are skipped (cleanup still runs)")
    args = parser.parse_args(argv)
    try:
        args.tiers = parse_tiers(args.tiers)
    except ValueError as exc:
        parser.error(str(exc))
    return args


def _install_signal_handlers(handler):
    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is not None:
            signal.signal(signum, handler)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    expected_size = args.size if args.size is not None else (PODVM_SIZE if args.sha256 == PODVM_SHA256 else None)
    started = time.monotonic()
    machine = platform.machine().lower()
    result = {
        "schema": SCHEMA, "kind": KIND, "version": VERSION, "startedAt": utc_now(),
        "pin": {"tool": "podvm", "tag": PODVM_TAG if args.sha256 == PODVM_SHA256 else "custom", "asset": PODVM_ASSET,
                "url": args.url, "sha256": args.sha256, "bytes": expected_size},
        "host": {
            "machine": machine,
            "kvmExists": os.path.exists("/dev/kvm"),
            "kvmAccessible": os.access("/dev/kvm", os.R_OK | os.W_OK) if os.path.exists("/dev/kvm") else False,
            "euid": os.geteuid() if hasattr(os, "geteuid") else None,
        },
        "image": args.image, "tiersRequested": args.tiers, "steps": {}, "ok": False,
    }
    exit_code = 0
    workdir = None
    session = None
    default_store_existed = os.path.exists(default_store_path())
    _install_signal_handlers(_raise_interrupted)
    try:
        if machine not in SUPPORTED_MACHINES:
            result["error"] = "no pinned podvm binary for machine {}".format(machine)
        else:
            workdir = tempfile.mkdtemp(prefix="gcp-podutils-", dir=args.base)
            result["workdir"] = workdir
            session = PodvmSession(workdir, started + args.deadline)
            log("podutils: downloading {} {}".format(PODVM_ASSET, PODVM_TAG))
            download = download_verified(args.url, session.binary, args.sha256, expected_size)
            result["download"] = download
            if not download.get("verified"):
                result["error"] = download.get("error") or "download not verified"
            else:
                result["installedSha256"] = sha256_file(session.binary)
                exercise(session, args.image, args.tiers, result)
                result["ok"] = bool((result.get("run") or {}).get("ok"))
    except Interrupted as exc:
        signame = signal.Signals(exc.signum).name
        log("podutils: interrupted by {}".format(signame))
        result["interrupted"] = signame
        exit_code = 128 + exc.signum
    except Exception as exc:
        result["error"] = describe_exception(exc)
    finally:
        _install_signal_handlers(signal.SIG_IGN)
        if workdir is not None:
            try:
                result["cleanup"] = cleanup(session, workdir, default_store_existed)
            except Exception as exc:
                result["cleanup"] = {"error": describe_exception(exc)}
        _install_signal_handlers(signal.SIG_DFL)
    result["finishedAt"] = utc_now()
    result["durationSeconds"] = round(time.monotonic() - started, 3)
    tier_summary = ", ".join("{}={}".format(tier, (entry or {}).get("ok")) for tier, entry in (result.get("tiers") or {}).items())
    log("podutils: version={} selectedRung={} run ok={} tiers: {} kvm={}".format(
        result.get("podvmVersion"), result.get("selectedRung"), (result.get("run") or {}).get("ok"),
        tier_summary or "none", result["host"]["kvmExists"]))
    sys.stdout.write(format_result_line(result) + "\n")
    sys.stdout.flush()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
