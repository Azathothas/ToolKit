# SPDX-License-Identifier: 0BSD
"""What is left on machines, in one table, before they end: `compute unsaved` and `compute down` for several names.

Work in Git and files outside the outputs come from the look of `compute down` (compute_unsaved). This adds what runs
in containers, the volumes, and the large new files by name, because an archive that was packed a minute ago is what a
user forgets. It also words what `compute down` left behind."""

import json
import time

from . import compute_fleet_look as fleet_look
from . import compute_unsaved as unsaved
from .compute_errors import printable
from .compute_unsaved import Undecided, plural, size_text
from .errors import BridgeError, ValidationError

AT_ONCE = 16
ENDS_AT_ONCE = 8
HOLDINGS_S = 40
QUICK_S = 15  # For `--yes`: a machine that does not answer delays its end no longer than that.

# Arguments: the handle, the seconds to look. A file counts if it is newer than the first start of the lease, as in
# compute_unsaved.LOOK. Docker can need root, and a rootless podman is asked as the user.
HOLDINGS = r"""
import json,os,shutil,subprocess,sys,time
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
containers,volumes,files,missed=[],[],[],[]
for tool in ("docker","podman"):
    if not shutil.which(tool): continue
    for call in ([tool],["sudo","-n",tool]) if tool=="docker" else ([tool],):
        try:
            containers+=[line[:120] for line in run(*call,"ps","--format","{{.Names}} ({{.Image}})") if line]
            names=run(*call,"volume","ls","-q")
            for line in run(*call,"volume","inspect","--format","{{.Name}}\t{{.Mountpoint}}",*names) if names else ():
                name,_,path=line.partition("\t"); size=None
                for root in ([],["sudo","-n"]):
                    try: size=int(run(*root,"du","-sk",path)[-1].split()[0])*1024; break
                    except (OSError,ValueError,IndexError,TimeoutError,subprocess.TimeoutExpired): pass
                volumes.append([name[:120],size])
            break
        except (OSError,TimeoutError,subprocess.TimeoutExpired): pass
    else: missed.append(tool)
skip={".cache",".cargo",".rustup",".npm",".venv","node_modules","__pycache__"}
seen=set()
for root in dict.fromkeys([home,"/workspace","/srv","/opt","/mnt","/tmp"]):
    try: device=os.stat(root).st_dev
    except OSError: continue
    for folder,inner,names in os.walk(root):
        if time.monotonic()>until: missed.append(root); break
        inner[:]=[n for n in inner if n not in skip and os.path.join(folder,n) not in ("/workspace",home)]
        for name in names:
            path=os.path.join(folder,name)
            try: info=os.lstat(path)
            except OSError: continue
            if info.st_dev!=device or info.st_size<20*10**6: continue
            # What came with the image got its place on this host later than the first key, but it is older inside.
            if (max(info.st_mtime,info.st_ctime) if root in (home,"/workspace") else info.st_mtime)<=since: continue
            if info.st_mode&0o170000!=0o100000 or (info.st_dev,info.st_ino) in seen: continue
            seen.add((info.st_dev,info.st_ino)); files.append([path,min(info.st_size,info.st_blocks*512)])
files.sort(key=lambda f:-f[1])
out=dict(containers=containers[:50],volumes=volumes[:50],files=files[:20],large_files=len(files),missed=missed)
print(json.dumps(json.loads(json.dumps(out,ensure_ascii=False).encode("utf-8","replace"))))
"""


def holdings(manager, row):
    """Containers, volumes and large new files, or a sentence why nobody knows."""
    argv = ["/usr/bin/python3", "-IB", "-c", HOLDINGS, row["compute"]["generation"], str(HOLDINGS_S - 10)]
    try:
        reply = fleet_look.on_machine(manager, row, argv, HOLDINGS_S)
        if reply.get("exit_code") != 0:
            return None, "the command did not finish"
        found = unsaved.sane(json.loads(reply["stdout"]))
        for name, size in (*found["volumes"], *found["files"]):
            if not isinstance(name, str) or not isinstance(size, (int, type(None))):
                raise ValueError
        if not all(isinstance(text, str) for text in (*found["containers"], *found["missed"])):
            raise ValueError
        return found, None
    except Exception as exc:  # noqa: BLE001 - this only adds to the look for unsaved work
        return None, fleet_look.failure(exc)["reason"]


def remains(manager, lease, *, skip_copy=False, quick=False):
    """What only exists on one machine: {"state": found, empty, unknown or gone, "unsaved": the look, ...}."""
    from .compute_draft import other_build

    worker, row = None, None
    try:
        from .compute_session import resolve_handle

        worker = resolve_handle(manager, lease)
        row = manager.record(worker)
        member = (row or {}).get("compute")
        if not isinstance(member, dict) or other_build(row) or row.get("state") != "running":
            return {"state": "gone", "handle": worker}  # Ended, or its end was decided before.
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
    if not quick:
        out["holdings"], why = holdings(manager, row)
        if why:
            out["holdings_unknown"] = why
    return out


def data_text(found):
    """`90.0 MB in /home/agent (12 files, largest: results 80.0 MB, notes 10.0 MB)`, for each root."""
    texts = []
    for root in found.get("looked_in") or ():
        inside = [item for item in found["data"] if item["path"].startswith(root.rstrip("/") + "/")]
        if not any(item["bytes"] for item in inside):
            continue
        largest = sorted(inside, key=lambda item: -item["bytes"])[:3]
        names = ", ".join(f"{item['path'][len(root.rstrip('/')) + 1 :]} {size_text(item['bytes'])}" for item in largest)
        size, count = sum(item["bytes"] for item in inside), sum(item["files"] for item in inside)
        texts.append(f"{size_text(size)} in {root} ({plural(count, 'file')}, largest: {names})")
    return texts


def lost_text(seen):
    """One sentence for the end of `compute down`: what was not saved, or that nobody knows."""
    if seen.get("state") == "unknown":
        return f"What was not saved is unknown, because {seen['why']}."
    if seen.get("state") != "found":
        return None
    found = seen["unsaved"]
    parts = data_text(found) + [unsaved.repository_line(repo) for repo in found["repositories"]]
    if not found["complete"]:
        parts.append("and what could not be looked at")
    parts = parts or ["some empty files"]
    return f"NOT saved, and gone with the machine: {'; '.join(parts)}."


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
    found, held = seen.get("unsaved"), seen.get("holdings")
    volumes = "?"
    if held:
        size = sum(size or 0 for _, size in held["volumes"])
        volumes = f"{len(held['volumes'])}, {size_text(size)}" if held["volumes"] else "-"
    return (
        name,
        "?" if held is None else str(len(held["containers"])) if held["containers"] else "-",
        volumes,
        "?" if found is None else git_cell(found),
        "?" if found is None else size_text(sum(item["bytes"] for item in found["data"])) if found["data"] else "-",
        "?" if held is None else str(held["large_files"]) if held["files"] else "-",
    )


def table(machines):
    lines = fleet_look.aligned([COLUMNS, *(cells(name, seen) for name, seen in machines.items())])
    for name, seen in machines.items():
        found, held, notes = seen.get("unsaved"), seen.get("holdings"), []
        if seen["state"] == "unknown":
            notes.append(f"what is unsaved is unknown, because {seen['why']}")
        if held:
            notes += [f"runs {text}" for text in held["containers"][:5]]
            notes += [f"volume {text} {'?' if size is None else size_text(size)}" for text, size in held["volumes"][:5]]
            notes += [f"{path} {size_text(size)}" for path, size in held["files"][:5]]
            if held["missed"]:
                notes.append(f"not looked at: {', '.join(held['missed'])}")
        if found:
            notes += [unsaved.repository_line(repo) for repo in found["repositories"][:5]]
            notes += data_text(found)
        lines += [f"{name}: {printable(text)}" for text in notes]
    return "\n".join(lines)


def look_at(manager, names, *, skip_copy=False):
    done = fleet_look.side_by_side(lambda name: remains(manager, name, skip_copy=skip_copy), names, AT_ONCE)
    return {
        name: {"state": "unknown", "why": fleet_look.failure(done[name])["detail"]}
        if isinstance(done[name], Exception)
        else done[name]
        for name in names
    }


def command(manager, args):
    """`compute unsaved [NAME...]`: only looks. Exit code 1 if a machine could not be looked at."""
    from .compute_job import running_leases

    errors = {}
    names = fleet_look.named(manager, args.leases) or [name for name, _ in running_leases(manager, errors)]
    machines = look_at(manager, names)
    code = int(bool(errors) or any(seen["state"] == "unknown" for seen in machines.values()))
    if args.as_json:
        rows = [{"name": name, **seen} for name, seen in machines.items()]
        return {"schema": "compute-unsaved/1", "machines": rows, "errors": errors}, code
    unread = [f"Could not read {what}: {why}" for what, why in errors.items()]
    return "\n".join([table(machines) if machines else "No running compute lease in this profile.", *unread]), code


def down_several(manager, args, *, ask, say):
    """`compute down A B C`: one look at all, one table, one question, and then the ends side by side."""
    from .compute_admission import prefix
    from .compute_lifecycle import down
    from .compute_share import tell_before_end

    if args.save is not None or args.include_credentials:
        raise ValidationError("--save takes one lease. Save each one with dot_bridge compute save NAME first.")
    names = fleet_look.named(manager, [args.handle, *args.more_handles])
    say(f"Looking for what only exists on {len(names)} machines, for at most {unsaved.ANSWER_S + HOLDINGS_S} s.")
    began = time.monotonic()
    machines = look_at(manager, names, skip_copy=args.skip_copy)
    say(table(machines))
    doubtful = [
        name
        for name, seen in machines.items()
        if seen["state"] in ("found", "unknown") or (seen.get("holdings") or {}).get("containers")
    ]
    rows = [{"name": name, **seen} for name, seen in machines.items()]
    if doubtful and not args.yes and not (ask and ask(f"Stop {len(names)} machines and lose what the table shows?")):
        why = f"Nothing was stopped, because of {', '.join(doubtful)}."
        report = {"schema": "compute-down/1", "state": "refused", "machines": rows}
        report.update(
            reason="not_confirmed" if ask else "unsaved_work",
            detail=f"{why} Save with dot_bridge compute save NAME, or stop them all the same with --yes.",
            next_argv=[*prefix(manager), "save", doubtful[0]],
        )
        return report, 1
    options = {"skip_copy": True} if args.skip_copy else {}

    def end(name):
        tell_before_end(manager, name, say)
        return down(manager, name, lambda text: None, **options)

    done, failed = fleet_look.side_by_side(end, names, ENDS_AT_ONCE), 0
    for row in rows:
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
    say(f"{len(rows) - failed} of {len(rows)} machines ended in {time.monotonic() - began:.0f} s.")
    state = "released" if not failed else "pending"
    return {"schema": "compute-down/1", "state": state, "machines": rows}, int(bool(failed))
