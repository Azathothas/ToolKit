# SPDX-License-Identifier: 0BSD
"""Read a batch of immutable save blocks through a single pinned SSH session."""

from contextlib import contextmanager
import json
import secrets
import subprocess

from . import ssh_family
from . import compute_keys, compute_session
from .compute_admission import issue, withdraw
from .compute_copy import progress_deadline
from .compute_draft import local, require

SEND = """
import json,os,re,stat,sys
directory=os.open(sys.argv[1],os.O_DIRECTORY|os.O_NOFOLLOW)
requests=json.load(sys.stdin)
print(sys.argv[2],flush=True)
for name,size in requests:
    if not re.fullmatch('[0-9a-f]{64}|pack-[0-9]+',name): raise ValueError("invalid block")
    fd=os.open(name,os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW,dir_fd=directory)
    with os.fdopen(fd,'rb') as f:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_size!=size: raise ValueError("changed block")
        data=f.read(size)
        if len(data)!=size: raise ValueError("short block")
        sys.stdout.buffer.write(data)
"""


@contextmanager
def reader(manager, worker, row, route, remote, requests):
    member = row["compute"]
    local(manager, worker, row)
    token = issue(member, "export") if route == "portal" else None
    if token:
        manager._store(worker, row)
    try:
        marker = secrets.token_hex(16)
        with compute_session.ticket(token):
            argv, env = compute_session.ssh_invocation(
                manager, worker, row, route, ["python3", "-IB", "-c", SEND, remote, marker]
            )
        with ssh_family.open_ssh(
            argv, env=compute_keys.own_pipes(env), stdin=subprocess.PIPE, stdout=subprocess.PIPE
        ) as proc:
            try:
                with progress_deadline([proc], operation="Save") as progress:
                    proc.stdin.write(json.dumps(list(requests.items())).encode())
                    proc.stdin.close()
                    # Ignore a bounded login banner before the binary response.
                    for _ in range(64):
                        line = proc.stdout.readline(4096)
                        if line == marker.encode() + b"\n":
                            break
                        if not line:
                            raise ConnectionError("Save stream could not start.")
                    else:
                        raise ValueError("Invalid save stream header.")

                    def read(size):
                        data = bytearray()
                        while len(data) < size:
                            piece = proc.stdout.read1(size - len(data))
                            require(piece, "Incomplete save stream. Repeat the save to continue.")
                            data.extend(piece)
                            progress()
                        return data

                    yield read
                    require(not proc.stdout.read(1) and proc.wait() == 0, "Incomplete save stream.")
            finally:
                if proc.poll() is None:
                    ssh_family.stop(proc)
    finally:
        if token:
            local(manager, worker, row)
            withdraw(member, "export")
            manager._store(worker, row)
