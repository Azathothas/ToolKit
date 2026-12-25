import hashlib
import io
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest
import websockets
from test_bake_filesystem import linux_command

from dot_bridge.cloud_worker_env import SOURCE_DIR


def test_unprivileged_sshd_key_and_host_isolation(tmp_path):
    prefix = linux_command()
    isolate = ["unshare", "--mount", "--propagation", "private", "--net", "--pid", "--fork", "--mount-proc"]
    if subprocess.run([*prefix, *isolate, "true"], capture_output=True).returncode:
        pytest.skip("Local Linux namespace unavailable")
    go = shutil.which("go")
    if not go:
        pytest.skip("Go is required for the baked Linux relay fixture.")
    binary = tmp_path / "dbrelay"
    env = dict(
        os.environ,
        GOOS="linux",
        GOARCH="amd64",
        GOAMD64="v1",
        CGO_ENABLED="0",
        GOTOOLCHAIN="go1.27.5",
        GOFLAGS="",
        GOEXPERIMENT="",
    )
    subprocess.run(
        [
            go,
            "build",
            "-mod=readonly",
            "-trimpath",
            "-buildvcs=false",
            "-ldflags=-s -w -buildid=",
            "-o",
            str(binary),
            ".",
        ],
        cwd=SOURCE_DIR / "relay",
        env=env,
        check=True,
    )
    pin = (SOURCE_DIR / "relay/dbrelay.sha256").read_text().split()[0].removeprefix("PINNED_SHA256=")
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == pin
    binary.chmod(0o755)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name in ("lease-sshd.conf", "lease-sshd.py"):
            archive.add(SOURCE_DIR / name, arcname=name)
        archive.add(Path(__file__).parent / "fixtures/lease_ssh_check.py", arcname="check.py")
        archive.add(Path(__file__).parent / "fixtures/lease_portal_proxy.py", arcname="proxy.py")
        archive.add(binary, arcname="dbrelay")
        package = Path(websockets.__file__).parent
        for source in package.rglob("*.py"):
            archive.add(source, arcname="websockets/" + source.relative_to(package).as_posix())
    script = """import os,sys,tarfile,tempfile,subprocess
with tempfile.TemporaryDirectory() as tmp:
    os.chmod(tmp,0o755)
    with tarfile.open(fileobj=sys.stdin.buffer,mode='r|') as tar:
        tar.extractall(tmp,filter='data')
    os.chmod(tmp+'/dbrelay',0o755)
    sys.exit(subprocess.call([*sys.argv[1:],sys.executable,'-IB',tmp+'/check.py',tmp]))"""
    proc = subprocess.run(
        [*prefix, "python3", "-IB", "-c", script, *isolate],
        input=buffer.getvalue(),
        capture_output=True,
        timeout=90,
    )
    assert proc.returncode == 0, (proc.stdout + proc.stderr).decode(errors="replace")
