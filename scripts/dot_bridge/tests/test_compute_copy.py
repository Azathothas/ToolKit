# SPDX-License-Identifier: 0BSD
import contextlib
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from linked_venv import linked_venv
from ports import free_port

from dot_bridge import cli, compute_copy as copy, msys_paths
from dot_bridge.cli import _build_parser
from dot_bridge.copy_files import PIECE


def test_copy_parser():
    args = _build_parser().parse_args(["compute", "copy", "dev:/file", "./file"])
    assert (args.source, args.destination, args.streams, args.via) == ("dev:/file", "./file", None, None)


@contextlib.contextmanager
def relay(delay=0, stall=0):
    script = Path(__file__).parent / "fixtures/copy_relay.py"
    proc = subprocess.Popen([sys.executable, script, str(delay), str(stall)], stdout=subprocess.PIPE)
    try:
        port = int(proc.stdout.readline())
        url = f"ws://127.0.0.1:{port}/v1/"
        yield (
            proc,
            {
                "urls": {"container": url + "c/copy", "client": url + "p/copy"},
                "container_token": "c",
                "client_token": "p",
            },
        )
    finally:
        proc.kill()
        proc.wait()
        proc.stdout.close()


def boot():
    """The remote start. Windows has no /proc, so there the same bytes run from a file with a name."""
    if os.name != "nt":
        return copy.BOOT
    lines = [line for line in copy.BOOT.splitlines() if not line.startswith("if not os.path.isdir")]
    program = "\n".join(lines).replace("f=tempfile.TemporaryFile()", "f=tempfile.NamedTemporaryFile(delete=False)")
    return program.replace("'/proc/self/fd/'+str(f.fileno())", "f.name")


def written(path):
    """Bytes of random content that arrived. Windows does not report the blocks of a file."""
    if os.name != "nt":
        return path.stat().st_blocks * 512
    with path.open("rb") as file:
        return sum(PIECE for data in iter(lambda: file.read(PIECE), b"") if any(data[:64]))


def run_pair(src, dst, grant, streams=4, kinds=("lease", "ssh")):
    ends = [copy.Endpoint(k, str(p)) for k, p in zip(kinds, (src, dst))]
    # Execute the bytes a remote SSH session receives. Isolated Python has no bridge installed via PYTHONPATH.
    argv = [sys.executable, "-IB", "-c", boot()]
    return copy.transfer(ends, [argv, argv], None, grant, streams)


@pytest.fixture
def folders(tmp_path, monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    src, dst = tmp_path / "from", tmp_path / "to"
    src.mkdir()
    dst.mkdir()
    return src, dst


@pytest.mark.parametrize("kinds", [("lease", "ssh"), ("ssh", "lease"), ("lease", "lease")])
def test_remote_tree(folders, kinds):
    src, dst = folders
    (src / "empty").touch()
    (src / "sub dir").mkdir()
    odd = Path("sub dir", "two words and a line" if os.name == "nt" else "two words\nand a line")
    (src / odd).write_bytes(os.urandom(3 * PIECE + 21))
    with relay() as (_, grant):
        result = run_pair(src, dst, grant, kinds=kinds)
    assert result["source_path"] == str(src) and result["destination_path"] == str(dst)
    assert result["bytes"] == result["sent"] == (src / odd).stat().st_size
    assert (dst / odd).read_bytes() == (src / odd).read_bytes()
    assert sorted(f.relative_to(dst) for f in dst.rglob("*")) == sorted(f.relative_to(src) for f in src.rglob("*"))


@pytest.mark.parametrize("name", ["note.txt", "tool.exe", "run.cmd"])
def test_an_untouched_file_looks_the_same_by_path_and_when_open(tmp_path, name):
    from dot_bridge import copy_files

    path = tmp_path / name
    path.write_bytes(b"one")
    time.sleep(0.05)
    with path.open("ab") as file:
        file.write(b"two")
    before = copy_files.stamp(path.lstat())
    with path.open("rb") as file:
        assert copy_files.stamp(os.fstat(file.fileno())) == before
    with path.open("ab") as file:
        file.write(b"three")
    assert copy_files.stamp(path.lstat()) != before


def test_large_sparse(folders):
    a, b = (path / "sparse" for path in folders)
    size = 64 << 20 if os.name == "nt" else 3 << 30  # NTFS fills the gap with zeros.
    with a.open("wb") as file:
        file.seek(size - 1)
        file.write(b"!")
    with relay() as (_, grant):
        result = run_pair(a, b, grant)
    assert result["bytes"] == size and result["sent"] == PIECE
    assert b.stat().st_size == size and (os.name == "nt" or b.stat().st_blocks * 512 < 4 * PIECE)
    with b.open("rb") as file:
        file.seek(size - 2)
        assert file.read() == b"\0!"
    with a.open("rb") as source, b.open("rb") as target:
        assert hashlib.file_digest(source, "sha256").digest() == hashlib.file_digest(target, "sha256").digest()


@pytest.mark.skipif(Path("/proc/self/fd").is_dir(), reason="needs a computer without /proc")
def test_other_computer_without_proc_says_what_to_use():
    result = subprocess.run([sys.executable, "-IB", "-c", copy.BOOT], input=b"0\n", capture_output=True)
    assert result.returncode == 1 and b"needs Linux on the other computer. Use scp" in result.stderr


@pytest.mark.parametrize("change", [False, True])
def test_interrupted_or_changed(folders, change):
    a, b = (path / "large" for path in folders)
    a.write_bytes(os.urandom(20 * PIECE))
    b.write_bytes(b"old")
    with relay(0.015) as (server, grant), ThreadPoolExecutor(1) as pool:
        attempt = pool.submit(run_pair, a, b, grant, 2)
        until = time.monotonic() + 30
        while time.monotonic() < until:
            parts = list(b.parent.glob(".dot-bridge-copy-*/data"))
            if parts and written(parts[0]) >= 4 * PIECE:
                break
            if attempt.done():
                attempt.result()
            time.sleep(0.01)
        else:
            pytest.fail("no partial transfer")
        if change:
            with a.open("r+b") as file:
                file.write(b"changed")
        else:
            server.kill()
        with pytest.raises(OSError):
            attempt.result(timeout=30)
    assert b.read_bytes() == b"old"
    with relay() as (_, grant):
        second = run_pair(a, b, grant)
    assert 0 < second["sent"] < a.stat().st_size
    with a.open("rb") as src, b.open("rb") as dst:
        assert hashlib.file_digest(src, "sha256").digest() == hashlib.file_digest(dst, "sha256").digest()
    assert list(b.parent.iterdir()) == [b]


@pytest.fixture
def ssh_config(tmp_path):
    if not Path("/usr/sbin/sshd").is_file():
        pytest.skip("needs OpenSSH server")
    for key in ("host", "client"):
        subprocess.run(["ssh-keygen", "-qt", "ed25519", "-C", "", "-N", "", "-f", tmp_path / key], check=True)
    port = free_port()
    cfg = tmp_path / "sshd"
    cfg.write_text(
        f"ListenAddress 127.0.0.1\nPort {port}\nHostKey {tmp_path}/host\nAuthorizedKeysFile {tmp_path}/client.pub\nStrictModes no\nPidFile none\nPasswordAuthentication no\n"
    )
    (tmp_path / "known").write_text("copy-test " + (tmp_path / "host.pub").read_text())
    ssh = tmp_path / "ssh"
    ssh.write_text(
        f"Host copy-test copy-test.dbr\n HostName 127.0.0.1\n Port {port}\n HostKeyAlias copy-test\n IdentityFile {tmp_path}/client\n UserKnownHostsFile {tmp_path}/known\n BatchMode yes\n IdentitiesOnly yes\n StrictHostKeyChecking yes\n"
    )
    daemon = subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", cfg])
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.05)
        yield ["ssh", "-F", str(ssh)]
    finally:
        daemon.terminate()
        daemon.wait()


@pytest.mark.parametrize("pull", [False, True])
def test_pc_ssh(folders, ssh_config, pull, monkeypatch, capsys):
    src, dst = (p / "a file\nwith lines" for p in folders)
    src.write_bytes(os.urandom(4 * PIECE + 11))
    conf = Path(ssh_config[-1]).read_text()
    monkeypatch.setattr(copy.compute_session, "ssh_config", lambda home: conf)
    operands = [f"copy-test.dbr:{src}", str(dst)] if pull else [str(src), f"copy-test.dbr:{dst}"]
    code = cli.main(["--codex-home", str(src.parent), "compute", "copy", "--streams", "4", "--json", *operands])
    assert code == 0
    out, err = capsys.readouterr()
    result = json.loads(out)
    assert "MB/s" in err
    # After a break the copy goes on with what is there, so the last attempt can have less to send.
    assert result["bytes"] == src.stat().st_size >= result["sent"]
    assert src.read_bytes() == dst.read_bytes()


def test_endpoint_paths():
    remote = "ssh://alias:2345/space here\nand%0Amore"
    assert copy.endpoint(remote) == copy.Endpoint("ssh", "/space here\nand\nmore", "alias", 2345)
    assert copy.endpoint("dev:/space here\nand more").path == "/space here\nand more"
    assert copy.endpoint("4v4g4d-draft-00000000000000000:/x").kind == "lease"
    argv = ["compute", "copy", remote, "/c/folder/out"]
    assert msys_paths.convert_argv(argv, _build_parser()) == [*argv[:-1], r"C:\folder\out"]


def test_checksum_mismatch_preserves_old_file(folders):
    from dot_bridge import copy_files

    class Corrupt:
        def send(self, data):
            pass

        def recv(self):
            return hashlib.sha256(b"right").digest() + b"wrong"

    dst = folders[1] / "out"
    dst.write_bytes(b"original")
    with pytest.raises(OSError, match="SHA-256"):
        copy_files.receive([Corrupt()], dst, {"entries": [([], 5)]}, lambda event: None)
    assert dst.read_bytes() == b"original"


def test_cli_reconnects_after_a_relay_cut(folders, ssh_config, monkeypatch, capsys):
    from urllib.parse import quote
    import threading
    import shutil

    src, dst = (folder / "bulk file\n" for folder in folders)
    src.write_bytes(os.urandom(16 * PIECE))
    cfg = Path(ssh_config[-1])
    monkeypatch.setattr(copy.compute_session, "ssh_config", lambda home: cfg.read_text())
    # Give stock SSH the test's outside-host config where the command would
    # normally read the user's. Lease connections already have their own -F.
    ssh = cfg.with_name("ssh-test")
    ssh.write_text(
        f"#!{sys.executable}\nimport sys, os\n"
        f"options = [] if '-F' in sys.argv else ['-F',{str(cfg)!r}]\n"
        f"os.execv({shutil.which('ssh')!r}, ['ssh', *options, *sys.argv[1:]])\n"
    )
    ssh.chmod(0o700)
    monkeypatch.setattr(copy.compute_keys, "binary", lambda _: str(ssh))
    calls = []

    @contextlib.contextmanager
    def minted(streams):
        calls.append(streams)
        with relay(0.02) as (proc, grant):

            def cut():
                while proc.poll() is None:
                    part = next(dst.parent.glob(".dot-bridge-copy-*/data"), None)
                    if part and part.stat().st_blocks * 512 >= 2 * PIECE:
                        proc.kill()
                        return
                    time.sleep(0.01)

            if len(calls) == 1:
                threading.Thread(target=cut, daemon=True).start()
            yield grant

    monkeypatch.setattr(copy, "pairing", minted)
    code = cli.main(
        [
            "--codex-home",
            str(src.parent),
            "compute",
            "copy",
            "--streams",
            "2",
            "--via",
            "rendezvous",
            "--json",
            f"copy-test.dbr:{src}",
            "ssh://copy-test" + quote(str(dst)),
        ]
    )
    out, err = capsys.readouterr()
    assert code == 0, err
    assert calls == [2, 2] and json.loads(out)["sent"] < src.stat().st_size
    assert src.read_bytes() == dst.read_bytes() and list(dst.parent.iterdir()) == [dst]


def test_mint_is_scoped_and_revoked_after_failure(monkeypatch):
    from unittest.mock import Mock

    lease = "a" * 32 + ".b." + "c" * 32
    origin = "https://relay.invalid"
    monkeypatch.setattr(copy.rdvlib, "base_url", lambda: origin)
    mint = Mock(return_value=dict(lease=lease, client_token="p", container_token="c"))
    revoke = Mock(return_value=(200, None))
    monkeypatch.setattr(copy.rdvlib, "mint", mint)
    monkeypatch.setattr(copy.rdvlib, "revoke", revoke)
    with pytest.raises(OSError, match="interrupted"), copy.pairing(16) as result:
        assert result["urls"]["client"] == "wss://relay.invalid/v1/p/" + lease
        raise OSError("interrupted")
    mint.assert_called_once_with(origin=origin, ttl_s=3600, max_clients=16, max_legs=16)
    revoke.assert_called_once_with(lease, "p", origin=origin)


def test_source_directory_changes_after_inventory(folders, monkeypatch):
    source, target = folders
    (source / "first").write_bytes(b"first")
    send = copy.send

    def add_file(process, value):
        if "manifest" in value:
            (source / "late").touch()
        send(process, value)

    monkeypatch.setattr(copy, "send", add_file)
    with relay() as (_, grant), pytest.raises(OSError):
        run_pair(source, target, grant)


@pytest.mark.skipif(os.name == "nt", reason="POSIX special files")
def test_existing_destination_fifo(folders):
    import stat

    source, target = (folder / "item" for folder in folders)
    source.write_bytes(b"data")
    os.mkfifo(target)
    with relay() as (_, grant), pytest.raises(copy.TransferError, match="Expected a regular file at the destination"):
        run_pair(source, target, grant)
    assert stat.S_ISFIFO(target.lstat().st_mode)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_resumed_file_is_published_privately(folders):
    from dot_bridge import copy_files

    source, target = (folder / "file" for folder in folders)
    source.write_bytes(b"finished")
    with pytest.raises(InterruptedError), copy_files.staging(target) as partial:
        partial.write(b"part")
        raise InterruptedError()
    next(target.parent.glob(".dot-bridge-copy-*/data")).chmod(0o644)
    with relay() as (_, grant):
        run_pair(source, target, grant)
    assert target.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("store", [{}, {"base_url": "https://relay.invalid"}])
def test_copy_without_operator_credentials(tmp_path, monkeypatch, capsys, store):
    monkeypatch.setattr(copy.rdvlib, "load_store", lambda: store)
    code = cli.main(
        ["--codex-home", str(tmp_path), "compute", "copy", "--via", "rendezvous", "first.dbr:/data", "second.dbr:/data"]
    )
    assert code != 0
    message = capsys.readouterr().err
    assert "operator store" in message and "local path" in message


def test_silent_helper_times_out(folders, monkeypatch):
    # The stand-in's own exit also bounds this test on versions without a deadline.
    monkeypatch.setattr(copy, "IDLE_TIMEOUT", 0.4, raising=False)
    ends = [copy.Endpoint(kind, str(path)) for kind, path in zip(("lease", "local"), folders)]
    sleepy = [sys.executable, "-c", "import time; time.sleep(4)"]
    with pytest.raises(TimeoutError, match="progress"):
        copy.transfer(ends, [sleepy, sleepy], None, None, 1)


def test_copy_keeps_existing_empty_directory(folders):
    source, destination = folders
    source = source / "note"
    source.write_bytes(b"contents")
    tag = hashlib.sha256(os.fsencode(source.name)).hexdigest()[:32]
    existing = destination / (".dot-bridge-copy-" + tag)
    existing.mkdir(mode=0o700)
    with relay() as (_, grant):
        run_pair(source, destination, grant)
    assert existing.is_dir() and list(existing.iterdir()) == []
    assert (destination / source.name).read_bytes() == source.read_bytes()


def test_distinct_names_on_case_insensitive_destination(folders, monkeypatch):
    from dot_bridge import copy_files

    root = folders[1]
    # Model the lookup behavior of a case-insensitive volume using ordinary files.
    lookup = copy_files.child
    monkeypatch.setattr(copy_files, "child", lambda parent, parts: lookup(parent, [p.lower() for p in parts]))

    class Pieces:
        def send(self, request):
            if request:
                self.requests = copy_files.REQUEST.iter_unpack(request)

        def recv(self):
            packed = bytearray()
            for index, _, _ in self.requests:
                data = bytes([index])
                packed.extend(copy_files.LENGTH.pack(33) + hashlib.sha256(data).digest() + data)
            return packed

    rows = [([], None), (["x"], 1), (["X"], 1)]
    with pytest.raises(OSError, match="same destination"):
        copy_files.receive([Pieces()], root, {"entries": rows}, lambda event: None)
    assert (root / "x").read_bytes() == b"\x01"


def test_destination_edited_during_copy(tmp_path):
    from dot_bridge import copy_files

    target = tmp_path / "output"
    target.write_bytes(b"prior content")
    with pytest.raises(OSError, match="Destination changed"), copy_files.staging(target) as partial:
        partial.write(b"source content")
        target.write_bytes(b"new local edit")
    assert target.read_bytes() == b"new local edit"


def test_empty_tree_entries_report_progress(tmp_path, monkeypatch):
    from dot_bridge import copy_files

    class Verify:
        def send(self, request):
            pass

        def recv(self):
            return b"verified"

    ticks = iter(range(100))
    monkeypatch.setattr(copy_files.time, "monotonic", lambda: next(ticks))
    events = []
    copy_files.receive([Verify()], tmp_path, {"entries": [([], None), (["empty"], 0)]}, events.append)
    assert len(events) >= 2


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
def test_new_destination_directory_keeps_source_permissions(folders):
    source, parent = folders
    (source / "private").mkdir(mode=0o700)
    target = parent / "new"
    before = os.umask(0o022)
    try:
        with relay() as (_, grant):
            run_pair(source, target, grant)
    finally:
        os.umask(before)
    for folder in (target, target / "private"):
        assert folder.stat().st_mode == (source / folder.relative_to(target)).stat().st_mode


def test_junction_metadata_is_rejected_before_directory_walk(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import copy_files

    # The Windows stat result for a directory junction has the directory mode
    # and a mount-point reparse tag, including on Python 3.11.
    before = tmp_path.stat()
    info = SimpleNamespace(**{name: getattr(before, name) for name in dir(before) if name.startswith("st_")})
    info.st_reparse_tag = 0xA0000003
    monkeypatch.setattr(Path, "lstat", lambda self: info)
    with pytest.raises(ValueError):
        copy_files.inventory(tmp_path)
    monkeypatch.setattr(copy_files.Directory, "existing", lambda self, name: info)
    with pytest.raises(OSError, match="junction"):
        copy_files.receive([None], tmp_path, {"entries": [([], None)]}, lambda event: None)


@pytest.mark.parametrize(
    ("endpoint", "hint"),
    [
        ("ssh://outside:0/output", "between 1 and 65535"),
        ("ssh://outside:65536/output", "between 1 and 65535"),
        ("ssh://[outside/output", "ssh://"),
        ("ssh://-outside/output", "host"),
    ],
)
def test_invalid_ssh_endpoint_explains_the_accepted_form(endpoint, hint):
    from dot_bridge.errors import ValidationError

    with pytest.raises(ValidationError, match=hint):
        copy.endpoint(endpoint)


def test_final_byte_count_without_publication_is_a_failure(folders):
    source, destination = folders
    ends = [copy.Endpoint("lease", str(source)), copy.Endpoint("local", str(destination))]
    setup = "import sys; b=sys.stdin.buffer; "
    exchange = "b.readline(); print('{}', flush=True); b.readline(); "
    sender = setup + "b.read(int(b.readline())); " + exchange
    receiver = setup + exchange + """print('{"bytes":1,"total":1,"sent":1,"rate":1}', flush=True)"""
    commands = [[sys.executable, "-c", script] for script in (sender, receiver)]
    with pytest.raises(copy.TransferError, match="confirm publication"):
        copy.transfer(ends, commands, None, None, 1)


@pytest.mark.parametrize("code", [0, 75, 1])
def test_a_connection_that_breaks_after_the_publication_fails_nothing(folders, code):
    """The receiver has everything, and only the last frame to the source was lost (75). A refusal (1) still counts."""
    source, destination = folders
    ends = [copy.Endpoint("lease", str(source)), copy.Endpoint("local", str(destination))]
    setup = "import sys; b=sys.stdin.buffer; "
    exchange = "b.readline(); print('{}', flush=True); b.readline(); "
    sender = setup + "b.read(int(b.readline())); " + exchange + f"sys.exit({code})"
    done = '{"bytes":1,"total":1,"sent":1,"rate":1,"published":true}'
    commands = [
        [sys.executable, "-c", script] for script in (sender, setup + exchange + f"print({done!r}, flush=True)")
    ]
    if code == 1:
        with pytest.raises(OSError):
            copy.transfer(ends, commands, None, None, 1)
    else:
        assert copy.transfer(ends, commands, None, None, 1)["bytes"] == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX file size limit")
def test_short_marker_write_can_be_retried(tmp_path):
    from dot_bridge import copy_files

    target = tmp_path / "out"
    program = """
import resource, signal, sys
from pathlib import Path
from dot_bridge.copy_files import staging
resource.setrlimit(resource.RLIMIT_FSIZE, (3, 3))
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
try:
    with staging(Path(sys.argv[1])):
        pass
except OSError:
    sys.exit(75)
"""
    assert subprocess.run([sys.executable, "-I", "-c", program, target]).returncode == 75
    with copy_files.staging(target) as stream:
        stream.write(b"finished")
    assert target.read_bytes() == b"finished"


@pytest.mark.parametrize("published", [True, False])
def test_cleanup_error_preserves_transfer_outcome(monkeypatch, capsys, published):
    grant = dict(lease="a" * 32 + ".b." + "c" * 32, client_token="p", container_token="c")
    monkeypatch.setattr(copy.rdvlib, "base_url", lambda: "https://relay.invalid")
    monkeypatch.setattr(copy.rdvlib, "mint", lambda **params: grant)
    monkeypatch.setattr(copy.rdvlib, "revoke", lambda *args, **kwargs: (503, "unavailable"))
    reason = "published" if published else "source changed"
    with pytest.raises(OSError, match=reason), copy.pairing(1):
        if not published:
            raise OSError("source changed")
    if not published:
        assert "revoke" in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="POSIX descriptor-relative rename")
def test_parent_replaced_with_link_at_publication(tmp_path, monkeypatch):
    from dot_bridge import copy_files

    root = tmp_path / "destination"
    parent = root / "parent"
    parent.mkdir(parents=True)
    moved = root / "moved"
    other = tmp_path / "other"
    other.mkdir()
    replace = os.replace

    def swap_then_replace(src, dst, **kwargs):
        assert os.path.samestat(os.fstat(kwargs["dst_dir_fd"]), parent.stat())
        assert os.path.samestat(os.fstat(kwargs["src_dir_fd"]), next(parent.glob(".dot-bridge-copy-*")).stat())
        assert src == "data" and dst == "output"
        parent.rename(moved)
        parent.symlink_to(other, target_is_directory=True)
        replace(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", swap_then_replace)

    class Pieces:
        def send(self, request):
            if request:
                _, self.offset, _ = copy_files.REQUEST.unpack(request)

        def recv(self):
            if self.offset == copy_files.VERIFY:
                return b"verified"
            return hashlib.sha256(b"verified").digest() + b"verified"

    events = []
    rows = [([], None), (["parent"], None), (["parent", "output"], 8)]
    with pytest.raises(OSError):
        copy_files.receive([Pieces()], root, {"entries": rows}, events.append)
    assert not any(event.get("published") for event in events)
    assert list(other.iterdir()) == []
    assert list(moved.iterdir()) == [moved / "output"]
    assert (moved / "output").read_bytes() == b"verified"


def test_destination_parent_link_is_refused(tmp_path):
    from dot_bridge import copy_files

    folder = tmp_path / "folder"
    folder.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(folder, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")
    with pytest.raises(OSError), copy_files.staging(link / "file"):
        pass
    assert list(folder.iterdir()) == []


@pytest.mark.skipif(os.name != "nt", reason="native NTFS directory and file handles")
def test_windows_publication_holds_parent_and_checks_handle(tmp_path, monkeypatch):
    from dot_bridge import copy_files, copy_windows

    parent = tmp_path / "parent"
    parent.mkdir()
    target = parent / "output"
    target.write_bytes(b"old")
    checks = []
    check_path = copy_windows.check_path

    def record(fd, path):
        check_path(fd, path)
        checks.append((fd, path))

    monkeypatch.setattr(copy_windows, "check_path", record)
    with copy_files.staging(target) as partial:
        fd = partial.fileno()
        data = next(parent.glob(".dot-bridge-copy-*/data"))
        with pytest.raises(PermissionError):
            parent.rename(tmp_path / "moved")
        checks.clear()
        partial.write(b"verified")
    assert checks == [(fd, data), (fd, target)]
    assert target.read_bytes() == b"verified"
    assert list(parent.iterdir()) == [target]


@pytest.mark.skipif(os.name != "nt", reason="native NTFS junction")
def test_windows_junction_parent_is_refused(tmp_path):
    import _winapi
    from dot_bridge import copy_files

    other = tmp_path / "other"
    other.mkdir()
    link = tmp_path / "junction"
    _winapi.CreateJunction(str(other), str(link))
    with pytest.raises(OSError), copy_files.staging(link / "output"):
        pass
    assert list(other.iterdir()) == []


@pytest.mark.skipif(os.name != "nt", reason="native Windows handle verification")
@pytest.mark.parametrize("after_rename", [False, True])
def test_windows_handle_check_failure_withholds_receipt(tmp_path, monkeypatch, after_rename):
    from dot_bridge import copy_files, copy_windows

    target = tmp_path / "output"
    target.write_bytes(b"old")
    events = []
    check_path = copy_windows.check_path
    verified = False

    class Verify:
        def send(self, request):
            pass

        def recv(self):
            nonlocal verified
            verified = True
            return b"verified"

    def reject(fd, path):
        check_path(fd, path)
        if verified and path.name == ("output" if after_rename else "data"):
            raise OSError("Unexpected destination handle path")

    monkeypatch.setattr(copy_windows, "check_path", reject)
    with pytest.raises(OSError, match="handle path"):
        copy_files.receive([Verify()], target, {"entries": [([], 0)]}, events.append)
    assert not any(event.get("published") for event in events)
    assert target.read_bytes() == (b"" if after_rename else b"old")


@pytest.mark.skipif(os.name == "nt", reason="outside Linux helper")
def test_bundled_receiver_refuses_linked_destination_parent(folders):
    source, parent = folders
    item = source / "item"
    item.write_bytes(b"verified")
    other = parent / "other"
    other.mkdir()
    link = parent / "redirect"
    link.symlink_to(other, target_is_directory=True)
    with relay() as (_, grant), pytest.raises(OSError):
        run_pair(item, link / "output", grant)
    assert list(other.iterdir()) == []


@pytest.fixture
def many(tmp_path, monkeypatch, capsys):
    """`compute copy` with stand-ins for the routes and for each transfer. `fate` says what happens to a path."""
    from types import SimpleNamespace

    this = SimpleNamespace(fate={}, ran=[], most=0, now=0)

    @contextlib.contextmanager
    def routes(manager):
        yield (lambda end: [end.kind, end.path]), ["forward"]

    def transfer(ends, commands, forward, grant, streams, show, stop=None):
        path = ends[1].path
        this.ran.append(path)
        this.now += 1
        this.most = max(this.most, this.now)
        time.sleep(0.05)
        this.now -= 1
        fate = this.fate.get(path)
        if fate == "breaks":
            raise copy.TransferError("cut", [75, 75])
        if fate:
            raise OSError(fate)
        show({"bytes": 5, "total": 5, "rate": 1})
        return {"bytes": 5, "total": 5, "sent": 5, "rate": 1}

    monkeypatch.setattr(copy, "routes", routes)
    monkeypatch.setattr(copy, "transfer", transfer)
    monkeypatch.setattr(copy, "pairing", lambda streams: contextlib.nullcontext({}))
    monkeypatch.setattr(copy, "time", SimpleNamespace(sleep=lambda seconds: None, monotonic=time.monotonic))

    def run(*words):
        args = _build_parser().parse_args(["compute", "copy", *words])
        report, code = copy.command(None, args)
        return report, code, capsys.readouterr().err

    this.run = run
    return this


def test_one_source_goes_to_many_places_and_only_so_many_at_once(many):
    places = [f"m{n}:/data" for n in range(9)]
    report, code, err = many.run("./src", places[0], *(w for p in places[1:] for w in ("--to", p)), "--json")
    assert code == 0 and [r["destination"] for r in report["receivers"]] == places
    assert all(r["exit_code"] == 0 and r["bytes"] == 5 for r in report["receivers"])
    assert len(many.ran) == 9 and 1 < many.most <= copy.SIDE_BY_SIDE
    assert err.count("complete.") == 9 and "0 to go" in err


def test_one_that_fails_stops_nobody_and_the_command_for_the_rest_is_named(many):
    many.fate = {"/full": "No space left on device", "/cut": "breaks"}
    report, code, err = many.run("lease:/a b", "one:/ok", "--to", "two:/full", "--to", "three:/cut", "--to", "four:/ok")
    assert (report, code) == (None, 1) and many.ran.count("/cut") == 3 and many.ran.count("/ok") == 2
    assert "two:/full: FAILED: No space left" in err and "2 of 4 are complete" in err
    last = err.strip().splitlines()[-1]
    assert last.endswith(
        copy.command_text(["dot_bridge", "compute", "copy", "lease:/a b", "two:/full", "--to", "three:/cut"])
    )
    many.fate = {"/cut": "breaks"}
    assert many.run("lease:/a", "one:/ok", "--to", "three:/cut")[1] == 75  # Only broken connections: a repeat can help.


def test_a_receiver_validation_error_keeps_the_other_receipts(many, monkeypatch):
    from dot_bridge.errors import ValidationError

    @contextlib.contextmanager
    def pairing(streams):
        raise ValidationError("Configure an HTTPS rendezvous origin.")
        yield

    monkeypatch.setattr(copy, "pairing", pairing)
    report, code, err = many.run(
        "dev:/file", "./local", "--to", "second:/file", "--json", "--profile", "work", "--via", "rendezvous"
    )
    assert code == 1 and [r["exit_code"] for r in report["receivers"]] == [0, 1]
    assert "--profile work" in err and "HTTPS" in err


def test_a_place_is_named_once_and_one_end_is_a_lease(many):
    from dot_bridge.errors import ValidationError

    for words in (("one:/x", "two:/y", "--to", "two:/y"), ("./x", "one:/y", "--to", "./z")):
        with pytest.raises(ValidationError):
            many.run(*words)
    assert not many.ran


def test_nul_in_copy_url_reports_the_path_problem(many):
    from dot_bridge.errors import ValidationError

    with pytest.raises(ValidationError, match="NUL"):
        many.run("dev:/src", "ssh://host/a%00b")
    assert not many.ran
    assert many.run("dev:/src", "ssh://host/ab")[1] == 0


def test_ctrl_c_ends_all_copies_and_starts_none_again(many, monkeypatch):
    import _thread

    began = []

    def transfer(ends, commands, forward, grant, streams, show, stop=None):
        began.append(ends[1].path)
        if len(began) == 4:
            _thread.interrupt_main()
        if ends[1].path == "/0":  # Ctrl-C reaches the connection too. That must not count as a break.
            time.sleep(1)
            raise copy.TransferError("cut", [255, 255])
        for _ in range(200):
            time.sleep(0.05)
            show({"bytes": 1, "total": 5, "rate": 1})

    monkeypatch.setattr(copy, "transfer", transfer)
    start = time.monotonic()
    report, code, err = many.run("./src", "one:/0", *(w for n in range(1, 9) for w in ("--to", f"two:/{n}")))
    assert (report, code) == (None, 130) and time.monotonic() - start < 6
    assert sorted(began) == ["/0", "/1", "/2", "/3"]


def test_ctrl_c_has_the_code_of_that_in_json(many, monkeypatch):
    import _thread

    def transfer(ends, commands, forward, grant, streams, show, stop=None):
        _thread.interrupt_main()
        assert stop.wait(60)
        show({"bytes": 1, "total": 5, "rate": 1})

    monkeypatch.setattr(copy, "transfer", transfer)
    report, code, _ = many.run("./src", "one:/0", "--to", "two:/1", "--json")
    assert code == 130 and [row["code"] for row in report["receivers"]] == ["interrupted"] * 2


def test_copy_retry_quotes_shell_arguments(monkeypatch):
    import shlex
    import shutil
    from types import SimpleNamespace

    monkeypatch.delenv("MSYSTEM", raising=False)
    words = ["dot_bridge", "compute", "copy", "./file's $name", 'lease:/both "quotes"']
    monkeypatch.setattr(copy, "os", SimpleNamespace(name="nt", environ={}))
    assert copy.command_text(words) == """& 'dot_bridge' 'compute' 'copy' './file''s $name' 'lease:/both "quotes"'"""
    if shell := shutil.which("pwsh"):
        probe = [sys.executable, "-c", "import json, sys; print(json.dumps(sys.argv[1:]))", *words]
        output = subprocess.check_output([shell, "-NoProfile", "-NonInteractive", "-Command", copy.command_text(probe)])
        assert json.loads(output) == words
    monkeypatch.setattr(copy, "os", SimpleNamespace(name="posix", environ={}))
    assert shlex.split(copy.command_text(words)) == words


def test_retry_keeps_copy_settings_and_profile(many):
    many.fate = {"/bad": "full"}
    _, code, err = many.run(
        "./source",
        "lease:/ok",
        "--to",
        "lease:/bad",
        "--profile",
        "p",
        "--config",
        "./p list",
        "--streams",
        "2",
        "--json",
    )
    assert code == 1
    retry = [
        "dot_bridge",
        "--profile",
        "p",
        "--config",
        "./p list",
        "compute",
        "copy",
        "./source",
        "lease:/bad",
        "--streams",
        "2",
        "--json",
    ]
    assert err.rstrip().endswith(copy.command_text(retry))


@pytest.mark.parametrize("size", [None, 1 << 20])
def test_both_logins_run_side_by_side(folders, monkeypatch, size):
    """Both SSH processes must exist before the first write, which can fill a pipe until login completes."""
    from unittest.mock import Mock

    if size:
        monkeypatch.setattr(copy, "bundle", lambda way: bytes(size))
    login = "import sys; b=sys.stdin.buffer; b.read(int(b.readline())); b.readline(); print('{}', flush=True)"
    ready = [sys.executable, "-c", login]
    ends = [copy.Endpoint("ssh", str(path), name) for path, name in zip(folders, ("box1", "box2"))]
    launch, heard = copy.ssh_family.open_ssh, copy.heard
    launched, replies = [], []

    @contextlib.contextmanager
    def open_ssh(*args, **kwargs):
        with launch(*args, **kwargs) as proc:
            launched.append(proc)
            pipe = proc.stdin

            def write(data):
                assert len(launched) == 2, "setup wrote before both logins started"
                return pipe.write(data)

            proc.stdin = Mock(wraps=pipe)
            proc.stdin.write.side_effect = write
            yield proc

    def note(process, progress):
        word = heard(process, progress)
        replies.append(word)
        if len(replies) == 2:
            raise RuntimeError("both are in")
        return word

    monkeypatch.setattr(copy.ssh_family, "open_ssh", open_ssh)
    monkeypatch.setattr(copy, "heard", note)
    with pytest.raises(RuntimeError, match="both are in"):
        copy.transfer(ends, [ready, ready], None, {"via": copy.RELAY, "podnet": {}}, 1)
    assert replies == [{}, {}]


@pytest.mark.parametrize("size", [None, 1 << 20])
def test_interrupt_reaps_helpers_waiting_for_setup(folders, monkeypatch, size):
    import threading

    if size:  # More than a pipe holds, so the stop comes while the first helper gets its program.
        monkeypatch.setattr(copy, "bundle", lambda way: bytes(size))
    ends = [copy.Endpoint(kind, str(path)) for kind, path in zip(("lease", "local"), folders)]
    stop = threading.Event()
    timer = threading.Timer(0.4, stop.set)
    timer.start()
    start = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match=copy.STOPPED):
            copy.one(ends, lambda end: [sys.executable, "-c", "import time; time.sleep(5)"], None, 1, stop=stop)
        assert time.monotonic() - start < 3
    finally:
        timer.join()


def test_interrupt_names_only_unconfirmed_destinations(many, monkeypatch):
    import threading
    from concurrent.futures import wait as wait_for

    gate = threading.Event()

    def transfer(ends, commands, forward, grant, streams, show, stop=None):
        if ends[1].path == "/done":
            gate.set()
            return {"bytes": 0, "total": 0}
        assert stop.wait(5)
        raise RuntimeError(copy.STOPPED)

    def interrupt(futures, **kw):
        assert gate.wait(5) and wait_for(futures[:1], timeout=5).done
        raise KeyboardInterrupt

    monkeypatch.setattr(copy, "transfer", transfer)
    monkeypatch.setattr(copy, "wait", interrupt)
    places = ["lease:/done"] + [f"lease:/{i}" for i in range(7)]
    _, code, err = many.run("./source", places[0], *(w for p in places[1:] for w in ("--to", p)))
    assert code == 130
    want = ["dot_bridge", "compute", "copy", "./source", places[1], *(w for p in places[2:] for w in ("--to", p))]
    assert err.rstrip().endswith("1 of 8 are complete. For the rest: " + copy.command_text(want))


def test_refused_remote_route_keeps_other_copy_results(many, monkeypatch):
    from dot_bridge.errors import ValidationError

    def refuse(streams):
        raise ValidationError("Copy requires an HTTPS rendezvous origin.")

    monkeypatch.setattr(copy, "pairing", refuse)
    report, code, err = many.run("lease:/data", "./local", "--to", "second:/remote", "--json", "--via", "rendezvous")
    assert code == 1 and [r["exit_code"] for r in report["receivers"]] == [0, 1]
    assert err.rstrip().endswith(
        copy.command_text(
            ["dot_bridge", "compute", "copy", "lease:/data", "second:/remote", "--via", "rendezvous", "--json"]
        )
    )


def test_retry_for_a_quoted_name_also_names_the_other_shell(many):
    many.fate = {"/bad": "full"}
    _, code, err = many.run("./it's a file", "lease:/ok", "--to", "lease:/bad")
    assert code == 1
    if os.name == "nt":
        line = 'dot_bridge compute copy "./it\'s a file" lease:/bad'
        assert f"For the rest: {line}" in err and "For sh" not in err  # Every shell there reads it alike.
    else:
        assert "For PowerShell: & 'dot_bridge' 'compute' 'copy' './it''s a file' 'lease:/bad'" in err


def test_explicit_zero_port_cannot_select_default_host_port():
    from dot_bridge.errors import ValidationError

    with pytest.raises(ValidationError, match="port"):
        copy.endpoint("ssh://outside:0/output")


def test_corrupt_batched_reply_preserves_destination(tmp_path):
    from dot_bridge import copy_files

    class Corrupt:
        def send(self, request):
            assert len(request) == 2 * copy_files.REQUEST.size

        def recv(self):
            return copy_files.LENGTH.pack(35) + hashlib.sha256(b"new").digest() + b"bad"

    target = tmp_path / "first"
    target.write_bytes(b"old")
    rows = [([], None), (["first"], 3), (["second"], 3)]
    with pytest.raises(OSError, match="SHA-256"):
        copy_files.receive([Corrupt()], tmp_path, {"entries": rows}, lambda event: None)
    assert target.read_bytes() == b"old"
    assert not (tmp_path / "second").exists()


@pytest.mark.parametrize("terminal", [True, False])
def test_many_receivers_report_partial_progress_on_one_terminal_line(many, monkeypatch, terminal):
    from threading import Barrier

    partial = Barrier(2)
    monkeypatch.setattr(copy.sys.stderr, "isatty", lambda: terminal)

    def transfer(ends, commands, forward, grant, streams, show, stop=None):
        last = {"bytes": 3, "total": 10, "sent": 3, "rate": 1}
        show(last)
        partial.wait(timeout=5)
        return {**last, "bytes": 10, "sent": 10}

    monkeypatch.setattr(copy, "transfer", transfer)
    report, code, err = many.run("./src", "first:/x", "--to", "second:/x", "--json")
    assert code == 0 and len(report["receivers"]) == 2
    if terminal:
        assert any("first:/x 30%" in line and "second:/x 30%" in line for line in err.splitlines())
    else:
        assert "\r" not in err
    assert err.count("complete.") == 2


def test_progress_line_fits_narrow_terminals_and_escapes_paths():
    state = {"first:/x\n\x1b[2J": {"bytes": 3, "total": 10}, "second:/x": {}, "third:/x": {"exit_code": 1}}
    line = copy.progress_line(state, 80)
    assert line.isprintable() and "30%" in line and "waiting" in line and "failed" in line
    assert copy.progress_line(state, 32) == "1/3 finished, 3 bytes verified"


def test_receiver_rechecks_published_files_before_confirming_a_tree(tmp_path):
    from dot_bridge import copy_files

    class Source:
        def send(self, request):
            if request:
                self.index, self.offset, _ = copy_files.REQUEST.unpack(request)

        def recv(self):
            if self.offset == copy_files.VERIFY:
                if self.index == 0:
                    # An edit of the same size in the same tick of the Windows clock (16 ms) leaves no trace.
                    before = (tmp_path / "output").stat().st_mtime_ns
                    while (tmp_path / "output").stat().st_mtime_ns == before:
                        (tmp_path / "output").write_bytes(b"edit")
                return b"verified"
            return hashlib.sha256(b"sent").digest() + b"sent"

    events = []
    rows = [([], None), (["output"], 4)]
    with pytest.raises(OSError, match="Destination changed"):
        copy_files.receive([Source()], tmp_path, {"entries": rows}, events.append)
    assert (tmp_path / "output").read_bytes() == b"edit"
    assert not any(event.get("published") for event in events)


@pytest.mark.parametrize("status", [75, 1])
def test_peer_exits_after_ready_before_receiving_manifest(folders, status):
    source, target = folders
    ends = [copy.Endpoint("lease", str(source)), copy.Endpoint("local", str(target))]
    sender = """
import os, sys
stream = sys.stdin.buffer
stream.read(int(stream.readline()))
stream.readline()
os.close(0)
print('{}', flush=True)
"""
    if status == 1:
        sender += """print('{"error":"source read failed","exit":1}', flush=True)\n"""
    sender += f"sys.exit({status})"
    receiver = "import sys; sys.stdin.buffer.readline(); print('{}', flush=True); sys.stdin.buffer.readline()"
    commands = [[sys.executable, "-c", program] for program in (sender, receiver)]
    with pytest.raises(copy.TransferError) as caught:
        copy.transfer(ends, commands, None, None, 1)
    assert caught.value.retryable == (status == 75)
    if status == 1:
        assert "source read failed" in str(caught.value)


def test_large_file_digest_table_is_allocated_once(monkeypatch):
    from dot_bridge import copy_files

    allocated = []

    def allocate(size):
        allocated.append(size)
        return bytearray(size)

    monkeypatch.setattr(copy_files, "bytearray", allocate, raising=False)
    size = 20 << 30
    sums = copy_files.Sums([size])
    for offset in (0, copy_files.PIECE, size - copy_files.PIECE):
        sums.put(0, offset, bytes(32))
    assert sum(allocated) <= 32 * (size // copy_files.PIECE)


def test_empty_legacy_lock_reports_recovery(folders, capsys):
    from dot_bridge import copy_files

    source, target = (folder / "item" for folder in folders)
    source.write_bytes(b"complete")
    stage = target.parent / copy_files.staging_name(target.name)
    stage.mkdir(mode=0o700)
    (stage / "lock").touch(mode=0o600)
    with relay() as (_, grant):
        result = run_pair(source, target, grant)
    assert "Recovered an empty copy lock" in capsys.readouterr().err
    assert result["bytes"] == 8 and target.read_bytes() == b"complete"
    assert not list(stage.glob("*"))


@pytest.mark.parametrize("content,data", [(b"mine", None), (b"", b"keep")])
def test_unrecognized_lock_is_preserved_with_path(tmp_path, content, data):
    from dot_bridge import copy_files

    target = tmp_path / "target"
    folder = tmp_path / copy_files.staging_name(target.name)
    folder.mkdir(mode=0o700)
    guard = folder / "lock"
    guard.write_bytes(content)
    if data is not None:
        (folder / "data").write_bytes(data)
    with pytest.raises(OSError) as failure, copy_files.staging(target):
        pytest.fail("unexpected takeover")
    assert str(guard) in str(failure.value)
    assert guard.read_bytes() == content
    if data is not None:
        assert (folder / "data").read_bytes() == data


@pytest.mark.skipif(os.name == "nt", reason="POSIX process signals")
@pytest.mark.parametrize("step", ["create", "write", "flush", "publish", "unlink", "data"])
def test_kill_during_marker_publication(tmp_path, step):
    from dot_bridge import copy_files

    target = tmp_path / "result"
    target.write_bytes(b"old")
    script = """
import os, signal, sys
from pathlib import Path
from dot_bridge import copy_files as f
def stop(step):
    if step == sys.argv[2]:
        os.kill(os.getpid(), signal.SIGKILL)
original_open = f.Directory.open
def open_entry(self, name, flags, **kw):
    fd = original_open(self, name, flags, **kw)
    if name.startswith('.marker-'):
        stop('create')
    if name == 'data':
        stop('data')
    return fd
f.Directory.open = open_entry
original_fsync = os.fsync
def flush(fd):
    stop('write')
    original_fsync(fd)
    stop('flush')
os.fsync = flush
original_link = os.link
def link(*args, **kw):
    original_link(*args, **kw)
    stop('publish')
os.link = link
original_unlink = f.Directory.unlink
def unlink(self, name):
    original_unlink(self, name)
    if name.startswith('.marker-'):
        stop('unlink')
f.Directory.unlink = unlink
with f.staging(Path(sys.argv[1])) as output:
    output.write(b'new')
"""
    import signal

    proc = subprocess.run([sys.executable, "-IBc", script, target, step])
    assert proc.returncode == -signal.SIGKILL
    stage = tmp_path / copy_files.staging_name(target.name)
    guard = stage / "lock"
    if guard.exists():
        assert guard.read_bytes() == b"dot_bridge compute copy v1\nresult"
    assert target.read_bytes() == b"old"
    with copy_files.staging(target) as output:
        output.write(b"new")
    assert target.read_bytes() == b"new" and not list(stage.glob("*"))


@pytest.mark.parametrize("phase", ["legacy", "pending", "published"])
def test_receiver_respects_a_live_marker_owner(tmp_path, phase):
    from dot_bridge import copy_files

    target = tmp_path / "target"
    stage = tmp_path / copy_files.staging_name(target.name)
    if phase == "legacy":
        stage.mkdir(mode=0o700)
    script = """
import os, sys
from pathlib import Path
from dot_bridge import copy_files as f
target, phase = Path(sys.argv[1]), sys.argv[2]
def pause():
    print('held', flush=True)
    assert sys.stdin.buffer.read(1) == b'x'
if phase == 'legacy':
    path = target.parent / f.staging_name(target.name) / 'lock'
    with path.open('x+b') as file:
        f.lock(file)
        pause()
else:
    if phase == 'pending':
        flush = os.fsync
        def pause_after_flush(fd):
            os.fsync = flush
            flush(fd)
            pause()
        os.fsync = pause_after_flush
    with f.staging(target) as output:
        if phase == 'published':
            pause()
        output.write(b'first')
"""
    with subprocess.Popen(
        [sys.executable, "-IBc", script, target, phase], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as first:
        try:
            assert first.stdout.readline().strip() == b"held"
            with pytest.raises(OSError), copy_files.staging(target):
                pytest.fail("two simultaneous receivers")
            assert not target.exists()
        finally:
            first.stdin.write(b"x")
            first.stdin.flush()
        assert first.wait(timeout=10) == 0
    if phase != "legacy":
        assert target.read_bytes() == b"first"
    with copy_files.staging(target) as output:
        output.write(b"next")
    assert target.read_bytes() == b"next"


def test_legacy_lock_with_another_owner_or_link_is_preserved(tmp_path, monkeypatch):
    from dot_bridge import copy_files

    target = tmp_path / "target"
    folder = tmp_path / copy_files.staging_name(target.name)
    folder.mkdir(mode=0o700)
    guard = folder / "lock"
    guard.touch()
    with monkeypatch.context() as patch:
        patch.setattr(copy_files, "owned", lambda file: False)
        with pytest.raises(OSError) as failure, copy_files.staging(target):
            pass
        assert str(guard) in str(failure.value) and guard.read_bytes() == b""
    os.link(guard, tmp_path / "other")
    with pytest.raises(OSError) as failure, copy_files.staging(target):
        pass
    assert str(guard) in str(failure.value) and guard.samefile(tmp_path / "other")


@pytest.mark.parametrize("existing,count", [(True, 0), (True, 1), (True, 3), (False, 0)])
def test_tree_receipt_counts_only_extra_files(folders, existing, count):
    source, parent = folders
    target = parent / "target"
    (source / "nested").mkdir()
    (source / "nested" / "copied").write_bytes(b"data")
    if existing:
        target.mkdir()
        (target / "empty").mkdir()
        (target / "nested").mkdir()
    if count:
        (target / "nested" / "kept").write_bytes(b"one")
    if count == 3:
        extra = target / "elsewhere"
        extra.mkdir()
        (extra / "kept").write_bytes(b"two")
        outside = parent / "outside"
        outside.mkdir()
        for leaf in ("a", "b"):
            (outside / leaf).touch()
        try:
            (extra / "link").symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"directory symlinks unavailable: {exc}")
    with relay() as (_, grant):
        result = run_pair(source, target, grant)
    receipt = copy.told_end({**result, "seconds": 1, "via": "ssh"})
    if count:
        assert result["extra_files"] == count
        line = "1 file there is not in the source." if count == 1 else "3 files there are not in the source."
        assert receipt.splitlines().count(line) == 1
        assert (target / "nested" / "kept").read_bytes() == b"one"
    else:
        assert "extra_files" not in result and "in the source" not in receipt
    if count == 3:
        assert (extra / "link").is_symlink() and (extra / "kept").read_bytes() == b"two"
    assert (target / "nested" / "copied").read_bytes() == b"data"


def test_single_file_receipt_ignores_neighbors(folders):
    source, target = folders
    item = source / "item"
    item.write_bytes(b"copied")
    (target / "neighbor").write_bytes(b"kept")
    with relay() as (_, grant):
        result = run_pair(item, target, grant)
    assert "extra_files" not in result and "extra_files_error" not in result
    assert (target / "item").read_bytes() == b"copied"
    assert (target / "neighbor").read_bytes() == b"kept"


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX directory permissions")
def test_tree_receipt_reports_unreadable_destination_subtree(folders):
    source, target = folders
    (source / "item").write_bytes(b"copied")
    hidden = target / "private"
    hidden.mkdir()
    (hidden / "kept").write_bytes(b"kept")
    hidden.chmod(0)
    try:
        if os.access(hidden, os.R_OK):
            pytest.skip("requires an account without a directory-read override")
        with relay() as (_, grant):
            result = run_pair(source, target, grant)
        receipt = copy.told_end({**result, "via": "ssh", "seconds": 1})
        assert "extra_files" not in result and "Could not count additional destination files" in receipt
        assert (target / "item").read_bytes() == b"copied"
    finally:
        hidden.chmod(0o700)
    assert (hidden / "kept").read_bytes() == b"kept"


@pytest.mark.parametrize("via", ["pc", "rendezvous"])
def test_retry_only_local_receivers_omits_remote_route(many, via):
    many.fate = {"./local": "full"}
    _, code, err = many.run("dev:/data", "./local", "--to", "other:/remote", "--via", via)
    assert code == 1
    assert err.rstrip().endswith(copy.command_text(["dot_bridge", "compute", "copy", "dev:/data", "./local"]))
    many.fate.clear()
    assert many.run("dev:/data", "./local")[1] == 0


@pytest.mark.parametrize("receivers", [1, 2])
def test_copy_errors_scrub_the_entire_url_login(many, receivers):
    import ipaddress

    host = "[" + str(ipaddress.IPv6Address(1)) + "]"
    many.fate = {"/bad": "failed to reach https://part%25:" + "continued@" + host + "/data"}
    extra = ["--to", "second:/ok"] if receivers == 2 else []
    report, code, err = many.run("./src", "first:/bad", *extra, "--json")
    text = json.dumps(report) + err
    assert code == 1 and host in text
    assert "part%25" not in text and "continued" not in text


def test_a_bare_exit_69_does_not_prove_the_relay_never_opened(folders):
    ends = [copy.Endpoint("ssh", str(path)) for path in folders]
    gone = [sys.executable, "-c", "raise SystemExit(69)"]
    with pytest.raises(copy.TransferError) as caught:
        copy.transfer(ends, [gone, gone], None, {"via": copy.RELAY, "podnet": {}}, 1)
    assert not caught.value.unreached and not caught.value.retryable


def test_tree_keeps_links_modes_and_times_without_machine_state(folders):
    src, dst = folders
    empty = src / "empty"
    empty.mkdir(mode=0o750)
    (src / "unpopulated").mkdir()
    with (src / "sparse").open("wb") as sparse:
        if os.name == "nt":
            from dot_bridge import copy_windows

            import ctypes
            from ctypes import wintypes

            flags = wintypes.DWORD()
            root = ctypes.create_unicode_buffer(32768)
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            if not kernel.GetVolumePathNameW(str(src), root, len(root)):
                raise ctypes.WinError(ctypes.get_last_error())
            if not kernel.GetVolumeInformationW(root, None, 0, None, None, ctypes.byref(flags), None, 0):
                raise ctypes.WinError(ctypes.get_last_error())
            if not flags.value & 0x40:  # FILE_SUPPORTS_SPARSE_FILES
                pytest.skip("Requires a filesystem with sparse file support")
            assert copy_windows.set_sparse(sparse.fileno())
        sparse.write(b"head")
        sparse.seek(4 * PIECE)
        sparse.write(b"!")
    tool = src / "tool"
    (src / ".dot-bridge-notes").write_text("notes")
    tool.write_bytes(b"tool")
    tool.chmod(0o751)
    os.link(tool, src / "alias")
    # A raw relative target can retain forward slashes in a Windows reparse point.
    try:
        (empty / "link").symlink_to(Path("..", "tool"))
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symbolic link privilege required")
        raise
    (src / "chain").symlink_to(Path("empty", "link"))
    assert (src / "chain").samefile(tool)
    (src / "outside").symlink_to(src.parent, target_is_directory=True)
    for path in (
        ".dot-bridge-lease",
        ".local/state/dot-bridge-group/pair",
        ".local/state/ssh/listener.pid",
        "forward.port",
        ".ssh/authorized_keys",
        "etc/ssh/ssh_host_ed25519_key",
    ):
        mark = src / path
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.touch()
    os.link(src / ".dot-bridge-lease", src / "marker-alias")
    when = 1_700_000_000_123_456_700  # Exactly representable by NTFS.
    from dot_bridge import copy_peer

    _, manifest = copy_peer.listed(src)
    sparse_index = next(i for i, (parts, _) in enumerate(manifest["entries"]) if parts == ["sparse"])
    assert manifest["metadata"][str(sparse_index)]["sparse"] is True
    for path in (tool, empty, src):
        os.utime(path, ns=(when, when))
    with relay() as (_, grant):
        result = run_pair(src, dst, grant)
    assert list((dst / "unpopulated").iterdir()) == []
    with (dst / "sparse").open("rb") as sparse:
        assert sparse.read(4) == b"head"
        sparse.seek(4 * PIECE - 1)
        assert sparse.read() == b"\0!"
    if os.name == "nt":
        import stat

        assert (dst / "sparse").stat().st_file_attributes & stat.FILE_ATTRIBUTE_SPARSE_FILE
    else:
        assert (dst / "sparse").stat().st_blocks * 512 < PIECE
    assert (dst / "tool").samefile(dst / "alias")
    assert (dst / ".dot-bridge-notes").read_text() == "notes"
    assert (dst / "chain").readlink() == Path("empty/link")
    assert (dst / "chain").samefile(dst / "tool")
    assert (dst / "empty/link").is_symlink() and (dst / "empty/link").read_bytes() == b"tool"
    assert not (dst / "outside").is_symlink() and set(result["omitted_links"]) == {"outside", "marker-alias"}
    assert not (dst / "marker-alias").exists()
    for path in (Path("."), Path("empty"), Path("tool")):
        assert (dst / path).stat().st_mode == (src / path).stat().st_mode
        assert (dst / path).stat().st_mtime_ns == when
    for path in (
        ".dot-bridge-lease",
        ".local/state/dot-bridge-group",
        ".local/state/ssh/listener.pid",
        "forward.port",
        ".ssh/authorized_keys",
        "etc/ssh/ssh_host_ed25519_key",
    ):
        assert not (dst / path).exists()


def test_copy_accounts_for_relative_links_written_with_forward_slashes(folders):
    src, dst = folders
    (src / "empty").mkdir()
    (src / "tool").write_bytes(b"tool")
    targets = {"empty/link": "../tool", "chain": "empty/link", "broken": "empty/missing"}
    try:
        for name, target in targets.items():
            (src / name).symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symbolic link privilege required")
        raise

    # Check the source independently of the manifest. Some filesystems cannot follow a literal slash.
    missing = {name for name in targets if not os.path.isfile(src / name)}
    assert "broken" in missing
    with relay() as (_, grant):
        result = run_pair(src, dst, grant)
    assert set(result["omitted_links"]) == missing
    text = copy.told_end(dict(result, seconds=1, via=copy.RELAY))
    for name, target in targets.items():
        if name in missing:
            assert not os.path.lexists(dst / name) and repr(name) in text
        else:
            assert (dst / name).readlink() == Path(target)
            assert (dst / name).read_bytes() == b"tool"


def test_project_state_and_authorized_keys_are_work(folders):
    from dot_bridge import copy_peer

    src, dst = folders
    work = src / ".local/state/project"
    work.mkdir(parents=True)
    (work / "authorized_keys").write_bytes(b"fixture")
    (src / ".ssh").mkdir()
    (src / ".ssh/authorized_keys").touch()
    _, manifest = copy_peer.listed(src)
    names = [parts for parts, _ in manifest["entries"]]
    assert [".local", "state", "project", "authorized_keys"] in names
    assert [".ssh", "authorized_keys"] not in names
    with relay() as (_, grant):
        run_pair(src, dst, grant)
    assert (dst / work.relative_to(src) / "authorized_keys").read_bytes() == b"fixture"


def test_copy_reports_excluded_machine_entries(folders):
    from dot_bridge import copy_peer

    src, dst = folders
    names = [".dot-bridge-lease", ".local/state/dot-bridge-group", "forward.port", ".ssh/authorized_keys"]
    for name in names:
        path = src / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    _, manifest = copy_peer.listed(src)
    assert sorted(manifest["omitted_state"]) == sorted(names)
    with relay() as (_, grant):
        result = run_pair(src, dst, grant)
    assert sorted(result["omitted_state"]) == sorted(names)
    assert all(repr(name) in copy.told_end(dict(result, seconds=1, via=copy.RELAY)) for name in names)


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory modes")
def test_merge_keeps_private_destination_directories(folders):
    src, dst = folders
    for base, mode in [(src, 0o755), (dst, 0o700)]:
        (base / "sub").mkdir()
        base.chmod(mode)
        (base / "sub").chmod(mode)
        (base / "sub/file").write_bytes(base.name.encode())
    (dst / "sub/extra").write_bytes(b"private")
    with relay() as (_, grant):
        result = run_pair(src, dst, grant)
    assert result["extra_files"] == 1
    assert (dst / "sub/file").read_bytes() == src.name.encode()
    assert (dst / "sub/extra").read_bytes() == b"private"
    assert [path.stat().st_mode & 0o777 for path in (dst, dst / "sub")] == [0o700, 0o700]


def test_copy_does_not_read_unlisted_alias_as_single_file(tmp_path):
    from dot_bridge import copy_files

    marker = tmp_path / ".dot-bridge-lease"
    marker.touch()
    os.link(marker, tmp_path / "work")
    with pytest.raises(ValueError, match="hard link"):
        copy_files.inventory(tmp_path / "work")


def test_guest_inbox_login_file_is_machine_state():
    from dot_bridge import copy_files

    assert copy_files.machine_state(Path("/workspace/lease/in/authorized_keys"))


@pytest.mark.parametrize("more", [(), ("--to", "other:/dst")])
def test_omissions_are_not_announced_as_complete(many, monkeypatch, more):
    monkeypatch.setattr(copy, "transfer", lambda *a, **kw: {"bytes": 0, "omitted_links": ["outside"]})
    report, code, err = many.run("./src", "lease:/dst", *more, "--json")
    assert code == 0 and "complete." not in err and "with omissions" in err
    assert all(row["omitted_links"] == ["outside"] for row in report.get("receivers", [report]))


@pytest.mark.skipif(os.name != "posix", reason="simulate Windows copy operations on POSIX")
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "time_denied"])
def test_windows_link_operations_without_posix_options(tmp_path, monkeypatch, kind):
    from types import SimpleNamespace
    from dot_bridge import copy_files

    import ntpath

    # Model the Windows os module without changing the platform for pathlib or pytest.
    native = SimpleNamespace(**vars(os))
    native.name = "nt"
    monkeypatch.setattr(copy_files, "windows_reserved", ntpath.isreserved)
    native.supports_dir_fd = set()
    native.supports_follow_symlinks = {os.stat}

    def restricted(fn):
        def call(*args, **kwargs):
            if fn not in native.supports_dir_fd and any(
                k.endswith("dir_fd") and v is not None for k, v in kwargs.items()
            ):
                raise NotImplementedError("dir_fd unavailable")
            if fn not in native.supports_follow_symlinks and not kwargs.get("follow_symlinks", True):
                raise NotImplementedError(f"{fn.__name__}: follow_symlinks unavailable")
            return fn(*args, **kwargs)

        return call

    for fn in (os.link, os.symlink, os.utime, os.stat, os.replace, os.mkdir, os.unlink, os.rmdir):
        setattr(native, fn.__name__, restricted(fn))
    monkeypatch.setattr(copy_files, "os", native)
    monkeypatch.setattr(copy_files, "stamp", lambda st: (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns))
    monkeypatch.setattr(copy_files, "lock", lambda file: None)
    calls = []

    def set_link_times(path, times):
        assert path.is_symlink()
        calls.append(tuple(times))
        if kind == "time_denied":
            raise PermissionError
        os.utime(path, ns=tuple(times), follow_symlinks=False)

    handles = SimpleNamespace(
        open_fd=lambda path, flags, **kw: os.open(path, flags, 0o600),
        check_path=lambda fd, path: None,
        set_link_times=set_link_times,
    )
    monkeypatch.setattr(copy_files, "copy_windows", handles, raising=False)
    times = [1_700_000_000_000_000_000, 1_700_000_000_123_456_700]
    detail = {"hardlink": 1} if kind == "hardlink" else {"symlink": ["file"], "times": times}
    manifest = {"entries": [([], None), (["file"], 0), (["link"], 0)], "metadata": {"2": detail}}
    events = []
    channel = SimpleNamespace(send=lambda request: None, recv=lambda: b"verified")
    copy_files.receive([channel], tmp_path, manifest, events.append)
    link = tmp_path / "link"
    assert events[-1]["published"] and link.samefile(tmp_path / "file")
    assert (tmp_path / "file").stat().st_mtime_ns != times[1]
    if kind == "hardlink":
        assert not link.is_symlink() and not calls
    else:
        assert link.is_symlink() and calls == [tuple(times)]
        if kind == "symlink":
            assert link.lstat().st_mtime_ns == times[1]


@pytest.mark.skipif(os.name != "nt", reason="Windows reparse point handles")
@pytest.mark.parametrize("directory", [True, False])
def test_windows_sets_link_time_without_changing_target(tmp_path, directory):
    from dot_bridge import copy_windows

    target = tmp_path / "target"
    if directory:
        target.mkdir()
    else:
        target.touch()
    link = tmp_path / "link"
    try:
        link.symlink_to(target.name, target_is_directory=directory)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symbolic link privilege required")
        raise
    before = target.stat().st_mtime_ns
    when = 1_700_000_000_123_456_700
    copy_windows.set_link_times(link, (when, when))
    assert link.lstat().st_mtime_ns == when
    assert target.stat().st_mtime_ns == before


@pytest.mark.skipif(os.name != "posix", reason="make the source links independently of Windows privileges")
@pytest.mark.parametrize("winerror", [1314, 5])
def test_receiver_link_privilege_preserves_files_and_reports_omissions(folders, monkeypatch, winerror):
    src, dst = folders
    (src / "dir").mkdir()
    (src / "file").write_bytes(b"sent")
    (src / "first").symlink_to("file")
    (src / "dir/next").symlink_to(Path("..", "first"))
    (src / "broken").symlink_to("absent")
    (dst / "first").write_bytes(b"existing")
    # Simulate the Windows error inside the bundled receiver, through to the public receipt.
    deny = f"""
def deny(*args, **kwargs):
    error = OSError("link creation refused")
    error.winerror = {winerror}
    raise error
os.symlink = deny
"""
    monkeypatch.setattr(copy, "BOOT", copy.BOOT.replace("import copy_peer", deny + "import copy_peer"))
    with relay() as (_, grant):
        if winerror != 1314:
            with pytest.raises(copy.TransferError, match="link creation refused"):
                run_pair(src, dst, grant)
            return
        result = run_pair(src, dst, grant)
    assert (dst / "file").read_bytes() == b"sent"
    assert (dst / "first").read_bytes() == b"existing"
    assert list((dst / "dir").iterdir()) == []
    assert result["extra_files"] == 1
    assert sorted(result["omitted_links"]) == ["broken", "dir/next", "first"]
    assert sorted(result["links_requiring_privilege"]) == ["dir/next", "first"]
    assert copy.copy_status(result) == "verified with omissions"
    text = copy.told_end(dict(result, seconds=1, via=copy.RELAY))
    assert "Developer Mode" in text and all(repr(name) in text for name in result["omitted_links"])


@pytest.mark.skipif(os.name != "nt", reason="native Windows symbolic link privilege")
def test_windows_receives_a_link_without_needing_to_create_one_at_source(tmp_path):
    from types import SimpleNamespace
    from dot_bridge import copy_files

    # A remote source can send a link even when this account cannot create one.
    manifest = {
        "entries": [([], None), (["file"], 0), (["link"], 0)],
        "metadata": {"2": {"symlink": ["file"], "times": [0, 0]}},
    }
    channel = SimpleNamespace(send=lambda request: None, recv=lambda: b"verified")
    events = []
    copy_files.receive([channel], tmp_path, manifest, events.append)
    report = events[-1]
    assert report["published"] and (tmp_path / "file").read_bytes() == b""
    link = tmp_path / "link"
    if link.is_symlink():
        assert link.samefile(tmp_path / "file") and not report.get("omitted_links")
    else:
        assert not os.path.lexists(link) and report["omitted_links"] == ["link"]


def test_copy_file_with_a_cache_link(folders):
    src, dst = folders
    package = src / "package"
    package.write_bytes(b"package")
    os.link(package, src.parent / "cached")
    with relay() as (_, grant):
        run_pair(package, dst, grant)
    assert (dst / "package").read_bytes() == b"package"
    assert not package.samefile(dst / "package")


def test_copy_external_state_and_package_links(folders):
    src, dst = folders
    home = Path.home()
    key = home / ".ssh/ssh_host_fixture"
    key.parent.mkdir()
    key.touch()
    os.link(key, src / "alias")
    store = home / "store"
    store.write_bytes(b"package")
    for name in ["file", "another"]:
        os.link(store, src / name)
    with relay() as (_, grant):
        result = run_pair(src, dst, grant)
    assert set(dst.iterdir()) == {dst / "file", dst / "another"}
    assert (dst / "file").samefile(dst / "another")
    assert not store.samefile(dst / "file")
    assert result["omitted_links"] == ["alias"]


def test_unreadable_state_only_withholds_unaccounted_links(tmp_path, monkeypatch):
    from dot_bridge import copy_peer

    src = tmp_path / "work"
    src.mkdir()
    state = tmp_path / ".dot_bridge"
    state.mkdir()
    (src / "plain").touch()
    os.link(src / "plain", src / "inside")
    (src / "alone").touch()
    os.link(src / "alone", tmp_path / "elsewhere")
    listdir = Path.iterdir

    def listing(path):
        if path == state:
            raise PermissionError
        return listdir(path)

    monkeypatch.setattr(Path, "iterdir", listing)
    _, manifest = copy_peer.listed(src)
    assert manifest["state_unreadable"]
    assert manifest["omitted_links"] == ["alone"]
    assert sorted(parts for parts, _ in manifest["entries"]) == [[], ["inside"], ["plain"]]


def test_inventory_stats_each_state_and_work_file_once(tmp_path, monkeypatch):
    from collections import Counter
    from dot_bridge import copy_files

    src = tmp_path / "tree"
    src.mkdir()
    work = src / "file"
    work.touch()
    os.link(work, tmp_path / "outside")
    pid = src / "listener.pid"
    pid.touch()
    state = src / ".dot_bridge"
    state.mkdir()
    token = state / "state"
    token.touch()
    watched = {work, pid, token}
    calls = Counter()
    original = Path.stat

    def count(path, *args, **kwargs):
        if path in watched:
            calls[path] += 1
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", count)
    rows = copy_files.inventory(src)
    assert [parts for parts, _, _ in rows] == [[], ["file"]]
    assert calls == dict.fromkeys(watched, 1)


def test_copy_pnpm_package_store(folders):
    src, dst = folders
    store = src.parent / "store"
    store.mkdir()
    package = src / "node_modules/.pnpm/widget@1/node_modules/widget"
    package.mkdir(parents=True)
    for name in ("index.js", "package.json"):
        blob = store / name
        blob.write_bytes(name.encode())
        os.link(blob, package / name)
    os.link(package / "index.js", package / "main.js")
    with relay() as (_, grant):
        run_pair(src, dst, grant)
    names = [p.relative_to(src) for p in src.rglob("*") if p.is_file()]
    assert len(names) == len([p for p in dst.rglob("*") if p.is_file()]) == 3
    for name in names:
        assert (dst / name).read_bytes() == (src / name).read_bytes()
    copied = dst / package.relative_to(src)
    assert (copied / "main.js").samefile(copied / "index.js")


def test_copy_uv_package_from_local_cache(folders):
    src, dst = folders
    site = linked_venv(src)
    with relay() as (_, grant):
        run_pair(site, dst, grant)
    expected = {p.relative_to(site) for p in site.rglob("*") if p.is_file()}
    assert {p.relative_to(dst) for p in dst.rglob("*") if p.is_file()} == expected
    for name in expected:
        assert (site / name).read_bytes() == (dst / name).read_bytes()


@pytest.mark.parametrize("multiple", [False, True])
def test_last_copy_line_counts_omissions(many, monkeypatch, multiple):
    missing = {"omitted_links": ["broken", "denied"], "omitted_state": ["listener.pid"]}

    def transfer(ends, *args, **kwargs):
        if ends[1].host.startswith("other"):
            return {"bytes": 0}
        return {"bytes": 0, **missing, "links_requiring_privilege": ["denied"], "extra_files": 1}

    monkeypatch.setattr(copy, "transfer", transfer)
    more = ("--to", "other:/dst") if multiple else ()
    result, code, err = many.run("./src", "lease:/dst", *more, "--json")
    assert code == 0
    row = result["receivers"][0] if multiple else result
    assert all(row[key] == value for key, value in missing.items())
    final = err.splitlines()[-1]
    assert "3 entries omitted" in final
    assert all(repr(name) in final for name in ("listener.pid", "broken", "denied"))


def test_local_source_uses_selected_profile(folders, monkeypatch, capsys):
    from types import SimpleNamespace

    src, _ = folders
    profile = src.parent / "profiles" / "selected"
    state = profile / ".dot_bridge" / "state"
    state.parent.mkdir(parents=True)
    state.touch()
    os.link(state, src / "work")
    args = _build_parser().parse_args(["compute", "copy", str(src / "work"), "ssh://remote/dst", "--json"])
    manager = SimpleNamespace(home=profile)

    def launch(end):
        if end.kind == "local":
            return [sys.executable, "-I", "-m", "dot_bridge.copy_peer"]
        reject = 'import sys; b=sys.stdin.buffer; b.read(int(b.readline())); b.readline(); print(\'{"error":"receiver stopped","exit":1}\')'
        return [sys.executable, "-c", reject]

    monkeypatch.setattr(copy.ssh_family, "open_ssh", subprocess.Popen)
    monkeypatch.setattr(copy, "routes", lambda *a, **kw: contextlib.nullcontext((launch, [])))
    _, code = copy.command(manager, args)
    assert code == 1
    assert "hard link to machine state" in capsys.readouterr().err


def test_known_state_outside_source(tmp_path, monkeypatch):
    from dot_bridge import copy_peer

    work = tmp_path / "work"
    work.mkdir()
    for index, name in enumerate(
        (
            ".dot-bridge-lease",
            ".dtn/state",
            ".ssh/authorized_keys2",
            ".local/state/dot-bridge-group/lease/host",
            ".config/dot_bridge/state",
            ".cache/dot-bridge/state",
            ".local/share/dot-bridge-cloud-worker/receipt",
            ".dot-bridge-install-fixture/receipt",
            "relay/pair-one.json",
            ".local/state/ssh/listener.pid",
        )
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        os.link(path, work / str(index))
    system = tmp_path / "system"
    ssh = system / "ssh"
    ssh.mkdir(parents=True)
    key = ssh / "ssh_host_fixture_key"
    key.touch()
    os.link(key, work / "system-key")
    if os.name == "nt":
        monkeypatch.setenv("PROGRAMDATA", str(system))
    else:
        original = Path.iterdir
        monkeypatch.setattr(Path, "iterdir", lambda path: original(ssh if path == Path("/etc/ssh") else path))
    _, manifest = copy_peer.listed(work)
    assert manifest["entries"] == [([], None)]
    assert set(manifest["omitted_links"]) == {p.name for p in work.iterdir()}


@pytest.mark.skipif(not hasattr(os, "O_TMPFILE"), reason="Linux anonymous files")
@pytest.mark.parametrize("fallback", [False, True])
def test_new_small_files_need_only_one_open_each(tmp_path, monkeypatch, fallback):
    from dot_bridge import copy_files as files

    try:
        fd = os.open(tmp_path, os.O_TMPFILE | os.O_RDWR, 0o600)
        try:
            os.link(f"/proc/self/fd/{fd}", tmp_path / "probe", src_dir_fd=fd)
        finally:
            os.close(fd)
    except OSError:
        pytest.skip("Filesystem cannot publish anonymous files")
    (tmp_path / "probe").unlink()
    opened = []
    original = os.open

    def counted(path, flags, *args, **kwargs):
        if flags & os.O_RDWR:
            opened.append(path)
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", counted)
    if fallback:
        link = os.link

        def no_proc(source, *args, **kwargs):
            if str(source).startswith("/proc/"):
                raise FileNotFoundError
            return link(source, *args, **kwargs)

        monkeypatch.setattr(os, "link", no_proc)

    class Source:
        def send(self, request):
            self.request = request

        def recv(self):
            if len(self.request) == files.REQUEST.size:
                return b"verified"
            reply = hashlib.sha256(b"x").digest() + b"x"
            return (files.LENGTH.pack(len(reply)) + reply) * 2

    rows = [([], None), (["one"], 1), (["two"], 1)]
    detail = dict(mode=0o640, times=[1000000000, 2000000000])
    files.receive([Source()], tmp_path, dict(entries=rows, metadata={"1": detail, "2": detail}), lambda event: None)
    for name in ("one", "two"):
        path = tmp_path / name
        assert path.stat().st_mtime_ns == 2000000000
        assert path.stat().st_mode & 0o777 == 0o640
        assert path.read_bytes() == b"x"
    if not fallback:
        assert len(opened) == 2


def test_received_bytes_are_verified_with_one_hash_and_a_readback(tmp_path, monkeypatch):
    from dot_bridge import copy_files as files

    payload = b"content to verify"
    digest = hashlib.sha256(payload).digest()

    class Source:
        def send(self, request):
            self.request = request

        def recv(self):
            if files.REQUEST.unpack(self.request)[1] == files.VERIFY:
                return b"verified"
            return digest + payload

    sha256 = hashlib.sha256
    hashes = []

    def counted(data=b""):
        if data == payload:
            hashes.append(1)
        return sha256(data)

    monkeypatch.setattr(hashlib, "sha256", counted)
    manifest = dict(entries=[([], len(payload))])
    target = tmp_path / "received"
    files.receive([Source()], target, manifest, lambda event: None)
    assert target.read_bytes() == payload
    assert len(hashes) == 1

    def corrupt(file, offset, data):
        file.seek(offset)
        return file.write(b"!" * len(data))

    monkeypatch.setattr(files, "write_at", corrupt)
    with pytest.raises(OSError, match="target gave back other bytes"):
        files.receive([Source()], tmp_path / "bad", manifest, lambda event: None)
    assert not (tmp_path / "bad").exists()


@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="requires directory search without read permission")
def test_merge_into_writable_directory_without_list_permission(folders):
    source, target = folders
    (source / "note").write_bytes(b"copied")
    target.chmod(0o300)
    try:
        if os.access(target, os.R_OK):
            pytest.skip("directory read permission is bypassed")
        with relay() as (_, grant):
            result = run_pair(source, target, grant)
        assert result["bytes"] == 6 and "extra_files_error" in result
        assert (target / "note").read_bytes() == b"copied"
        assert target.stat().st_mtime_ns == source.stat().st_mtime_ns
        assert target.stat().st_mode & 0o777 == 0o300
    finally:
        target.chmod(0o700)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions and file times")
def test_matching_small_files_need_no_space_for_replacements(folders):
    source, destination = folders
    inodes = {}
    for root in folders:
        for name in ("one", "two"):
            path = root / name
            path.write_bytes(name.encode())
            path.chmod(0o600)
            # A later atime survives a relatime read of the basis.
            os.utime(path, ns=(2_000_000_000_000_000_000, 1_600_000_000_000_000_000))
            if root == destination:
                path.read_bytes()
                if path.stat().st_atime_ns != 2_000_000_000_000_000_000:
                    pytest.skip("filesystem changes atime on every read")
                inodes[name] = path.stat().st_ino
    with relay() as (_, grant):
        result = run_pair(source, destination, grant)
    assert result["sent"] == 0
    assert {p.name: p.stat().st_ino for p in destination.iterdir()} == inodes


def test_source_without_hard_link_identity_cannot_merge_unrelated_files(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from dot_bridge import copy_peer

    source = tmp_path / "work"
    source.mkdir()
    for name, data in (("a", b"first"), ("b", b"second")):
        path = source / name
        path.write_bytes(data)
        os.link(path, tmp_path / name)

    lstat = Path.lstat

    def missing_identity(path):
        info = lstat(path)
        if path.parent == source:
            fields = {key: getattr(info, key) for key in dir(info) if key.startswith("st_")}
            return SimpleNamespace(**(fields | {"st_ino": 0}))
        return info

    monkeypatch.setattr(Path, "lstat", missing_identity)
    with pytest.raises(ValueError, match="identify the hard-linked source"):
        copy_peer.listed(source)


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory timestamp permissions")
def test_merge_reports_an_existing_directory_timestamp_refusal(tmp_path, monkeypatch):
    from dot_bridge import copy_files

    class Verify:
        def send(self, request):
            pass

        def recv(self):
            return b"verified"

    target = tmp_path / "shared"
    target.mkdir()
    original = os.utime

    def times(path, *args, **kwargs):
        fd = path if isinstance(path, int) else kwargs.get("dir_fd")
        if fd is not None and os.path.samestat(os.fstat(fd), target.stat()):
            raise PermissionError("Only the directory owner can set explicit times")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "utime", times)
    events = []
    rows = [([], None), (["note"], 0)]
    detail = {"0": dict(mode=0o755, times=[1_000_000_000, 1_000_000_000])}
    copy_files.receive([Verify()], target, dict(entries=rows, metadata=detail), events.append)
    assert (target / "note").is_file() and events[-1]["published"]
    warning = events[-1]["directory_time_warning"]
    assert "1 affected" in warning and {"notice": warning} in events


def metadata_pair(folders):
    src, dst = folders
    source, target = src / "file", dst / "file"
    data = b"verified" * (PIECE // 4)
    for path in (target, source):
        path.write_bytes(data)
    target.chmod(0o600)
    source.chmod(0o640)
    when = 1_700_000_000_000_000_000
    os.utime(source, ns=(when, when))
    return src, dst, target.stat()


@pytest.mark.parametrize("pull", [False, True])
def test_pc_tree_updates_the_existing_inode(folders, ssh_config, pull, monkeypatch, capsys):
    src, dst, original = metadata_pair(folders)
    conf = Path(ssh_config[-1]).read_text()
    monkeypatch.setattr(copy.compute_session, "ssh_config", lambda home: conf)
    operands = [f"copy-test.dbr:{src}", str(dst)] if pull else [str(src), f"copy-test.dbr:{dst}"]
    assert cli.main(["--codex-home", str(src.parent), "compute", "copy", "--streams", "2", "--json", *operands]) == 0
    assert json.loads(capsys.readouterr().out)["sent"] == 0
    result = (dst / "file").stat()
    assert os.path.samestat(result, original) and result.st_mtime_ns == (src / "file").stat().st_mtime_ns


def test_two_bundled_peers_update_the_existing_inode(folders):
    src, dst, original = metadata_pair(folders)
    with relay() as (_, grant):
        receipt = run_pair(src, dst, grant, streams=2, kinds=("lease", "lease"))
    assert receipt["sent"] == 0 and os.path.samestat(original, (dst / "file").stat())


@pytest.mark.parametrize("name", ["absent.dbr", "absent"])
def test_absent_lease_offline_has_json_recovery(tmp_path, monkeypatch, capsys, name):
    import errno

    def offline(*args, **kwargs):
        raise OSError(errno.ENETUNREACH, "Network is unreachable")

    monkeypatch.setattr(copy, "over_relay", offline)
    code = cli.main(["--codex-home", str(tmp_path), "compute", "copy", f"{name}:/a", "ssh://remote/b", "--json"])
    assert code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["reason"] == "no_active_record"
    assert "absent" in report["detail"] and "compute list --offline" in report["detail"]


def stalled_queue_size(proc):
    # The relay flushes its sample before forwarding the stalled frame.
    proc.kill()
    output, _ = proc.communicate(timeout=5)
    assert output.strip(), "Missing stalled relay queue sample"
    return int(output)


def test_missing_stall_sample_ends_the_check():
    with relay() as (proc, _), pytest.raises(AssertionError, match="queue sample"):
        stalled_queue_size(proc)


def test_single_stream_stays_below_relay_limit(folders):
    src, dst = (path / "bulk" for path in folders)
    src.write_bytes(os.urandom(50 * PIECE))
    with relay(stall=1) as (proc, grant):
        result = run_pair(src, dst, grant, streams=1)
        assert 0 < stalled_queue_size(proc) < 24 << 20
    assert result["sent"] == src.stat().st_size
    with src.open("rb") as a, dst.open("rb") as b:
        assert hashlib.file_digest(a, "sha256").digest() == hashlib.file_digest(b, "sha256").digest()


def test_stand_in_releases_pair_on_queue_overflow(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from fixtures import copy_relay

    monkeypatch.setattr(copy_relay, "LIMIT", 1)
    source = MagicMock()
    source.__aiter__.return_value = [b"xx"]
    source.close = AsyncMock()
    target = AsyncMock()

    async def check():
        await asyncio.wait_for(copy_relay.forward(source, target, 0, 0), timeout=1)
        source.close.assert_awaited_once_with(1013, "relay backpressure")
        target.send.assert_not_awaited()

    asyncio.run(check())
