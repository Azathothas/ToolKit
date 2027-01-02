# SPDX-License-Identifier: 0BSD
"""What is left on machines, in one table, before they end: `compute unsaved` and `compute down` for several names.

Work in Git and files outside the outputs come from the look of `compute down` (compute_unsaved). This adds what runs
in containers, the volumes, and the large new files by name, because an archive that was packed a minute ago is what a
user forgets. It also words what `compute down` left behind."""

import json
import subprocess
import time

from . import compute_fleet_look as fleet_look
from . import compute_unsaved as unsaved
from .compute_errors import NO_ACTIVE_RECORD, printable
from .compute_unsaved import Undecided, plural, size_text
from .errors import BridgeError, ValidationError
from .guest_kit.save_rules import OWN_HOME, tool_source

AT_ONCE = 16
ENDS_AT_ONCE = 8
HOLDINGS_S = 40
QUICK_S = 15  # For `--yes`: a machine that does not answer delays its end no longer than that.

# Arguments: the handle, the seconds to look. A file counts if it is newer than the first start of the lease, as in
# compute_unsaved.LOOK. Docker can need root, and a rootless podman is asked as the user.
HOLDINGS = r"""
import json,os,shutil,socket,subprocess,sys,time
until=time.monotonic()+float(sys.argv[2]); home=os.path.realpath(os.path.expanduser("~"))
since=0.0
for key in (os.path.join(home,".local/state/dot-bridge-cloud-worker/leases",sys.argv[1],"host"),"/etc/ssh/ssh_host_ed25519_key"):
    try: since=os.stat(key).st_mtime; break
    except OSError: pass
def run(*argv):
    left=until-time.monotonic()
    if left<=0: raise TimeoutError
    done=subprocess.run(argv,stdin=subprocess.DEVNULL,capture_output=True,text=True,errors="replace",timeout=left)
    if done.returncode: raise OSError(argv[0])
    return done.stdout.splitlines()
def size(path):
    for root in ([],["sudo","-n"]):
        try: return int(run(*root,"du","-sk",path)[-1].split()[0])*1024
        except (OSError,ValueError,IndexError,TimeoutError,subprocess.TimeoutExpired): pass
def docker_runs():
    try:
        with socket.socket(socket.AF_UNIX) as s: s.settimeout(5); s.connect(sys.argv[3] if len(sys.argv)>3 else "/var/run/docker.sock")
    except (FileNotFoundError,ConnectionRefusedError): return False
    except OSError: pass
    return True
containers,volumes,files,missed=[],[],[],[]
# Job inventory
jobs,job_misses=job_inventory(home,until)
missed.extend(job_misses)
jobs=sorted(sorted(jobs,key=lambda j:(not j[1],j[0]))[:50])
for tool in ("docker","podman"):
    if not shutil.which(tool): continue
    # A program that nobody used yet has nothing. Asking podman would make its folder, and docker answers only if it runs.
    if tool=="podman" and not os.path.isdir(home+"/.local/share/containers/storage"): continue
    if tool=="docker" and not docker_runs():
        for root in ([],["sudo","-n"]):
            try:
                volumes+=[[os.path.basename(p)[:120],size(p)] for p in run(*root,"find","/var/lib/docker/volumes","-mindepth","1","-maxdepth","1","-type","d")]
                break
            except (OSError,TimeoutError,subprocess.TimeoutExpired): pass
        continue
    for call in ([tool],["sudo","-n",tool]) if tool=="docker" else ([tool],):
        try:
            containers+=[line[:120] for line in run(*call,"ps","--format","{{.Names}} ({{.Image}})") if line]
            names=run(*call,"volume","ls","-q")
            for line in run(*call,"volume","inspect","--format","{{.Name}}\t{{.Mountpoint}}",*names) if names else ():
                name,_,path=line.partition("\t")
                volumes.append([name[:120],size(path)])
            break
        except (OSError,TimeoutError,subprocess.TimeoutExpired): pass
    else: missed.append(tool)
skip={".cache",".cargo",".rustup",".npm",".venv","node_modules","__pycache__"}
own=tuple(os.path.join(home,name) for name in OWN_HOME)
settings=(home+"/.local",home+"/.config")
seen=set()
for root in dict.fromkeys([home,*(sys.argv[4:] or ["/workspace","/srv","/opt","/mnt","/tmp"])]):
    try: device=os.stat(root).st_dev
    except OSError: continue
    for folder,inner,names in os.walk(root):
        if time.monotonic()>until: missed.append(root); break
        if {"HEAD","objects","refs"}<=set(inner+names): inner[:]=[]; continue  # A bare repository. The other look asks Git.
        inner[:]=[n for n in inner if n not in skip and n!=".git" and os.path.join(folder,n) not in ("/workspace",home,*own) and not (folder.startswith(settings) and tool_folder(Path(folder,n),Path(home)))]
        for name in names:
            path=os.path.join(folder,name)
            try: info=os.lstat(path)
            except OSError: continue
            if info.st_dev!=device or info.st_size<20*10**6 or max(info.st_mtime,info.st_ctime)<=since: continue
            if folder.startswith(settings) and tool_file(Path(path),Path(home)): continue
            if info.st_mode&0o170000!=0o100000 or (info.st_dev,info.st_ino) in seen: continue
            seen.add((info.st_dev,info.st_ino)); files.append([path,min(info.st_size,info.st_blocks*512)])
# A file that Git has is no loss: the other look tells changes and commits that no remote has.
repos={}
for path,_ in files:
    top=os.path.dirname(path)
    while top!="/" and not os.path.exists(top+"/.git"): top=os.path.dirname(top)
    if top!="/": repos.setdefault(top,[]).append(os.path.relpath(path,top))
tracked=set()
for top,names in repos.items():
    for at in range(0,len(names),200):
        try: known=run("git","--literal-pathspecs","-c","safe.directory=*","-c","core.fsmonitor=false","-C",top,"ls-files","-z","--",*names[at:at+200])
        except (OSError,TimeoutError,subprocess.TimeoutExpired): continue  # Then they count.
        tracked.update(os.path.join(top,name) for name in "\n".join(known).split("\0") if name)
files=sorted((f for f in files if f[0] not in tracked),key=lambda f:-f[1])
out=dict(jobs=jobs,containers=containers[:50],volumes=volumes[:50],files=files[:20],large_files=len(files),missed=missed)
print(json.dumps(json.loads(json.dumps(out,ensure_ascii=False).encode("utf-8","replace"))))
""".replace("# Job inventory", f"OWN_HOME={OWN_HOME!r}\n" + tool_source() + unsaved.JOB_INVENTORY)


def holdings(manager, row, limit_s=None):
    """Jobs, containers, volumes and large new files, or a sentence why nobody knows."""
    most = HOLDINGS_S if limit_s is None else max(1, limit_s)
    argv = ["/usr/bin/python3", "-IB", "-c", HOLDINGS, row["compute"]["generation"], str(most * 3 / 4)]
    try:
        reply = fleet_look.on_machine(manager, row, argv, most, strict=limit_s is not None)
        if reply.get("exit_code") != 0:
            return None, "the command did not finish"
        found = unsaved.sane(json.loads(reply["stdout"]))
        found.setdefault("jobs", [])
        if not all(isinstance(name, str) and isinstance(running, bool) for name, running in found["jobs"]):
            raise ValueError
        for name, size in (*found["volumes"], *found["files"]):
            if not isinstance(name, str) or not isinstance(size, (int, type(None))):
                raise ValueError
        if not all(isinstance(text, str) for text in (*found["containers"], *found["missed"])):
            raise ValueError
        return found, None
    except Exception as exc:  # noqa: BLE001 - this only adds to the look for unsaved work
        slow = isinstance(exc, (subprocess.TimeoutExpired, TimeoutError))
        return None, "that took too long" if slow else fleet_look.failure(exc)["reason"]


def remains(manager, lease, *, skip_copy=False, quick=False):
    """What only exists on one machine: {"state": found, empty, unknown or gone, "unsaved": the look, ...}."""
    from .compute_draft import compute_receipt, local, other_build

    worker, row, began = None, None, time.monotonic()
    try:
        from .compute_session import is_surely_empty, resolve_handle

        worker = resolve_handle(manager, lease)
        row = manager.record(worker)
        if not row:
            return {"state": "gone", "handle": worker}
        member = compute_receipt(row)
        if other_build(row):
            return {
                "state": "unknown",
                "handle": worker,
                "why": "Use the build that created this lease to inspect its work.",
            }
        if row.get("state") != "running":
            return {"state": "gone", "handle": worker}  # Its end was decided before, or nobody could use it yet.
        local(manager, worker, row)
        if is_surely_empty(member):
            return {"state": "gone", "handle": worker}  # Its disk is new and empty.
        outputs = [] if skip_copy else member.get("outputs", ["outputs"])
        if quick:
            found = unsaved.look(manager, row, outputs, limit=min(unsaved.ANSWER_S, QUICK_S))
        else:
            if unsaved.gone(manager, worker, row):
                return {"state": "gone", "handle": worker}
            found = unsaved.look(manager, row, outputs)
    except Undecided as doubt:
        return {"state": "unknown", "handle": worker, "why": str(doubt)}
    except (BridgeError, OSError, ValueError, KeyError, TypeError) as exc:
        return {"state": "unknown", "handle": worker, "why": fleet_look.failure(exc)["detail"]}
    kept = bool(found["repositories"] or found["data"])
    state = "found" if kept else "empty" if found["complete"] else "unknown"
    out = {"state": state, "handle": worker, "unsaved": found}
    if state == "unknown":
        out["why"] = "these parts could not be looked at: " + ", ".join(found.get("unfinished") or ["the rest"])
    left = QUICK_S - (time.monotonic() - began) if quick else None
    out["copied"] = [f"/workspace/{name}" for name in outputs]  # The end itself copies these.
    out["holdings"], why = holdings(manager, row, left)
    if why:
        out["holdings_unknown"] = why
    return out


def held(seen, *, jobs="running"):
    """Whatever is on a machine beside the unsaved files, in words. `jobs`: only those that run, or every one but the
    setup, whose output is on the machine alone."""
    found = seen.get("holdings") or {}
    out = [
        f"{'running ' if running else ''}job {name}"
        for name, running in found.get("jobs") or ()
        if (running if jobs == "running" else running or name.partition(".")[0] != "setup")
    ]
    out += [f"running container {text}" for text in found.get("containers") or ()]
    out += [
        f"volume {name} {'of unknown size' if size is None else size_text(size)}"
        for name, size in found.get("volumes") or ()
    ]
    # Each large file by its name, also one that the look for unsaved work leaves out: below `build` or `out`, or one that
    # Git ignores. Only what the end copies, and what that look names itself, is not said again.
    named = {item["path"] for item in (seen.get("unsaved") or {}).get("data") or ()}
    copied = tuple(root + "/" for root in seen.get("copied") or ())
    out += [
        f"{path} {size_text(size)}"
        for path, size in found.get("files") or ()
        if path not in named and not path.startswith(copied)
    ]
    if (more := found.get("large_files", 0) - len(found.get("files") or ())) > 0:
        out.append(f"{more} more large files")
    return out


def unknown(seen):
    """What nobody knows about this machine, as the end of a sentence with `because`, or None."""
    if seen["state"] == "unknown":
        return seen["why"]
    if why := seen.get("holdings_unknown"):
        return f"its jobs, containers and volumes could not be looked at ({why})"
    if missed := (seen.get("holdings") or {}).get("missed"):
        return f"these parts could not be looked at: {', '.join(missed)}"
    return None


def unseen(seen):
    """Work was found, and a part of the machine could not be looked at: that part, in words."""
    found = seen.get("unsaved") or {}
    if seen["state"] != "found" or found.get("complete", True):
        return []
    return ["not looked at: " + (", ".join(found.get("unfinished") or ()) or "the rest")]


def everything(seen, *, jobs="running"):
    """All that ends with this machine, in words."""
    found = seen.get("unsaved") if seen["state"] in ("found", "unknown") else None
    if not found:
        return held(seen, jobs=jobs)
    texts = data_text(found) + [unsaved.repository_line(repo) for repo in found["repositories"]]
    if not texts and (found["data"] or found["repositories"]):
        texts = ["some empty files"]
    if not seen.get("holdings"):  # Else those name the jobs.
        texts += [f"running job {name}" for name in found.get("unfinished_jobs", [])]
    return texts + unseen(seen) + held(seen, jobs=jobs)


def data_text(found):
    """`90.0 MB in /workspace (12 files, largest: results 80.0 MB, notes 10.0 MB)`, for each root."""
    texts = []
    for root in found.get("looked_in") or ():
        inside = [item for item in found["data"] if item["path"].startswith(root.rstrip("/") + "/")]
        if not any(item["bytes"] for item in inside):
            continue
        largest = sorted(inside, key=lambda item: -item["bytes"])
        # Settings are small. They would never be among the largest, and nobody would know that they go.
        largest = largest[:3] + [item for item in largest[3:] if item["path"].endswith(("/.config", "/.local"))]
        names = ", ".join(f"{item['path'][len(root.rstrip('/')) + 1 :]} {size_text(item['bytes'])}" for item in largest)
        size, count = sum(item["bytes"] for item in inside), sum(item["files"] for item in inside)
        texts.append(f"{size_text(size)} in {root} ({plural(count, 'file')}, largest: {names})")
    return texts


def lost_text(seen):
    """One sentence for the end of `compute down`: what was not saved, or that nobody knows."""
    if not seen.get("state") or seen["state"] == "gone":
        return None
    parts, why = everything(seen), unknown(seen)
    history = unsaved.copy_history(seen.get("unsaved") or {})
    prefix = "Present at retirement" if history else "NOT saved, and gone with the machine"
    texts = [f"{prefix}: {'; '.join(parts)}."] if parts else []
    texts.extend(history)
    if why:
        texts.append(f"What {'else ' if parts else ''}was not saved is unknown, because {why}.")
    return " ".join(texts) or None


def git_cell(found):
    count = {key: sum(repo.get(key) or 0 for repo in found["repositories"]) for key in ("uncommitted", "unpushed")}
    stashes = sum(repo.get("stashes") or 0 for repo in found["repositories"])
    parts = [
        plural(number, word)
        for number, word in ((count["uncommitted"], "file"), (count["unpushed"], "commit"), (stashes, "stash"))
        if number
    ]
    if any(repo.get("problem") for repo in found["repositories"]):
        parts.append("not checked")
    return ", ".join(parts).replace("stashs", "stashes") or "-"


COLUMNS = ("NAME", "CONTAINERS", "VOLUMES", "GIT NOT PUSHED", "OUTSIDE THE OUTPUTS", "LARGE NEW FILES")


def cells(name, seen):
    if seen["state"] == "gone":
        return (name, "gone", "-", "-", "-", "-")
    found, there = seen.get("unsaved"), seen.get("holdings")
    volumes = "?"
    if there:
        size = sum(size or 0 for _, size in there["volumes"])
        volumes = f"{len(there['volumes'])}, {size_text(size)}" if there["volumes"] else "-"
    return (
        name,
        "?" if there is None else str(len(there["containers"])) if there["containers"] else "-",
        volumes,
        "?" if found is None else git_cell(found),
        "?" if found is None else size_text(sum(item["bytes"] for item in found["data"])) if found["data"] else "-",
        "?" if there is None else str(there["large_files"]) if there["files"] else "-",
    )


def table(machines):
    lines = fleet_look.aligned([COLUMNS, *(cells(name, seen) for name, seen in machines.items())])
    for name, seen in machines.items():
        found, there, notes = seen.get("unsaved"), seen.get("holdings"), []
        if why := unknown(seen):
            notes.append(f"what is unsaved is unknown, because {why}")
        if there:
            notes += [f"job {text} runs" for text, running in there.get("jobs") or () if running]
            notes += [f"runs {text}" for text in there["containers"][:5]]
            notes += [
                f"volume {text} {'?' if size is None else size_text(size)}" for text, size in there["volumes"][:5]
            ]
            notes += [f"{path} {size_text(size)}" for path, size in there["files"][:5]]
        if found:
            notes += [unsaved.repository_line(repo) for repo in found["repositories"][:5]]
            notes += data_text(found) + unseen(seen)
        lines += [f"{name}: {printable(text)}" for text in notes]
    return "\n".join(lines)


def handle_of(manager, lease):
    """The handle behind a name now, or None."""
    from .compute_session import resolve_handle

    try:
        return resolve_handle(manager, lease)
    except BridgeError:
        return None


def look_at(manager, leases, *, skip_copy=False, quick=False):
    """{name: what is on it} for {name: handle}, side by side. `quick`: one limit of QUICK_S for all of them together."""
    options = {"quick": True} if quick else {}
    done = fleet_look.side_by_side(
        lambda name: remains(manager, leases[name], skip_copy=skip_copy, **options),
        leases,
        len(leases) if quick else AT_ONCE,
        limit_s=QUICK_S if quick else None,
    )
    out = {}
    for name in leases:
        seen = done.get(name) or {"state": "unknown", "why": f"it gave no answer in {QUICK_S} s"}
        if isinstance(seen, Exception):
            seen = {"state": "unknown", "why": fleet_look.failure(seen)["detail"]}
        out[name] = {**seen, "handle": leases[name]}
    return out


def command(manager, args):
    """`compute unsaved [NAME...]`: only looks. Exit code 1 if a machine could not be looked at."""
    from .compute_job import running_leases

    errors = {}
    names = fleet_look.named(manager, args.leases) or [name for name, _ in running_leases(manager, errors)]
    machines = look_at(manager, {name: handle_of(manager, name) for name in names})
    code = int(bool(errors) or any(unknown(seen) for seen in machines.values()))
    if args.as_json:
        rows = [
            {"name": name, **seen, **({"code": "unsaved_unknown"} if unknown(seen) else {})}
            for name, seen in machines.items()
        ]
        return {"schema": "compute-unsaved/1", "machines": rows, "errors": errors}, code
    unread = [f"Could not read {what}: {why}" for what, why in errors.items()]
    return "\n".join([table(machines) if machines else "No running compute lease in this profile.", *unread]), code


def named_leases(manager, names, say):
    """{name: (handle, created)}. One that has ended already is said and left out, so that the same command can be
    repeated. A command that names no lease at all is a wrong name."""
    from .compute_session import resolve_handle

    out, missing = {}, None
    for name in dict.fromkeys(name.removesuffix(".dbr") for name in names):
        try:
            handle = resolve_handle(manager, name)
            row = manager.record(handle)
        except BridgeError as exc:
            if exc.code != NO_ACTIVE_RECORD:
                raise
            row, missing = None, missing or exc
        if row is None:
            say(f"{name} has ended already, or never was.")
            out[name] = None
        elif all(handle != found[0] for found in out.values() if found):
            out[name] = handle, row.get("created")
    if missing and not any(out.values()):
        raise missing
    return out


def down_several(manager, args, *, ask, say):
    """`compute down A B C`: one look at all, one table, one question, and then the ends side by side."""
    from contextlib import ExitStack

    from .compute_writers import activity

    if args.save is not None or args.include_credentials:
        raise ValidationError("--save takes one lease. Save each one with dot_bridge compute save NAME first.")
    named = named_leases(manager, [args.handle, *args.more_handles], say)
    leases = {name: found for name, found in named.items() if found}
    with ExitStack() as inspections:
        blocked = {}
        if not args.yes:
            for name, (handle, _) in leases.items():
                if (manager.record(handle) or {}).get("state") == "running":
                    try:
                        inspections.enter_context(activity(manager, handle, "inspection"))
                    except BridgeError as exc:
                        blocked[name] = exc
        return _down_several(manager, args, named, leases, blocked, ask, say)


def _down_several(manager, args, named, leases, blocked, ask, say):
    from .compute_admission import prefix
    from .compute_job import _compute_command
    from .compute_lifecycle import down
    from .compute_share import tell_before_end

    most = QUICK_S if args.yes else unsaved.ANSWER_S + HOLDINGS_S
    say(
        f"Looking for what only exists on {plural(len(leases), 'machine')}, for at most {most} s{' together' * args.yes}."
    )
    began = time.monotonic()
    handles = {name: handle for name, (handle, _) in leases.items()}
    machines = look_at(manager, handles, skip_copy=args.skip_copy, quick=args.yes)
    say(table(machines))
    from .compute_replace_finish import before_end

    only = {name for name, h in handles.items() if (told := before_end(manager, h, say, quick=args.yes)) and told[1]}
    doubtful = [name for name, seen in machines.items() if everything(seen) or unknown(seen) or name in only]
    rows = [{"name": name, **(machines.get(name) or {"state": "gone", "handle": None})} for name in named]
    if (
        doubtful
        and not args.yes
        and not (ask and ask(f"Stop {plural(len(leases), 'machine')} and lose what the table shows?"))
    ):
        why = f"Nothing was stopped, because of {', '.join(doubtful)}."
        report = {"schema": "compute-down/1", "state": "refused", "machines": rows}
        report.update(
            reason="not_confirmed" if ask else "unsaved_work",
            detail=f"{why} Save with {_compute_command(manager, 'save', doubtful[0])}, or stop them all the same with --yes.",
            next_argv=[*prefix(manager), "save", doubtful[0]],
        )
        return report, 1
    options = {"skip_copy": True} if args.skip_copy else {}

    def end(name):
        """Exactly the lease that was looked at. By now another one can have its name."""
        if name in blocked:
            raise blocked[name]
        handle, created = leases[name]
        row = manager.record(handle)
        if row is None or row.get("created") != created:
            return {"state": "released", "reason": NO_ACTIVE_RECORD}, 0
        tell_before_end(manager, handle, say)
        return down(manager, handle, lambda text: None, **options)

    done, failed = fleet_look.side_by_side(end, leases, ENDS_AT_ONCE), 0
    for row in rows:
        if row["name"] not in leases:
            row["end"] = {"state": "released", "reason": NO_ACTIVE_RECORD}
            continue
        result = done[row["name"]]
        if isinstance(result, Exception):
            row["end"], code = {"state": "refused", **fleet_look.failure(result)}, 1
        else:
            report, code = result
            row["end"] = {key: report.get(key) for key in ("state", "reason", "detail", "checkpoint")}
        failed += bool(code)
        if code:
            say(f"{row['name']}: its end is not confirmed: {row['end'].get('detail') or row['end']['reason']}")
        elif text := lost_text(row):
            row["not_saved"] = text
            say(f"{row['name']}: {text}")
    say(f"{len(rows) - failed} of {plural(len(rows), 'machine')} ended in {time.monotonic() - began:.0f} s.")
    state = "released" if not failed else "pending"
    return {"schema": "compute-down/1", "state": state, "machines": rows}, int(bool(failed))
