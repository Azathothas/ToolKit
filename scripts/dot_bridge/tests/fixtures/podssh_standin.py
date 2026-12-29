# SPDX-License-Identifier: 0BSD
"""A stand-in for the `mux` commands of podssh, with real processes. Python runs it as `python mux VERB --home HOME`.

So the pool, its watcher and the launch of commands are tested where neither the client nor an sshd is at hand, above
all on Windows. It logs in nowhere: `exec` runs the command on this computer. Two words are its own: `signal NAME` and
`lost`, which is a connection that broke after the command began."""

import json
import shlex
import subprocess
import sys
import time
from pathlib import Path

LIMIT_S = 120  # A test that broke off leaves nothing behind for longer.


def write(path, data):
    path.parent.mkdir(exist_ok=True)
    fresh = path.with_name(path.name + ".new")
    fresh.write_text(json.dumps(data), encoding="utf-8")
    for _ in range(100):
        try:
            return fresh.replace(path)
        except PermissionError:  # Windows, while the bridge reads it.
            time.sleep(0.01)
    raise SystemExit(70)


def machines(home):
    try:
        return json.loads((home / "registry.json").read_text(encoding="utf-8"))["machines"]
    except FileNotFoundError:
        return []


def up(home):
    try:
        return time.time() - (home / "beat").stat().st_mtime < 2
    except OSError:
        return False


def begin(verb, home):
    hidden = {"creationflags": 0x08000200} if sys.platform == "win32" else {"start_new_session": True}
    null = subprocess.DEVNULL
    argv = [sys.executable, "mux", verb, "--home", str(home)]
    return subprocess.Popen(argv, stdin=null, stdout=null, stderr=null, **hidden).pid


def serve(verb, home):
    until = time.monotonic() + LIMIT_S
    while time.monotonic() < until and home.is_dir() and not (home / "stop").exists():
        if verb == "run":
            try:
                (home / "beat").touch()
            except OSError:
                break
        time.sleep(0.05)


def execute(home, rest):
    result, name, command = Path(rest[rest.index("--result") + 1]), rest[-2], shlex.split(rest[-1])
    told = dict(schema=1, ok=True, sent=True, lost=False, exit_code=None, signal=None)
    if not up(home) or name not in [one["name"] for one in machines(home)]:
        write(result, {**told, "ok": False, "sent": False})
        return 69
    if command[0] == "signal":
        write(result, {**told, "signal": command[1]})
        return 137
    if command[0] == "lost":
        print("begun", flush=True)
        write(result, {**told, "ok": False, "lost": True})
        return 255
    code = 0 if command == ["true"] else subprocess.run(command).returncode
    write(result, {**told, "exit_code": code})
    return code


def main(argv):
    at = argv.index("--home")
    home, rest = Path(argv[at + 1]), argv[:at] + argv[at + 2 :]
    verb, rest = rest[0], rest[1:]
    if verb in ("guard", "run"):
        serve(verb, home)
    elif verb == "add":
        write(home / "registry.json", {"machines": [*machines(home), {"name": rest[0], "args": rest[1:]}]})
    elif verb == "remove":
        write(home / "registry.json", {"machines": [one for one in machines(home) if one["name"] != rest[-1]]})
    elif verb == "start":
        if not up(home):
            write(home / "guard.json", {"pid": begin("guard", home)})
            write(home / "m" / "all.json", {"pid": begin("run", home)})
        while not up(home):
            time.sleep(0.02)
    elif verb == "check":
        return 0 if up(home) and rest[-1] in [one["name"] for one in machines(home)] else 69
    elif verb == "stop":
        (home / "stop").touch()
    elif verb == "exec":
        return execute(home, rest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
