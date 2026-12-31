# SPDX-License-Identifier: 0BSD
"""Compare the local 0.2.4 tag with a commit. Run with the project's development Python.

Use tools/speed_compare.py HEAD --json for raw samples. A WORSE figure exits 1.
Redirect JSON to a file, then use --mcp FILE to serve those figures over stdio.
An incomplete comparison exits 2. Each group runs in fresh processes and private profiles.
On Windows run .venv\\Scripts\\python.exe tools/speed_compare.py HEAD from scripts/dot_bridge.
Install the frozen development environment before disconnecting the network. Keep the release tag in the local repository.

Each group runs five pairs by default and turns the order from pair to pair, so that neither revision is always second.
The table shows best and median samples.
The median change must exceed both five percent of baseline and the larger median absolute deviation.
Higher throughput is better. Every other figure favors lower values.
CLI memory is RSS just before exit. MCP times start at process launch for fresh and repeat sessions.
Gateway times cover loopback room turns, including the first response body byte and complete streamed response.
Gateway CPU excludes the load generator. Memory includes the stateless service stand-in.
The timer uses admitted leases, a persistent loopback HTTP service and a simulated hour.
"""

import argparse
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import zipfile
from fractions import Fraction
from pathlib import Path

import psutil

BASE = "refs/tags/dot-bridge-v0.2.4"
PROJECT = Path(__file__).resolve().parents[1]
WORKER = Path(__file__).with_name("speed_workloads.py")
GROUPS = ("cli", "mcp", "gateway", "compute", "copy", "timer")


def schedule(pairs):
    # The side that runs second measures slower for that alone: turn the order from pair to pair.
    for pair in range(pairs):
        yield from ("candidate", "baseline") if pair % 2 else ("baseline", "candidate")


def sample_value(sample):
    """Keep CPU time per turn exact until the result has been classified."""
    if isinstance(sample, dict) and sample.keys() == {"cpu_ns", "turns"}:
        ns, turns = sample["cpu_ns"], sample["turns"]
        if type(ns) is int and ns >= 0 and type(turns) is int and turns > 0:
            return Fraction(ns, 1_000_000 * turns)
    if type(sample) in (int, float) and sample >= 0 and math.isfinite(sample):
        return Fraction(str(sample))
    raise ValueError("Invalid measurement. Check the workload and repeat this group.")


def compare(a, b, higher=False):
    """Use the larger within-revision median absolute deviation, in the original units."""

    def summary(series):
        values = [sample_value(x) for x in series]
        middle = statistics.median(values)
        row = dict(
            samples=[float(v) if isinstance(raw, dict) else raw for raw, v in zip(series, values, strict=True)],
            best=float((max if higher else min)(values)),
            median=middle,
            mad=statistics.median(abs(x - middle) for x in values),
        )

        if any(isinstance(raw, dict) for raw in series):
            row["counters"] = series
        return row

    baseline, candidate = summary(a), summary(b)
    noise = max(baseline["mad"], candidate["mad"])
    middle = baseline["median"]
    threshold = max(noise, middle / 20)
    if candidate["median"] > middle + threshold:
        verdict = "better" if higher else "WORSE"
    elif candidate["median"] < middle - threshold:
        verdict = "WORSE" if higher else "better"
    else:
        verdict = "same"
    for side in (baseline, candidate):
        side.update(median=float(side["median"]), mad=float(side["mad"]))
    return dict(baseline=baseline, candidate=candidate, noise=float(noise), verdict=verdict)


def environment(folder, project):
    # Do not inherit credentials, proxy configuration, profile selectors or Python hooks.
    env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"}}
    git = Path(shutil.which("git")).resolve().parent
    system = str(Path(env["SYSTEMROOT"]) / "System32") if os.name == "nt" else os.defpath
    env["PATH"] = os.pathsep.join([str(git), system])
    for key, child in dict(
        HOME="home",
        USERPROFILE="home",
        CODEX_HOME="profile",
        TMPDIR="tmp",
        TEMP="tmp",
        TMP="tmp",
        LOCALAPPDATA="local",
        APPDATA="roaming",
        XDG_CONFIG_HOME="config",
        XDG_CACHE_HOME="cache",
        XDG_STATE_HOME="state",
    ).items():
        path = folder / child
        path.mkdir(exist_ok=True, parents=True)
        env[key] = str(path)
    env.update(
        PYTHONPATH=os.pathsep.join(str(project / p) for p in ("tests/offline", "src", "tests")),
        PYTHONUTF8="1",
        PYTHONHASHSEED="0",
        NO_PROXY="*",
        GIT_CONFIG_NOSYSTEM="1",
    )
    return env


def revision(ref):
    return subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", ref + "^{commit}"],
        cwd=PROJECT,
        text=True,
        stderr=subprocess.DEVNULL,
    ).strip()


def snapshot(commit, folder):
    folder.mkdir()
    archive = folder / "source.zip"
    subprocess.run(
        ["git", "archive", "--format=zip", "-o", archive, commit, "scripts/dot_bridge", "scripts/cg_profile", "skills"],
        cwd=PROJECT.parents[1],
        check=True,
        stderr=subprocess.DEVNULL,
    )
    with zipfile.ZipFile(archive) as source:
        source.extractall(folder)
    archive.unlink()
    root = folder / "scripts/dot_bridge"
    # Resolve checkout resources from this revision even in a shared editable development environment.
    init = (root / "src/dot_bridge/__init__.py").read_text(encoding="utf-8")
    version = re.search(r'^__version__ = "([^"]+)"', init, re.MULTILINE).group(1)
    meta = root / f"src/dot_bridge-{version}.dist-info/extra_metadata"
    meta.mkdir(parents=True)
    (meta.parent / "METADATA").write_text(f"Name: dot-bridge\nVersion: {version}\n", encoding="utf-8")
    paths = dict(root=root, cloud_worker=root / "cloud_worker")
    paths.update(
        {
            "cg_profile.ps1": folder / "scripts/cg_profile/cg_profile.ps1",
            "SKILL.md": folder / "skills/dot-bridge/SKILL.md",
            "guest_kit/checkpoint.py": root / "src/dot_bridge/compute_checkpoint_guest.py",
        }
    )
    (meta / "checkout.json").write_text(json.dumps(paths, default=str), encoding="utf-8")
    return root


def run_group(root, group, folder):
    with tempfile.TemporaryDirectory(dir=folder) as work:
        proc = subprocess.Popen(
            [sys.executable, "-P", WORKER, group],
            env=environment(Path(work), root),
            cwd=work,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            proc.wait(timeout=1200)
        except BaseException:
            if proc.poll() is None:
                root_process = psutil.Process(proc.pid)
                owned = root_process.children(recursive=True)
                for process in [root_process, *owned]:
                    try:
                        process.kill()
                    except psutil.NoSuchProcess:
                        pass
                proc.wait()
                psutil.wait_procs(owned, timeout=10)
            raise
        if proc.returncode:
            # Only expose the controlled diagnostic, never command output, paths or credentials.
            details = (
                json.loads((Path(work) / "failure.json").read_bytes()) if (Path(work) / "failure.json").exists() else {}
            )
            raise ValueError(
                f"{group} exited {proc.returncode} at {details.get('location', 'startup')} "
                f"({details.get('type', 'process failure')}). Check the local fixtures and rerun this group."
            )
        return json.loads((Path(work) / "metrics.json").read_bytes())


def measure(ref, groups, pairs):
    refs = dict(baseline=revision(BASE), candidate=revision(ref))
    result = dict(revisions=refs, pairs=pairs, python=sys.version.split()[0], rows={}, errors=[])
    with tempfile.TemporaryDirectory(dir=Path.cwd(), prefix="speed-") as folder:
        folder = Path(folder)
        roots = {key: snapshot(commit, folder / key) for key, commit in refs.items()}
        for group in groups:
            samples = {side: [] for side in refs}
            for side in schedule(pairs):
                print(f"{group} {len(samples[side]) + 1}/{pairs} {side}", file=sys.stderr, flush=True)
                try:
                    values = run_group(roots[side], group, folder)
                    if not isinstance(values, dict):
                        raise ValueError("Invalid measurement. Check the workload and repeat this group.")
                    for sample in values.values():
                        sample_value(sample)
                except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                    message = (
                        str(exc)
                        if type(exc) is ValueError
                        else f"{type(exc).__name__}. Check the local environment and repeat."
                    )
                    result["errors"].append(dict(group=group, side=side, pair=len(samples[side]) + 1, message=message))
                    break
                samples[side].append(values)
            else:
                keys = samples["baseline"][0].keys()
                if not keys or any(s.keys() != keys for side in samples.values() for s in side):
                    result["errors"].append(dict(group=group, message="Metric sets differ. Check the workload."))
                    continue
                for name in keys:
                    result["rows"][name] = compare(
                        *([s[name] for s in series] for series in samples.values()), higher=name.endswith("requests/s")
                    )
    return result


def serve_report(report):
    """Expose the operator-selected report to a local MCP client."""
    tool = dict(
        name="speed_compare",
        description="Read the saved speed comparison.",
        inputSchema=dict(type="object", properties={}, additionalProperties=False),
    )
    content = dict(structuredContent=report, content=[dict(type="text", text=json.dumps(report))])
    for line in sys.stdin:
        ident = None
        try:
            request = json.loads(line)
            if (
                not isinstance(request, dict)
                or request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str)
            ):
                reply = dict(error=dict(code=-32600, message="Invalid JSON-RPC request."))
            elif "id" not in request:
                continue
            else:
                ident = request["id"]
                method, params = request["method"], request.get("params", {})
                if method == "initialize":
                    reply = dict(
                        result=dict(
                            protocolVersion="2025-06-18",
                            capabilities=dict(tools={}),
                            serverInfo=dict(name="speed-compare", version="1"),
                        )
                    )
                elif method == "tools/list":
                    reply = dict(result=dict(tools=[tool]))
                elif method == "ping":
                    reply = dict(result={})
                elif method == "tools/call":
                    if (
                        isinstance(params, dict)
                        and params.get("name") == tool["name"]
                        and params.get("arguments", {}) == {}
                    ):
                        reply = dict(result=content)
                    else:
                        reply = dict(error=dict(code=-32602, message="Call speed_compare with empty arguments."))
                else:
                    reply = dict(error=dict(code=-32601, message="Unknown method."))
        except ValueError:
            reply = dict(error=dict(code=-32700, message="Invalid JSON."))
        print(json.dumps(dict(jsonrpc="2.0", id=ident, **reply)), flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("commit", nargs="?")
    parser.add_argument("--pairs", type=int, default=5)
    parser.add_argument(
        "--group", action="append", choices=GROUPS, help="Run only this workload. Repeat to select more."
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true")
    output.add_argument("--mcp", type=Path, metavar="FILE", help="Serve a saved JSON report over stdio.")
    args = parser.parse_args()
    if args.mcp:
        if args.commit or args.group:
            parser.error("Give --mcp only the saved report.")
        try:
            report = json.loads(args.mcp.read_bytes())
            if (
                not isinstance(report, dict)
                or not isinstance(report.get("rows"), dict)
                or not isinstance(report.get("errors"), list)
            ):
                raise ValueError
        except (ValueError, OSError):
            parser.error("Could not read a comparison. Supply a file written with --json.")
        return serve_report(report)
    if not args.commit:
        parser.error("Supply the commit to compare with 0.2.4.")
    if args.pairs < 3:
        parser.error("Use at least three pairs to measure noise.")
    try:
        result = measure(args.commit, dict.fromkeys(args.group or GROUPS), args.pairs)
    except (OSError, subprocess.SubprocessError, zipfile.BadZipFile):
        result = dict(
            rows={}, errors=[dict(message="Could not prepare local revisions. Check the tag, commit and free space.")]
        )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print("Figure | 0.2.4 best / median | candidate best / median | noise | result")
        for name, row in result["rows"].items():
            figures = [f"{row[side]['best']:.5g} / {row[side]['median']:.5g}" for side in ("baseline", "candidate")]
            print(name, *figures, f"{row['noise']:.5g}", row["verdict"], sep=" | ")
        for error in result["errors"]:
            print(error.get("group", "setup"), error["message"], file=sys.stderr)
    return 2 if result["errors"] else int(any(row["verdict"] == "WORSE" for row in result["rows"].values()))


if __name__ == "__main__":
    sys.exit(main())
