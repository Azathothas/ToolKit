import io
import subprocess
import tarfile
from pathlib import Path

import pytest
from test_bake_filesystem import linux_command

from dot_bridge.cloud_worker_env import SOURCE_DIR


def test_unprivileged_sshd_key_and_host_isolation():
    prefix = linux_command()
    isolate = ["unshare", "--mount", "--propagation", "private", "--net", "--pid", "--fork", "--mount-proc"]
    if subprocess.run([*prefix, *isolate, "true"], capture_output=True).returncode:
        pytest.skip("Local Linux namespace unavailable")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name in ("lease-sshd.conf", "lease-sshd.py"):
            archive.add(SOURCE_DIR / name, arcname=name)
        archive.add(Path(__file__).parent / "fixtures/lease_ssh_check.py", arcname="check.py")
    script = """import os,sys,tarfile,tempfile,subprocess
with tempfile.TemporaryDirectory() as tmp:
    os.chmod(tmp,0o755)
    with tarfile.open(fileobj=sys.stdin.buffer,mode='r|') as tar:
        tar.extractall(tmp,filter='data')
    sys.exit(subprocess.call([*sys.argv[1:],sys.executable,'-IB',tmp+'/check.py',tmp]))"""
    proc = subprocess.run(
        [*prefix, "python3", "-IB", "-c", script, *isolate],
        input=buffer.getvalue(),
        capture_output=True,
        timeout=90,
    )
    assert proc.returncode == 0, (proc.stdout + proc.stderr).decode(errors="replace")
