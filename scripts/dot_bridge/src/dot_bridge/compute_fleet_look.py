# SPDX-License-Identifier: 0BSD
"""How fast a machine is, and whether it is good: `compute measure` and `compute check`.

Both use only the standard library of the Python on the machine. A speed says nothing alone, because the service has
processors of several kinds and hosts with busy neighbours. So it is compared with that of the machines measured by the
same call, and it holds until the machine starts again: after a restart by the service it can be on another host."""

import json
import statistics
import threading
import time
from collections import deque
from contextvars import copy_context

from .compute_exchange import host_command
from . import compute_download
from . import compute_network as network
from .compute_errors import NO_ACTIVE_RECORD, printable
from .errors import BridgeError, ValidationError

AT_ONCE = 16  # Logins side by side from one PC.
SPEED_S = 120
SLOW = 1.5  # Times the middle of the machines of the same call and of the same processor.
SLOW_FROM = 4  # Fewer of one processor have no middle that says anything.
CHECK_MS = 90_000
DISK_FREE = 5 * 10**9
MEMORY_FREE = 10**9
FILES = 1024
TOOLS = ("git", "curl", "python3", "jq", "tmux", "rsync")
WEB = {"github": "https://github.com", "pypi": "https://pypi.org/simple/pip/"}

# The same work on each processor, all of them at the same time, twice. No thread: Python runs only one at a time.
SPEED = (
    network.PROBE
    + compute_download.REMOTE
    + f"\nMEASURE_REQUESTS = {network.MEASURE_REQUESTS}\nMEASURE_SPAN_S = {network.MEASURE_SPAN_S}\n"
    + r"""
if probe_quiet():
    print(json.dumps({"probe_quiet":True})); raise SystemExit
probe_began = time.monotonic()
probe_rows, download = [], None
if len(sys.argv) > 2:
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        getting = pool.submit(fetch_download, sys.argv[1])
        urls = json.loads(sys.argv[2])
        probe_rows = probe_rounds(urls, MEASURE_REQUESTS // len(urls), MEASURE_SPAN_S)
        download = getting.result()
import hashlib,json,os,shutil,time
def text(path):
    try: return open(path).read()
    except OSError: return ""
cpus=len(os.sched_getaffinity(0))
quota=text("/sys/fs/cgroup/cpu.max").split()
if len(quota)==2 and quota[0]!="max": cpus=min(cpus,max(1,int(quota[0])//int(quota[1])))
def work():
    b=b"x"*65536
    for _ in range(6000): b=hashlib.sha256(b).digest()*2048
    s=0
    for i in range(6000000): s+=i*i%7
def everywhere():
    began=time.perf_counter(); children=[]
    for _ in range(cpus):
        child=os.fork()
        if not child:
            code=1
            try: work(); code=0
            finally: os._exit(code)
        children.append(child)
    if any([os.waitpid(child,0)[1] for child in children]): raise SystemExit("a process of the measurement ended early")
    return round(time.perf_counter()-began,3)
def disk(folder,block=os.urandom(1<<20)):
    path=os.path.join(folder,".dot-bridge-speed-%d"%os.getpid())
    try:
        if shutil.disk_usage(folder).free<2*10**9: return None
        began=time.perf_counter()
        with open(path,"wb") as f:
            for _ in range(128): f.write(block)
            f.flush(); os.fsync(f.fileno())
        return round((128<<20)/1e6/(time.perf_counter()-began))
    except OSError: return None
    finally:
        try: os.unlink(path)
        except OSError: pass
load=os.getloadavg()[0]
folder="/workspace" if os.access("/workspace",os.W_OK) else os.path.expanduser("~")
rounds,disks=[],[]
for _ in range(2): rounds.append(everywhere()); disks.append(disk(folder))
names=[l.split(":",1)[1].strip() for l in text("/proc/cpuinfo").splitlines() if l.startswith("model name")]
print(json.dumps(dict(rounds=rounds,disks=[d for d in disks if d],cpus=cpus,cpu=names[0] if names else None,load=round(load,2),
    boot=text("/proc/sys/kernel/random/boot_id").strip(), probe_elapsed=time.monotonic()-probe_began, probes=probe_ages(probe_rows),
    download=probe_ages([download])[0] if download else None)))
"""
)

# It runs in a login of the user, so the limits and the way out are those of the user's programs.
CHECK = (
    network.PROBE
    + r"""
import json,os,resource,shutil,subprocess,sys,threading,time,urllib.error,urllib.request
if probe_quiet():
    print(json.dumps({"probe_quiet":True})); raise SystemExit
asked=json.loads(sys.argv[1])
def text(path):
    try: return open(path).read().strip()
    except OSError: return None
def web(url):
    if asked.get("probe"):
        code, _ = probe_one(url)
        return int(code) if code.isdigit() else code
    for pause in (2,None):
        try:
            with request_slot(), urllib.request.urlopen(urllib.request.Request(url,headers={"User-Agent":"curl/8.5.0"}),timeout=20) as reply:
                return reply.status
        except BlockingIOError: return "quiet"
        except urllib.error.HTTPError as exc: return exc.code
        except (OSError,ValueError) as exc:
            why=str(getattr(exc,"reason",exc))[:120] or type(exc).__name__
            transport=isinstance(exc,OSError)
        if pause: time.sleep(pause)
    return (why, transport)
def docker():
    if not shutil.which("docker"): return {"installed":False}
    why="no answer"
    for argv in (["docker"],["sudo","-n","docker"]):
        try: done=subprocess.run([*argv,"info","--format","{{.Driver}}"],stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=25)
        except (OSError,subprocess.TimeoutExpired) as exc: why=type(exc).__name__; continue
        if not done.returncode and done.stdout.strip(): return {"installed":True,"driver":done.stdout.strip()[:40],"sudo":len(argv)>1}
        why=((done.stderr or done.stdout).strip().splitlines() or [why])[-1][:120]
    return {"installed":True,"why":why}
out={"missing":[name for name in asked["tools"] if not shutil.which(name)],"web":{}}
def ask(name,url):
    result=web(url)
    if isinstance(result,tuple):
        result,transport=result
        if transport: out.setdefault("web_transport",{})[name]=True
    out["web"][name]=result
threads=[threading.Thread(target=ask,args=item,daemon=True) for item in asked["web"].items()]
for one in threads: one.start()
out["docker"]=docker()
for one in threads: one.join(50)
memory={l.split(":")[0]:int(l.split()[1])*1024 for l in (text("/proc/meminfo") or "").splitlines() if l.startswith("Mem")}
folder="/workspace" if os.path.isdir("/workspace") else os.path.expanduser("~")
out.update(disk_free_bytes=shutil.disk_usage(folder).free,memory_free_bytes=memory.get("MemAvailable"),
    files=resource.getrlimit(resource.RLIMIT_NOFILE)[0],load=round(os.getloadavg()[0],2),
    machine_id=text("/etc/machine-id"),workspace=text("/workspace/.dot-bridge-lease"),boot=text("/proc/sys/kernel/random/boot_id"))
print(json.dumps(out))
"""
)


def side_by_side(call, items, at_once, *, stop=None, tick=None, tick_s=60, limit_s=None):
    """{item: result of call(item), or its exception}. Ctrl-C comes through at once, also on Windows, and starts no
    further item: the threads are no reason for the program to stay, so what they do must survive its end.
    `limit_s`: one limit for all together. What has no answer by then is not in the results."""
    results, todo, stop = {}, deque(items), stop or threading.Event()

    def run():
        while not stop.is_set():
            try:
                item = todo.popleft()
            except IndexError:
                return
            try:
                results[item] = call(item)
            except Exception as exc:  # noqa: BLE001 - one machine never hides the others
                results[item] = exc

    threads = [
        threading.Thread(target=copy_context().run, args=(run,), daemon=True) for _ in range(min(at_once, len(todo)))
    ]
    said = began = time.monotonic()
    try:
        for thread in threads:
            thread.start()
        while left := [thread for thread in threads if thread.is_alive()]:
            if limit_s is not None and time.monotonic() - began >= limit_s:
                stop.set()
                return dict(results)
            left[0].join(0.2 if limit_s is None else 0.05)
            if tick and time.monotonic() - said >= tick_s:
                said = time.monotonic()
                tick(results)
    except BaseException:
        stop.set()
        raise
    return results


def on_machine(manager, row, argv, limit_s, *, strict=False):
    """One command as the user of the machine, over the channel of the service: no login, no process on this PC.
    `strict`: the service gets no more time than the command."""
    options = {"timeout_ms": int(limit_s * 1000), **({"rpc_timeout": limit_s} if strict else {})}
    if "guest_options" in row["compute"]:
        from .compute_guest import direct

        return direct(manager, row, argv, **options)
    return host_command(manager, row, argv, cwd="/tmp", **options)


def running(manager, lease):
    """(handle, record) of a lease that a command can reach."""
    from .compute_draft import check_row
    from .compute_session import resolve_handle

    worker = resolve_handle(manager, lease)
    row = manager.record(worker)
    if not row or not isinstance(row.get("compute"), dict) or row.get("state") != "running":
        raise BridgeError(f"{lease} is no running compute lease.", code=NO_ACTIVE_RECORD)
    check_row(manager, worker, row)
    return worker, row


def change(manager, worker, edit, *, wait=30.0):
    """Store `edit(compute part of the record)` against parallel writers, such as the lease timer."""
    from .compute_draft import LeaseRowChanged, local, state

    for attempt in range(5):
        try:
            with state(manager, worker, wait=wait):
                row = manager.record(worker)
                if row is None or row.get("state") != "running":
                    raise BridgeError("The lease has ended.", code=NO_ACTIVE_RECORD)
                local(manager, worker, row)
                edit(row["compute"])
                manager._store(worker, row)
                return row
        except LeaseRowChanged:
            if attempt == 4:
                raise
            time.sleep(0.2)


def read_speed(text, urls=None, download_url=None, *, started=None):
    """The answer of SPEED. The machine can be in other hands, so a senseless answer is none."""
    seen = network.read_probe_reply(text, urls, download_url)
    if seen.get("probe_quiet") is True:
        raise BridgeError("The lease is quiet. Measure again after its quiet deadline.", code="lease_quiet")
    rounds = [float(value) for value in seen["rounds"]]
    disks = [int(value) for value in seen.get("disks") or ()]
    if len(rounds) != 2 or not all(0 < value < SPEED_S for value in rounds) or not 0 < int(seen["cpus"]) < 10_000:
        raise ValueError("senseless speed")
    now = time.time()
    error = 0
    if started:
        wall, monotonic = started
        error = network.timing_error(time.monotonic() - monotonic, now - wall, seen.get("probe_elapsed"))
    probes = network.observations(
        seen.get("probes", []),
        urls or network.DEFAULT,
        now,
        timing_error_s=error,
        max_rounds=network.MEASURE_REQUESTS // len(urls or network.DEFAULT),
    )
    return {
        "network": network.summary(probes),
        "download": compute_download.observation(
            seen.get("download"), compute_download.target(download_url), now, timing_error_s=error
        ),
        "seconds": min(rounds),  # A neighbour that was busy for a moment makes one round longer.
        "rounds": rounds,
        "cpus": int(seen["cpus"]),
        "cpu": processor(seen.get("cpu")),
        "disk_mb_s": min(disks) if disks else None,
        "load": max(0.0, min(float(seen.get("load") or 0), 1e6)),
        "boot": printable(str(seen.get("boot") or "")[:36]),
        "at": time.time(),
    }


def processor(name):
    """`INTEL(R) XEON(R) PLATINUM 8573C` is `Intel Xeon Platinum 8573C`. The kernel of a guest has no such name."""
    name = printable(" ".join(str(name or "").split())[:80])
    if not name or name == "UML":
        return None
    for noise in ("(R)", "(TM)", " CPU", " Processor"):
        name = name.replace(noise, "")
    return " ".join(w.title() if w.isalpha() and w.isupper() and w not in ("AMD", "EPYC") else w for w in name.split())


def measure(manager, lease, urls=None, download_url=None, *, host=False):
    """Measure one machine and keep the result in the record of its lease."""
    from . import rpc_log
    from .compute_repeat import steady

    worker, row = running(manager, lease)
    urls = network.targets(urls)
    download_url = compute_download.target(download_url or row["compute"].get("download_url"))
    argv = ["/usr/bin/python3", "-IB", "-c", SPEED, download_url, json.dumps(urls)]

    def dispatch():
        try:
            if host:
                from .compute_draft import access

                access(manager, worker, row, admitting=True)
                return manager.service.execute(
                    row["environment_id"], argv, cwd="/tmp", timeout_ms=(SPEED_S + network.MEASURE_SPAN_S + 8) * 1000
                )
            return on_machine(manager, row, argv, SPEED_S + network.MEASURE_SPAN_S + 8)
        except Exception as exc:
            if tuple(urls) != network.DEFAULT or download_url != compute_download.DEFAULT_URL:
                # Keep the transport exception itself for retry classification.
                exc.compute_public_detail = (
                    f"The transport did not confirm a measurement. Run dot_bridge compute check {worker}."
                )
            raise

    started = time.time(), time.monotonic()
    with rpc_log.private_probe(tuple(urls) != network.DEFAULT or download_url != compute_download.DEFAULT_URL):
        reply = steady("The speed measurement", dispatch)
    if reply.get("exit_code") != 0:
        raise BridgeError(f"The speed measurement ended with exit {reply.get('exit_code')}.", code="env_command_failed")
    try:
        speed = read_speed(reply["stdout"], urls, download_url, started=started)
    except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
        raise BridgeError(
            f"The speed measurement gave no usable answer. Run dot_bridge compute check {worker}.",
            code="env_bad_response",
        ) from exc
    settled = network.settled_after(row["compute"])
    if host:
        speed["source"] = "host"
    if started[0] < settled:
        speed["warming_up"] = True
    if speed["download"] and speed["download"]["at"] < settled:
        speed["download"]["warming_up"] = True
    if busy(speed):
        for probe in speed["network"]["rounds"]:
            probe["busy"] = True
        if speed["download"]:
            speed["download"]["busy"] = True
    if host and (not speed["boot"] or not any(not r.get("busy") for r in speed["network"]["rounds"])):
        raise BridgeError(
            f"The host supplied no usable network observation for this boot. Run dot_bridge compute status {worker}.",
            code="env_bad_response",
        )
    if speed["cpu"] is None and "guest_options" in row["compute"]:
        speed["cpu"] = container_cpu(manager, row)

    def save(member):
        member.update(speed=speed, probe_urls=urls, download_url=download_url)
        compute_download.remember(member, speed["download"], speed["boot"], speed["at"])
        network.remember(member, speed["network"]["rounds"], speed["boot"], speed["at"])

    change(manager, worker, save)
    return worker, speed


def container_cpu(manager, row):
    argv = ["sh", "-c", "grep -m1 '^model name' /proc/cpuinfo"]
    try:
        reply = host_command(manager, row, argv, cwd="/tmp", timeout_ms=15_000)
    except Exception:  # noqa: BLE001 - only the name of the processor is lost
        return None
    return processor((reply.get("stdout") or "").partition(":")[2])


def compare(speeds):
    """{name: how many times slower than the middle of its kind}, for names with a speed. None without a middle: two
    processors differ by half although both machines are good, and of two or three machines nobody knows the slow one."""
    idle = {name: speed for name, speed in speeds.items() if speed and not speed.get("warming_up") and not busy(speed)}
    kinds = {}
    for speed in idle.values():
        kinds.setdefault(speed.get("cpu"), []).append(speed["seconds"])
    middle = {cpu: statistics.median(all_) for cpu, all_ in kinds.items() if cpu and len(all_) >= SLOW_FROM}
    return {
        name: round(speed["seconds"] / middle[speed["cpu"]], 2)
        if name in idle and middle.get(speed.get("cpu"))
        else None
        for name, speed in speeds.items()
        if speed
    }


def busy(speed):
    # A container's load average includes its neighbours. Its probe samples mark saturation from its own cgroup.
    if speed.get("source") == "host":
        return False
    return speed.get("cpus", 0) > 0 and speed.get("load", 0) > speed["cpus"] / 2


def is_slow(ratio):
    return ratio is not None and ratio > SLOW


def failure(exc):
    from .compute_calls import scrub

    return {
        "reason": getattr(exc, "code", type(exc).__name__),
        "detail": scrub(getattr(exc, "compute_public_detail", exc)),
    }


def aligned(rows):
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return ["  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip() for row in rows]


def speed_cells(speed, ratio):
    if not speed:
        return ("-", "-", "-", "-", "-")
    return (
        f"{speed['seconds']:.2f} s" + ("" if ratio is None else f" x{ratio:.1f}" + (" SLOW" if is_slow(ratio) else "")),
        speed["cpu"] or "unknown",
        str(speed["cpus"]),
        "-" if speed["disk_mb_s"] is None else f"{speed['disk_mb_s']} MB/s",
        compute_download.text(speed.get("download")),
    )


SPEED_COLUMNS = ("SPEED", "PROCESSOR", "CPUS", "DISK WRITE", "DOWNLOAD")
SPEED_NOTE = (
    "SPEED is the time for the same work on all processors, so less is better. With at least four machines of one "
    f"processor, x1.0 is their middle, and SLOW is more than x{SLOW}."
)


def named(manager, names):
    """The leases that a command names, without the second one of a pair that means the same machine."""
    from .compute_session import resolve_handle

    found = {}
    for name in names:
        try:
            handle = resolve_handle(manager, name)
        except BridgeError as exc:
            if exc.code != NO_ACTIVE_RECORD:
                raise
            handle = name.removesuffix(".dbr")
        found.setdefault(handle, name.removesuffix(".dbr"))
    return list(found.values())


def measure_command(manager, args):
    """`compute measure NAME...`: again on machines that are there, all at the same time."""
    names = named(manager, args.leases)
    urls = network.targets(getattr(args, "probe_url", None))
    download_url = getattr(args, "download_url", None)
    if download_url is not None:
        compute_download.target(download_url)
    done = side_by_side(lambda name: measure(manager, name, urls, download_url), names, 64)
    speeds = {name: None if isinstance(done[name], Exception) else done[name][1] for name in names}
    from .compute_fitness import assess

    records = manager.records(errors={})
    verdicts = assess(
        manager,
        records,
        measured={value[0]: value[1] for value in done.values() if not isinstance(value, Exception)},
    )
    ratio, rows = compare(speeds), []
    for name in names:
        if (speed := speeds[name]) is None:
            rows.append({"name": name, **failure(done[name])})
        else:
            rows.append({"name": name, "handle": done[name][0], **speed, "ratio": ratio[name]})
            rows[-1]["slow"] = is_slow(ratio[name])
            rows[-1]["unfit"] = verdicts.get(done[name][0])
    report = {
        "schema": "compute-measure/1",
        "machines": rows,
        "shared_endpoints": network.shared_endpoints(
            speeds,
            urls,
            accounts={r["name"]: records.get(r["handle"], {}).get("account") for r in rows if "handle" in r},
        ),
    }
    code = int(any("reason" in row for row in rows))
    return (report if args.as_json else measure_table(report)), code


def network_text(net):
    if not net["asked"]:
        return "No HTTPS result. Check that curl is available on the machine."
    worst = f"{net['worst_ms']} ms"
    return (
        f"HTTPS {net['asked']} asked, {net['failed']} failed, {net['slow']} slow, worst {worst}, codes {net['codes']}."
    )


def measure_table(report):
    from .compute_copy import command_text
    from .compute_fitness import description

    rows, notes = [("NAME", *SPEED_COLUMNS)], [SPEED_NOTE] * any("seconds" in one for one in report["machines"])
    for one in sorted(report["machines"], key=lambda row: row.get("seconds", float("inf"))):
        rows.append((one["name"], *speed_cells(one if "seconds" in one else None, one.get("ratio"))))
        if net := one.get("network"):
            notes.append(f"{one['name']}: {network_text(net)}")
        if fault := one.get("unfit"):
            check = command_text(["dot_bridge", "compute", "check", one["name"]])
            notes.append(f"{one['name']}: {description(fault)}. Run {check}.")
        if "reason" in one:
            notes.append(f"{one['name']}: not measured: {one['reason']}: {one['detail']}")
        elif busy(one):
            notes.append(f"{one['name']}: it was busy (load {one['load']:.1f}), so its speed can be too low.")
        elif max(one["rounds"]) > SLOW * min(one["rounds"]):
            notes.append(f"{one['name']}: uneven, {' and '.join(f'{value:.2f} s' for value in one['rounds'])}.")
    notes.extend(map(network.shared_text, report.get("shared_endpoints", [])))
    return "\n".join([*aligned(rows), *notes])


def tool_names(text):
    """`--tools git,node`: names of programs, instead of the default ones."""
    if text is None:
        return list(TOOLS)
    names = [name.strip() for name in text.split(",") if name.strip()]
    if not all(name.isprintable() and "/" not in name and not name.startswith("-") for name in names):
        raise ValidationError("--tools takes names of programs with commas, for example git,node,docker.")
    return list(dict.fromkeys(names))


def lost_disk(row):
    """What the lease timer found out about the disk after the last return of the machine, or None."""
    from . import compute_session

    try:
        if found := getattr(compute_session, "require_same_disk", None):
            found(row["compute"])
    except BridgeError as exc:
        return printable(exc)
    return None


def disk_fault(row, seen):
    """Why this is not the disk of the lease, or None. `known` is false if nothing was ever noted to compare with."""
    member = row["compute"]
    if "guest_options" in member:
        before, now = (member.get("uml_identity") or {}).get("machine_id"), seen.get("machine_id")
    else:
        before, now = member.get("workspace_id"), seen.get("workspace")
    if not before:
        return None, False
    return (None if now == before else "NEW DISK: everything that was on it is gone"), True


def endpoint_failures(seen, endpoints):
    web = seen.get("web") or {}
    return {
        name: web.get(name)
        for name in endpoints
        if type(web.get(name)) is not int or web[name] >= 500 or web[name] in (407, 429)
    }


def confirmed_web_failure(status, transport):
    return (
        transport is True
        or (type(status) is int and (500 <= status <= 599 or status in (407, 429)))
        or status
        in ("curl_5", "curl_6", "curl_7", "curl_28", "curl_35", "curl_52", "curl_55", "curl_56", "curl_60", "curl_92")
    )


def judge(row, seen, tools, *, endpoints=WEB):
    """The faults of one machine, in words. None is good."""
    docker = seen.get("docker") or {}
    faults = [f"missing: {', '.join(seen['missing'])}"] if seen["missing"] else []
    if seen["disk_free_bytes"] < DISK_FREE:
        faults.append(f"only {seen['disk_free_bytes'] / 1e9:.1f} GB of disk free")
    if (seen.get("memory_free_bytes") or 0) < MEMORY_FREE:
        faults.append(f"only {(seen.get('memory_free_bytes') or 0) / 1e9:.1f} GB of memory free")
    if 0 <= seen["files"] < FILES:
        faults.append(f"only {seen['files']} open files for each program")
    for name, status in endpoint_failures(seen, endpoints).items():
        faults.append(f"no way to {name}: {status or 'no answer'}")
    if docker.get("installed") and not docker.get("driver"):
        faults.append(f"docker does not answer: {docker.get('why')}")
    elif not docker.get("installed") and ("docker" in tools or "guest_options" in row["compute"]):
        if "docker" not in seen["missing"]:
            faults.append("missing: docker")
    fault, _ = disk_fault(row, seen)
    return [printable(text) for text in ([fault] if fault else []) + faults]


def check(manager, lease, tools, *, urls=None):
    """One machine: {"ok", "faults", ...}. It logs in as the user does."""
    from .compute_calls import run
    from . import rpc_log

    try:
        worker, row = running(manager, lease)
        if why := lost_disk(row):
            return {"name": lease, "handle": worker, "ok": False, "login": False, "same_disk": False, "faults": [why]}
        endpoints = WEB if urls is None else {f"probe_{i}": url for i, url in enumerate(network.targets(urls), 1)}
        program = CHECK
        argv = [
            "python3",
            "-IB",
            "-c",
            program,
            json.dumps({"tools": tools, "web": endpoints, "probe": urls is not None}),
        ]
        if urls is not None:
            private_failure = {
                "name": lease,
                "handle": worker,
                "ok": False,
                "login": False,
                "faults": [
                    f"The transport did not confirm the custom endpoint check. Run dot_bridge compute check {worker}."
                ],
            }
        before = row["compute"].get("service_failure")
        started = time.time()
        try:
            with rpc_log.private_probe(urls is not None):
                reply, _ = run(manager, worker, argv, timeout_ms=CHECK_MS)
        except (BridgeError, OSError):
            if urls is not None:
                return private_failure
            raise
    except (BridgeError, OSError) as exc:
        from .compute_disturbance import kind

        return {
            **({"service_kind": key} if (key := kind(exc)) else {}),
            "name": lease,
            "ok": False,
            "login": False,
            "faults": [f"no login: {failure(exc)['detail']}"],
        }
    out = {"name": lease, "handle": worker, "ok": False, "login": False}
    if "exit_code" not in reply or reply.get("transport_failure"):
        if urls is not None:
            return private_failure
        why = reply.get("detail") or reply.get("stderr") or reply.get("reason") or "no answer"
        key = reply.get("service_kind")
        if not key and reply.get("transport_failure") and not reply.get("reason"):
            # A separate proxy process can record the typed failure during this login.
            # Exit 255 and the wording of stderr alone say nothing about the service.
            try:
                saved = ((manager.record(worker) or {}).get("compute") or {}).get("service_failure")
                if saved and saved != before and started <= saved["at"] <= time.time():
                    key = saved["kind"]
            except (BridgeError, OSError, KeyError, TypeError, AttributeError):
                pass
        return {**out, **({"service_kind": key} if key else {}), "faults": [f"no login: {printable(why)}"]}
    out["login"] = True
    try:
        if reply["exit_code"] != 0:
            raise ValueError
        seen = network.read_probe_reply(reply["stdout"], urls)
        if seen.get("probe_quiet") is True:
            return {**out, "faults": ["The lease is quiet. Check again after its quiet deadline."]}
        if urls is not None:
            # This guest program returns only protocol codes. Arbitrary stderr or reflected URLs
            # are not evidence and must not travel with a fleet report.
            web = seen.get("web") or {}
            seen["web"] = {
                name: value
                if type(value) is int
                and 100 <= value <= 599
                or isinstance(value, str)
                and value.startswith("curl_")
                and value[5:].isascii()
                and value[5:].isdigit()
                and len(value) <= 7
                else "unavailable"
                for name in endpoints
                if (value := web.get(name)) is not None
            }
        faults = judge(row, seen, tools, endpoints=endpoints)
        if failed := endpoint_failures(seen, endpoints):
            transport = seen.get("web_transport") or {}
            out["confirmed_endpoints"] = [
                name for name, status in failed.items() if confirmed_web_failure(status, transport.get(name))
            ]
            out["only_endpoint_faults"] = len(faults) == len(out["confirmed_endpoints"])
    except (ValueError, TypeError, KeyError, AttributeError):
        if reply["exit_code"] == 0:
            return {
                **out,
                "faults": [f"The check did not finish with usable guest data. Run dot_bridge compute check {worker}."],
            }
        why = "python3 is missing" if reply["exit_code"] == 127 else f"exit {reply['exit_code']}"
        return {**out, "faults": [f"the check itself did not finish: {why}"]}
    keys = ("disk_free_bytes", "memory_free_bytes", "files", "web", "docker", "load")
    same = None if not (known := disk_fault(row, seen))[1] else known[0] is None
    return {**out, "ok": not faults, "faults": faults, "same_disk": same, **{key: seen.get(key) for key in keys}}


CHECK_COLUMNS = (
    "NAME",
    "GOOD",
    "DISK FREE",
    "MEMORY FREE",
    "FILES",
    "GITHUB",
    "PYPI",
    "DOCKER",
    "SAME DISK",
    "DOWNLOAD",
    "FAULTS",
)


def check_cells(one):
    faults = one["faults"][1:] if one.get("service_unreachable") else one["faults"]
    verdict = "yes" if one["ok"] else "unknown" if one.get("service_unreachable") and not faults else "NO"
    if "files" not in one:
        return (one["name"], verdict, *("-" * 7), compute_download.text(one.get("download")), "; ".join(faults))
    web, docker = one.get("web") or {}, one.get("docker") or {}
    return (
        one["name"],
        verdict,
        f"{one['disk_free_bytes'] / 1e9:.0f} GB",
        "-" if one["memory_free_bytes"] is None else f"{one['memory_free_bytes'] / 1e9:.1f} GB",
        "no limit" if one["files"] < 0 else str(one["files"]),
        *(str(web[name]) if type(web.get(name)) is int else "no" for name in WEB),
        printable(docker.get("driver") or "-"),
        {True: "yes", False: "NO", None: "unknown"}[one["same_disk"]],
        compute_download.text(one.get("download")),
        "; ".join(faults),
    )


def check_many(manager, names, tools):
    done = side_by_side(lambda name: check(manager, name, tools), names, AT_ONCE)
    return [
        {"name": name, "ok": False, "login": False, "faults": [failure(done[name])["detail"]]}
        if isinstance(done[name], Exception)
        else done[name]
        for name in names
    ]


def check_command(manager, args):
    """`compute check [NAME...]`: exit code 0 only if all of them are good."""
    from .compute_job import running_leases

    errors = {}
    names = named(manager, args.leases) or [name for name, _ in running_leases(manager, errors)]
    rows = check_many(manager, names, tool_names(args.tools))
    from .compute_fitness import boot_of, verdict, description
    from .compute_session import alias_of

    records = manager.records(errors=errors)
    from .compute_disturbance import detect

    by_name = {alias_of(r["compute"]): k for k, r in records.items() if isinstance(r.get("compute"), dict)}
    contacts = {}
    handles = []
    for row in rows:
        handle = row.get("handle") or by_name.get(row["name"]) or row["name"]
        handles.append(handle)
        contacts[handle] = row.pop("service_kind", None)
        source = records.get(handle) or {}
        member = source.get("compute") or {}
        now = time.time()
        from . import compute_tls

        row["tls"] = compute_tls.report(member)
        for finding in compute_tls.faults(member, row["name"]):
            row["ok"] = False
            row["faults"].append(finding["text"])
        if download := compute_download.latest(member, now, boot_of(member, now)):
            row["download"] = download
        if fault := verdict(member, time.time()):
            row["unfit"] = fault
            row["ok"] = False
            row["faults"].append(description(fault))
    incident, affected = detect(records, contacts)
    for handle, row in zip(handles, rows, strict=True):
        if handle in affected:
            row["service_unreachable"] = True
            row["faults"][:1] = ["service_unreachable"]
    good = sum(row["ok"] for row in rows)
    bad = [
        row["name"] for row in rows if not row["ok"] and (not row.get("service_unreachable") or len(row["faults"]) > 1)
    ]
    unknown = len(rows) - good - len(bad)
    code = int(bool(unknown or bad or errors))
    if args.as_json:
        for row in rows:
            if row["ok"]:
                continue
            row["code"] = (
                "service_unreachable"
                if row.get("service_unreachable")
                else "login_failed"
                if not row.get("login", True)
                else "machine_unfit"
                if row.get("unfit")
                else "check_failed"
            )
        return {**incident, "schema": "compute-check/1", "good": not code, "machines": rows, "errors": errors}, code
    if not rows and not errors:
        return "No running compute lease in this profile. dot_bridge compute up NAME starts one.", 0
    text = aligned([CHECK_COLUMNS, *map(check_cells, rows)]) if rows else []
    if incident:
        text.append(incident["disturbance"]["detail"])
    text += [f"Could not read {what}: {why}" for what, why in errors.items()]
    summary = f"{good} of {len(rows)} are good."
    if bad:
        summary += f" Not good: {', '.join(bad)}."
    if unknown:
        from .compute_warning import plural

        summary += f" Could not check {plural(unknown, 'lease')}."
    text.append(summary)
    return "\n".join(text), code
