"""The group door edits an SSH user's real files in an isolated home."""

import os
import stat
import sys

import pytest

if sys.platform != "linux":
    pytest.skip("The group door runs on Linux", allow_module_level=True)

from dot_bridge import group_door as group

TEAM = "# Written by dot_bridge: the other machines of this group.\n# machine peer\nHost peer\n"


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    top = tmp_path / "door"
    top.mkdir()
    monkeypatch.setattr(group, "TOP", top)
    return tmp_path / ".ssh/config"


@pytest.mark.parametrize(
    "original", [None, b"", b"Host mine\r\n  User me\r\n# last", b"# " + group.CONFIG_LINE + group.CONFIG_LINE]
)
@pytest.mark.parametrize("linked", [False, True])
def test_join_twice_then_leave(config, original, linked):
    config.parent.mkdir()
    target = config.parent.parent / "linked config" if linked else config
    if linked:
        config.symlink_to(target)
    if original is not None:
        target.write_bytes(original)
        target.chmod(0o640)
    for _ in range(2):
        group.ssh_config(TEAM)
    assert (config.parent / "dot-bridge-group.conf").read_text() == TEAM
    group.ssh_config(None)
    assert config.is_symlink() == linked
    if original is None:
        assert not target.exists()
    else:
        assert target.read_bytes() == original
        assert stat.S_IMODE(target.stat().st_mode) == 0o640


def test_user_edit_after_join(config):
    group.ssh_config(TEAM)
    config.write_bytes(b"# new first\r\n" + config.read_bytes().replace(b"\n", b"\r\n") + b"Host new")
    config.chmod(0o644)
    group.ssh_config(None)
    assert config.read_bytes() == b"# new first\r\nHost new"
    assert stat.S_IMODE(config.stat().st_mode) == 0o644


@pytest.mark.parametrize("interrupt_at", ["dot-bridge-group.conf", "config"])
def test_leave_after_interrupted_join(config, monkeypatch, interrupt_at):
    replace = os.replace

    def interrupt(src, dst):
        if dst.name == interrupt_at:
            raise OSError("interrupted")
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            group.ssh_config(TEAM)
    group.ssh_config(None)
    assert not config.parent.exists()


def test_unrelated_include_file(config):
    config.parent.mkdir()
    own = config.with_name("dot-bridge-group.conf")
    own.write_bytes(b"Host mine")
    with pytest.raises(OSError, match="dot-bridge-group.conf"):
        group.ssh_config(TEAM)
    group.ssh_config(None)
    assert own.read_bytes() == b"Host mine"
    assert not config.exists()


def test_process_exit_after_config_publish(config, monkeypatch):
    publish = os.replace
    pid = os.fork()
    if pid == 0:

        def crash(src, dst):
            publish(src, dst)
            if dst == config:
                os._exit(75)

        try:
            os.replace = crash
            group.ssh_config(TEAM)
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 75
    assert config.read_bytes() == group.CONFIG_LINE
    group.ssh_config(None)
    assert not config.parent.exists()


def test_old_installation_preserves_config_of_unknown_origin(config):
    config.parent.mkdir()
    config.write_bytes(group.CONFIG_LINE)
    config.with_name("dot-bridge-group.conf").write_text(TEAM)
    (group.TOP / "sshd_config").touch()
    group.ssh_config(None)
    assert config.read_bytes() == b""
    assert not config.with_name("dot-bridge-group.conf").exists()


@pytest.mark.parametrize("first_link", [False, True])
def test_sync_follows_replaced_config_link(config, first_link):
    config.parent.mkdir()
    first = config.with_name("first") if first_link else config
    if first_link:
        config.symlink_to(first)
    first.write_bytes(b"Host first")
    group.ssh_config(TEAM)
    config.unlink()
    second = config.with_name("second")
    second.write_bytes(b"Host second")
    config.symlink_to(second)
    group.ssh_config(TEAM)
    assert config.read_bytes() == group.CONFIG_LINE + b"Host second"
    group.ssh_config(None)
    assert config.is_symlink()
    assert second.read_bytes() == b"Host second"
    if first_link:
        assert first.read_bytes() == b"Host first"
