# SPDX-License-Identifier: 0BSD
"""What the lease timer last saw of a machine: size, load, memory, disk, processes, network and kernel.

Status, ls and top only read it. The reasons to act (`findings`) come from here too, so all three say the same."""

import json
import re
import sys
import time

from . import compute_tls
from .compute_exchange import host_command
from .compute_draft import grant_ended, reply_lost
from .compute_errors import printable
from .compute_fleet_mark import STATE
from .compute_host import PROCESS_LIMIT, PROCESS_WARN_PERCENT

HOST_ROOM_BYTES = 2 * 10**9  # What the container below a guest keeps free when its disk grows.
OBSERVE_S = 240
CLOSE_S = 60  # The pace for a machine that has a finding, so that the next minutes before a limit are seen.
STALE_S = 900  # An older observation is told as what it is: the past.
TREND_S = 1200  # The growth of the disk is that of the last 4 to 24 minutes, also at the pace of one minute.
FULL_SOON_S = 2700
OBSERVE_TIMEOUT_MS = 20_000
DISK_WARN_PERCENT = 85
MEMORY_WARN_PERCENT = 85
BUSY_ANSWER_S = 8  # One look takes about a second. A machine that needs longer lets logins wait too.
BUSY_LOAD = 4  # Programs that wait for each processor, over five minutes.
MISSED_LOOKS = 2
# One program for a plain machine and for a guest. The process limit of a guest is that of its own kernel. `portal`
# says whether anything accepts connections on the port of the owner portal. `busy_us` and the bytes of the network
# count up, so two looks give the use between them. Memory that only caches files is free. `grows`: the kernel and the
# image take a longer disk while they run (compute_grow).
OBSERVE_FACTS = """
import json,os,re,socket
from pathlib import Path
def text(path):
    try: return Path(path).read_text()
    except OSError: return ""
def words(path): return text(path).split()
def table(path):
    rows=(line.replace(":"," ").split() for line in text(path).splitlines())
    return {r[0]:int(r[1]) for r in rows if len(r)>1 and r[1].isdigit()}
group="/sys/fs/cgroup/"
cpus=len(os.sched_getaffinity(0))
quota=words(group+"cpu.max")
if len(quota)==2 and quota[0]!="max": cpus=min(cpus,max(1,int(quota[0])//int(quota[1])))
info=table("/proc/meminfo")
memory=total=info["MemTotal"]*1024
used=total-info.get("MemAvailable",info.get("MemFree",0))*1024
for name in ("memory.max","memory.high"):
    limit=words(group+name)
    if limit and limit[0]!="max": memory=min(memory,int(limit[0]))
if memory<total and (now:=words(group+"memory.current")):
    files=table(group+"memory.stat")
    used=max(0,int(now[0])-sum(files.get(k,0) for k in ("active_file","inactive_file","slab_reclaimable")))
largest=None
if used>memory*0.8:
    for name in os.listdir("/proc"):
        pages=words("/proc/"+name+"/statm") if name.isdigit() else ()
        if len(pages)>2 and (largest is None or int(pages[1])>largest[1]):
            largest=[text("/proc/"+name+"/comm").strip(),int(pages[1])]
    if largest: largest[1]*=os.sysconf("SC_PAGE_SIZE")
busy=table(group+"cpu.stat").get("usage_usec") if quota else None
if busy is None:
    ticks=[int(v) for v in text("/proc/stat").split("\\n")[0].split()[1:9]]
    busy=(sum(ticks)-sum(ticks[3:5]))*1000000//os.sysconf("SC_CLK_TCK")
net=[0,0]
for line in text("/proc/net/dev").splitlines()[2:]:
    name,_,counts=line.partition(":")
    if re.match("lo$|docker|veth|br-|virbr|cni|podman|tailscale|tun|wg",name.strip()): continue
    counts=counts.split(); net[0]+=int(counts[0]); net[1]+=int(counts[8])
disk=os.statvfs("/workspace" if os.path.isdir("/workspace") else "/")
taken=(disk.f_blocks-disk.f_bfree)*disk.f_frsize
limits=[int(v[0]) for v in (words("/proc/sys/kernel/pid_max"),words("/proc/sys/kernel/threads-max")) if v]
try:
    socket.create_connection(("127.0.0.1",8080),2).close(); portal=True
except OSError: portal=False
grows=os.access("/usr/lib/podos/vm-seed",os.X_OK) and any(Path("/sys/class/block").glob("ubd*/rescan"))
boot=(words("/proc/sys/kernel/random/boot_id") or [""])[0]
chip=(re.findall(r"^model name[ \\t]*: (.+)$",text("/proc/cpuinfo"),re.M) or [""])[0]
jobs={}
for one in Path.home().glob(".local/state/dot-bridge/jobs/*/job.json"):
    try:
        meta=json.loads(one.read_text()); end=one.with_name("end.json"); keeper=text("/proc/%d/stat"%meta["keeper"]).rpartition(")")[2].split()
        lives=meta["boot"]==boot and len(keeper)>19 and keeper[0]!="Z" and keeper[19]==meta["keeper_birth"]
        done=json.loads(text(end).strip() or "null")
        state="running" if lives and done is None else "lost" if done is None else "stopped" if done.get("stopped") else done["exit_code"]
        if json.loads(one.read_text())["id"]==meta["id"]:
            jobs[meta["id"]]=[meta["started"],one.parent.name,state]
    except (OSError,ValueError,KeyError,TypeError): continue
ordered=sorted(jobs.items(),key=lambda j:j[1][0])
# The keeper retains up to 50 older ends and the current run. A burst of starts must not displace their exits.
ended=[item for item in ordered if item[1][2]!="running"][-51:]
running=[item for item in ordered if item[1][2]=="running"]
jobs={k:v[1:] for k,v in ended+running[-20:]}
"""
OBSERVE_RESULT = """print(json.dumps(dict(cpus=cpus,memory_bytes=memory,disk_bytes=disk.f_blocks*disk.f_frsize,disk_used_bytes=taken,
    disk_free_bytes=disk.f_bavail*disk.f_frsize,processes=sum(n.isdigit() for n in os.listdir("/proc")),
    process_limit=min(limits,default=0),kernel=os.uname().release,kernel_build=os.uname().version,portal=portal,load=os.getloadavg()[:2],
    memory_used_bytes=used,memory_largest=largest,busy_us=busy,net_in_bytes=net[0],net_out_bytes=net[1],
    boot=boot,grows=grows,jobs=jobs,jobs_running=len(running),cpu_model=chip, probes=globals().get("previous_probes", []), probe_ids=globals().get("previous_probe_ids"),
    download=globals().get("previous_download"))))
"""
OBSERVE = OBSERVE_FACTS + OBSERVE_RESULT
MOST = 2**60  # No machine has more bytes or processes. A larger number would break every report that shows it.
NUMBERS = ("cpus", "memory_bytes", "disk_bytes", "disk_used_bytes", "disk_free_bytes", "processes", "process_limit")
# What a look can also have. A report leaves out what it does not know.
COUNTS = ("jobs_running", "memory_used_bytes", "busy_us", "net_in_bytes", "net_out_bytes")
ROOM = ("host_free_bytes", "image_bytes", "image_used_bytes")
# A guest comes without /workspace, and `install` and `mkdir` gave a new one to root. The documents name exactly this
# folder for scp. So the folder as it was delivered goes to the user, at the admission and at each look at a guest
# that runs. What is in it keeps its owner, and a folder whose owner or rights somebody chose stays as it is.
OWN_WORKSPACE = (
    "case $(stat -c %u:%a /workspace 2>&-) in 0:755|'') sudo -n install -d -o agent -g agent /workspace 2>&-;; esac"
)


def number(value, least=0):
    """A number that a machine told. It can be in other hands (compute_share), so a senseless answer is none."""
    if not least <= (found := int(value)) <= MOST:
        raise ValueError("senseless number")
    return found


def chip(model):
    """`EPYC 9V74` of "AMD EPYC 9V74 80-Core Processor", `Xeon 8573C` of "Intel(R) Xeon(R) Platinum 8573C"."""
    if not isinstance(model, str) or not model.strip():
        return None
    words = re.sub(r"\((?:R|TM)\)|@.*", " ", model, flags=re.I).split()
    plain = {"amd", "intel", "cpu", "processor", "platinum", "gold", "silver", "bronze"}
    kept = [w for w in words if w.casefold() not in plain and not re.fullmatch(r"\d+-core", w, re.I)]
    return " ".join(kept)[:24] or model.strip()[:24]


def told_jobs(said):
    """The jobs of `compute job` that a machine named: {id: [name, state]}. It can be in other hands, so it is checked."""
    if not isinstance(said, dict):
        return {}
    return {
        key: value
        for key, value in list(said.items())[-71:]
        if re.fullmatch("[0-9a-f]{8}", key)
        and isinstance(value, list)
        and len(value) == 2
        and isinstance(value[0], str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value[0])
        and (value[1] in ("running", "stopped", "lost") or (type(value[1]) is int and 0 <= value[1] <= 255))
    }


def look(manager, row, *, read_only=False):
    """One command on the machine, over the channel that every visit of the timer uses. No login."""
    from . import compute_download, compute_maintenance, compute_network, compute_probe_quiet, rpc_log
    from .compute_draft import service_time
    from .compute_record import quiet_deadline

    now = time.time()
    routine = compute_maintenance._in_timer and not read_only
    if routine and quiet_deadline(row["compute"]) > service_time(now):
        return {"probe_quiet": True}
    previous = row["compute"].get("last_network_probe")
    due = not isinstance(previous, (int, float)) or not 0 <= now - previous < OBSERVE_S - compute_network.EARLY_S
    sample = routine and due
    member = row["compute"]
    check_tls = routine and compute_tls.due(member, now)
    program = OBSERVE
    if check_tls:
        program = (
            OBSERVE_FACTS
            + compute_tls.source(member)
            + OBSERVE_RESULT.replace("dict(cpus=", "dict(tls=tls_result,cpus=", 1)
        )
    argv = ["/usr/bin/python3", "-IB", "-c", program]
    if sample:
        urls = compute_network.targets(row["compute"].get("probe_urls"))
        download_url = compute_download.target(row["compute"].get("download_url"))
        download_due = compute_download.reserve(manager, row, now)
        argv[-1] = (
            compute_network.PROBE
            + compute_download.REMOTE
            + compute_download.TIMER
            + compute_probe_quiet.SKIP
            + compute_network.TIMER_PROBE
            + program
        )
        argv.extend([json.dumps(urls), download_url, "1" if download_due else "0"])
    elif routine:
        argv[-1] = compute_probe_quiet.STATE + compute_probe_quiet.SKIP + program
    guest = "guest_options" in member
    started = time.monotonic()
    with rpc_log.private_probe(
        (check_tls and bool(member.get("probe_urls")))
        or sample
        and (tuple(urls) != compute_network.DEFAULT or download_url != compute_download.DEFAULT_URL)
    ):
        if guest:
            from .compute_guest import direct

            if not read_only:
                argv = ["sh", "-c", f'{OWN_WORKSPACE}; exec "$@"', "_", *argv]
            reply = direct(manager, row, argv, room=True, timeout_ms=OBSERVE_TIMEOUT_MS)
        else:
            reply = host_command(manager, row, argv, cwd="/tmp", timeout_ms=OBSERVE_TIMEOUT_MS)
    if reply.get("exit_code") != 0:
        return None
    if sample:
        try:
            seen = compute_network.read_probe_reply(reply["stdout"], urls, download_url)
        except ValueError:
            return None
    else:
        seen = json.loads(reply["stdout"])
    if routine and seen.get("probe_quiet") is True:
        return {"probe_quiet": True}
    facts = {name: number(seen[name], name == "cpus") for name in NUMBERS}
    if check_tls:
        facts["tls"] = compute_tls.observation(seen.get("tls"), now)
    if sample:
        facts["last_network_probe"] = now
        received = time.time()
        error = compute_network.timing_error(time.monotonic() - started, received - now)
        facts["download"] = compute_download.observation(
            seen.get("download"), download_url, received, timing_error_s=error
        )
        facts["network_rounds"] = compute_network.observations(
            seen.get("probes", []),
            urls,
            received,
            max_age=86400,
            timing_error_s=error,
            probe_ids=seen.get("probe_ids"),
            max_rounds=compute_network.TIMER_REQUESTS // len(urls),
        )
    if not guest or not facts["process_limit"]:
        facts["process_limit"] = PROCESS_LIMIT
    facts.update({name: number(seen[name]) for name in COUNTS if seen.get(name) is not None})
    room = reply.get("room") or {}
    facts.update({name: number(room[name]) for name in ROOM if name in room})
    # The kernel of a guest names itself as its processor. The container below names the real one.
    if model := printable(str((room if guest else seen).get("cpu_model") or "")[:80]).strip():
        facts["cpu_model"] = model
    if seen.get("load"):
        one, five = seen["load"]
        facts["load"] = [number(100 * value) / 100 for value in (one, five)]
    if seen.get("memory_largest"):
        name, size = seen["memory_largest"]
        facts["memory_largest"] = [printable(str(name)[:40]), number(size)]
    if isinstance(seen.get("jobs"), dict):  # None at all is an answer, too.
        facts["jobs"] = told_jobs(seen["jobs"])
    return {
        **facts,
        "kernel": printable(str(seen["kernel"])[:80]),
        "kernel_build": printable(str(seen.get("kernel_build") or "")[:80]),
        "boot": printable(str(seen.get("boot") or "")[:36]),
        "grows": seen.get("grows") is True,
        "portal": seen["portal"] is True,
        "at": time.time(),
        "answer_s": round(time.monotonic() - started, 1),
    }


def compare(facts, last):
    """Add what only two looks can tell: the use of the processors and of the network, and an older look for the
    growth of the disk. Counters of another boot, or that went back, say nothing."""
    passed = facts["at"] - last.get("at", 0)
    if not last.get("boot") or last["boot"] != facts["boot"] or not 20 <= passed <= 3600:
        return
    for name, key, whole in (
        ("cpu_percent", "busy_us", 10_000 * facts["cpus"]),
        ("net_in_bytes_per_second", "net_in_bytes", 1),
        ("net_out_bytes_per_second", "net_out_bytes", 1),
    ):
        if key in facts and key in last and (more := facts[key] - last[key]) >= 0:
            facts[name] = round(more / passed / whole)
    if "cpu_percent" in facts:
        facts["cpu_percent"] = min(100, facts["cpu_percent"])
    before, newer = last.get("earlier") or {}, last.get("newer") or {}
    seen = {"at": last["at"], "disk_used_bytes": last["disk_used_bytes"]}
    if not 0 <= facts["at"] - before.get("at", 0) <= TREND_S:
        before, newer = newer or seen, {}
    elif not newer and facts["at"] - before["at"] >= TREND_S / 2:
        newer = seen  # It takes the place of the older one, so that the time between them never gets short.
    facts.update(earlier=before, **({"newer": newer} if newer else {}))


def observe(manager, worker, row, *, read_only=False, at_once=False):
    """Part of a timer visit whose lease was proven. A machine that does not answer this keeps its last observation."""
    from .compute_draft import local
    from .compute_maintenance import time_for_repair

    member = row["compute"]
    last = member.get("machine") or {}
    pause = CLOSE_S if last and findings(report(member, time.time())) else OBSERVE_S
    if member.get("guest_stopped") or not time_for_repair():
        return
    if (
        not at_once
        and 0 <= time.time() - last.get("at", 0) < pause
        and not (not read_only and member.get("guest_route") and "tls" not in member)
    ):
        return
    if read_only:
        from .compute_admission import authority_check
        from .compute_draft import proof

        if row.get("state") != "running" or member.get("admission") != "admitted" or member.get("replaced"):
            return
        with authority_check(manager, worker, row, locked=False):
            proof(manager, worker, row, running=True)
    facts = answer(manager, row, read_only=read_only)
    if facts is None:
        local(manager, worker, row)
        if last:
            missed = last.get("missed") or {"since": time.time(), "count": 0}
            member["machine"] = {**last, "missed": {**missed, "count": missed["count"] + 1}}
        else:
            member["first_look_missed_at"] = time.time()
        manager._store(worker, row)
        return
    if facts.get("probe_quiet"):
        return
    compare(facts, last)
    if (
        not facts.pop("portal")
        and not read_only
        and "guest_options" not in member
        and (member.get("ssh") or {}).get("origin")
    ):
        # The relay behind the owner portal ended by itself. A guest has a supervisor for it. A relay that does not
        # start costs the logins, never the copies of the outputs or the renewal: it is noted and tried again.
        from .compute_admission import FAILURES
        from .compute_record import step
        from .compute_repeat import cause_text
        from .compute_session import start_portal

        step("starting the relay of the portal again")
        try:
            start_portal(manager, worker, row)
        except FAILURES as exc:
            facts["relay_failed"] = cause_text(exc)
    from .compute_draft import state

    with state(manager, worker):
        # A simultaneous foreground measurement may already have added to this hour.
        local(manager, worker, row)
        member.pop("first_look_missed_at", None)
        if (probe := facts.pop("last_network_probe", None)) is not None:
            member["last_network_probe"] = probe
        if rounds := facts.pop("network_rounds", None):
            from . import compute_network

            compute_network.remember(member, rounds, facts["boot"], facts["at"], timer=True)
        if download := facts.pop("download", None):
            from . import compute_download

            compute_download.remember(member, download, facts["boot"], facts["at"])
        if tls := facts.pop("tls", None):
            member["tls"] = tls
        member["machine"] = facts
        manager._store(worker, row)


def answer(manager, row, *, read_only=False):
    """`look`, or None for a machine that did not answer it."""
    from .compute_admission import FAILURES

    try:
        return look(manager, row, read_only=read_only)
    except FAILURES:
        return None


def percent(part, whole, up=0):
    return (100 * part + up * (whole - 1)) // whole if whole > 0 else None


def report(member, now):
    """The stored observation in the form of the compute/1 report, or None before the first one."""
    facts = member.get("machine")
    if not isinstance(facts, dict):
        return None
    from .compute_lifecycle import utc

    taken, free = facts["disk_used_bytes"], facts["disk_free_bytes"]
    used = facts.get("memory_used_bytes")
    missed = facts.get("missed") or {}
    speed = member.get("speed") or {}  # From `compute measure`. That of an earlier boot says nothing now.
    known = {
        "speed_seconds": speed.get("seconds") if speed.get("boot") and speed["boot"] == facts.get("boot") else None,
        "cpu_model": facts.get("cpu_model"),
        "cpu_type": chip(facts.get("cpu_model")),
        "jobs_running": facts.get("jobs_running")
        if "jobs_running" in facts or facts.get("jobs") is None
        else sum(state == "running" for _, state in facts["jobs"].values()),
        "load": facts.get("load"),
        "cpu_percent": facts.get("cpu_percent"),
        "memory_used_percent": None if used is None else percent(used, facts["memory_bytes"], up=1),
        "memory_largest": facts.get("memory_largest"),
        "disk_free_bytes": free,
        "disk_full_in_seconds": full_in(facts),
        "disk_can_grow_to_bytes": growth_limit(facts) if facts.get("grows") else None,
        "host_free_bytes": facts.get("host_free_bytes"),
        "net_in_bytes_per_second": facts.get("net_in_bytes_per_second"),
        "net_out_bytes_per_second": facts.get("net_out_bytes_per_second"),
        "answer_seconds": facts.get("answer_s"),
        "missed_looks": missed.get("count"),
        "relay_failed": facts.get("relay_failed"),
    }
    return {
        "size": f"{facts['cpus']}v{round(facts['memory_bytes'] / 2**30)}g{round(facts['disk_bytes'] / 10**9)}d",
        "cpus": facts["cpus"],
        "memory_bytes": facts["memory_bytes"],
        "disk_bytes": facts["disk_bytes"],
        "disk_used_percent": percent(taken, taken + free, up=1),  # as df counts it
        "processes": facts["processes"],
        "process_limit": facts["process_limit"],
        "process_percent": percent(facts["processes"], facts["process_limit"]),
        "kernel": facts["kernel"],
        "observed_at": utc(facts["at"]),
        "observed_seconds_ago": max(0, int(now - facts["at"])),
        **{name: value for name, value in known.items() if value is not None},
    }


def full_in(facts):
    """Seconds until the disk is full if it goes on as in the last minutes, or None for one that does not grow."""
    before = facts.get("earlier") or {}
    more, passed = facts["disk_used_bytes"] - before.get("disk_used_bytes", 0), facts["at"] - before.get("at", 0)
    if not before or more <= 0 or passed < OBSERVE_S * 0.8:
        return None
    left = int(facts["disk_free_bytes"] * passed / more)
    return left if left <= 86_400 else None


def growth_limit(facts):
    """The largest disk that the container below the guest has room for. Its file has holes, so what the guest has not
    written yet still has to fit there."""
    if any(facts.get(name) is None for name in ROOM):
        return None
    return max(facts["image_bytes"], facts["image_used_bytes"] + facts["host_free_bytes"] - HOST_ROOM_BYTES)


def more_disk(seen, name):
    """What to do about a disk that fills up. A guest can get a longer one while it runs."""
    limit = seen.get("disk_can_grow_to_bytes")
    if limit is None:
        return "Delete files or save them elsewhere."
    size = seen["disk_bytes"] // 10**9
    wanted = min(limit // 10**9, max(size * 3 // 2, size + 20))
    if wanted < size + 5:
        return "The container has no room for a larger one. Delete files or save them elsewhere."
    return f"dot_bridge compute grow {name} {wanted} makes it larger while the machine runs. Or delete files."


PROCESSES_HIGH = re.compile(r"\d+ of about \d+ processes exist\. .*? replace the machine\.")


def findings(seen, name="NAME"):
    """What the user has to act on, from `report`: a reason for programs and a text for people."""
    if not seen:
        return []
    found = []
    age = seen["observed_seconds_ago"]
    old = age > STALE_S
    is_, ago = ("was", f" {span(age)} ago") if old else ("is", "")

    def tell(reason, text):
        found.append({"reason": reason, "text": text})

    if seen.get("relay_failed"):
        tell(
            "relay_down",
            f"The relay of the portal does not start, so logins fail: {seen['relay_failed']}. The lease timer tries it "
            f"again. dot_bridge compute up --resume {name} checks the lease now.",
        )
    if seen.get("missed_looks", 0) >= MISSED_LOOKS:
        tell(
            "no_answer",
            f"It did not answer the last {seen['missed_looks']} looks of the lease timer, so these values are "
            f"{span(age)} old. A machine at its limits does that. Save its outputs with dot_bridge compute checkpoint {name}.",
        )
    disk, left = seen["disk_used_percent"] or 0, seen.get("disk_full_in_seconds")
    if disk >= DISK_WARN_PERCENT:
        tell("disk_high", f"The disk {is_} {disk} percent full{ago}. {more_disk(seen, name)}")
    elif left is not None and left <= FULL_SOON_S and not old:
        tell(
            "disk_filling",
            f"The disk is {disk} percent full, and full in about {span(left)} if it goes on like this. "
            + more_disk(seen, name),
        )
    if seen.get("host_free_bytes", HOST_ROOM_BYTES) < HOST_ROOM_BYTES:
        tell(
            "host_disk_high",
            f"The container below the guest {'had' if old else 'has'} {amount(seen['host_free_bytes'])} left{ago}. "
            "When it is full, everything in the guest that writes stands still. Delete files in the guest: that gives "
            "the room back.",
        )
    memory = seen.get("memory_used_percent") or 0
    if memory >= MEMORY_WARN_PERCENT:
        program = seen.get("memory_largest")
        most = f" The largest program {is_} {program[0]} with {amount(program[1])}." if program else ""
        tell(
            "memory_high",
            f"The memory {is_} {memory} percent in use{ago}.{most} Without free memory the kernel ends programs.",
        )
    if (seen["process_percent"] or 0) >= PROCESS_WARN_PERCENT:
        tell(
            "processes_high",
            f"{seen['processes']} of about {seen['process_limit']} processes exist. At the limit the machine starts no "
            f"command. End programs, or save the outputs with dot_bridge compute checkpoint {name} and replace the machine.",
        )
    load = (seen.get("load") or [0, 0])[-1]
    slow = seen.get("answer_seconds", 0) >= BUSY_ANSWER_S and load >= seen["cpus"]  # Else the network is slow.
    if not old and (slow or load >= BUSY_LOAD * seen["cpus"]):
        tell(
            "busy",
            f"It is busy: load {load:g} on {seen['cpus']} processors, and it answered after "
            f"{seen.get('answer_seconds', 0):g} s. Logins take longer meanwhile. The lease itself is right.",
        )
    return found


def warnings(seen, name="NAME"):
    return [finding["text"] for finding in findings(seen, name)]


def restarts(member):
    """The last restart by the platform for the report, with what it kept and what it ended, or None."""
    from .compute_lifecycle import utc
    from .compute_session import LISTENER_ENDED, SERIES_S

    last, pending = member.get("restarted") or {}, member.get("restart") or {}
    at, count = last.get("at"), last.get("count", 0)
    if pending and pending.get("reason") != LISTENER_ENDED:
        at, count = pending["at"], count + 1  # It is not completely admitted again yet.
    if not count:
        return None
    if "guest_options" in member:  # Its container, or only its kernel. `guest_end` says more.
        container = (pending if pending.get("at") == at else last).get("container")
        what = "The platform restarted the container, and the guest with it," if container else "The guest restarted"
        ended = "It started again from its disk, so all its sessions and programs ended"
    else:
        what = "The platform restarted the machine"
        ended = "Running programs, background jobs and /dev/shm are gone"
    often = f" (restart {count} of this lease)" if count > 1 else ""
    series = last.get("series") or {}
    together = series.get("count", 0) + bool(pending and at != last.get("at"))
    if together > 1 and at - last.get("at", 0) <= SERIES_S:
        often = f" (restart {count} of this lease, {together} since {utc(series['since'])})"
    # A restart is counted only after the marks on the disk were compared (compute_session.same_machine).
    kept = (
        "its SSH key, its lease and its disk are the same. Files written in the last minute may be lost or empty "
        "unless flushed with sync or fsync"
    )
    return {
        "at": utc(at),
        "count": count,
        "detail": f"{what} at {utc(at)}{often}. {ended}; {kept}.",
    }


def guest_end(member):
    """How the last life of the guest ended, from its kit, with what only this side knows."""
    from .compute_guest import BY_CONTAINER, NO_EVIDENCE

    end = member.get("guest_end")
    if not isinstance(end, dict):
        return None
    last = member.get("restart") or member.get("restarted") or {}
    if last.get("container") and end.get("evidence") in (None, "", NO_EVIDENCE):
        return {**end, "cause": BY_CONTAINER}
    return end


OUTAGE_MACHINES = 3
OUTAGE_S = 1800


def restarted_together(rows, now):
    """{worker: (first, last)} of the machines that the service stopped or restarted in the last half hour. Only its own
    word counts: a machine without an answer can also mean that the network of this PC is down."""
    from .compute_session import LISTENER_ENDED

    def times(member):
        guest = "guest_options" in member
        last, pending = member.get("restarted") or {}, member.get("restart") or {}
        failed = (member.get("timer") or {}).get("failed") or {}
        if last and (last.get("container") or not guest):
            yield (last.get("series") or {}).get("since") or last["at"], last["at"]
        if pending and pending.get("reason") != LISTENER_ENDED and (pending.get("container") or not guest):
            yield pending["at"], pending["at"]
        if since := member.get("stopped_since"):
            yield since, now
        if failed.get("stopped"):
            yield failed["at"], failed["at"]

    found = {}
    for worker, row in rows.items():
        try:
            seen = [
                (first if isinstance(first, (float, int)) and 0 <= first <= at else at, at)
                for first, at in times(row["compute"])
                if 0 <= now - at < OUTAGE_S
            ]
        except (AttributeError, KeyError, TypeError):
            continue  # A damaged record says nothing here, and never stops the timer.
        if seen and row.get("state") == "running":
            found[worker] = min(first for first, _ in seen), max(at for _, at in seen)
    return found


def platform_start(row):
    """When the platform last started the machine, with a guest its container. None if the record cannot tell."""
    member = row["compute"]
    last, pending = member.get("restarted") or {}, member.get("restart") or {}
    from .compute_session import LISTENER_ENDED

    count = last.get("count", 0)
    if (
        pending
        and pending.get("reason") != LISTENER_ENDED
        and ("guest_options" not in member or pending.get("container"))
    ):
        return pending["at"]
    if not count:
        return row.get("create_at")
    if "guest_options" not in member or last.get("container"):
        return last["at"]
    # The last one was only the guest. 0.2.0 keeps no older one, so with more than one nobody knows.
    return last.get("container_at") or (row.get("create_at") if count == 1 else None)


def uptime_warning(row, now):
    if row.get("state") != "running" or condition(row) in ("stopped", "expired", "replaced", "new disk"):
        return None
    since = row.get("create_at")
    if isinstance(since, (int, float)) and now - since >= 44 * 3600:
        return "This lease is at least 44 hours old. Based on a few cases, outages may be more frequent at this age. Use compute save and a fresh machine for long work."
    return None


def condition(row):
    """One word for the state of a lease, from the stored record."""
    member = row["compute"]
    if reply_lost(row):
        return "unconfirmed"
    if row.get("state") != "running":
        if row.get("state") == "cleanup_pending":
            return "closing" if member.get("closing") else "ending"  # Its owner ends it, or its grant is over.
        return str(row.get("state") or "unverified")
    if member.get("replaced"):
        from .compute_session import has_new_disk

        return "new disk" if has_new_disk(member) else "replaced"
    if grant_ended(row, 0):
        return "expired"
    if member.get("stopped_since"):
        return "stopped"
    if member.get("restart") or member.get("guest_repair_pending"):
        return "repairing"
    if member.get("guest_stopped"):
        return "guest stopped"
    if member.get("failed_checks"):
        return "checks failed (" + ", ".join(member["failed_checks"]) + ")"
    return "running" if member.get("admission", "admitted") == "admitted" else member["admission"]


# --- a guest with an old kernel. Here, because `compute top` needs nothing else of compute_guest ---------------

# These show old private memory in place of a mapped file when a program comes near the limit of memory areas.
OLD_KERNELS = frozenset(
    {
        "e50f96ed036180240d4f1870450d1ba0e632e7737bce00b6585d30c64e2a984b",  # PinnedSha256, 0.2.0 to 0.2.4
        "d1ba50ca419b7cc5df1e589d55e9bb9fe560c038506014b098ae2b9798074b2f",  # PinnedSha256
        "6c794d3ab40b9e35079ce4df64954e1d0b1ee5f1de71af0ebeb2eb64cd127424",  # PinnedSha256
    }
)


# The same three in the `uname -v` of a guest. Its `uname -r` is the same for every kernel of this line.
OLD_BUILDS = frozenset({"b10c63f1", "646fc802", "7a5171f6"})


# The network programs of a guest before the current one, as the pins of the kit name them.
OLD_ROUTERS = frozenset(
    {
        "d3484c736c9ff2290d19e213bf6f30ebea6c84fa6c93fcfa1d341c8a8cfae448",  # PinnedSha256, podnet v0.4.0-beta.32
        "2ced99e815f37d497493b190b97b1d80e97ce39df6603ae3139603f50d8830ea",  # PinnedSha256, podnet v0.4.0-beta.31
        "5ccb7cf6e1e0f08313799578e5f575742f876df5eb5bc6a380be0f4e7913425c",  # PinnedSha256
        "b59eb44580ea0c25a90fcf71c5a8eded7b8f8dccc6fd37da2bfc83773736b874",  # PinnedSha256
        "952bd393d39aa1374fc5a04d021533cd9451b5f4373fe949e77c82d4ec933cd6",  # PinnedSha256
    }
)


def guest_runs(row):
    member = row.get("compute")
    return (
        row.get("state") == "running"
        and isinstance(member, dict)
        and "guest_options" in member
        and bool(member.get("uml_identity"))
        and not member.get("guest_stopped")
        and not member.get("replaced")
    )


def old_router(row):
    """Whether this guest runs an older network program. Versions before this one did not note which one it is."""
    if not guest_runs(row):
        return False
    member = row["compute"]
    if (router := member.get("guest_router")) is None:
        return "passt" not in (member.get("guest_net"), member["guest_options"].get("net"))
    return router in OLD_ROUTERS


def old_kernel(row):
    """(whether the running kernel is an old one, whether the last start had one). None: nobody looked since that start.

    Only a look inside the guest knows the running kernel. A reboot inside keeps the file, and a file that somebody
    replaced runs from the next start on."""
    if not guest_runs(row):
        return False, False
    member = row["compute"]
    if (kernel := member.get("guest_kernel")) is not None:
        started = kernel in OLD_KERNELS
    else:  # Versions before this one did not note the kernel, and the usual engine had one of these.
        started = member.get("guest_engine") in (None, "inproc")
    seen = member.get("machine") or {}
    since = max((member.get(name) or {}).get("at", 0) for name in ("restart", "restarted"))
    if not seen.get("kernel_build") or seen.get("at", 0) <= since:
        return None, started
    mark = re.match(r"#\d+\.([0-9a-f]{8})\b", seen["kernel_build"])
    return bool(mark) and mark[1] in OLD_BUILDS, started


def old_kernel_lines(found):
    """For a name, its old_kernel() and its old_router(): calm lines for `compute top`, `doctor` and the end of an
    update. One restart brings both programs, so each guest is in one line."""
    kernel, router, lines = "a kernel that can show old memory in a mapped file", "an older network program", []
    groups = {}
    for name, (runs, started), *old in found:
        verb = "run" if runs else "started with" if runs is None and started else None
        if verb or any(old):
            groups.setdefault((verb, any(old)), []).append(name)
    for (verb, old), names in sorted(groups.items(), key=lambda item: (item[0][0] or "~", item[0][1])):
        names, one = sorted(names), len(names) == 1
        which = names[0] if one else "NAME"
        list_ = "" if one else f" NAME: {', '.join(names[:8])}{' and more' if len(names) > 8 else ''}."
        run = "runs" if one else "run"
        what = f"{run if verb == 'run' else verb} {kernel}" if verb else f"{run} {router}"
        if verb and old:
            what += f", and {run} {router}" if verb != "run" else f" and {router}"
        more = ""
        if verb == "started with":
            more = f" The lease timer has not looked at the running {'kernel' if old else 'one'} since."
            more += "" if old else " If this line stays:"
        lines.append(
            f"{'1 guest' if one else f'{len(names)} guests'} {what}.{more} dot_bridge compute guest restart {which} ends "
            f"{'its' if one else 'the'} programs in the guest and starts the new {'ones' if verb and old else 'one'}."
            f"{list_}"
        )
    return lines


# --- compute list in a terminal -------------------------------------------------------------------------------

COLUMNS = (
    "NAME",
    "STATE",
    "SIZE",
    "PROCESSOR",
    "SPEED",
    "DISK",
    "PROCS",
    "SEEN",
    "AGE",
    "ENDS",
    "KERNEL",
    "PROFILE",
    "UNFIT",
    "DOWNLOAD",
)


def amount(count):
    """12.3 GB, 940 MB: decimal, as df -H and the size of a machine count."""
    unit = "B"
    for larger in ("kB", "MB", "GB"):
        if count < 1000:
            break
        count, unit = count / 1000, larger
    return f"{count:.1f} {unit}" if count < (100 if unit == "GB" else 10) and unit != "B" else f"{round(count)} {unit}"


def span(seconds):
    minutes = max(0, int(seconds)) // 60
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    return f"{hours}h{minutes % 60:02d}m" if hours < 24 else f"{hours // 24}d{hours % 24}h"


def age_text(lease):
    """`2d4h`, and `2d4h, up 3h55m` if the platform has started the machine again since."""
    age, up = lease.get("age_seconds"), lease.get("platform_up_seconds")
    if age is None:
        return None
    return span(age) + (f", up {span(up)}" if up is not None and age - up >= 120 else "")


def speed_text(seconds):
    """The time of one small task on all processors. Less is faster."""
    return f"{seconds:.2f}s" if isinstance(seconds, (int, float)) else "-"


def lease_name(handle, row):
    from .compute_session import alias_of

    return alias_of(row["compute"]) or handle


def lease_row(row):
    from . import compute_download
    from .compute_fitness import label

    lease, dash = row.get("compute") or {}, "-"
    seen = lease.get("machine") or {}

    def share(key):
        return dash if seen.get(key) is None else f"{seen[key]}%"

    ends = dash if lease.get("remaining_seconds") is None else "in " + span(lease["remaining_seconds"])
    if lease.get("condition") == "expired":
        ends = "ended " + str(lease.get("service_expires_at"))
    elif lease.get("kept_until"):
        ends = "kept until " + lease["kept_until"].removeprefix("until ")
    return (
        lease.get("name") or row["name"],
        STATE
        if lease.get("spare_of") and lease.get("condition") == "running"
        else lease.get("condition") or row["state"],
        seen.get("size") or dash,
        seen.get("cpu_type") or dash,
        speed_text(seen.get("speed_seconds")),
        share("disk_used_percent"),
        share("process_percent"),
        dash if seen.get("observed_seconds_ago") is None else span(seen["observed_seconds_ago"]) + " ago",
        age_text(lease) or dash,
        ends,
        seen.get("kernel") or dash,
        row.get("profile") or dash,
        label(lease),
        compute_download.text(lease.get("download")),
    )


def silent_timer(lease):
    """A lease that nobody looks after: its facts are old and nothing renews it."""
    timer = lease.get("timer") or {}
    tick = timer.get("last_tick", 0)
    from .compute_maintenance import HELD, problem_text

    if (timer.get("failed") or {}).get("since") and (problem := problem_text(timer)):
        return f"The lease timer is {problem}"
    if lease.get("timer_publication") and not lease.get("quiet_until") and time.time() - tick > STALE_S:
        return lease["timer_publication"]
    if lease.get("condition") not in ("running", "expired", "repairing") or time.time() - tick <= STALE_S:
        return None
    if lease.get("quiet_until"):
        return None
    since = f"for {span(time.time() - tick)}" if tick else "yet"
    starts = "" if HELD in (lease.get("warning") or "") else " Any compute up, keep or extend command starts the timer."
    return f"The lease timer has not looked at it {since}.{starts}"


def shared(lease):
    from .compute_group import line as group_line
    from .compute_share import line

    told = [line(view) for view in lease.get("shares") or ()]
    return [*told, group_line(lease["group"])] if lease.get("group") else told


def table(report):
    """The leases as a table with one line for each thing to know, and how much else the listing has."""
    leases = [r for r in report["resources"] if r["kind"] == "lease" and r.get("compute")]
    lines = []
    if leases:
        rows = [COLUMNS, *map(lease_row, leases)]
        widths = [max(len(row[i]) for row in rows) for i in range(len(COLUMNS))]
        lines = ["  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip() for row in rows]
        for row in leases:
            lease = row["compute"]
            name = lease.get("name") or row["name"]
            restarted = (lease.get("restarted") or {}).get("detail")
            for text in (
                *shared(lease),
                restarted,
                lease.get("warning"),
                None if row.get("service_unreachable") or lease.get("timer_publication") else silent_timer(lease),
                row.get("reason"),
            ):
                if text:
                    lines.append(f"{name}: {text}")
    else:
        lines = ["No compute lease. dot_bridge compute up NAME starts one."]
    lines.extend(item["detail"] for item in report.get("previous_reservations", ()))
    for resource in report["resources"]:
        if resource["kind"] == "ended_machine":
            lines.append(f"WARNING: {resource['reason']}")
        if resource.get("managed_here") is False and resource["kind"] in ("lease", "slot"):
            lines.append(f"{resource.get('configuration') or resource['name']}: {resource['reason']}")
    # The command itself says once that the sign-in was revoked, in place of a line for each source.
    codes = {source: code for source, code in report["errors"].items() if code != "reauth_required"}
    lines.extend(item["detail"] for item in report.get("service_drift", []))
    if incident := report.get("disturbance"):
        lines.append(incident["detail"])
        for row in leases:
            if row.get("service_unreachable"):
                codes.pop("lease " + row["name"], None)
    lines += [f"Could not read {source}: {code}" for source, code in codes.items()]
    others = len(report["resources"]) - len(leases)
    if others:
        lines.append(f"{others} other entries (environments, slots, configurations, workers): compute list --json")
    return "\n".join(lines)


NO_SELECTION = "No leases selected. Nothing ran. Run `dot_bridge compute top`."


def wants_table(args):
    """A person at a terminal reads a table. Programs keep the JSON report, with or without --json."""
    return not args.as_json and sys.stdout.isatty()
