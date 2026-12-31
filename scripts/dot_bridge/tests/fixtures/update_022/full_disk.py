# SPDX-License-Identifier: 0BSD
"""Fill only the private tmpfs containing the selection journal, then free space and retry."""

import errno
import json
import os
import subprocess
import sys
from pathlib import Path

versions, cli, tag = sys.argv[1:]


def run(*args, status=0):
    p = subprocess.run([cli, *args, "--json"], capture_output=True, timeout=90)
    assert p.returncode == status, p.returncode
    return json.loads(p.stdout)


filler = Path(versions, ".ballast")
space = os.statvfs(versions)
assert space.f_blocks * space.f_frsize <= 1024**2 and os.path.ismount(versions)
before = run("gateway", "share", "list")
with filler.open("xb") as stream:
    block = bytes(4096)
    try:
        while True:
            os.write(stream.fileno(), block)
    except OSError as exc:
        assert exc.errno == errno.ENOSPC
    full = run("update", "--to", tag, status=1)
    assert os.strerror(errno.ENOSPC) in full["error"] and full["retry"]
    assert run("version")["version"] == "0.2.2"
    assert run("gateway", "share", "list") == before
filler.unlink()
assert run("update", "--to", tag)["path_version"] == run("version")["version"] == "0.2.3"
assert run("gateway", "share", "list") == before
