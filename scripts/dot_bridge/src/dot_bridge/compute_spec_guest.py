#!/usr/bin/env python3
# SPDX-License-Identifier: 0BSD
"""One job on the guest. This file travels alone and supports Python 3.10."""

import base64
import ctypes
import fcntl
import hashlib
import json
import os
import pwd
import re
import resource
import signal
import stat
import subprocess
from contextlib import contextmanager
import tempfile
import select
import threading
import time
from pathlib import Path


LIMITS_FILE = Path("/etc/security/limits.d/90-dot-bridge.conf")


OUTPUT = threading.Lock()


@contextmanager
def job_output(clean):
    if clean is None:
        yield subprocess.DEVNULL
        return
    reader, writer = os.pipe()

    parent = os.getpid()
    folder = os.environ.get("DOT_BRIDGE_JOB_DIR")
    done, finished = os.pipe()

    def show(line, output):
        if os.getppid() == parent:
            try:
                print(line, flush=True)
                return
            except BrokenPipeError:
                pass
        if output:
            output.write(line + "\n")
            output.flush()

    def copy(output):
        inside_key = False
        with os.fdopen(reader, "rb") as stream:
            limit = 64 << 10  # The keeper reads 64 KiB per page.
            while raw := stream.readline(limit + 1):
                if len(raw) > limit:
                    tail = b""
                    while raw:
                        if b"-----BEGIN " in tail + raw:
                            inside_key = True
                        tail = raw[-10:]
                        if raw.endswith(b"\n"):
                            break
                        raw = stream.readline(limit + 1)
                    show("| Oversized command output line omitted", output)
                    continue
                line = raw.decode(errors="replace").rstrip("\r\n")
                if "-----BEGIN " in line and "PRIVATE KEY-----" in line:
                    inside_key = True
                if inside_key:
                    shown = "<redacted-private-key>"
                    if "-----END " in line and "PRIVATE KEY-----" in line:
                        inside_key = False
                else:
                    shown = clean(line)
                show("| " + shown, output)

    pid = os.fork()
    if not pid:
        try:
            os.setsid()
            os.close(writer)
            os.close(done)
            os.close(0)
            if folder:
                fd = os.open(Path(folder) / "service-output.log", os.O_APPEND | os.O_WRONLY | os.O_CREAT, 0o600)
                with os.fdopen(fd, "a", encoding="utf8") as output:
                    copy(output)
            else:
                copy(None)
        finally:
            os._exit(0)
    os.close(reader)
    os.close(finished)
    try:
        yield writer
    finally:
        os.close(writer)
        if select.select([done], [], [], 1)[0]:
            os.waitpid(pid, 0)
        os.close(done)


class PartError(Exception):
    pass


def atomic(path, data, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def publish(path, data, mode):
    """Keep the inode displaced by this publication, even if an editor renamed it just now."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent) as stream:
        stream.write(data)
        stream.flush()
        os.fchmod(stream.fileno(), mode)
        os.fsync(stream.fileno())
        try:
            os.link(stream.name, path)
        except FileExistsError:
            if not (path.is_symlink() or path.is_file()):
                raise PartError("Destination is not a file or link; inspect it before applying")
            exchange = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
            if exchange is None:
                raise PartError("Atomic file exchange unavailable; move the existing target aside and repeat apply")
            base = path.with_name(path.name + ".before-dot-bridge")
            backup = base
            index = 0
            while True:
                try:
                    os.link(stream.name, backup)
                    break
                except FileExistsError:
                    index += 1
                    backup = base.with_name(f"{base.name}.{index}")
            # Linux renameat2(AT_FDCWD, backup, AT_FDCWD, path, RENAME_EXCHANGE).
            if exchange(-100, os.fsencode(backup), -100, os.fsencode(path), 2):
                raise OSError(ctypes.get_errno(), "Cannot exchange the target and its backup. Inspect both files")
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)


class Runner:
    def __init__(self, snapshot, workspace, lock, dry, output):
        self.spec = snapshot["spec"]
        self.output = output
        self.files = snapshot["files"]
        self.workspace = Path(workspace)
        self.lock = lock
        self.dry = dry
        self.state = Path(lock.name).parent
        self.detail = ""

    def path(self, name):
        return self.workspace / Path(name).expanduser()

    def command(self, *argv, cwd=None, check=True, capture=False, timeout=None):
        # The process around the command keeps the lock, and the deadline of the file, even if the runner dies.
        # Without `timeout` in the file a command runs as long as it needs. Its output and its age are in the job.
        around = ["sh", "-c", 'exec 3<&0 </dev/null; (exec 3<&-; exec "$@"); exit $?', "_"]
        if timeout is not None:
            around = ["timeout", "--kill-after=5s", str(timeout), "sh", "-c", 'exec "$@" </dev/null', "_"]
        with subprocess.Popen(
            [*around, *argv],
            cwd=cwd or self.workspace,
            stdin=self.lock,
            stdout=subprocess.PIPE if capture else self.output,
            stderr=self.output,
            start_new_session=True,
        ) as process:
            try:
                output, _ = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise PartError(f"Command exceeded {timeout} seconds")
            if timeout is not None and process.returncode == 124:
                raise PartError(f"Command timeout or exit 124 after a budget of {timeout} seconds")
            if check and process.returncode:
                raise PartError(f"{argv[0]} exited {process.returncode}")
            if capture:
                return (output or b"").decode(errors="replace").rstrip("\n")
            return process.returncode

    def ensure(self, right, change):
        if right():
            return "right"
        if self.dry:
            return "skipped"
        change()
        if not right():
            raise PartError("Proof still fails after the change")
        return "done"

    def packages(self, packages):
        missing = []

        def inspect():
            missing.clear()
            for package in packages:
                status = self.command("dpkg-query", "-W", "-f=${Status}", "--", package, check=False, capture=True)
                if status != "install ok installed":
                    missing.append(package)
            return not missing

        def install():
            self.detail = "apt waits while another program holds the package lock"
            self.command(
                "sudo",
                "-n",
                "env",
                "DEBIAN_FRONTEND=noninteractive",
                "apt-get",
                "-o",
                "DPkg::Lock::Timeout=-1",
                "--no-remove",
                "-y",
                "install",
                "--",
                *missing,
            )

        return self.ensure(inspect, install)

    def limits(self, limits):
        value = limits["nofile"]
        login = pwd.getpwuid(os.getuid()).pw_name
        target = LIMITS_FILE
        content = f"{login} - nofile {value}\n".encode()
        self.detail = "PAM login limit; runner soft/hard nofile: " + str(resource.getrlimit(resource.RLIMIT_NOFILE))

        def right():
            return target.exists() and target.read_bytes() == content

        def apply():
            with tempfile.NamedTemporaryFile() as src:
                src.write(content)
                src.flush()
                staging = str(target) + ".tmp"
                self.command("sudo", "-n", "install", "-m", "0644", "--", src.name, staging)
                self.command("sudo", "-n", "mv", "-fT", "--", staging, str(target))

        return self.ensure(right, apply)

    def git(self, settings):
        def query(key):
            return self.command("git", "config", "--global", "--get", "user." + key, capture=True, check=False)

        def apply():
            for k, v in settings.items():
                if query(k) != v:
                    self.command("git", "config", "--global", "user." + k, v)

        return self.ensure(lambda: all(query(k) == v for k, v in settings.items()), apply)

    def file(self, row, content):
        path = self.path(row["to"])
        mode = int(row.get("mode", "0644"), 8)
        data = base64.b64decode(content, validate=True)
        if data.startswith(b"#!") and data.partition(b"\n")[0].endswith(b"\r") and b"\0" not in data:
            data = data.replace(b"\r\n", b"\n")
        digest = hashlib.sha256(data).digest()

        def right():
            return (
                not path.is_symlink()
                and path.is_file()
                and stat.S_IMODE(path.stat().st_mode) == mode
                and hashlib.sha256(path.read_bytes()).digest() == digest
            )

        return self.ensure(right, lambda: publish(path, data, mode))

    def script(self, row, cwd, field, identity):
        if self.dry and "proof" in row:
            self.detail = "Shell proof skipped during dry run"
            return "skipped"
        timeout = row.get("timeout")
        if timeout:
            unit = timeout[-1]
            scale = {"s": 1, "m": 60, "h": 3600, "d": 86400}
            timeout = int(timeout[:-1]) * scale[unit] if unit in scale else int(timeout)
        stamp = self.state / hashlib.sha256(json.dumps([identity, row], sort_keys=True).encode()).hexdigest()

        def right():
            if "proof" in row:
                return self.command("sh", "-c", row["proof"], cwd=cwd, check=False, timeout=timeout) == 0
            return stamp.exists()

        def apply():
            if field not in row:
                raise PartError("Repository proof failed; supply setup or repair the checkout")
            self.command("sh", "-c", row[field], cwd=cwd, timeout=timeout)
            if "proof" not in row:
                atomic(stamp, b"ok\n", 0o600)

        return self.ensure(right, apply)

    def repo(self, row):
        path = self.path(row["path"])
        url = row["url"]

        def git(*argv, **kw):
            return self.command("git", "-C", str(path), *argv, **kw)

        if path.exists():
            if not (path / ".git").exists() or git("remote", "get-url", "origin", capture=True) != url:
                raise PartError("Destination has another remote or is not a checkout; inspect it")
            if git("status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none", capture=True):
                self.detail = "Dirty checkout left alone"
                return "skipped"
        ref = row.get("ref")
        pinned = ref and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", ref)
        if not path.exists():
            if self.dry:
                return "skipped"
            path.parent.mkdir(parents=True, exist_ok=True)
            # A killed clone never leaves a half-initialized destination in the user's way.
            with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
                dest = str(Path(tmp) / "checkout")
                self.command("git", "clone", *(["--branch", ref] if ref and not pinned else []), "--", url, dest)
                if pinned:
                    self.command("git", "-C", dest, "fetch", "--", "origin", ref)
                    self.command("git", "-C", dest, "checkout", "--detach", "FETCH_HEAD")
                os.rename(dest, path)
            changed = True
        else:
            changed = False
        branch = git("symbolic-ref", "--short", "HEAD", capture=True, check=False)
        if pinned:
            fetch_ref = remote = ref.lower()
        elif ref and not branch:
            fetch_ref = "refs/tags/" + ref
            refs = git("ls-remote", "--exit-code", "--", "origin", fetch_ref, fetch_ref + "^{}", capture=True)
            remote = refs.splitlines()[-1].split()[0]
        else:
            if not branch or ref and branch != ref:
                raise PartError("Checkout has a different branch; inspect it")
            fetch_ref = "refs/heads/" + branch
            remote = git("ls-remote", "--exit-code", "--", "origin", fetch_ref, capture=True).split()[0]

        def current():
            return git("rev-parse", "HEAD", capture=True) == remote

        def update():
            git("fetch", "--", "origin", fetch_ref)
            ancestry = git("merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD", check=False)
            if ancestry == 1:
                return False
            if ancestry:
                raise PartError("Cannot check ancestry; inspect the checkout")
            git("merge", "--ff-only", "--no-overwrite-ignore", "FETCH_HEAD")

        if current():
            states = ["right"]
        elif self.dry:
            states = ["skipped"]
        elif update() is False:
            self.detail = "Fast-forward is unavailable; local commits left alone"
            return "skipped"
        elif not current():
            raise PartError("Remote changed during the update; repeat apply")
        else:
            states = ["done"]
        if "hooks" in row:
            states.append(
                self.ensure(
                    lambda: git("config", "--get", "core.hooksPath", capture=True, check=False) == row["hooks"],
                    lambda: git("config", "core.hooksPath", row["hooks"]),
                )
            )
        if "setup" in row or "proof" in row:
            states.append(self.script(row, path, "setup", [str(path), remote]))
        return "done" if changed or "done" in states else "skipped" if "skipped" in states else "right"

    def readme(self):
        target = self.workspace / "MACHINE.md"
        note = self.spec.get("note", {})
        names = [part for part, _ in self.parts() if part != "README"]
        lines = [
            "# Machine",
            "",
            note.get("purpose", ""),
            "",
            note.get("rules", ""),
            "",
            "## Configured parts",
            "",
            *("- " + name for name in names),
            "",
            "Inspect this lease with `dot_bridge compute spec show NAME`.",
            "Check the configured parts with `dot_bridge compute apply NAME --dry-run`.",
            "",
        ]
        data = "\n".join(lines).encode()
        owned = self.state / "readme-digest"
        digest = hashlib.sha256(data).hexdigest().encode()
        if target.is_symlink() or target.exists():
            if not target.is_symlink() and target.is_file():
                current = target.read_bytes()
                if current == data:
                    return "right"
                if owned.exists() and owned.read_bytes() == hashlib.sha256(current).hexdigest().encode():
                    if self.dry:
                        return "skipped"
                    publish(target, data, 0o644)
                    atomic(owned, digest, 0o600)
                    return "done"
            self.detail = "Existing MACHINE.md preserved"
            return "skipped"
        if self.dry:
            return "skipped"
        # Link complete bytes into the free name. A competing user creation wins.
        with tempfile.NamedTemporaryFile(dir=self.workspace) as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            try:
                os.link(stream.name, target)
            except FileExistsError:
                self.detail = "Existing MACHINE.md preserved"
                return "skipped"
        atomic(owned, digest, 0o600)
        return "done"

    def parts(self):
        spec = self.spec
        if spec.get("machine"):
            yield "options", lambda: "right"
        system = spec.get("system", {})
        if system.get("packages"):
            yield "packages", lambda: self.packages(system["packages"])
        if system.get("limits"):
            yield "limits", lambda: self.limits(system["limits"])
        if spec.get("git"):
            yield "git", lambda: self.git(spec["git"])
        for row in spec.get("repo", []):
            yield "repo " + row["path"], lambda: self.repo(row)
        for row, content in zip(spec.get("file", []), self.files):
            yield "file " + row["to"], lambda: self.file(row, content)
        for row in spec.get("step", []):
            yield "step " + row["name"], lambda: self.script(row, self.path(row.get("cwd", ".")), "run", "step")

        yield "README", self.readme


def main(snapshot, workspace="/workspace", only=None, dry=False, marker="", clean=None):
    def emit(part, state, start, detail=""):
        with OUTPUT:
            print(
                marker
                + json.dumps(
                    dict(
                        part=part,
                        state=state,
                        seconds=round(time.monotonic() - start, 3),
                        **({"detail": clean(detail) if clean else detail} if detail else {}),
                    )
                ),
                flush=True,
            )

    state = Path.home() / ".local/state/dot-bridge/machine-spec"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with job_output(clean) as output, (state / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            emit("lock", "failed", time.monotonic(), "Another machine-file runner is running")
            return 1
        runner = Runner(snapshot, workspace, lock, dry, output)
        failed = False
        matched = False
        for part, action in runner.parts():
            start = time.monotonic()
            runner.detail = ""
            selected = only is None or only in (part, part.split(" ", 1)[0])
            matched |= selected
            try:
                status = action() if selected and not failed else "skipped"
            except (PartError, OSError, ValueError) as exc:
                runner.detail = " ".join(filter(None, (runner.detail, str(exc))))
                status = "failed"
                failed = True
            # A user command may have left a partial line in the job log.
            if marker:
                print()
            emit(part, status, start, runner.detail)
        if only and not matched:
            emit(only, "failed", time.monotonic(), "No matching part")
            return 1
        return int(failed)
