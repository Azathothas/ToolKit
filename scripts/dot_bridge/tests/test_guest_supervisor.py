"""The guest's supervisor (vm/setup.bash) with stand-ins for its kernel and its network program (#179, #160)."""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from dot_bridge.guest_kit import guest_up

NOTHING = "{ :; }"  # The body of a shell function that does nothing.
SETUP = Path(guest_up.__file__).with_name("vm") / "setup.bash"
pytestmark = pytest.mark.skipif(
    os.name != "posix" or not shutil.which("bash") or not os.path.isdir("/proc/self/task"), reason="Linux processes"
)
# What runs in place of the two programs. bash is copied to bin/linux, so /proc/PID/exe names the guest's kernel. A copy
# of `sleep` does not run under another name where all of the coreutils are one program, as in Ubuntu 26.04.
WAITS = """-c 'read -rt 300 <> "$0"' "$W"/never"""  # Nobody writes to this pipe.
STANDINS = """
SILENT=2 FIRST=3 DISK=8 LOOK=0.2 JOIN=2
decoy_start() { :; }
gssh() { false; }
answers() { [ -e "$W"/answers ]; }
user() {
  case "$*" in
    */bin/passt*) exec bash "$W"/router ;;
    */bin/linux*) exec "$W"/bin/linux WAITS ;;
  esac
}
""".replace("WAITS", WAITS)
ROUTER = """cd "$DOT_BRIDGE_GUEST_HOME/run" && python3 -c 'import socket; socket.socket(1).bind("net.sock")'
exec sleep 300
"""


@pytest.fixture
def vm(tmp_path):
    home = tmp_path / "vm"
    for name in ("bin", "run", "seed/rw"):
        (home / name).mkdir(parents=True)
    shutil.copy(shutil.which("bash"), home / "bin/linux")
    os.mkfifo(home / "never")
    (home / "bin/passt").write_text("#!/bin/sh\n")
    (home / "conf").write_text("name=g\nmem=1G\ncpus=1\nssh_port=2022\nmtu=1500\nextra=\nspare=1\nforward=\n")
    (home / "router").write_text(ROUTER)
    return home


# The first process of some containers is a program that collects no children. This one takes its place for the test:
# what loses its parent goes to it and stays as a zombie.
KEEPS = """
import ctypes, subprocess, sys
ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)
sys.exit(subprocess.Popen(sys.argv[1:]).wait())
"""
first_process = pytest.mark.parametrize("keeps", [False, True], ids=["this machine", "keeps zombies"])


def bash(home, body, *, timeout=40, standins=STANDINS, keeps=False, meminfo=None):
    """Run a few lines of shell with the functions of the shipped script."""
    source = SETUP.read_text(encoding="utf8")
    if meminfo is not None:
        source = source.replace("'/proc/meminfo'", repr(str(meminfo)))
    program = home.parent / "program.sh"
    program.write_text(source[: source.index("\ncase ${1:-} in\n")] + standins + body)
    env = {**os.environ, "DOT_BRIDGE_GUEST_HOME": str(home), "DOT_BRIDGE_GUEST_CONTENT": str(home.parent / "none")}
    with (home.parent / "out").open("w+") as out:
        argv = [*([sys.executable, "-c", KEEPS] if keeps else []), "bash", str(program)]
        proc = subprocess.Popen(argv, cwd=home, env=env, stdout=out, stderr=out, start_new_session=True)
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            code = "timeout"
        finally:
            subprocess.run(["pkill", "-KILL", "-s", str(proc.pid)], check=False)
            proc.wait()
        out.seek(0)
        return code, out.read()


def ends(home):
    return [json.loads(line) for line in (home / "ends.jsonl").read_text().splitlines()]


@pytest.mark.parametrize("before", [False, True])
def test_the_seed_lies_inside_the_shared_folder_without_bind_mounts(vm, before):
    """hostfs of Linux 7.4 follows no link that leaves the share, and a container may refuse bind mounts."""
    if before:
        (vm / "seed/hostname").write_text("kept")
    code, said = bash(vm, "\nmount() { return 1; }\nshare\n")
    assert code == 0, said
    root = {"R": vm / "run", "W": vm}[re.search(r'"hostfs=\$(\w)/share"', SETUP.read_text())[1]] / "share"
    seed = (root / "seed").resolve()
    assert seed.is_relative_to(root.resolve()) and (seed / "rw").is_dir()
    assert not os.path.isabs(os.readlink(vm / "seed")) and (vm / "seed").samefile(seed)
    if before:
        assert (seed / "hostname").read_text() == "kept"
    assert bash(vm, "\nmount() { return 1; }\nshare\nshare\n")[0] == 0


def test_a_guest_without_a_first_sign_is_ended_and_its_threads_are_kept(vm):
    code, said = bash(vm, '\nmachine || rc=$?; echo "rc ${rc:-0}"; cat "$R"/why\n', timeout=25)
    assert code == 0, said
    assert "rc 137" in said and re.search(r"no sign of life for \d+ s and no answer of its SSH server", said)
    record = next((vm / "ends").glob("*.txt")).read_text()
    assert re.search(r"^\d+/task/\d+ S \d+ \S+ ", record, re.M), record
    assert "== console" in record and "Writeback=" in record


def test_ssh_is_the_second_sign_of_life(vm):
    (vm / "answers").touch()
    body = """
(sleep 7; touch "$W"/still; rm "$W"/answers) &
machine || true; [ -e "$W"/still ] && echo "it went on"
"""
    code, said = bash(vm, body, timeout=30)
    assert code == 0 and "it went on" in said, said
    assert said.count("but its SSH server answers") == 1


def test_a_guest_that_waits_for_the_disk_gets_more_time(vm):
    """The limit for the disk is far until the guard has seen the wait, however slow the machine is. Then it is near."""
    body = """
DISK=60
eval "$(declare -f lives | sed '1s/lives/real_lives/')"
lives() {
  [ "$1" != disk ] || return 0
  [ "$3" != "waits for the disk" ] || { DISK=$((quiet + 3)); echo "until $DISK"; }
  real_lives "$@"
}
s=$SECONDS; machine || true; echo "lived $((SECONDS - s))"
"""
    code, said = bash(vm, body, timeout=40)
    assert code == 0, said
    until = int(re.search(r"until (\d+)", said)[1])
    assert int(re.search(r"lived (\d+)", said)[1]) >= until >= 6
    assert said.count("waits for the disk of the runtime") == 1 and len(list((vm / "ends").glob("*.txt"))) == 2


def test_a_thread_held_in_the_kernel_counts_as_waiting_for_the_disk(vm):
    """A parent of vfork is in state D until its child ends, as a guest CPU is while the host writes its data."""
    python = Path("/usr/bin/python3").resolve()
    if not python.is_file():
        pytest.skip("needs the system's Python")
    meminfo = vm / "meminfo"
    meminfo.write_text("Writeback: 0 kB\n")
    idle = bash(vm, f'\n"$W"/bin/linux {WAITS} & sleep 0.5; lives disk && echo waits || echo free\n', meminfo=meminfo)
    (vm / "bin/linux").unlink()
    shutil.copy(python, vm / "bin/linux")
    held = "import ctypes,time; ctypes.CDLL(None).syscall(58); time.sleep(300)"
    body = f"""
PYTHONHOME=/usr "$W"/bin/linux -c '{held}' &
for _ in $(seq 40); do lives disk && {{ echo waits; break; }}; sleep 0.25; done
"""
    assert "waits" in bash(vm, body, meminfo=meminfo)[1]
    assert idle[0] == 0 and idle[1].strip() == "free"


def test_a_dead_network_program_ends_the_life_in_order(vm):
    body = '\n(sleep 2; kill "$(cat "$R"/passt.pid)") &\nmachine || rc=$?; echo "rc $rc"; cat "$R"/why\n'
    code, said = bash(vm, body, timeout=25)
    assert code == 0 and "rc 143" in said and "the network program ended" in said, said


@first_process
def test_a_new_router_alone_brings_the_guest_back(vm, keeps):
    """The router dies under a guest that runs. Only the supervisor starts it again, once, and the guest goes on."""
    (vm / "answers").touch()
    (vm / "router").write_text('echo $$ >> "$DOT_BRIDGE_GUEST_HOME"/run/routers\n' + ROUTER)
    body = """
(
 until [ -s "$R"/linux.pid ] && runs "$(cat "$R"/linux.pid)"; do sleep "$LOOK"; done
 cat "$R"/linux.pid > "$W"/still
 kill -KILL "$(cat "$R"/passt.pid)"
 until grep -q "has its network again" "$W"/../out; do sleep "$LOOK"; done
 runs "$(cat "$R"/passt.pid)" && runs "$(cat "$W"/still)" && echo yes > "$W"/router-runs
 touch "$R"/stop; kill -KILL "$(cat "$W"/still)"
) &
machine || true
for p in $(cat "$R"/routers); do ! runs "$p" || echo "left $p"; done
"""
    code, said = bash(vm, body, timeout=30, keeps=keeps)
    assert code == 0 and "it is started again, and the guest goes on" in said and "has its network again" in said, said
    routers = (vm / "run/routers").read_text().split()
    assert len(routers) == 2 and "left" not in said
    assert (vm / "seed/router").read_text().split()[1] == routers[1]  # So the guest hears of it (trust.LINK_PROGRAM).
    assert (vm / "still").read_text().strip() and (vm / "router-runs").read_text().strip()
    assert not (vm / "ends.jsonl").exists()


def test_a_router_that_dies_again_at_once_ends_the_guest_in_order(vm):
    (vm / "answers").touch()
    body = """
(sleep 2; kill -KILL "$(cat "$R"/passt.pid)"; sleep 3; kill -KILL "$(cat "$R"/passt.pid)") &
machine || rc=$?; echo "rc $rc"; cat "$R"/why
"""
    code, said = bash(vm, body, timeout=30)
    assert code == 0 and "rc 143" in said and said.rstrip().endswith("the network program ended"), said


def test_a_router_that_the_kit_ends_twice_leaves_the_guest_alone(vm):
    """The kit gives the router other settings before and after an enrollment that fails. That is no dying router."""
    (vm / "answers").touch()
    body = """
touch "$W"/seed/rw/alive; (while sleep 0.5; do touch "$W"/seed/rw/alive; done) &
(for _ in 1 2; do sleep 2.5; touch "$R"/router-asked; kill "$(cat "$R"/passt.pid)"; done; sleep 3
 ! runs "$(cat "$R"/linux.pid)" || echo "it goes on"; [ ! -e "$R"/router-asked ] || echo "still asked"
 kill -KILL "$(cat "$R"/passt.pid)") &
machine || rc=$?; echo "rc $rc"
"""
    code, said = bash(vm, body, timeout=40)
    assert code == 0 and "it goes on" in said and "still asked" not in said and "rc 143" in said, said


@first_process
def test_stop_ends_the_kernel_and_the_router_of_a_killed_supervisor(vm, keeps):
    standins = STANDINS.replace("gssh() { false; }", 'gssh() { kill -KILL "$(cat "$W"/run/linux.pid)"; }')
    body = """
answers() { true; }; watch() { :; }; enough() { :; }
run & s=$!
until [ -s "$R"/linux.pid ]; do sleep 0.1; done; sleep 0.5
all="$(cat "$R"/linux.pid) $(cat "$R"/passt.pid)"
kill -KILL $s
stop; sleep 0.5
for p in $all; do ! runs "$p" || echo "left $p"; done
"""
    code, said = bash(vm, body, timeout=60, standins=standins, keeps=keeps)
    assert code == 0 and "stopped" in said and "left" not in said, said


@first_process
def test_the_guard_of_a_killed_supervisor_ends_with_the_kernel(vm, keeps):
    """It goes on alone. If it missed that end, it would later write a cause into the record of the next life."""
    body = """
SILENT=600 FIRST=600; watch() { :; }; enough() { :; }
eval "$(declare -f guard | sed '1s/guard/real_guard/')"
guard() { real_guard "$@"; touch "$W"/guard-ended; }
run & s=$!
until [ -s "$R"/linux.pid ]; do sleep 0.1; done; sleep 0.5
kill -KILL $s; kill -KILL "$(cat "$R"/linux.pid)"; sleep 2
[ -e "$W"/guard-ended ] && echo "the guard ended"; [ ! -e "$R"/why ] && echo "no cause"
"""
    code, said = bash(vm, body, timeout=40, keeps=keeps)
    assert code == 0 and "the guard ended" in said and "no cause" in said, said


@first_process
def test_the_watcher_of_a_killed_supervisor_ends(vm, keeps):
    """Two of them would act on the shared storage at the same time."""
    body = """
own="W=$W R=$R host_content=/no; room() { :; }; short() { :; }; $(declare -f runs watch | sed 's/sleep 4/sleep .2/')"
( bash -c "$own; watch & echo \\$! > $W/watcher; echo \\$\\$ > $W/super; sleep 300; :" & )
until [ -s "$W"/super ]; do sleep 0.1; done; sleep 0.5; p=$(cat "$W"/watcher)
runs "$p" && echo "it watches"; kill -KILL "$(cat "$W"/super)"; sleep 1.5; runs "$p" || echo "it ended too"
"""
    code, said = bash(vm, body, timeout=20, keeps=keeps)
    assert code == 0 and "it watches\nit ended too" in said, said


@first_process
@pytest.mark.parametrize("name", ["plain", "a) Z (b"])
def test_only_a_process_that_runs_counts(vm, name, keeps):
    """Its name can hold brackets and spaces, and look like a state."""
    program = vm / "bin" / name
    shutil.copy(shutil.which("bash"), program)
    body = f"""
( "$W/bin/{name}" {WAITS} & echo $! > "$W"/pid ); p=$(cat "$W"/pid); sleep 0.2
runs "$p" && echo "it runs"; kill -KILL "$p"; sleep 0.5; runs "$p" || echo "it has ended"
[ ! -d "/proc/$p" ] || echo "its folder is there"; runs 999999999 || echo "nobody"; runs $$ && echo "this one runs"
"""
    code, said = bash(vm, body, keeps=keeps)
    assert code == 0 and said.count("it runs\nit has ended\n") == 1 and "nobody\nthis one runs" in said, said
    assert "its folder is there" in said or not keeps


def test_two_decoys_wait_under_their_own_name(vm):
    """When the RAM runs out, the system ends them before the guest. `up` and `check` count them by their name."""
    # In Ubuntu 26.04 all of the coreutils are one program, which ends under a name that it does not know.
    (vm / "tools").mkdir()
    (vm / "tools/sleep").write_text('#!/bin/sh\nPATH=${PATH#*:}; exec sleep "$@"\n')
    (vm / "tools/sleep").chmod(0o755)
    body = """
PATH=$W/tools:$PATH
"$W"/bin/linux WAITS & kernel=$!
decoys $kernel & d=$!
named() { pgrep -s $$ -f '^dot-bridge-guest-decoy'; }
for _ in $(seq 50); do [ "$(named | wc -l)" != 2 ] || break; sleep 0.1; done
first=$(named | paste -sd,); sleep 4; echo "stay $([ "$(named | paste -sd,)" = "$first" ] && echo same)"
for p in $(named); do echo "adj $(cat /proc/$p/oom_score_adj)"; done
kill -KILL "$(named | head -n 1)"; sleep 4; echo "again $(named | wc -l)"
kill $d; wait $d || true; sleep 0.3; echo "left $(named | wc -l)"
""".replace("WAITS", WAITS)
    code, said = bash(vm, body, timeout=60)
    assert code == 0 and "stay same" in said and "again 2" in said and "left 0" in said, said
    assert "ended a decoy" in said
    adjusted = [int(n) for n in re.findall(r"adj (\d+)", said)]
    assert len(adjusted) == 2 and min(adjusted) >= 70, said


KERNEL_LINE = STANDINS.replace('exec "$W"/bin/linux', 'printf "%s\\n" "$@" > "$W"/kernel; exec "$W"/bin/linux')


@pytest.mark.parametrize("disk", ["", "colab"], ids=["a new disk", "a disk of before"])
@pytest.mark.parametrize("kernel", ["7.4", "7.4 of dac5838", "older"])
def test_the_kernel_gets_the_words_that_it_and_the_disk_know(vm, kernel, disk):
    """A machine keeps its disk when its kernel moves on, and the kernels for a refusing host are older ones."""
    (vm / "conf").write_text((vm / "conf").read_text().replace("extra=", "extra=uml_patch=0"))
    if kernel != "7.4":
        with (vm / "bin/linux").open("a") as file:
            file.write("# " + ("#1.b10c63f1" if "of" in kernel else "") + "\n")
    fragile, kernel = kernel != "7.4", kernel[:3] if kernel != "older" else kernel
    body = f"""
named_shares() {{ {"true" if kernel == "7.4" else "false"}; }}; image_prefix() {{ {f"echo {disk}" if disk else ":"}; }}
mkdir -p "$W"/share/drive "$W"/share/content; seeded; machine || true
"""
    code, said = bash(vm, body, timeout=25, standins=KERNEL_LINE)
    assert code == 0, said
    words = (vm / "kernel").read_text().split()
    share = (vm / "share").resolve()
    named = {f"hostfs.{name}={share}/{name}" for name in ("seed", "content", "drive")}
    before = {"root=/dev/ubda", "sysctl.net.ipv4.ip_forward=1", "sysctl.vm.dirty_bytes=209715200"}
    assert {"sysctl.vm.dirty_expire_centisecs=500", "sysctl.vm.dirty_writeback_centisecs=100"} <= set(words)
    assert "uml_patch=0" in words and not any(w.startswith("shmem_enabled") for w in words)
    assert next(w for w in words if w.startswith("vec0:")).endswith(",vec=0") is fragile
    assert named <= set(words) if kernel == "7.4" else f"hostfs={vm}/share" in words and not named & set(words)
    assert ("GLIBC_TUNABLES=glibc.pthread.rseq=0" in words) is (kernel == "older")
    assert before <= set(words) if disk or kernel == "older" else not before & set(words)
    assert ("colab.seed=/seed" in words) is bool(disk)


@pytest.mark.parametrize("known", [True, False])
def test_the_kernel_itself_says_whether_it_shares_folders_by_name(vm, known):
    (vm / "bin/linux").write_text(f"#!/bin/sh\necho '  hostfs.{'<name>' if known else 'x'}=<dir>'\n")
    assert bash(vm, "\nnamed_shares && echo named || echo old\n")[1].strip() == ("named" if known else "old")


@pytest.mark.parametrize("files, prefix", [("podos-firstboot README", "podos"), ("README", ""), (None, "")])
def test_a_disk_says_by_its_programs_which_seed_it_takes(vm, files, prefix):
    listing = "\n".join(f"/1/100755/0/0/{name}/1/" for name in (files or "").split())
    code, said = bash(
        vm, f"\ndebugfs() {{ echo '{listing}'; return {int(files is None)}; }}\necho \"[$(image_prefix)]\"\n"
    )
    assert code == 0 and said.strip() == f"[{prefix}]"


def test_a_router_that_does_not_start_is_named_and_is_no_fault_of_the_kernel(vm):
    (vm / "router").write_text("echo 'podnet: route start failed: stage=network' >&2; exit 69\n")
    code, said = bash(vm, '\nmachine || rc=$?; echo "rc $rc"; cat "$R"/router\n', timeout=20)
    assert code == 0 and "rc 1" in said, said
    assert "did not start (exit 69): podnet: route start failed: stage=network" in said
    assert not (vm / "run/linux.pid").exists()


def test_a_stop_during_the_start_of_the_router_ends_the_router(vm):
    (vm / "router").write_text("exec sleep 300\n")
    body = """
(sleep 1; touch "$R"/stop) &
machine && echo "life over"
runs "$(cat "$R"/passt.pid)" && echo left || echo gone
[ -e "$R"/router ] || echo "no fault"
"""
    code, said = bash(vm, body, timeout=15)
    assert code == 0 and "life over\ngone\nno fault" in said, (code, said)
    assert not (vm / "run/linux.pid").exists()


@pytest.mark.parametrize("trial", [False, True])
def test_a_start_ends_at_a_dead_router_unless_another_way_is_left(vm, trial):
    """The other kernels do not help a router: trying them all cost 7 minutes before the next network ran."""
    (vm / "supervisor").write_text(f"echo dead > run/router; {'touch run/podnet-trial;' if trial else ''} sleep 30")
    body = """
CMD=$W/supervisor; chmod +x "$CMD"; share() { :; }; cd "$W"
gssh() { [ $SECONDS -ge 4 ]; }
start && echo up || echo "gave up after $SECONDS"
"""
    (vm / "supervisor").write_text("#!/bin/bash\n" + (vm / "supervisor").read_text())
    code, said = bash(vm, body, timeout=25)
    assert code == 0, said
    assert ("up after" in said) if trial else re.search(r"gave up after [0-3]$", said, re.M), said


def test_the_guest_starts_only_after_the_router_is_ready(vm):
    (vm / "router").write_text(
        "touch run/podnet-wait run/podnet-trial\n"
        + ROUTER.replace("exec", "sleep 2; echo {} > podnet-ready.json\nexec")
    )
    body = """
(sleep 1.5; [ -e "$R"/linux.pid ] && echo early || echo waited) &
(sleep 4; kill -KILL "$(cat "$R"/linux.pid)") &
machine || true; [ -e "$R"/podnet-trial ] || echo "trial over"
"""
    code, said = bash(vm, body, timeout=25)
    assert code == 0 and "waited" in said and "trial over" in said, said


@pytest.mark.parametrize("reply,alive", [(b"SSH-2.0-OpenSSH_9.6\r\n", True), (b"", False)])
def test_an_answer_is_the_banner_of_sshd(vm, reply, alive):
    """The network program accepts the connection for a dead guest too, and closes it."""
    import socket
    import threading

    with socket.create_server(("127.0.0.1", 0)) as server:

        def serve():
            conn, _ = server.accept()
            conn.sendall(reply)
            conn.close()

        threading.Thread(target=serve, daemon=True).start()
        conf = (vm / "conf").read_text().replace("2022", str(server.getsockname()[1]))
        (vm / "conf").write_text(conf)
        code, said = bash(vm, "\nif answers; then echo alive; else echo dead; fi\n", standins="")
    assert code == 0 and ("alive" in said) is alive, said


@pytest.mark.parametrize(
    "life,cause",
    [
        ('echo "um: the host has ended process 26 (no memory left?): the guest ends"; exit 1', "lost a host thread"),
        ('echo poweroff > "$W"/seed/rw/end; exit 0', "powered itself off"),
        ('printf "state=poweroff\\ntime=1\\n" > "$W"/seed/rw/state; exit 0', "powered itself off"),
        ('printf "state=running\\ntime=1\\n" > "$W"/seed/rw/state; exit 10', "the guest rebooted"),
        ("exit 11", "the guest kernel panicked"),
        ('echo "um: CPU 1: a process is lost"; exit 12', "lost one of its processes on the host"),
        ("exit 13", "stood still for a minute"),
        ('echo "um: host: memfd_create is refused"; exit 14', "this host refuses what the guest kernel needs"),
        ('echo "um: host: 3 processes are left"; exit 15', "too few processes or too little memory"),
        ("exit 1", "the guest kernel ended with exit 1"),
        ("kill -SEGV $BASHPID", "ended by signal 11"),
    ],
)
def test_each_end_of_a_life_has_a_time_and_a_cause(vm, life, cause):
    body = f"""
room() {NOTHING}; short() {NOTHING}; enough() {NOTHING}; ulimit -c 0
user() {{ case "$*" in */bin/passt*) exec bash "$W"/router ;; */bin/linux*) sleep 1; {life} ;; esac; }}
(until [ -s "$W"/ends.jsonl ]; do sleep 0.1; done; touch "$R"/stop) &
run
"""
    code, said = bash(vm, body, timeout=30)
    assert code == 0, said
    first = ends(vm)[0]
    assert cause in first["cause"] and re.fullmatch(r"[\d-]{10}T[\d:]{8}Z", first["at"]), first
    seen = guest_up.last_end(vm.parent)
    assert set(seen) == {"at", "lived_s", "cause", "console", "evidence"}
    if "host thread" in cause:
        assert first["console"].startswith("um: ") and (vm / "ends" / first["evidence"]).is_file()


@pytest.mark.parametrize(
    "code, state, lives",
    # A reboot starts again at once, a power-off and a host that refuses this kernel do not, the rest waits longer.
    [(0, "reboot", 4), (10, "reboot", 4), (0, "poweroff", 1), (0, "halt", 1), (14, "", 1), (11, "", 3), (15, "", 3)],
)
def test_each_exit_code_of_the_kernel_has_its_own_answer(vm, code, state, lives):
    say = f'printf "state={state}\\n" > "$W"/seed/rw/state;' if state else ""
    body = f"""
room() {NOTHING}; short() {NOTHING}; enough() {NOTHING}
sleep() {{ command sleep 0.1; }}
user() {{ case "$*" in
  */bin/passt*) exec bash "$W"/router ;;
  */bin/linux*) echo x >> "$W"/lives; [ "$(wc -l < "$W"/lives)" -lt {lives} ] || touch "$R"/stop; {say}
    echo "um: host: a reason"; exit {code} ;; esac; }}
run; [ ! -e "$R"/off ] || echo "it is off"; cat "$R"/host 2>/dev/null || true
"""
    done, said = bash(vm, body, timeout=40)
    assert done == 0 and len((vm / "lives").read_text().split()) == lives, said
    assert ("it is off" in said) is (state in ("poweroff", "halt")) and ("um: host: a reason" in said) is (code == 14)


def test_the_word_of_the_life_before_says_nothing_about_this_one(vm):
    """The image reads the old file to tell how the life before ended, so it stays there at a start."""
    (vm / "seed/rw/state").write_text("state=poweroff\ntime=1\n")
    body = """
room() { :; }; short() { :; }; enough() { :; }
user() { case "$*" in */bin/passt*) exec bash "$W"/router ;; */bin/linux*) sleep 1; exit 11 ;; esac; }
(until [ -s "$W"/ends.jsonl ]; do sleep 0.2; done; touch "$R"/stop) &
run; [ -e "$R"/off ] || echo "it goes on"
"""
    code, said = bash(vm, body, timeout=30)
    assert code == 0 and "it goes on" in said, said
    assert "panicked" in ends(vm)[0]["cause"]


@pytest.mark.parametrize("state, ended", [("running", True), ("starting", False)])
def test_a_guest_that_starts_slowly_gets_the_time_of_a_first_sign(vm, state, ended):
    """rw/state is written each second while the guest starts, and a busy disk can still make it late."""
    standins = STANDINS.replace("FIRST=3", "FIRST=20")
    body = f"""
(sleep 1; echo state={state} > "$W"/seed/rw/state; sleep 7; [ ! -d "/proc/$(cat "$R"/linux.pid)" ] || echo "it goes on"
 touch "$R"/stop; kill -KILL "$(cat "$R"/linux.pid)" 2>/dev/null) &
lives() {{ false; }}; machine || true; wait
"""
    code, said = bash(vm, body, timeout=40, standins=standins)
    assert code == 0 and ("it goes on" in said) is not ended, said


def test_a_supervisor_that_was_ended_from_outside_is_noted_by_the_next_one(vm):
    (vm / "life").write_text("1000\n")
    (vm / "run/console").write_text("last words\n")
    (vm / "run/linux.pid").write_text("1\n")
    code, said = bash(vm, '\nroom() { :; }; short() { :; }\ntouch "$R"/stop\nrun\n', timeout=20)
    assert code == 0, said
    assert ends(vm)[0]["exit"] is None and "container" in ends(vm)[0]["cause"]
    assert ends(vm)[0]["console"] == "last words" and not (vm / "life").exists()


def test_the_records_stay_bounded(vm):
    (vm / "run/console").write_text("x" * 5000 + "\n")
    body = """
echo $EPOCHSECONDS > "$W"/life
for i in $(seq 25); do lives end "" 1 "$(cat "$W"/life)" "" >/dev/null; done
for i in $(seq 10 25); do lives record "$W/ends/$i.txt" fixture; done
"""
    code, said = bash(vm, body)
    assert code == 0, said
    assert len(ends(vm)) == 20 and len(ends(vm)[0]["console"]) == 300
    assert sorted(p.name for p in (vm / "ends").iterdir()) == [f"{i}.txt" for i in range(16, 26)]


def test_last_end_tolerates_a_missing_or_damaged_record(tmp_path):
    assert guest_up.last_end(tmp_path) is None
    (tmp_path / "vm").mkdir()
    (tmp_path / "vm/ends.jsonl").write_text('{"at": 1}\nnot json\n')
    assert guest_up.last_end(tmp_path) is None


NEEDED = ("zstd", "setpriv", "ssh-keygen", "pgrep")


# Ends every process of one test folder: by its program, its folder or the machine that its environment names. It runs
# in a session of its own and waits for the end of its stdin, so it also works when the test run itself is killed.
SWEEP = """
import os, signal, sys, time
home = sys.argv[1]
sys.stdin.read()
def ours(pid):
    proc = f"/proc/{pid}/"
    try:
        places = [os.readlink(proc + name) for name in ("exe", "cwd")]
        named = open(proc + "environ", "rb").read().split(bytes(1))
    except OSError:
        return False
    return any(place.startswith(home + "/") for place in places) or os.fsencode("DOT_BRIDGE_GUEST_HOME=" + home) in [
        entry[: len(home) + 22] for entry in named]
for _ in range(20):
    found = [int(p) for p in os.listdir("/proc") if p.isdigit() and int(p) != os.getpid() and ours(p)]
    if not found: break
    for pid in found:
        try: os.kill(pid, signal.SIGKILL)
        except ProcessLookupError: pass
    time.sleep(0.1)
"""


@pytest.fixture
def swept(tmp_path):
    argv = [sys.executable, "-c", SWEEP, str(tmp_path)]
    sweeper = subprocess.Popen(argv, stdin=subprocess.PIPE, cwd="/", start_new_session=True)
    yield tmp_path
    sweeper.stdin.close()
    sweeper.wait(timeout=20)


def test_the_sweep_ends_the_programs_of_a_killed_test_run(tmp_path):
    (tmp_path / "bin").mkdir()
    shutil.copy(shutil.which("bash"), tmp_path / "bin/linux")
    os.mkfifo(tmp_path / "never")
    kernel = [str(tmp_path / "bin/linux"), "-c", 'read -rt 300 <> "$0"', str(tmp_path / "never")]
    run = f"""
import subprocess, sys
sweeper = [sys.executable, "-c", {SWEEP!r}, {str(tmp_path)!r}]
subprocess.Popen(sweeper, stdin=subprocess.PIPE, cwd="/", start_new_session=True)
kernel = subprocess.Popen({kernel!r}, cwd="/", start_new_session=True)
print(kernel.pid, flush=True)
import time; time.sleep(300)
"""
    with subprocess.Popen([sys.executable, "-c", run], stdout=subprocess.PIPE, text=True, cwd="/") as cut:
        kernel = int(cut.stdout.readline())
        cut.kill()
    until = time.monotonic() + 10
    while os.path.exists(f"/proc/{kernel}") and " Z " not in Path(f"/proc/{kernel}/stat").read_text():
        assert time.monotonic() < until, "the machine outlives the test run"
        time.sleep(0.1)


@pytest.mark.skipif(not all(map(shutil.which, NEEDED)), reason="needs " + ", ".join(NEEDED))
def test_the_installer_starts_restarts_and_stops_a_machine(swept):
    """The whole installer. The guest's kernel is a copy of bash: its first word, `mem=...`, is a script in run/."""
    tmp_path = swept
    import hashlib

    kit, tools = tmp_path / "kit", tmp_path / "tools"
    kit.mkdir()
    tools.mkdir()
    home = tmp_path / "root/dot-bridge-guest"
    shutil.copy(shutil.which("bash"), kit / "linux")
    (kit / "passt").write_text("#!/bin/bash\n" + ROUTER.replace("DOT_BRIDGE_GUEST_HOME", "VM_HOME"))
    (tmp_path / "disk").write_bytes(b"not a file system" * 1000)
    for name in ("e2fsck", "resize2fs", "debugfs"):
        (tools / name).write_text("#!/bin/sh\nexit 0\n")
        (tools / name).chmod(0o755)
    subprocess.run(["zstd", "-q", str(tmp_path / "disk"), "-o", str(kit / "root.ext4.zst")], check=True)
    sums = [f"{hashlib.sha256(p.read_bytes()).hexdigest()} {p.name}\n" for p in sorted(kit.iterdir())]
    (kit / "SHA256SUMS").write_text("".join(sums))
    (home / "run").mkdir(parents=True)
    (home / "run/mem=512M").write_text(
        f"S={home}/share/seed/rw; echo guest console; [ -d $S ] || exit 9\n"
        "while sleep 0.2; do echo $EPOCHSECONDS > $S/alive; [ ! -e off ] || { echo poweroff > $S/end; exit 0; }; done\n"
    )
    # In place of the guest's SSH server: it answers while the guest writes its sign of life.
    (tools / "ssh").write_text(
        f"#!/bin/bash\n[ -s {home}/seed/rw/alive ] || exit 255\n"
        f'case "$*" in *poweroff*) touch {home}/run/off ;; esac\nexit 0\n'
    )
    (tools / "ssh").chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "VM_HOME": str(home),
        "DOT_BRIDGE_GUEST_HOME": str(home),
        "DOT_BRIDGE_GUEST_CONTENT": str(tmp_path / "none"),
        "VM_SPARE": "1",
    }
    installed = home / "dot-bridge-guest"

    def call(program, *args):
        with (tmp_path / "said").open("w+") as said:
            done = subprocess.run(
                ["bash", str(program), *args], env=env, stdin=subprocess.DEVNULL, stdout=said, stderr=said, timeout=120
            )
            said.seek(0)
            return done.returncode, said.read()

    try:
        options = ["--name", "g", "--mem", "512M", "--disk", "1G", "--engine", "inproc", "--ssh-port", "2099"]
        code, said = call(SETUP, "up", "--kit", str(kit), *options)
        assert code == 0 and "\nchanged g: " in said, said
        assert os.readlink(home / "seed") == "share/seed" and (home / "seed/authorized_keys").is_file()
        first = (home / "run/linux.pid").read_text()
        os.kill(int(first), 9)

        def again():
            """The next life runs. Its PID file is gone until its router is ready."""
            try:
                return (home / "ends.jsonl").exists() and (home / "run/linux.pid").read_text() not in ("", first)
            except FileNotFoundError:
                return False

        until = time.monotonic() + 40
        while not again():
            assert time.monotonic() < until, (home / "log").read_text() if (home / "log").exists() else "no new life"
            time.sleep(0.2)
        assert "signal 9" in ends(home)[0]["cause"] and ends(home)[0]["console"] == "guest console"
        time.sleep(1)
        code, said = call(installed, "stop")
        assert code == 0 and "stopped on request" in ends(home)[-1]["cause"], said
        assert not (home / "life").exists()
    finally:
        code, said = call(SETUP, "down")
    assert code == 0 and not home.exists(), said


def test_router_startup_uses_its_child_when_the_note_is_wrong(vm):
    body = """
touch "$R"/stop
cat() { if [[ $1 == "$R/passt.pid" ]]; then echo 999999999; else command cat "$@"; fi; }
kill() { echo "selected $2"; }
wait() { :; }
network || true
echo "child $(command cat "$R"/passt.pid)"
"""
    code, said = bash(vm, body)
    assert code == 0 and re.search(r"selected (\d+)\nchild \1\b", said), said


def test_supervisor_note_requires_the_command_of_this_guest(vm):
    body = """
mkfifo "$W/never.up"
bash -c 'echo > "$0.up"; read -rt 20 <> "$0"' "$W/never" _run & echo $! > "$R/super.pid"
read -rt 20 < "$W/never.up" || exit 2
if super; then exit 1; fi
"""
    assert bash(vm, body)[0] == 0


@pytest.mark.parametrize("tag", ["0.2.0", "0.2.1", "0.2.2", "0.2.3", "0.2.4"])
def test_the_supervisor_of_a_guest_from_an_earlier_release_is_known(vm, tmp_path, tag):
    import history

    place = "src/dot_bridge/guest_kit/vm/setup.bash"
    earlier = (history.unpack(tmp_path / "earlier", "dot-bridge-v" + tag, place) / place).read_text(encoding="utf8")
    (start,) = [line for line in earlier.splitlines() if '"$CMD" _run >>' in line]
    program = vm / "dot-bridge-guest"
    program.write_text(earlier.splitlines()[0] + '\ntouch "${0%/*}/run/began"\nread -rt 20 <> "${0%/*}/never"\n')
    program.chmod(0o755)
    body = f"""
{start}
for _ in $(seq 100); do [ ! -e "$R/began" ] || break; sleep 0.1; done
[ "$(super)" = "$(cat "$R/super.pid")" ] && kill "$(super)"
"""
    code, said = bash(vm, body)
    assert code == 0, said


def test_a_strict_guest_that_hangs_without_its_router_is_started_again(vm):
    """Its way stays down. Only the sign of life in the share tells of the guest then, and it gets more time."""
    (vm / "answers").touch()
    (vm / "podnet-net.env").write_text('{"https_proxy": "", "via": "warp", "fallback": false}')
    (vm / "router").write_text('[ ! -e "$DOT_BRIDGE_GUEST_HOME"/down ] || exit 69\n' + ROUTER)
    body = """
AWAY=300 SILENT=1 DISK=6
touch "$W"/seed/rw/alive; (for _ in $(seq 16); do sleep 0.5; touch "$W"/seed/rw/alive; done; date +%s > "$W"/hung) &
(sleep 2; rm "$W"/answers; touch "$W"/down; kill -KILL "$(cat "$R"/passt.pid)") &
machine || true
echo "silent for $(($(date +%s) - $(cat "$W"/hung))) s"; cat "$R"/why
"""
    code, said = bash(vm, body, timeout=60)
    assert code == 0, said
    assert "and the guest goes on" in said and "no sign of life" in said.splitlines()[-1], said
    assert int(re.search(r"silent for (\d+) s", said)[1]) >= 5, said


@pytest.mark.parametrize("strict", [True, False])
def test_a_router_that_cannot_join_leaves_a_strict_guest_running(vm, strict):
    """The router dies while its only way is down. It is tried again until the way is back."""
    (vm / "answers").touch()
    fallback = ', "fallback": false' if strict else ""
    (vm / "podnet-net.env").write_text('{"https_proxy": "", "via": "warp"%s}' % fallback)
    (vm / "router").write_text('[ ! -e "$DOT_BRIDGE_GUEST_HOME"/down ] || exit 69\n' + ROUTER)
    body = """
AWAY=1
touch "$W"/seed/rw/alive; (while sleep 0.5; do touch "$W"/seed/rw/alive; done) &
(sleep 2; touch "$W"/down; kill -KILL "$(cat "$R"/passt.pid)"; sleep 4
 ! runs "$(cat "$R"/linux.pid)" || echo "the guest goes on"; rm "$W"/down; sleep 8
 runs "$(cat "$R"/passt.pid)" && echo "the router is back"; touch "$R"/stop; kill -KILL "$(cat "$R"/linux.pid)") &
machine || true
[ ! -e "$R"/why ] || cat "$R"/why
"""
    code, said = bash(vm, body, timeout=40)
    assert code == 0, said
    if strict:
        assert "the guest goes on" in said and "the router is back" in said, said
        assert "is tried again in 1 s" in said and "tried again in 2 s" in said and "has its network again" in said
    else:
        assert "is tried again in" not in said and "the network program ended" in said, said


@pytest.mark.parametrize("cut", [210, 1800])
def test_strict_router_detects_proxy_return(vm, cut):
    """Advance the supervisor clock in production ticks. Only the proxy and router are stand-ins."""
    (vm / "podnet-net.env").write_text('{"fallback": false}')
    (vm / "run/console").touch()
    (vm / "run/passt.pid").write_text("gone")
    body = """
unset SECONDS; SECONDS=0 LOOK=5 SILENT=10000 RANDOM=41
date() { echo 1; }
grep() { if [ "$1" = -qa ]; then return 1; fi; command grep "$@"; }
sleep() { SECONDS=$((SECONDS+$1)); }
runs() { [ "$1" = guest ] && [ "$SECONDS" -lt $((CUT+500)) ] || [ "$1" = back ]; }
sign() { date +%s; }
word() { echo running; }
engine() { echo inproc; }
proxy_up() { echo "probe $SECONDS"; [ $SECONDS -ge CUT ]; }
rejoin() {
  echo "router $SECONDS"
  [ $SECONDS -ge CUT ] || return 1
  echo back > "$R"/passt.pid
}
guard guest
""".replace("CUT", str(cut))
    code, said = bash(vm, body)
    assert code == 0, said
    attempts = [int(t) for t in re.findall(r"^router (\d+)", said, re.M)]
    assert cut <= attempts[-1] <= cut + 30, attempts
    assert all(b - a >= 10 for a, b in zip(attempts, attempts[1:]))
    probes = [int(t) for t in re.findall(r"^probe (\d+)", said, re.M)]
    assert probes and max(probes) <= attempts[-1]
    assert all(b - a >= 10 for a, b in zip(probes, probes[1:]))


def test_proxy_probe_only_connects_to_configured_socket(vm):
    import socket

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        (vm / "podnet-net.env").write_text(
            json.dumps({"https_proxy": "http://127.0.0.1:%d" % listener.getsockname()[1]})
        )
        assert bash(vm, "proxy_up")[0] == 0
        with listener.accept()[0] as client:
            assert client.recv(1) == b""
    assert bash(vm, "proxy_up")[0] != 0
