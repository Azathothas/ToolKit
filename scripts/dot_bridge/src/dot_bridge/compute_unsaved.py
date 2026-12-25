# SPDX-License-Identifier: 0BSD
"""What only exists on a machine: asked before `compute down` ends it.

The declared outputs are copied by the retirement itself. Everything else is lost with the machine: uncommitted files,
commits that no remote has, stashes, and files outside the outputs. One bounded command looks for them. A machine that
has ended, or that does not answer, cannot be looked at and never keeps its lease."""

import json
import time

from .compute_draft import grant_ended, other_build, require
from .errors import BridgeError

LOOK_S = 30  # The program stops looking after this time and says what it did not reach.
ANSWER_S = LOOK_S + 15
RETRY_S = 3
UNSAVED = "unsaved_work"
# Arguments: the declared outputs, the time of the first admission, the seconds to look. Files that are older than the
# admission came with the machine.
LOOK = r"""
import json,os,shutil,subprocess,sys,time
from pathlib import Path
outputs,since,budget=json.loads(sys.argv[1]),float(sys.argv[2]),float(sys.argv[3])
until=time.monotonic()+budget
work,home=Path("/workspace"),Path.home()
if len(sys.argv)>4: work=Path(sys.argv[4])
declared=[work/name for name in outputs]
git=shutil.which("git")
repos,data,open_=[],{},[]
caches={"node_modules","__pycache__",str(home/"go/pkg")}
def left(): return until-time.monotonic()
def run(path,*argv):
    env=dict(os.environ,GIT_OPTIONAL_LOCKS="0",GIT_TERMINAL_PROMPT="0",LC_ALL="C")
    done=subprocess.run([git,"-c","safe.directory=*","-c","core.fsmonitor=false","-C",str(path),*argv],env=env,
        stdin=subprocess.DEVNULL,capture_output=True,text=True,errors="replace",timeout=max(0.1,left()))
    if done.returncode: raise ValueError((done.stderr.strip().splitlines() or ["git failed"])[-1][:200])
    return done.stdout
def check(path):
    row={"path":str(path)}
    repos.append(row)
    if not git: row["problem"]="git is missing on the machine"; return
    try:
        files=[item[3:] for item in run(path,"status","--porcelain=v1","-z","--no-renames").split("\0") if item]
        row.update(uncommitted=len(files),files=files[:10])
        try: row["branch"]=run(path,"symbolic-ref","--short","-q","HEAD").strip()
        except ValueError: row["branch"]=None
        try: head=[run(path,"rev-parse","--verify","-q","HEAD").strip()]
        except ValueError: head=[]
        commits=run(path,"log","--format=%h %s",*head,"--branches","--not","--remotes").splitlines() if head else []
        row.update(unpushed=len(commits),commits=[line[:100] for line in commits[:5]])
        row["stashes"]=len(run(path,"stash","list").splitlines())
        if (path/".gitmodules").is_file():
            for line in run(path,"submodule","foreach","--quiet","--recursive","pwd").splitlines(): check(Path(line))
    except subprocess.TimeoutExpired: row["problem"]="no time left"; open_.append(str(path))
    except (OSError,ValueError) as exc: row["problem"]=str(exc)[:200]
def walk(root,skip):
    try: device=root.stat().st_dev
    except OSError: return
    stack=[root]
    while stack:
        folder=stack.pop()
        if left()<=0: open_.append(str(folder)); return
        if folder in declared: continue
        if os.path.lexists(folder/".git"): check(folder); continue
        try: entries=list(os.scandir(folder))
        except OSError: continue
        for entry in entries:
            path=folder/entry.name
            if folder==root and skip(entry.name) or caches & {entry.name,str(path)}: continue
            try:
                info=os.lstat(path)
                if entry.is_dir(follow_symlinks=False):
                    if info.st_dev==device: stack.append(path)
                    continue
            except OSError: continue
            if path in declared or max(info.st_mtime,info.st_ctime)<=since: continue
            top=str(root/path.relative_to(root).parts[0])
            item=data.setdefault(top,[0,0]); item[0]+=1; item[1]+=info.st_size
walk(work,lambda name: name.startswith(".dot-bridge") or name=="compute-guest-in")
if home!=work and work not in home.parents: walk(home,lambda name: name.startswith("."))
lost=[r for r in repos if r.get("problem") or r["uncommitted"] or r["unpushed"] or r["stashes"]]
rows=[dict(path=p,files=n,bytes=b) for p,(n,b) in sorted(data.items(),key=lambda i:(-i[1][1],i[0]))]
print(json.dumps(dict(looked_in=[str(work),str(home)],complete=not open_,unfinished=open_[:5],
    repositories=lost[:50],repositories_checked=len(repos),data=rows[:50],data_entries=len(rows))))
"""


class NoAnswer(Exception):
    """The machine gave no answer in the time for the look."""


def ask_machine(manager, row):
    """One command with its own deadline, in the guest if there is one. A lost connection is tried again until then."""
    from .compute_admission import CLOCK_SKEW_S, FAILURES, unavailable

    member = row["compute"]
    argv = ["/usr/bin/python3", "-IB", "-c", LOOK, json.dumps(member.get("outputs", ["outputs"]))]
    argv += [str(member["admitted_at"] - CLOCK_SKEW_S), str(LOOK_S)]
    until = time.monotonic() + ANSWER_S
    while True:
        cause = "no answer"
        options = {"timeout_ms": int(max(1, until - time.monotonic()) * 1000)}
        try:
            if "guest_options" in member:
                from .compute_guest import direct

                reply = direct(manager, row, argv, **options)
            else:
                reply = manager.service.execute(row["environment_id"], argv, cwd="/tmp", **options)
            if reply.get("exit_code") != 255:  # 255: SSH to the guest found nobody.
                return reply
        except FAILURES as exc:
            cause = getattr(exc, "code", type(exc).__name__)
            if not unavailable(exc):
                raise NoAnswer(cause) from exc
        if time.monotonic() + RETRY_S >= until:
            raise NoAnswer(cause)
        time.sleep(RETRY_S)


def unknown(problem):
    """The machine answers, but nobody can tell what is on it."""
    return {
        "looked_in": [],
        "complete": False,
        "unfinished": [],
        "repositories": [],
        "data": [],
        "problem": problem,
    }


def look(manager, row):
    """What would be lost, as a dict. NoAnswer if the machine does not say anything."""
    if row["compute"].get("guest_stopped"):
        return unknown("The guest is stopped, so its disk cannot be read. compute guest-up NAME up starts it.")
    reply = ask_machine(manager, row)
    if reply.get("exit_code") != 0:
        why = "Python is missing" if reply.get("exit_code") in (126, 127) else "the command did not finish"
        return unknown(f"The machine answers, but it could not be searched: {why}.")
    try:
        found = json.loads(reply["stdout"])
        require(isinstance(found["repositories"], list) and isinstance(found["data"], list), "Invalid answer.")
    except (BridgeError, ValueError, KeyError, TypeError):
        return unknown("The machine answers, but its list of files could not be read.")
    return found


def is_empty(found):
    return bool(found["complete"] and not found["repositories"] and not found["data"])


def size_text(count):
    for unit in ("bytes", "kB", "MB", "GB"):
        if count < 1000 or unit == "GB":
            return f"{count:.0f} {unit}" if unit == "bytes" else f"{count:.1f} {unit}"
        count /= 1000
    return None


def plural(count, word):
    return f"{count} {word}{'' if count == 1 else 's'}"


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


def lines(found, outputs):
    """The list for people: one line for each repository and each entry of the work folder."""
    out = [repository_line(repo) for repo in found["repositories"]]
    kept = ", ".join(outputs)
    out += [
        f"{item['path']}: {plural(item['files'], 'file')}, {size_text(item['bytes'])}, outside the outputs ({kept})"
        for item in found["data"]
    ]
    hidden = found.get("data_entries", 0) - len(found["data"])
    if hidden > 0:
        out.append(f"{hidden} more entries outside the outputs")
    if found.get("problem"):
        out.append(found["problem"])
    elif not found["complete"]:
        out.append(f"The look ended after {LOOK_S} s. Not looked at: {', '.join(found['unfinished']) or 'the rest'}.")
    return out


def summary(found):
    counts = [
        plural(sum(r.get("uncommitted") or 0 for r in found["repositories"]), "uncommitted file"),
        plural(sum(r.get("unpushed") or 0 for r in found["repositories"]), "unpushed commit"),
        plural(sum(r.get("stashes") or 0 for r in found["repositories"]), "stash").replace("stashs", "stashes"),
        plural(sum(item["files"] for item in found["data"]), "file") + " outside the outputs",
    ]
    named = [text for text in counts if not text.startswith("0 ")]
    if not found["complete"] or any(r.get("problem") for r in found["repositories"]):
        named.append("parts that could not be looked at")
    return ", ".join(named)


def may_have_work(row):
    """A user could work on this machine, and it is still there. Nothing else is worth a question."""
    member = row["compute"]
    return bool(
        row.get("state") == "running"
        and not other_build(row)
        and member.get("admitted_at")
        and not member.get("replaced")
        and not grant_ended(row, 0)
    )


def refusal(manager, row, worker, reason, detail, **fields):
    from .compute_admission import prefix
    from .compute_lifecycle import projection

    out = projection(manager.home, worker, row)
    called = out["name"] or worker
    out.update(state="refused", reason=reason, detail=detail, next_argv=[*prefix(manager), "ssh", called], **fields)
    return out, 1


def phase_of(manager, row):
    """The service's word about the machine. An outage is asked again twice, and then raised."""
    from .compute_admission import FAILURES, unavailable

    for attempt in range(3):
        try:
            return manager.service.status(row["environment_id"], timeout=20).get("phase")
        except FAILURES as exc:
            if attempt == 2 or not unavailable(exc):
                raise
            time.sleep(RETRY_S)


def guard(manager, lease, *, yes=False, ask=None, say=lambda text: None):
    """Before `compute down`: None if it may go on, or the report and exit code of the refusal.

    `ask(question)` is given in a terminal only. Without it, work that would be lost refuses the stop."""
    from .cloud_env import PHASE_STOPPED
    from .compute_admission import FAILURES, unavailable
    from .compute_errors import Outcome
    from .compute_session import resolve_handle

    if yes:
        return None
    try:
        worker = resolve_handle(manager, lease)
        row = manager.record(worker)
    except BridgeError:
        return None  # The stop itself refuses these with their own reasons.
    if row is None or not isinstance(row.get("compute"), dict) or not may_have_work(row):
        return None
    name = lease
    say(f"Looking for unsaved work on {name}, for at most {ANSWER_S} s. --yes skips this.")
    try:
        if phase_of(manager, row) in PHASE_STOPPED:
            say(f"The service has already stopped {name}, so nothing on it can be looked at.")
            return None
    except FAILURES as exc:
        if not unavailable(exc):
            return None
        # The stop could not end the machine now either, and the lease timer would end it later, with work on it that
        # nobody has seen.
        cause = getattr(exc, "code", type(exc).__name__)
        detail = (
            f"Nothing was stopped, because the service does not answer from this PC ({cause}), and what is unsaved on "
            f"{name} is unknown. Try again, or stop it anyway with --yes."
        )
        return refusal(manager, row, worker, "service_unreachable", detail, error_class=Outcome.TRANSIENT.value)
    try:
        found = look(manager, row)
    except NoAnswer as silence:
        say(f"{name} does not answer ({silence}). What is unsaved there is unknown.")
        if ask is None or ask(f"Stop {name}?"):
            return None
        return refusal(manager, row, worker, "not_confirmed", "Nothing was stopped.")
    if is_empty(found):
        say(f"No unsaved work in {' and '.join(found['looked_in'])}.")
        return None
    listed = lines(found, row["compute"].get("outputs", ["outputs"]))
    say(f"These exist only on {name} and would be lost:\n" + "\n".join("  " + text for text in listed))
    if ask is not None:
        if ask(f"Stop {name} and lose this?"):
            return None
        return refusal(manager, row, worker, "not_confirmed", "Nothing was stopped.", unsaved=found)
    detail = (
        f"Nothing was stopped, because {name} has {summary(found)}, and they exist only there. Save them, or stop it "
        "anyway with --yes."
    )
    return refusal(manager, row, worker, UNSAVED, detail, unsaved=found, error_class="local_precondition")


def terminal_question():
    """`ask` for a person at a terminal, or None. The question goes to stderr: stdout has only the report."""
    import sys

    if not (sys.stdin and sys.stdin.isatty() and sys.stderr.isatty()):
        return None

    def ask(question):
        print(question + " [y/N] ", end="", file=sys.stderr, flush=True)
        return sys.stdin.readline().strip().casefold() in ("y", "yes")

    return ask
