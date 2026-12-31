# SPDX-License-Identifier: 0BSD
"""What only exists on a machine: asked before `compute down` or `env stop` ends it.

The declared outputs are copied by the retirement itself. Everything else is lost with the machine: uncommitted files,
commits that no remote has, stashes, and files outside the outputs. One bounded command looks for them.

Only two answers end a machine without a question: the look was complete and found nothing, or the machine is proven to
be gone (the service deleted it, its grant ended, or it stays stopped). Everything else is unknown: the time was over, a
folder could not be read, the service or the machine does not answer, or the platform stopped it for the moment. A
person at a terminal decides then. Without one nothing is stopped or recorded, because the lease timer would end the
machine later, when nobody looks."""

import json
from pathlib import PurePosixPath
import subprocess
import time

from .compute_exchange import host_command
from .compute_draft import STOPPED_PATIENCE_S, environment_status, has_ended, local, other_build, require
from .compute_errors import Outcome, printable
from .compute_warning import plural
from .compute_record import clock_text
from .errors import BridgeError
from .guest_kit.save_rules import OWN_HOME, search_source, tool_source

LOOK_S = 30  # The program stops looking after this time and says what it did not reach.
ANSWER_S = LOOK_S + 15
RETRY_S = 3
UNSAVED, UNKNOWN = "unsaved_work", "unsaved_unknown"
# Part of the two programs that look at a machine. The keeper of a job reserves end.json before the job starts, so only a
# readable receipt in it says that the job ended. Without one the job runs as long as its keeper or its first process
# does (job_remote.state). A job that a restart of the machine ended has nothing left to wait for. A record that nobody
# can read counts as a job that runs.
JOB_INVENTORY = r"""
def job_inventory(home,until):
    import stat
    root=os.path.join(home,".local/state/dot-bridge/jobs")
    jobs,misses=[],[]
    def load(folder,name):
        fd=os.open(os.path.join(folder,name),os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW)
        try: return json.loads(os.read(fd,1<<22)) if stat.S_ISREG(os.fstat(fd).st_mode) else None
        finally: os.close(fd)
    def lives(job):
        with open("/proc/sys/kernel/random/boot_id") as stream: boot=stream.read().strip()
        if job["boot"]!=boot: return False
        for pid,born in ((job["keeper"],job["keeper_birth"]),(job["pid"],job["pid_birth"])):
            try:
                with open("/proc/%d/stat"%pid) as stream: fields=stream.read().rpartition(")")[2].split()
            except (FileNotFoundError,ProcessLookupError): continue
            if fields[0]!="Z" and fields[19]==born: return True
        return False
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if time.monotonic()>until: misses.append("job inventory timed out"); break
                if not entry.is_dir(follow_symlinks=False): continue
                try: os.lstat(os.path.join(entry.path,"job.json"))
                except FileNotFoundError: continue
                except OSError: misses.append("job "+entry.name[:64]+" (cannot inspect)"); continue
                try: runs=type(load(entry.path,"end.json")["exit_code"]) is not int
                except (OSError,ValueError,KeyError,TypeError,RecursionError): runs=True
                if runs:
                    try: runs=lives(load(entry.path,"job.json"))
                    except (OSError,ValueError,KeyError,IndexError,TypeError,RecursionError): pass
                jobs.append([entry.name[:64],runs])
    except FileNotFoundError: pass
    except OSError: misses.append("job directory")
    return jobs,misses
"""
# Arguments: the declared outputs, the seconds to look, the handle. What came with the machine is older than the host
# key that its first start made, by the machine's own clock. Without that key every file counts.
LOOK = r"""
import json,os,shutil,subprocess,sys,time,fnmatch
from pathlib import Path
outputs,budget,handle=json.loads(sys.argv[1]),float(sys.argv[2]),sys.argv[3]
until=time.monotonic()+budget
work,home=(Path(os.path.realpath(p)) for p in (sys.argv[4] if len(sys.argv)>4 else "/workspace",Path.home()))
shm=Path(sys.argv[5]) if len(sys.argv)>5 else Path("/dev/shm")
roots=list(dict.fromkeys([work,home,shm]))
totals=globals().get("totals",False)
saving=globals().get("saving",False)
credentials=globals().get("credentials",False)
loose,skipped,empty_dirs=[],[],[]
def skip(path,why,partial=False):
    if saving: skipped.append(dict(path=str(path),reason=why,partial=partial or why not in ("declared output","Git metadata","platform state","home or platform exclusion","clean repository")))
def secret(name):
    name=name.lower()
    if not credentials and (name in (".ssh",".aws",".gnupg",".kube",".netrc",".gitconfig",".git-credentials",".npmrc",".pypirc","authorized_keys","credentials","auth","key","keys") or any(fnmatch.fnmatchcase(name,p) for p in (".env",".env.*","*.pem","*.key","*.p12","*.pfx","id_*","*token*","*credential*","auth.*","auth_*","auth-*","*.keystore","*.gpg","*_key","*.env",".envrc","*secret*"))): return "credential"
def exclusion(name):
    name=name.lower()
    if name.startswith((".dot-bridge", ".leasekit")) or name in (".dw",".codex",".config",".docker","compute-guest-in",".dot_bridge",".dot-bridge-cloud-worker","dot-bridge-cloud-worker"): return "platform state"
    return secret(name)
def path_exclusion(path):
    return next((reason for part in path.parts if (reason:=exclusion(part))),None)
declared={work/name for name in outputs}
git=shutil.which("git")
repos,data,unfinished,seen,queue=[],{},[],set(),[]
since=0.0
for key in (home/".local/state/dot-bridge-cloud-worker/leases"/handle/"host",Path("/etc/ssh/ssh_host_ed25519_key")):
    try: since=key.stat().st_mtime; break
    except OSError: pass
# A system SSH key can predate the image. Only a mark of this lease dates the user's home.
home_start=0
for mark in (home/".local/state/dot-bridge-cloud-worker/leases"/handle/"host",work/".dot-bridge-lease"):
    try:
        mark_time=mark.lstat().st_mtime
        home_start=min(home_start or mark_time,mark_time)
    except OSError: pass
# A guest has none of these marks. It made its system SSH key itself, at its first start.
if not home_start and globals().get("guest",False): home_start=since
home_settings=(home/".config",home/".local")
def repository(folder):
    # uv puts an empty .git into its cache, so that Git stops there. That is no repository, and its files count.
    try: info=(folder/".git").lstat()
    except OSError: return False
    return info.st_size>0 or (info.st_mode&0o170000)!=0o100000
def left(): return until-time.monotonic()
def missed(path,why): unfinished.append(str(path)+" ("+why+")"); skip(path,why,True)
def run(path,*argv):
    # A damaged repository must not be answered for by the one around it.
    env=dict(os.environ,GIT_OPTIONAL_LOCKS="0",GIT_TERMINAL_PROMPT="0",LC_ALL="C")
    env["GIT_CEILING_DIRECTORIES"]=str(Path(path).parent)
    trust=[] if saving else ["-c","safe.directory=*"]
    if left()<=0: raise subprocess.TimeoutExpired("git",budget)
    done=subprocess.run([git,*trust,"-c","core.fsmonitor=false","-C",str(path),*argv],env=env,
        stdin=subprocess.DEVNULL,capture_output=True,text=True,errors="surrogateescape",timeout=max(0.1,left()))
    if done.returncode:
        if "dubious ownership" in done.stderr: raise ValueError("Git refused repository ownership")
        raise ValueError((done.stderr.strip().splitlines() or ["git failed"])[-1][:200])
    return done.stdout
def head_of(path):
    try: return [run(path,"rev-parse","--verify","-q","HEAD").strip()]
    except ValueError: return []  # a new branch without a commit
def check(path,bare=False):
    path=Path(os.path.realpath(path))
    if path in seen or any(path==d or d in path.parents for d in declared): return
    seen.add(path)
    row=dict(path=str(path),uncommitted=0,files=[],branch=None,unpushed=0,commits=[],stashes=0)
    repos.append(row)
    if not git: row["problem"]="git is missing on the machine"; return
    try:
        # The user's own settings can hide new files or changed submodules. They do not count here.
        asked=("status","--porcelain=v1","-z","--no-renames","--untracked-files=all" if totals else "--untracked-files=normal","--ignore-submodules=none")
        files=[] if bare else [item[3:] for item in run(path,*asked).split("\0") if item]
        if not bare and not saving:
            # Git omits ignored files from status. Nested repositories have their own checks.
            parents={}
            def nested(folder):
                if folder==path: return False
                if folder not in parents: parents[folder]=(folder/".git").exists() or nested(folder.parent)
                return parents[folder]
            for name in run(path,"ls-files","-oiz","--exclude-standard").split("\0"):
                if not name or name.endswith("/"): continue
                item=path/name
                if item in declared or any(root in item.parents for root in declared): continue
                if not nested(item.parent) and not inside_remade(item.parent,(path,),home): files.append(name)
        # Files that the user told git to skip: git status never compares them.
        flags=[] if bare else [item for item in run(path,"ls-files","-v","-z").split("\0") if item]
        quiet=[item[2:] for item in flags if (item[0]=="S" or item[0].islower()) and (path/item[2:]).is_file()]
        if quiet:
            kept=[item.split()[1] for item in run(path,"ls-files","-s","-z","--",*quiet).split("\0") if item]
            now=run(path,"hash-object","--",*quiet).split()
            files+=[name for name,old,new in zip(quiet,kept,now) if old!=new]
        if totals:
            for name in files:
                if left()<=0: missed(path,"no time left"); break
                item=path/name
                try:
                    info=item.lstat()
                    if item.is_dir(): missed(item,"untracked directory"); continue
                    row["bytes"]=row.get("bytes",0)+info.st_size
                except FileNotFoundError: pass
                except OSError: missed(item,"unreadable")
        row.update(uncommitted=len(files),files=files[:10])
        try: row["branch"]=run(path,"symbolic-ref","--short","-q","HEAD").strip()
        except ValueError: pass
        # A linked worktree shares its branches and stashes with the repository, which is checked itself.
        shared=run(path,"rev-parse","--git-dir","--git-common-dir").splitlines()
        linked=len({os.path.realpath(path/name) for name in shared})>1
        tips=[*head_of(path),*([] if linked else ["--branches"])]
        if tips:
            # Only a remote outside of this machine still has them when it is gone.
            known=["^"+oid for oid in sorted(set(remote_refs(lambda *argv: run(path,*argv)).values()))]
            commits=run(path,"log","--format=%h %s",*tips,*known,*(["--not","--branches"] if linked else []))
            commits=commits.splitlines()
            if not linked and run(path,"for-each-ref","--count=1","refs/tags"):
                # A clone brings tags that are on no branch. Only a commit that was made since the start counts.
                made=time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime(since))
                others=(*known,"--not",*tips)
                commits+=run(path,"log","--format=%h %s","--since="+made,"--tags",*others).splitlines()
            if not linked:
                commits+=run(path,"log","--format=%h %s","--reflog","--not","--all",*head_of(path)).splitlines()
            row.update(unpushed=len(commits),commits=[line[:100] for line in commits[:5]])
        if not linked and run(path,"for-each-ref","refs/stash"):
            row["stashes"]=int(run(path,"rev-list","--walk-reflogs","--count","refs/stash"))
        entries=run(path,"worktree","list","--porcelain","-z").split("\0\0")
        for entry in entries:
            lines=entry.split("\0")
            if lines[0].startswith("worktree "):
                candidate=Path(lines[0][9:])
                if "bare" not in lines and shared and candidate==Path(os.path.realpath(path/shared[-1])): continue
                if candidate.exists(): queue.append((candidate,"bare" in lines))
        if (path/".gitmodules").is_file():
            found=run(path,"submodule","foreach","--quiet","--recursive","pwd").splitlines()
            queue.extend((Path(line),False) for line in found)
    except subprocess.TimeoutExpired: row["problem"]="no time left"; missed(path,"no time left")
    except (OSError,ValueError) as exc: row["problem"]=str(exc)[:200]
unfinished_jobs=[]
def walk(root,omit):
    if saving: return  # guest_kit/save_collect.py has a walk of its own.
    try: device=root.stat().st_dev
    except FileNotFoundError: return
    except OSError as exc: missed(root,exc.strerror or "unreadable"); return
    # (folder, its files count). Below a repository git tells about the files, but not about what it ignores.
    stack=[(root,True,False)]
    while stack:
        folder,count,settings=stack.pop()
        if left()<=0:
            missed(folder,"no time left")
            if not totals:
                for rest,_,_ in stack: missed(rest,"no time left")
            return
        if folder in declared: skip(folder,"declared output"); continue
        try:
            with os.scandir(folder) as listing:
                if totals or settings:
                    entries=listing
                    bare=all(os.path.lexists(folder/n) for n in ("HEAD","objects","refs"))
                    tracked=repository(folder)
                else:
                    entries=list(listing)
                    names={entry.name for entry in entries}
                    bare={"HEAD","objects","refs"} <= names
                    tracked=".git" in names and repository(folder)
                if bare: check(folder,bare=True); continue
                if tracked: check(folder); count=False
                for entry in entries:
                    if (totals or settings) and left()<=0: missed(folder,"no time left"); return
                    path=folder/entry.name
                    if entry.name==".git": skip(path,"Git metadata"); continue
                    if path in roots and path!=root: continue
                    if path in home_settings and not home_start:
                        missed(path,"no lease start mark")
                        continue
                    if settings and (path in own_paths or tool_folder(path,home)): continue
                    why=None if path in home_settings else exclusion(entry.name)
                    if why=="credential" and count and not settings and not (folder==home and entry.name.startswith(".")):
                        top="" if totals else str(root/path.relative_to(root).parts[0]); item=data.setdefault(top,[0,0]); item[0]+=1
                    if (folder==root and omit(entry.name)) or (why=="platform state" and not searched(folder,roots,home)):
                        skip(path,why or "home or platform exclusion")
                        continue
                    try:
                        folder_too=entry.is_dir(follow_symlinks=False)
                        if not folder_too and ((why and not settings) or not count): continue
                        info=entry.stat(follow_symlinks=False)
                        if folder_too:
                            if info.st_dev!=device: missed(path,"another file system")
                            else: stack.append((path,count and (not why or settings and why=="credential") and not searched(path,roots,home),settings or path in home_settings))
                            continue
                    except FileNotFoundError: missed(path,"disappeared during scan"); continue
                    except OSError as exc: missed(path,exc.strerror or "unreadable"); continue
                    if path in declared: skip(path,"declared output"); continue
                    if not saving and max(info.st_mtime,info.st_ctime)<=(home_start if settings else since): continue
                    if settings and tool_file(path,home): continue
                    if saving: loose.append(path)
                    top="" if totals else str(root/path.relative_to(root).parts[0])
                    item=data.setdefault(top,[0,0]); item[0]+=1; item[1]+=info.st_size
        except FileNotFoundError: missed(folder,"disappeared during scan")
        except OSError as exc: missed(folder,exc.strerror or "unreadable")
# Shared search rules
own_paths={home/name for name in OWN_HOME}
# Inspect the job receipts
if not saving:
    jobs,job_misses=job_inventory(home,until)
    unfinished.extend(job_misses)
    unfinished_jobs=[name for name,runs in jobs if runs][:50]
walk(work,lambda name: name in (".dot-bridge-lease","compute-guest-in"))
if home!=work: walk(home,lambda name: name in (".git",".sudo_as_admin_successful",*OWN_HOME))
# A replacement can have put work of the user there, inside a cache that is not searched otherwise. Its archives are none.
if not saving:
    for place in [*(home/".cache/dot-bridge").glob("replace-*/older-*"),*(home/".cache/dot-bridge").glob("replace-*/setup-*")]:
        count=size=0
        files=(os.path.join(at,n) for at,_,names in os.walk(place,onerror=lambda exc: missed(exc.filename,"unreadable")) for n in names) if place.is_dir() and not place.is_symlink() else [place]
        for name in files:
            if left()<=0: missed(place,"no time left"); break
            try: size+=os.lstat(name).st_size; count+=1
            except OSError: missed(place,"unreadable")
        data[str(place)]=[count,size]
        if left()<=0: break
# The platform and podman keep files of their own there, on a machine that nobody has used, too.
locks=("libpod_lock","libpod_rootless_lock_%d"%getattr(os,"getuid",int)())
if shm not in (work,home): walk(shm,lambda name: name in locks or name=="codex-orbit-desktop" and (shm/name).is_dir())
while queue:
    if left()<=0:
        for pending,_ in queue: missed(pending,"no time left")
        break
    check(*queue.pop())
lost=repos if saving else [r for r in repos if own_work(r)]
rows=[dict(path=p,files=n,bytes=b) for p,(n,b) in sorted(data.items(),key=lambda i:(-i[1][1],i[0]))]
found=dict(looked_in=list(map(str,roots)),complete=not unfinished,unfinished=unfinished[:10],
    repositories=lost[:50],repositories_checked=len(repos),data=rows[:50],data_entries=len(rows))
if unfinished_jobs: found["unfinished_jobs"]=unfinished_jobs
# A file name need not be UTF-8, but the report is.
if totals:
    other=bool(unfinished_jobs or any(r["unpushed"] or r["stashes"] for r in lost))
    print(json.dumps(dict(files=sum(r["files"] for r in rows)+sum(r["uncommitted"] for r in lost),
        bytes=sum(r["bytes"] for r in rows)+sum(r.get("bytes",0) for r in lost),other=other,
        complete=not unfinished and not any(r.get("problem") for r in lost))))
elif not saving: print(json.dumps(json.loads(json.dumps(found,ensure_ascii=False).encode("utf-8","replace"))))
""".replace("# Shared search rules", f"OWN_HOME={OWN_HOME!r}\n" + search_source() + tool_source()).replace(
    "# Inspect the job receipts", JOB_INVENTORY
)


class NoAnswer(Exception):
    """The machine gave no answer in the time for the look."""


def ask_machine(manager, row, outputs, limit=None, *, totals=False):
    """One command with its own deadline, in the guest if there is one. A lost connection is tried again until then."""
    from .compute_admission import FAILURES, unavailable

    member = row["compute"]
    look_s = LOOK_S if limit is None else min(LOOK_S, limit * 2 / 3)
    argv = [
        "/usr/bin/python3",
        "-IB",
        "-c",
        ("totals=True\n" if totals else "") + ("guest=True\n" if "guest_options" in member else "") + LOOK,
        json.dumps(outputs),
        str(look_s),
        member["generation"],
    ]
    until = time.monotonic() + (ANSWER_S if limit is None else limit)
    while True:
        cause = "no answer"
        options = {"timeout_ms": int(max(1, until - time.monotonic()) * 1000)}
        if limit is not None:  # Else the service is given 30 seconds more to say that the time is over.
            options["rpc_timeout"] = options["timeout_ms"] / 1000
        try:
            if "guest_options" in member:
                from .compute_guest import direct

                reply = direct(manager, row, argv, **options)
            else:
                reply = host_command(manager, row, argv, cwd="/tmp", **options)
            if reply.get("exit_code") != 255:  # 255: SSH to the guest found nobody.
                return reply
        except (*FAILURES, subprocess.SubprocessError) as exc:
            slow = isinstance(exc, (subprocess.TimeoutExpired, TimeoutError))
            cause = "the connection was too slow" if slow else getattr(exc, "code", type(exc).__name__)
            if not unavailable(exc):
                raise NoAnswer(cause) from exc
        if totals or time.monotonic() + RETRY_S >= until:
            raise NoAnswer(cause)
        time.sleep(RETRY_S)


class Undecided(Exception):
    """Nobody can tell what is unsaved on this machine. `cause` is a code, the message completes "because ..."."""

    def __init__(self, cause, why, found=None):
        super().__init__(why)
        self.cause, self.found = cause, found


def look(manager, row, outputs, limit=None):
    """What would be lost, from a machine that answers. Undecided if it does not, or if its answer says nothing."""
    if row["compute"].get("guest_stopped"):
        raise Undecided("guest_stopped", "its guest is stopped (compute guest up NAME starts it)")
    try:
        reply = ask_machine(manager, row, outputs, limit)
    except NoAnswer as silence:
        raise Undecided("no_answer", f"it runs but gave no answer in {limit or ANSWER_S} s ({silence})") from silence
    if reply.get("exit_code") != 0:
        why = "Python is missing there" if reply.get("exit_code") in (126, 127) else "the command did not finish"
        raise Undecided("search_failed", f"it could not be searched: {why}")
    try:
        found = sane(json.loads(reply["stdout"]))
        require(isinstance(found["repositories"], list) and isinstance(found["data"], list), "Invalid answer.")
        require(found["complete"] in (True, False), "Invalid answer.")
        jobs = found.get("unfinished_jobs", [])
        require(isinstance(jobs, list) and all(isinstance(name, str) for name in jobs), "Invalid job inventory.")
        lines(found, ""), summary(found, False)  # What cannot be told is no answer.
    except Exception as exc:  # noqa: BLE001
        raise Undecided("search_failed", "its list of files could not be read") from exc
    found.pop("verified_copies", None)
    found.pop("copy_warning", None)
    paths = [item["path"] for item in [*found["data"], *found["repositories"]]]
    found.update(prior_copies(row["compute"], paths))
    return found


def prior_copies(member, paths, *, locations=True):
    paths = [PurePosixPath(path) for path in paths]
    copies = []
    for entry in member.get("verified_copies", []):
        source = PurePosixPath(entry["source"])
        if any(path.is_relative_to(source) or source.is_relative_to(path) for path in paths):
            copies.append(
                entry
                if locations
                else dict(source=entry["source"], destination="location recorded on the operator's PC")
            )
    if not copies:
        return {}
    return dict(
        verified_copies=copies,
        copy_warning="Earlier copies were not rechecked. They may cover only part of this work, have changed or be gone. Check them before stopping.",
    )


def copy_history(found):
    warning = found.get("copy_warning")
    return [
        f"Copy previously verified: {entry['source']} to {entry['destination']}."
        for entry in found.get("verified_copies", [])
    ] + ([warning] if warning else [])


def sane(value):
    """The answer with names that a terminal can show and counts that have an end. The names are those of files, and
    somebody else can have the machine (compute_share)."""
    if isinstance(value, dict):
        return {key: sane(one) for key, one in value.items()}
    if isinstance(value, list):
        return [sane(one) for one in value]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0, min(int(value), 2**63))
    return printable(value) if isinstance(value, str) else value


def size_text(count):
    for unit in ("bytes", "kB", "MB", "GB"):
        if count < 1000 or unit == "GB":
            return f"{count:.0f} {unit}" if unit == "bytes" else f"{count:.1f} {unit}"
        count /= 1000
    return None


def repository_line(repo):
    parts = []
    if repo.get("uncommitted"):
        names = ", ".join(repo.get("files", [])[:3]) + (", ..." if repo["uncommitted"] > 3 else "")
        parts.append(f"{plural(repo['uncommitted'], 'uncommitted file')} ({names})")
    if repo.get("unpushed"):
        parts.append(plural(repo["unpushed"], "commit") + " that no remote has")
    if repo.get("stashes"):
        parts.append("1 stash" if repo["stashes"] == 1 else f"{repo['stashes']} stashes")
    if repo.get("problem"):
        parts.append(f"not checked: {repo['problem']}")
    branch = f" (branch {repo['branch']})" if repo.get("branch") else ""
    return f"{repo['path']}{branch}: {', '.join(parts)}"


def lines(found, kept):
    """The list for people: one line for each repository and each entry of the work folder."""
    out = [repository_line(repo) for repo in found["repositories"]]
    out += [
        f"{item['path']}: {plural(item['files'], 'file')}, {size_text(item['bytes'])}, {kept}" for item in found["data"]
    ]
    hidden = found.get("data_entries", 0) - len(found["data"])
    if hidden > 0:
        out.append(f"{hidden} more entries, {kept}")
    out += [f"job {name}, which still runs" for name in found.get("unfinished_jobs", [])]
    if not found["complete"]:
        out.append("Not looked at: " + (", ".join(found.get("unfinished") or ()) or "the rest"))
    return out


def summary(found, skip_copy):
    counts = [
        plural(sum(r.get("uncommitted") or 0 for r in found["repositories"]), "uncommitted file"),
        plural(sum(r.get("unpushed") or 0 for r in found["repositories"]), "unpushed commit"),
        plural(sum(r.get("stashes") or 0 for r in found["repositories"]), "stash").replace("stashs", "stashes"),
        plural(sum(item["files"] for item in found["data"]), "file")
        + (" that --skip-copy leaves behind" if skip_copy else " outside the outputs"),
        plural(len(found.get("unfinished_jobs", [])), "running job"),
    ]
    named = [text for text in counts if not text.startswith("0 ")]
    if not found["complete"] or any(r.get("problem") for r in found["repositories"]):
        named.append("parts that could not be looked at")
    return ", ".join(named)


def refusal(manager, row, worker, reason, detail, step, **fields):
    from .compute_admission import prefix
    from .compute_lifecycle import projection, result

    out = projection(manager.home, worker, row) if row else result(manager.home, worker)
    called = out["name"] or worker
    next_argv = [*prefix(manager), step]
    if step != "list":
        next_argv.append(called)
    out.update(state="refused", reason=reason, detail=detail, next_argv=next_argv, **fields)
    return out, 1


def gone(manager, worker, row):
    """True: the service proves that the machine will not come back. False: it can hold work. Undecided otherwise."""
    from .cloud_env import PHASE_STOPPED
    from .compute_admission import FAILURES, unavailable

    for attempt in range(3):
        try:
            # After the end of its grant the service may forget a machine. Before that, "not found" proves nothing.
            phase = environment_status(manager, row, row.get("environment_id"), running=False).get("phase")
            break
        except FAILURES as exc:
            code = getattr(exc, "code", type(exc).__name__)
            if attempt < 2 and unavailable(exc):
                time.sleep(RETRY_S)
                continue
            if unavailable(exc):
                raise Undecided("service_unreachable", f"the service does not answer from this PC ({code})") from exc
            raise Undecided(code, f"the service did not tell its state ({code})") from exc
    try:
        ended = has_ended(manager, worker, row, phase, patience=True)
    except FAILURES as exc:
        if getattr(exc, "code", None) == "service_time_unknown":
            raise Undecided(exc.code, "the service did not confirm its time") from exc
        raise Undecided("lease_changed", "its record changed in this moment") from exc
    if not ended and phase in PHASE_STOPPED:
        until = clock_text(row["compute"]["stopped_since"] + STOPPED_PATIENCE_S)
        raise Undecided(
            "container_stopped",
            f"the platform stopped it for now and can start it again with its files. It counts as gone at {until}",
        )
    return ended


def guard(
    manager,
    lease,
    *,
    yes=False,
    skip_copy=False,
    ask=None,
    say=lambda text: None,
    seen=None,
    until_end=None,
    verified_outputs=(),
    show_copy_destinations=True,
):
    """Before a stop: None if it may go on, or the report and exit code of the refusal.

    `ask(question)` is given in a terminal only. Without it, work that would be lost and an unknown state refuse."""
    from .compute_session import is_surely_empty, resolve_handle

    from .compute_replace_finish import anything, before_end

    if skip_copy:
        say("Skipping the final copy of the outputs. Files that no checkpoint holds are lost.")
    if yes:
        before_end(manager, lease, say, quick=True, seen=seen)
        if until_end is not None:
            from .compute_writers import end_sessions

            until_end.enter_context(end_sessions())
        return None
    worker = row = None
    seen = {} if seen is None else seen  # Takes what was found, for the words after the stop (lost_text).
    try:
        worker = seen["handle"] = resolve_handle(manager, lease)
        row = manager.record(worker)
    except BridgeError as exc:
        if exc.code != "invalid_registry":
            return None  # There is no such lease. The stop itself says so.
        detail = (
            "Nothing was stopped because the lease registry could not be read. Check it with dot_bridge compute list."
        )
        return refusal(manager, None, worker, UNKNOWN, detail, "list", cause=exc.code)
    member = (row or {}).get("compute")
    if not isinstance(member, dict) or other_build(row) or row.get("state") != "running":
        return None  # No compute lease, refused by the stop itself, or its end was decided before.
    if until_end is not None:
        from .compute_writers import activity

        try:
            until_end.enter_context(activity(manager, worker, "inspection"))
        except BridgeError as exc:
            report, code = refusal(manager, row, worker, exc.code, str(exc), "down")
            if words := exc.details.get("retirement_next"):
                from .compute_admission import prefix

                report["next_argv"] = [*prefix(manager), *words]
            elif exc.code == "ssh_command_active":
                report["next_argv"].extend((["--skip-copy"] if skip_copy else []) + ["--yes"])
            return report, code
    try:
        local(manager, worker, row)
    except BridgeError as exc:
        detail = f"Nothing was stopped. The lease could not be verified: {exc} Check it with dot_bridge compute status {worker}."
        return refusal(manager, None, worker, exc.code, detail, "status", cause=exc.code)
    if "guest_options" in member and not (member.get("admitted_at") or member.get("admission") == "admitted"):
        return None  # Nobody can log in to a guest before its first admission.
    if is_surely_empty(member):
        say(f"{lease} has a new, empty disk, so there is nothing to look at.")
        return None
    say(f"Looking for unsaved work on {lease}, for at most {ANSWER_S} s. --yes skips this.")
    previous = before_end(manager, worker, say)
    outputs = [] if skip_copy else member.get("outputs", ["outputs"])
    outputs = [*outputs, *verified_outputs, *(previous[2] if previous else ())]  # The new machine has those.
    try:
        if gone(manager, worker, row):
            say(f"{lease} is gone at the service, so there is nothing to look at.")
            return None
        found = look(manager, row, outputs)
        if not show_copy_destinations and found.get("verified_copies"):
            found["verified_copies"] = [
                {"source": entry["source"], "destination": "location recorded on the operator's PC"}
                for entry in found["verified_copies"]
            ]
        jobs = found.get("unfinished_jobs", [])
        empty = not found["repositories"] and not found["data"] and not jobs
        if empty and not found["complete"]:
            missed = ", ".join(found.get("unfinished") or ()) or "a part of it"
            raise Undecided("search_incomplete", f"these parts could not be looked at: {missed}", found)
        if empty and previous and not previous[3]["complete"] and not anything(previous[3]):
            raise Undecided("search_incomplete", "the previous disk could not be fully inspected", found)
    except Undecided as doubt:
        say(f"What is unsaved on {lease} is unknown, because {doubt}.")
        seen.update(state="unknown", why=str(doubt))
        if ask is not None:
            if ask(f"Stop {lease} all the same?"):
                return None
            return refusal(manager, row, worker, "not_confirmed", "Nothing was stopped.", "status", cause=doubt.cause)
        detail = (
            f"Nothing was stopped. What is unsaved on {lease} is unknown, because {doubt}. Try again, or stop it "
            "all the same with --yes."
        )
        fields = dict(cause=doubt.cause, error_class=Outcome.TRANSIENT.value)
        if doubt.found:
            fields["unsaved"] = doubt.found
        return refusal(manager, row, worker, UNKNOWN, detail, "status", **fields)
    if empty and previous and previous[1]:
        if ask is not None and ask(f"Stop {lease} and lose this?"):
            return None
        detail = f"Nothing was stopped, because some things exist only on {lease}: they are named above. Bring them over, or stop it anyway with --yes."
        fields = dict(unsaved=found, only_there=previous[0])
        return refusal(manager, row, worker, "not_confirmed" if ask else UNSAVED, detail, "status", **fields)
    if empty:
        say(f"No unsaved work in {' and '.join(found['looked_in'])}.")
        return None
    seen.update(state="found", unsaved=found)
    if jobs and found["complete"] and not found["repositories"] and not found["data"]:
        return only_jobs(manager, lease, worker, row, found, ask, say)
    kept = "not copied because of --skip-copy" if skip_copy else f"outside the outputs ({', '.join(outputs)})"
    listed = "\n".join("  " + text for text in lines(found, kept))
    extra = ["--include-outputs"] if skip_copy else []
    from .compute_job import _compute_command

    hint = _compute_command(manager, "save", lease, *extra)
    history = copy_history(found)
    heading = f"Work on {lease} before retirement" if history else f"These exist only on {lease} and would be lost"
    say(f"{heading}:\n{listed}\n" + "".join(line + "\n" for line in history) + f"Save them with {hint}")
    if ask is not None:
        if ask(f"Stop {lease} and lose this?"):
            return None
        report, code = refusal(
            manager, row, worker, "not_confirmed", f"Nothing was stopped. Save with {hint}", "save", unsaved=found
        )
    else:
        detail = f"Nothing was stopped, because {lease} has {summary(found, skip_copy)}. Save with {hint}, or stop it anyway with --yes."
        report, code = refusal(
            manager, row, worker, UNSAVED, detail, "save", unsaved=found, error_class="local_precondition"
        )
    report["next_argv"].extend(extra)
    return report, code


def only_jobs(manager, lease, worker, row, found, ask, say):
    """Nothing is lost but jobs that still run. No save keeps those, so the way on is to wait for them."""
    from .compute_job import _compute_command

    jobs = found["unfinished_jobs"]
    running, wait = job_text(jobs), ["wait", lease, jobs[0]] if len(jobs) == 1 else ["list", lease]
    hint = _compute_command(manager, "job", *wait)
    way = f"Wait for {'it' if len(jobs) == 1 else 'them'} with {hint}"
    say(f"Still running on {lease}, and would end with it: {running}\n{way}")
    if ask is not None and ask(f"Stop {lease} and end {'this job' if len(jobs) == 1 else 'these jobs'}?"):
        return None
    fields = dict(unsaved=found, error_class="local_precondition")
    detail = f"Nothing was stopped, because this still runs on {lease}: {running}. {way}, or stop it anyway with --yes."
    if ask is not None:
        fields, detail = dict(unsaved=found), f"Nothing was stopped. {way}"
    report, code = refusal(manager, row, worker, "not_confirmed" if ask else UNSAVED, detail, "job", **fields)
    report["next_argv"][-1:] = wait
    return report, code


def job_text(jobs):
    more = f" and {len(jobs) - 5} more" if len(jobs) > 5 else ""
    return f"{'job' if len(jobs) == 1 else 'jobs'} {', '.join(jobs[:5])}{more}"


def terminal_question():
    """`ask` for a person at a terminal, or None. The question goes to stderr: stdout has only the report."""
    import sys

    if not (sys.stdin and sys.stdin.isatty() and sys.stderr.isatty()):
        return None

    def ask(question):
        print(question + " [y/N] ", end="", file=sys.stderr, flush=True)
        return sys.stdin.readline().strip().casefold() in ("y", "yes")

    return ask


def measure(manager, worker, row, now):
    """During a timer visit, under the operation lock shared with the final copy."""
    member = row["compute"]
    if (
        row.get("state") != "running"
        or member.get("admission") != "admitted"
        or member.get("guest_stopped")
        or member.get("replaced")
        or "final_copy" in member
        or 0 <= now - member.get("unsaved_attempt", now - 900) < 900
    ):
        return
    member["unsaved_attempt"] = now
    manager._store(worker, row)
    try:
        reply = ask_machine(manager, row, member.get("outputs", ["outputs"]), limit=3, totals=True)
        if reply["exit_code"] != 0:
            return
        counts = json.loads(reply["stdout"])
        if all(type(counts[key]) is int and 0 <= counts[key] <= 2**63 for key in ("bytes", "files")) and all(
            type(counts[key]) is bool for key in ("complete", "other")
        ):
            member["unsaved"] = dict(at=now, **{k: counts[k] for k in ("files", "bytes", "complete", "other")})
    except (NoAnswer, KeyError, TypeError, ValueError, ArithmeticError, RecursionError):
        pass  # A missed look never clears the last good count.
