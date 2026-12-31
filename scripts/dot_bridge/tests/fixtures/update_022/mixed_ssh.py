# SPDX-License-Identifier: 0BSD
"""Hold a login against the rehearsal's private SSH server, or try the other release's pool."""

import getpass
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path


def dial(port):
    with socket.create_connection(("127.0.0.1", int(port))) as conn:

        def upstream():
            try:
                while data := os.read(0, 65536):
                    conn.sendall(data)
                conn.shutdown(socket.SHUT_WR)
            except OSError:
                pass

        threading.Thread(target=upstream, daemon=True).start()
        while data := conn.recv(65536):
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()


def machine(mode, home, folder):
    from dot_bridge import compute_admission, compute_keys, podssh_login, podssh_package, podssh_pool
    from dot_bridge.env_access import Environments

    worker = json.loads((folder / "grant.json").read_bytes())["handle"]
    manager = Environments(home, None, None)
    row = manager.record(worker)
    if mode == "prepare":
        public = compute_keys.identity(home, worker)
        (folder / "authorized").write_text(public + "\n")
        host_key = " ".join((folder / "host.pub").read_text().strip().split()[:2])
        compute_keys.pin(home, worker, worker, host_key)
        row["compute"]["ssh"] = {"host_key": host_key}
        compute_admission.stamp(row["compute"], worker, {"boot_id": "stand-in"})
        manager._store(worker, row)
        return
    exe = podssh_package.install(home)
    assert exe and exe.is_file()
    pool = podssh_pool.Pool(home, exe)
    login = podssh_login.binding(home, worker, row, "auto", False)
    # Only the transport destination is local. The pool lock, watcher, registry, login key and pin are real.
    add = podssh_login.Mux.add

    def local_add(mux, name, client, key, proxy, target):
        add(mux, name, client, key, proxy, getpass.getuser() + "@fixture")

    podssh_login.Mux.add = local_add
    proxy = [sys.executable, "-IB", str(Path(__file__).resolve()), "proxy", (folder / "port").read_text()]
    try:
        with pool.use(worker, "auto", False, login, proxy) as mux:
            assert mode != "blocked", "The other version took over an occupied mux"
            if mode == "hold":
                print("ready", flush=True)
                assert sys.stdin.readline().strip() == "finish"
            run = subprocess.run(mux.exec(login[0], folder / "outcome", "true"), capture_output=True, timeout=25)
            assert run.returncode == 0, run.returncode
            assert podssh_login.outcome(folder / "outcome", 0) == "remote"
            print(podssh_package.pin()["version"], flush=True)
    except podssh_login.Unavailable as exc:
        assert mode == "blocked" and "draining" in str(exc).lower(), str(exc)
        print("draining", flush=True)


if __name__ == "__main__":
    if sys.argv[1] == "proxy":
        dial(sys.argv[2])
    else:
        machine(sys.argv[1], Path(os.environ["CODEX_HOME"]), Path(sys.argv[2]))
