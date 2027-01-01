import json
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("event,old", [("after_up", None), ("after_replace", "previous")])
def test_hook_gets_one_public_record_and_failure_is_remembered(tmp_path, monkeypatch, event, old):
    from dot_bridge import compute_hooks as hooks, compute_fleet_look

    (tmp_path / "config.toml").write_text(f'[dot_bridge.compute]\n{event} = ["my-program", "one argument"]')
    member = dict(alias="sample", group={"name": "crew"}, routes={"portal": {"ok": True, "credential": "private"}})
    row = {"compute": member}
    manager = SimpleNamespace(home=tmp_path, record=lambda h: row)
    monkeypatch.setattr(compute_fleet_look, "change", lambda m, h, edit: edit(member) or row)
    called = []

    def run(argv, **options):
        called.append((argv, options))
        return SimpleNamespace(returncode=9)

    monkeypatch.setattr(hooks.subprocess, "run", run)
    warning = hooks.run(manager, event, "current", old)
    assert "exit 9" in warning and warning in hooks.warnings(member)
    hooks.run(manager, event, "current", old)
    (call,) = called
    argv, options = call
    assert argv == ["my-program", "one argument"] and options["timeout"] == 60 and not options.get("shell")
    assert len(options["input"].splitlines()) == 1
    assert json.loads(options["input"]) == dict(
        name="sample", old_handle=old, new_handle="current", profile=str(tmp_path), group="crew", ways=["portal"]
    )


def test_timer_commit_and_cli_share_one_hook(tmp_path, monkeypatch):
    import time
    from dot_bridge import compute_admission as admission, compute_hooks as hooks, compute_fleet_look, compute_lifecycle

    (tmp_path / "config.toml").write_text('[dot_bridge.compute]\nafter_up = ["notify"]')
    member = dict(recovery_certifying=True, checks_completed_at=time.time())
    row = {"compute": member}
    manager = SimpleNamespace(home=tmp_path, record=lambda h: row)
    monkeypatch.setattr(admission, "commit", lambda *args: member.update(admission="admitted") or row)
    monkeypatch.setattr(compute_fleet_look, "change", lambda m, h, edit: edit(member) or row)
    called = []
    monkeypatch.setattr(
        hooks.subprocess, "run", lambda argv, **kw: called.append(argv) or SimpleNamespace(returncode=0)
    )
    compute_lifecycle.commit_recovery(manager, "current", row)
    assert called == [["notify"]]
    hooks.run(manager, "after_up", "current")
    assert called == [["notify"]]
