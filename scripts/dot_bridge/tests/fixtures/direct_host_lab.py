"""A direct host in unprivileged Linux namespaces: `direct_host_lab.py FOLDER SESSIONS`.

outer  -> unshare: user (root), mount and PID namespaces
init   PID 1, which never reaps, like the lease container's `tail -f /dev/null`
check  the login user `agent` starts the shipped lease daemon, opens sessions and leaves detached jobs behind
Prints one JSON line with the process counts and the forwarding results.
"""

import json
import os
import pwd
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HANDLE = "env-" + "e" * 32
# The daemon's state stays in the lab's home, also where the account has another one.
START = """
import os, pwd, runpy, sys, types
user = types.SimpleNamespace(pw_name=pwd.getpwuid(os.getuid()).pw_name, pw_dir=os.environ["HOME"])
pwd.getpwuid = lambda uid: user
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def outer(folder, sessions):
    isolate = ["unshare", "--user", "--map-root-user", "--mount", "--pid", "--fork", "--mount-proc", "--kill-child"]
    os.execvp("unshare", [*isolate, sys.executable, "-IB", __file__, "init", folder, sessions])


def init(folder, sessions):
    home = Path(folder) / "home"
    home.mkdir()
    named = pwd.getpwuid(1000).pw_name == "agent"
    for name, line in (("passwd", f"agent:x:1000:1000::{home}:/bin/sh"), ("group", "agent:x:1000:")):
        (Path(folder) / name).write_text(line + "\n")
        # A lease container refuses the mount, and its own login user has the right name already.
        subprocess.run(["mount", "--bind", f"{folder}/{name}", f"/etc/{name}"], check=not named, capture_output=True)
    os.environ["HOME"] = str(home)
    login = ["unshare", "--user", "--map-user=1000", "--map-group=1000"]
    child = os.spawnvp(os.P_NOWAIT, login[0], [*login, sys.executable, "-IB", __file__, "check", folder, sessions])
    # Only the check itself is waited for. Everything else that PID 1 inherits stays a zombie.
    os._exit(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]))


def processes():
    states = []
    for proc in Path("/proc").iterdir():
        if proc.name.isdigit():
            try:
                states.append((proc / "stat").read_text().rsplit(")", 1)[1].split()[0])
            except OSError:
                pass
    return {"count": len(states), "zombies": states.count("Z")}


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"forwarded")

    def log_message(self, *args):
        pass


def fetch(port):
    from urllib.request import ProxyHandler, build_opener

    for _ in range(50):
        try:
            return build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{port}/", timeout=5).read().decode()
        except OSError:
            time.sleep(0.1)
    return "refused"


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def check(folder, sessions):
    home = Path.home()
    share = home / ".local/share/dot-bridge-cloud-worker"
    share.mkdir(parents=True)
    (home / ".local/state/dot-bridge-cloud-worker").mkdir(parents=True)
    (share / "lease-sshd.py").write_bytes((Path(folder) / "lease-sshd.py").read_bytes())
    config = (Path(folder) / "lease-sshd.conf").read_text()
    probe = Path(folder) / "probe.conf"
    probe.write_text("PerSourcePenaltyExemptList 127.0.0.1/32\n")
    if b"Bad configuration" in subprocess.run(["/usr/sbin/sshd", "-T", "-f", probe], capture_output=True).stderr:
        # OpenSSH before 9.8 has neither the penalties nor this option.
        config = "".join(line for line in config.splitlines(True) if not line.startswith("PerSourcePenalty"))
    if pwd.getpwuid(os.getuid()).pw_dir != str(home):
        # sshd checks the owners up to the account's own home, and these namespaces hide who owns /.
        config = config.replace("StrictModes yes", "StrictModes no")
    (share / "lease-sshd.conf").write_text(config)
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-C", "", "-N", "", "-f", home / "client"], check=True)
    public = (home / "client.pub").read_text().strip()
    start = [sys.executable, "-IB", "-c", START, str(share / "lease-sshd.py"), HANDLE, public]
    receipt = json.loads(subprocess.check_output(start))
    assert json.loads(subprocess.check_output(start)) == receipt  # a second start keeps the daemon
    (home / "known").write_text(f"[127.0.0.1]:{receipt['port']} {receipt['host_key']}\n")
    ssh = ["ssh", "-F", "/dev/null", "-T", "-i", str(home / "client"), "-p", str(receipt["port"])]
    for option in ("BatchMode=yes", "IdentityAgent=none", f"UserKnownHostsFile={home / 'known'}"):
        ssh += ["-o", option]
    result = {"before": processes()}
    reaper = parent_of(HANDLE)
    result["reaper_name"] = Path(f"/proc/{reaper}/comm").read_text().strip()
    os.kill(reaper, signal.SIGTERM)  # what `pkill -f python3` does

    # A session leaves a detached job, whose parent ends first, as agents do all day.
    command = "id -un; setsid -f sh -c 'sleep 0.2; true' >/dev/null 2>&1 </dev/null"

    def worker(count):
        for _ in range(count):
            done = subprocess.run([*ssh, "agent@127.0.0.1", command], capture_output=True, timeout=60)
            assert done.stdout.strip() == b"agent", done.stderr

    failures = []
    threads = [threading.Thread(target=lambda n=n: attempt(worker, n, failures)) for n in split(int(sessions), 8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    time.sleep(1.5)
    result.update(sessions=int(sessions), failures=failures[:3], after=processes(), reaped=reaped(folder))

    server = HTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for flag in ("-L", "-R"):
        port = free_port()
        forward = [*ssh, "-N", "-o", "ExitOnForwardFailure=yes", flag]
        tunnel = subprocess.Popen(
            [*forward, f"{port}:127.0.0.1:{server.server_port}", "agent@127.0.0.1"], stderr=subprocess.DEVNULL
        )
        result[flag] = fetch(port)
        tunnel.kill()
        tunnel.wait()
    agent = subprocess.run([*ssh, "-A", "agent@127.0.0.1", "echo ${SSH_AUTH_SOCK:-none}"], capture_output=True)
    result["agent"] = agent.stdout.decode().strip()

    # The daemon's end: the reaper stays for a job that still runs and leaves after it.
    record = json.loads((home / ".local/state/dot-bridge-cloud-worker/leases" / HANDLE / "listener.json").read_text())
    parent = int(Path(f"/proc/{record['pid']}/stat").read_text().rsplit(")", 1)[1].split()[1])
    subprocess.run([*ssh, "agent@127.0.0.1", "setsid -f sleep 2 >/dev/null 2>&1 </dev/null"], check=True)
    os.kill(record["pid"], signal.SIGTERM)
    time.sleep(1)
    result["reaper"] = {"pid1": parent == 1, "with_job": Path(f"/proc/{parent}").exists()}
    time.sleep(2.5)
    stat = Path(f"/proc/{parent}/stat")
    result["reaper"]["after_job"] = stat.exists() and stat.read_text().rsplit(")", 1)[1].split()[0] != "Z"
    result["ended"] = identity(folder)
    # The admission after a restart of the machine finds the lease's files and none of its processes.
    again = json.loads(subprocess.check_output(start))
    result["running"] = identity(folder)
    result["relays"] = end_relay(folder)
    login = subprocess.run([*ssh, "agent@127.0.0.1", "id -un"], capture_output=True, timeout=60)
    name = Path(f"/proc/{parent_of(HANDLE)}/comm").read_text().strip()
    result["again"] = {"same": again == receipt, "login": login.stdout.decode().strip(), "parent": name}
    # A second daemon whose reaper is gone.
    other = "env-" + "f" * 32
    subprocess.run([*start[:-2], other, public], check=True, stdout=subprocess.DEVNULL)
    os.kill(parent_of(other), signal.SIGKILL)
    time.sleep(0.5)
    result["reaped_after_kill"] = reaped(folder)
    print(json.dumps(result))


def parent_of(handle):
    lease = Path.home() / ".local/state/dot-bridge-cloud-worker/leases" / handle
    pid = json.loads((lease / "listener.json").read_text())["pid"]
    return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])


def identity(folder):
    return json.loads(subprocess.check_output([sys.executable, "-IB", str(Path(folder) / "identity.py"), HANDLE]))


def end_relay(folder):
    """Which relay stand-ins are left: the one of this lease, and the one of another lease."""
    names = {"ours": HANDLE, "other": "env-" + "d" * 32}
    sleep = [sys.executable, "-c", "import time; time.sleep(30)", "ws-serve", "-lease"]
    relays = {key: subprocess.Popen([*sleep, name]) for key, name in names.items()}
    time.sleep(0.5)
    ender = subprocess.Popen([sys.executable, "-IB", str(Path(folder) / "end_relay.py"), HANDLE])
    while ender.poll() is None:
        relays["ours"].poll()  # reaps it, or it would stay in /proc
        time.sleep(0.05)
    left = {key: relay.poll() is None for key, relay in relays.items()}
    relays["other"].kill()
    return {**left, "code": ender.returncode}


def reaped(folder):
    program = [sys.executable, "-IB", str(Path(folder) / "processes.py")]
    return json.loads(subprocess.check_output(program)).get("reaped")


def attempt(worker, count, failures):
    try:
        worker(count)
    except Exception as exc:
        failures.append(repr(exc)[:300])


def split(total, parts):
    return [total // parts + (n < total % parts) for n in range(parts)]


if __name__ == "__main__":
    if sys.argv[1] == "init":
        init(*sys.argv[2:])
    elif sys.argv[1] == "check":
        check(*sys.argv[2:])
    else:
        outer(*sys.argv[1:])
