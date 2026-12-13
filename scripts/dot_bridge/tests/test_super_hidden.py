# SPDX-License-Identifier: 0BSD
import pytest

from dot_bridge.supervise_store import checkpoint


@pytest.fixture
def profile(tmp_path):
    home = tmp_path / ".codex"
    home.mkdir()
    root = tmp_path / "workspace"
    (root / "supervise").mkdir(parents=True)
    args = {
        "action": "run",
        "job_id": "job1",
        "objective": "Regression test",
        "project_ids": ["supervise"],
    }
    return home, root, args


def test_hidden_profile_checkpoint(profile):
    home, root, args = profile
    with checkpoint(home, root, args) as (state, save):
        save()
        assert (home / "supervise" / "job1.json").is_file()

    for action in ("resume", "status"):
        with checkpoint(home, root, {"action": action, "job_id": "job1"}) as (s, _):
            assert s == state


def test_symlink_store_rejected(profile, tmp_path):
    home, root, args = profile
    target = tmp_path / "target"
    target.mkdir()
    try:
        (home / "supervise").symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Directory symlinks unavailable")

    with pytest.raises(ValueError), checkpoint(home, root, args):
        pass
    assert not list(target.iterdir())


def test_hidden_project_id_rejected(profile):
    home, root, args = profile
    (root / ".hidden").mkdir()
    args["project_ids"] = [".hidden"]

    with pytest.raises(ValueError, match="Invalid project ID"), checkpoint(home, root, args):
        pass
