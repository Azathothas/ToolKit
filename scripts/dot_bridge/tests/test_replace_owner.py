# SPDX-License-Identifier: 0BSD
"""What a copy cannot bring over is found and named before a machine is bought, all of it at once."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from dot_bridge import compute_replace as swap, compute_replace_work as work, replace_files as files
from dot_bridge.errors import BridgeError

linux = pytest.mark.skipif(sys.platform == "win32", reason="Runs on a Linux lease")


def special_below(folder):
    """How many entries have something beside their owner. They are listed too, and the image of a machine decides how
    many its own folders have: none on a leased machine, more than a thousand on one of GitHub."""

    def special(path):
        mode, link = path.lstat().st_mode, path.is_symlink()
        strange = not (link or path.is_dir() or path.is_file())
        return bool(strange or not link and mode & 0o7000 or os.listxattr(path, follow_symlinks=False))

    return sum(special(path) for path in folder.rglob("*"))


@linux
def test_what_is_special_below_a_folder_of_somebody_else_is_listed_each_once(tmp_path, monkeypatch):
    """Without root nobody can give a file away. So the group of this user is another one here, for every entry."""
    theirs = tmp_path / "workspace/theirs"
    (theirs / "shared/deep").mkdir(parents=True)
    for name in ("plain", "shared/noted", "shared/deep/plain"):
        (theirs / name).write_text(name)
    (theirs / "link").symlink_to("plain")
    (theirs / "shared").chmod(0o2755)
    os.mkfifo(theirs / "shared/deep/pipe")
    os.setxattr(theirs / "shared/noted", "user.note", b"1")
    assert (theirs / "shared").stat().st_mode & 0o7000 == 0o2000
    inherited = (theirs / "shared/deep").stat().st_mode & 0o7000  # Made before the bit was set.
    assert not inherited and special_below(theirs) == 3
    group = os.getgid()
    monkeypatch.setattr(files.os, "getgid", lambda: group + 1)
    found = files.survey(tmp_path / "workspace")
    assert found["listed"] == 1 + special_below(theirs) and found["count"] == 1 + 7
    kinds = {Path(entry["path"]).name: entry["kinds"] for entry in found["entries"]}
    assert kinds == {
        "theirs": ["owner"],
        "shared": ["bits", "owner"],
        "noted": ["lists", "owner"],
        "pipe": ["special", "owner"],
    }


@linux
def test_a_real_second_owner_is_counted_and_named_once():
    """The system folders of the test machine belong to root and this user does not: a real second owner."""
    root = Path("/usr/share")
    if os.getuid() == 0 or (root / "doc").stat().st_uid != 0:
        pytest.skip("needs a user that is not root")
    found = files.survey(root, exclude=[p.name for p in root.iterdir() if p.name != "doc"])
    # Only the top folder is listed for its owner, everything below it is counted.
    assert found["count"] > 10 and found["listed"] == 1 + special_below(root / "doc")
    assert found["entries"][0]["path"] == "/usr/share/doc" and "belongs to root:root" in found["entries"][0]["why"]
    assert found["tops"] == ["/usr/share/doc"] and found["owner"] == files.named(os.getuid(), os.getgid())
    with pytest.raises(files.Unmovable, match="belongs to root:root"):
        files.pack(root / "doc", Path("/nowhere/x.tar"), "0" * 64)


@linux
def test_every_other_kind_is_found_in_one_look(tmp_path):
    root = tmp_path / "workspace"
    (root / "app" / "deep").mkdir(parents=True)
    (root / "fixed").mkdir()
    for name in ("plain", "bits", "closed", "list"):
        (root / "app" / name).write_text(name)
    os.mkfifo(root / "app/deep/pipe")
    os.symlink("/etc/passwd", root / "app/link")  # Its target belongs to root. The link itself does not.
    os.chmod(root / "app/bits", 0o4755)
    os.chmod(root / "app/closed", 0)
    os.chmod(root / "fixed", 0o555)
    kinds = {"bits": ["bits"], "closed": ["unreadable"], "pipe": ["special"], "fixed": ["fixed"]}
    try:
        os.setxattr(root / "app/list", "user.note", b"1")
        kinds["list"] = ["lists"]
    except OSError:
        pass  # This file system has none.
    try:
        found = files.survey(root)
        assert {Path(e["path"]).name: e["kinds"] for e in found["entries"]} == kinds and found["count"] == len(kinds)
        assert files.survey(root / "app/link", whole=False)["count"] == 0
    finally:
        os.chmod(root / "fixed", 0o755)


def test_owners_from_a_stand_in(tmp_path, monkeypatch):
    """This machine cannot make files of others, so lstat tells of some: the folder of a database, and one file."""
    for name in ("db/data", "app/out"):
        (tmp_path / name).mkdir(parents=True)
        (tmp_path / name / "file").write_text("x")
    real = Path.lstat
    ours = tmp_path.stat()

    def lstat(path):
        info = real(path)
        name = path.relative_to(tmp_path).as_posix() if path.is_relative_to(tmp_path) else ""
        other = (999, 999) if name.startswith("db/data") else (ours.st_uid, 0x7FFF) if name == "app/out/file" else None
        if not other:
            return info
        return SimpleNamespace(st_mode=info.st_mode, st_uid=other[0], st_gid=other[1], st_size=info.st_size)

    fake = SimpleNamespace(**{n: getattr(os, n) for n in ("access", "R_OK", "W_OK", "X_OK")})
    fake.getuid, fake.getgid, fake.listxattr = lambda: ours.st_uid, lambda: ours.st_gid, lambda *a, **k: []
    monkeypatch.setattr(files, "os", fake)
    monkeypatch.setattr(Path, "lstat", lstat)
    found = files.survey(tmp_path)
    assert found["count"] == 3 and [Path(e["path"]).name for e in found["entries"]] == ["file", "data"]
    assert [e["kinds"] for e in found["entries"]] == [["owner"], ["service"]]
    assert [Path(top).name for top in found["tops"]] == ["app"]  # A chown of the database folder would break it.


@linux
@pytest.mark.parametrize("top", ["root", "ours"])
def test_no_chown_goes_over_the_data_of_a_service(tmp_path, monkeypatch, top):
    """Docker makes volumes and volumes/db as root, and the database takes volumes/db/data for its own user."""
    for name in ("volumes/db/data", "volumes/logs", "plain"):
        (tmp_path / name).mkdir(parents=True)
        (tmp_path / name / "file").write_text("x")
    real, ours = Path.lstat, tmp_path.stat()

    def lstat(path):
        info = real(path)
        name = path.relative_to(tmp_path).as_posix() if path.is_relative_to(tmp_path) else ""
        uid = 999 if name.startswith("volumes/db/data") else 0 if name.startswith("volumes") else ours.st_uid
        if name == "volumes" and top == "ours":
            uid = ours.st_uid
        return SimpleNamespace(
            st_mode=info.st_mode, st_uid=uid, st_gid=ours.st_gid if uid == ours.st_uid else uid, st_size=info.st_size
        )

    fake = SimpleNamespace(**{n: getattr(os, n) for n in ("access", "R_OK", "W_OK", "X_OK")})
    fake.getuid, fake.getgid, fake.listxattr = lambda: ours.st_uid, lambda: ours.st_gid, lambda *a, **k: []
    monkeypatch.setattr(files, "os", fake)
    monkeypatch.setattr(Path, "lstat", lstat)
    found = files.survey(tmp_path)
    data = str(tmp_path / "volumes/db/data")
    assert found["services"] == [data] and data in [e["path"] for e in found["entries"]]
    monkeypatch.setattr(work, "remote", lambda m, i, h, verb: found)
    manager = SimpleNamespace(record=lambda h: {"compute": {"guest_options": {}}})
    lines = work.movable(manager, {"handle": "old"})["lines"]
    advice = [line for line in lines if "sudo chown" in line]
    assert any("pg_dump" in line and "volumes/db/data" in line for line in lines)
    assert not any(name in line for line in advice for name in ("volumes ", "volumes/db")) and len(advice) == (
        top == "ours"
    )


FOUND = dict(
    owner="user:user",
    count=7,
    listed=2,
    tops=["/workspace/db", "/workspace/my app"],
    services=["/workspace/db"],
    services_left=0,
    entries=[
        dict(path="/workspace/db", kinds=["service"], why="belongs to 999:999"),
        dict(path="/workspace/my app/x", kinds=["owner"], why="belongs to user:root"),
    ],
)


@pytest.mark.parametrize("guest", [True, False])
def test_the_words_name_the_paths_and_what_to_do(monkeypatch, guest):
    row = {"compute": {"guest_options": {}} if guest else {}}
    manager = SimpleNamespace(record=lambda h: row)
    monkeypatch.setattr(work, "remote", lambda m, i, h, verb: FOUND)
    text = "\n".join(work.movable(manager, {"handle": "old"})["lines"])
    assert "/workspace/db belongs to 999:999" in text and "database" in text
    command = "sudo chown -hR user:user '/workspace/my app/x'"
    assert "pg_dump" in text and not any("chown" in l and "/workspace/db" in l for l in text.splitlines())
    assert (command in text) == guest and ("no sudo" in text) == (not guest)
    many = dict(
        FOUND,
        services=[],
        listed=900,
        entries=[dict(FOUND["entries"][1], path=f"/workspace/my app/{n}") for n in range(20)],
    )
    monkeypatch.setattr(work, "remote", lambda m, i, h, verb: many)
    found = work.movable(manager, {"handle": "old"})
    assert "and 892 more" in found["lines"] and ("'/workspace/my app'" in "\n".join(found["lines"])) == guest


@pytest.mark.parametrize("yes", [False, True])
def test_preview_and_preflight_refuse_before_a_purchase(tmp_path, monkeypatch, yes):
    """Seen live: one file of agent:root. Four machines were bought and it failed after 13 minutes without a name."""
    from contextlib import nullcontext

    row = dict(state="running", compute=dict(alias="dev", admission="admitted", guest_options={}))
    manager = SimpleNamespace(home=tmp_path, path=tmp_path / "l", record=lambda h: row, records=lambda: {"old": row})
    monkeypatch.setattr(swap, "snapshot", lambda *a: [dict(handle="old", alias="dev", generation="old", disk="d")])
    monkeypatch.setattr(swap, "local", lambda *a: None)
    monkeypatch.setattr(swap, "was_admitted", lambda row: True)
    monkeypatch.setattr(swap, "answers", lambda *a: True)
    monkeypatch.setattr(swap.end, "identity", lambda *a: row["compute"])
    monkeypatch.setattr(swap.end, "holdings", lambda *a: None)
    monkeypatch.setattr(swap.end.compute_writers, "activity", lambda *a, **k: nullcontext())
    monkeypatch.setattr(work, "workspace_idle", lambda *a: None)
    monkeypatch.setattr(work, "remote", lambda m, i, h, verb: FOUND if len(i["id"]) == 24 else pytest.fail(verb))
    monkeypatch.setattr(swap.candidates, "admit", lambda *a: pytest.fail("bought a batch"))
    report, code = swap.command(manager, "dev", yes=yes)
    machine = report["machines"][0]
    assert code == 1 and machine["reason"] == "replacement_unverified" and machine["unmovable"]["count"] == 7
    assert machine["state"] == ("kept" if yes else "blocked")
    text = swap.display(report)
    assert "7 entries in /workspace cannot be moved" in text and "Nothing was leased" in text and "sudo chown" in text
    assert yes or "This buys 0 machines." in text
    json.dumps(report)


def test_later_in_the_swap_the_paid_machine_is_named(monkeypatch):
    monkeypatch.setattr(work, "remote", lambda m, i, h, verb: FOUND)
    manager = SimpleNamespace(record=lambda h: {"compute": {}})
    item = dict(handle="old", winner="slot", candidates={"slot": {"handle": "new"}})
    with pytest.raises(BridgeError) as caught:
        work.copy(manager, item, lambda: None)
    text = str(caught.value)
    assert "/workspace/db belongs to 999:999" in text and "Nothing on the source was changed" in text
    assert (
        "slot waits for the same command and costs" in text
        and "compute down slot --yes ends it" in text
        and len(text) < 500
    )


@pytest.mark.parametrize("change", ["corrected", "arrived", "new", "vanished", "trial", "foreign", "used"])
def test_the_same_command_goes_on_after_any_change_of_the_source(monkeypatch, change):
    """Seen live: after a copy that broke off each saved file refused the paid machine, at every repeat."""
    from dot_bridge import compute_fleet_end

    a, b, c = (letter * 64 for letter in "abc")
    source, dest, sent = {"app": a, "db": b}, {"app": a}, []
    monkeypatch.setattr(work, "require_movable", lambda *a: None)
    monkeypatch.setattr(work, "inventory", lambda m, i, worker, names=(): dict(source if worker == "old" else dest))
    monkeypatch.setattr(compute_fleet_end, "holdings", lambda *a: (dict(containers=[], missed=[]), None))

    def remote(m, i, handle, verb, name, value=None):
        sent.append((verb, handle, name, (value or "-")[0]))
        if verb == "install":
            assert name not in dest
            dest[name] = value
        if verb == "aside":
            assert handle == "new"
            return change != "used" and bool(dest.pop(name))
        return f"/home/user/.cache/dot-bridge/replace-op/{value}.tar"

    monkeypatch.setattr(work, "remote", remote)
    monkeypatch.setattr(work.compute_copy, "command", lambda *a: ({}, 0))
    item = dict(id="op", handle="old", winner="slot", candidates={"slot": {"handle": "new"}})
    item.update(files=dict(source), transferring="db", copied={"app": a})
    if change == "vanished":
        del source["app"]
    elif change == "corrected":
        source["db"] = c
    elif change == "new":
        source["later"] = c
    else:
        source["app"] = c
    if change == "trial":
        item["trial_inputs"] = {"app": a}
    if change == "foreign":  # Not what was copied: a program on the new machine changed it.
        dest["app"] = "d" * 64
    manager = SimpleNamespace(record=lambda h: {"compute": {}})
    if change in ("trial", "used"):
        with pytest.raises(BridgeError) as caught:
            work.copy(manager, item, lambda: None)
        assert caught.value.code == "replacement_conflict" and "compute down slot --yes" in str(caught.value)
        return
    work.copy(manager, item, lambda: None)
    assert dest == source == item["files"] and "transferring" not in item
    assert (("aside", "new", "app", "o") in sent) == (change == "arrived")  # Only what the source has newer is deleted.
    assert (("aside", "new", "app", "-") in sent) == (change in ("foreign", "vanished"))


@pytest.mark.parametrize("changes", [1, 2, 3])
def test_a_file_saved_after_the_copy_begins_it_anew(monkeypatch, changes):
    from contextlib import nullcontext

    item = dict(id="op", handle="old", alias="dev", stage="inspect", winner="slot", files={"app": "0" * 64})
    item["candidates"] = {"slot": {"handle": "new"}}
    seen, state = [], dict(source=1, copied=0)
    order = ["copy", "trial", "inspect", "complete"]
    plan = SimpleNamespace(save=lambda d: None, advance=lambda d, i: i.update(stage=order[order.index(i["stage"]) + 1]))
    manager = SimpleNamespace(record=lambda h: {"state": "running", "compute": {}})

    def inventory(m, i, worker, names=()):
        return {"app": str(state["source" if worker == "old" else "copied"]) * 64}

    def copy(m, i, save):
        seen.append("copy")
        state["copied"] = state["source"]
        i["files"] = inventory(m, i, "old")
        state["source"] += seen.count("copy") < changes  # And the user saves once more.

    monkeypatch.setattr(swap.end, "exclusion", lambda *a: nullcontext())
    monkeypatch.setattr(work, "inventory", inventory)
    monkeypatch.setattr(work, "remote", lambda *a: {})
    monkeypatch.setattr(work, "trial", lambda *a: None)
    monkeypatch.setattr(swap.end, "inspect", lambda m, i: work.verify(m, i))
    monkeypatch.setattr(swap.tailnet, "prepare", lambda *a: None)
    monkeypatch.setattr(swap.end, "holdings", lambda *a: seen.append("jobs"))
    monkeypatch.setattr(work, "workspace_idle", lambda *a: seen.append("editor"))
    monkeypatch.setattr(work, "copy", copy)
    if changes == 3:
        with pytest.raises(BridgeError, match="Files keep changing.*Stop what writes there.*/workspace/app on dev"):
            swap.proceed(manager, plan, {}, item)
        assert item["stage"] == "copy"  # The same command goes on later, with the same machine.
        return
    swap.proceed(manager, plan, {}, item)
    assert item["stage"] == "complete" and state["copied"] == state["source"]
    assert seen == ["jobs", "editor", "copy"] * changes  # Both are looked at again before each copy.


@linux
def test_a_change_while_it_is_read_is_told_apart(tmp_path, monkeypatch):
    (tmp_path / "file").write_text("1")
    seen = {tmp_path / "file": files.stamp(tmp_path / "file")}
    (tmp_path / "file").write_text("22")
    with pytest.raises(files.Changed):
        files.unchanged(seen)
    (tmp_path / "file").unlink()
    with pytest.raises(files.Changed):
        files.unchanged(seen)


@linux
def test_a_link_in_a_read_only_folder_arrives(tmp_path):
    """Found beside the owner: the new machine could not make the link, after the purchase and without a name."""
    for name in ("source", "dest"):
        (tmp_path / name).mkdir()
    folder = tmp_path / "source/app/fixed"
    folder.mkdir(parents=True)
    os.symlink("x", folder / "link")
    (folder / "x").write_text("x")
    os.chmod(folder, 0o555)
    try:
        assert files.survey(tmp_path / "source")["count"] == 0
        digest = files.inventory(tmp_path / "source")["app"]
        files.pack(tmp_path / "source/app", tmp_path / "a.tar", digest)
        files.install(tmp_path / "dest/app", tmp_path / "a.tar", digest)
        arrived = tmp_path / "dest/app/fixed"
        assert files.inventory(tmp_path / "dest") == {"app": digest} and os.readlink(arrived / "link") == "x"
        assert arrived.stat().st_mode & 0o777 == 0o555
        assert abs(arrived.stat().st_mtime - folder.stat().st_mtime) < 0.001
    finally:
        for path in (folder, tmp_path / "dest/app/fixed"):
            if path.exists():
                os.chmod(path, 0o755)


def test_a_closed_folder_of_a_database_is_named(tmp_path, monkeypatch):
    """Seen live: postgres makes its folder with mode 0700 for uid 999. It was refused as "could not complete inventory"."""
    (tmp_path / "db").mkdir()
    ours, real = tmp_path.stat(), Path.lstat

    def lstat(path):
        info = real(path)
        return (
            SimpleNamespace(st_mode=info.st_mode & ~0o777 | 0o700, st_uid=999, st_gid=999, st_size=0)
            if path.name == "db"
            else info
        )

    def closed(path):
        if path.name == "db":
            raise PermissionError(13, "closed")
        return listing(path)

    fake = SimpleNamespace(**{n: getattr(os, n) for n in ("access", "R_OK", "W_OK", "X_OK")})
    fake.getuid, fake.getgid, fake.listxattr = lambda: ours.st_uid, lambda: ours.st_gid, lambda *a, **k: []
    listing = Path.iterdir
    monkeypatch.setattr(files, "os", fake)
    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(Path, "iterdir", closed)
    found = files.survey(tmp_path)
    assert found["count"] == 1 and found["entries"][0]["kinds"] == ["service"] and "999" in found["entries"][0]["why"]
    monkeypatch.setattr(work, "remote", lambda m, i, h, verb: found)
    with pytest.raises(BridgeError) as caught:
        work.require_movable(SimpleNamespace(record=lambda h: {"compute": {"guest_options": {}}}), {"handle": "old"})
    text = "\n".join([str(caught.value), *caught.value.details["unmovable"]["lines"]])
    assert "db belongs to 999" in text and "pg_dump" in text and "chown" not in text


@pytest.mark.parametrize("words", [["ssh"], ["copy"], ["job", "start"], ["keep"], ["assign"]])
def test_no_use_by_name_takes_a_paid_machine_out_of_an_open_replacement(tmp_path, monkeypatch, words):
    """Seen live: a message sent the person to the winner, the login took it, and four machines had to be bought again."""
    from dot_bridge import cli, compute_fleet_look, compute_fleet_mark as mark, compute_session

    new = "env-" + "b" * 32
    member = dict(alias="swap-1", generation=new, fleet="op", replacement_id="op")
    row = dict(state="running", compute=member)
    rows = {new: row, "old": dict(state="running", compute=dict(alias="dev", workspace_id="d"))}
    manager = SimpleNamespace(
        home=tmp_path, path=tmp_path / "leases.json", records=lambda **k: rows, record=lambda h, **k: rows.get(h)
    )
    monkeypatch.setattr(compute_fleet_look, "change", lambda m, h, edit: edit(member))
    monkeypatch.setattr(compute_session, "resolve_handle", lambda *a, **k: new)
    args = SimpleNamespace(
        compute_action=words[0], handle="swap-1", more_handles=[], lease="swap-1", job_action="start"
    )
    args.source, args.destination, args.copy_to = "swap-1.dbr:/x", str(tmp_path), []
    used = ["swap-1"] if words == ["assign"] else cli._used_leases(args, manager)
    assert used and not cli._used_leases(
        SimpleNamespace(compute_action="job", job_action="log", lease="swap-1"), manager
    )
    journal = dict(sources=[dict(id="op", alias="dev", handle="old", disk="d", stage="copy")])
    (tmp_path / "compute-replace.json").write_text(json.dumps(journal))
    with pytest.raises(BridgeError) as caught:
        mark.take(manager, used)
    text = str(caught.value)
    assert "open replacement of dev" in text and "on dev." in text and "compute down swap-1 ends it" in text
    assert member["fleet"] == "op" and "fleet_was" not in member
    for closed in (dict(journal, finished=True), dict(sources=[dict(journal["sources"][0], stage="complete")])):
        (tmp_path / "compute-replace.json").write_text(json.dumps(closed))
        assert mark.open_replacement(manager, member) is None
    mark.take(manager, used)
    assert "fleet" not in member


@pytest.mark.parametrize("broken", ["install", "pack", "conflict", "mount", "late", "removed"])
def test_no_message_sends_a_person_to_the_new_machine(monkeypatch, broken):
    """Seen live: "Inspect the workspace on HANDLE" named the winner, and the login cost the whole replacement."""
    from dot_bridge import compute_fleet_look

    old, new = ("env-" + c * 32 for c in "ab")
    source, dest = {"db": "b" * 64}, {}
    item = dict(id="op", alias="dev", handle=old, winner="swap-1", candidates={"swap-1": {"handle": new}})
    monkeypatch.setattr(work, "require_movable", lambda *a: None)
    monkeypatch.setattr(work, "recorded_disk", lambda m, i, handle: (handle, {"machine_id": "d"}))

    def on_machine(manager, handle, argv, limit):
        verb = argv[4]
        if verb == broken:
            return {"exit_code": 1}
        if verb == "inventory":
            return (
                {"exit_code": 42}
                if broken == "mount"
                else {"exit_code": 0, "stdout": json.dumps(source if handle == old else dest)}
            )
        if verb == "repos":
            return {"exit_code": 0, "stdout": "{}"}
        return {"exit_code": 0, "stdout": json.dumps(f"/home/user/.cache/dot-bridge/replace-op/{argv[-1]}.tar")}

    monkeypatch.setattr(compute_fleet_look, "on_machine", on_machine)
    monkeypatch.setattr(work.compute_copy, "command", lambda *a: ({}, 0))
    monkeypatch.setattr(work, "set_aside", lambda *a, **k: [])  # Something on the new machine uses it.
    if broken == "conflict":
        dest["db"] = "c" * 64
    if broken == "removed":
        dest["db"], item["files"] = source.pop("db"), {"db": "b" * 64}
    if broken == "late":
        dest["db"], item["files"], source["db"] = "b" * 64, {"db": "b" * 64}, "c" * 64
    with pytest.raises(BridgeError) as caught:
        (work.verify if broken == "late" else work.copy)(None, item, *([] if broken == "late" else [lambda: None]))
    text = str(caught.value)
    assert "compute ssh dev -- ls -la /workspace" in text and "compute ssh swap-1" not in text and new not in text
    assert "swap-1" in text and "compute down swap-1" in text and len(text) < 500
    assert broken in ("mount", "removed") or "/workspace/db" in text


@pytest.mark.parametrize("case", ["root", "clone", "closed", "refused", "container", "used", "extra"])
@pytest.mark.parametrize("guest", [True, False])
def test_what_the_setup_made_gives_way_to_the_entry_of_the_source(monkeypatch, case, guest):
    """Our own advice led there: chown on the source, four machines bought, and the setup made the folder as root again."""
    from dot_bridge import compute_fleet_end, compute_fleet_look

    source, dest, sent = {"app": "a" * 64}, {"app": "c" * 64, "tools": "d" * 64}, []
    row = {"compute": {"guest_options": {}} if guest else {}}
    item = dict(id="op", alias="dev", handle="old", winner="swap-1", candidates={"swap-1": {"handle": "new"}})
    if case == "extra":
        source.clear()
    if case == "closed":
        item["setup"] = "e" * 64
    monkeypatch.setattr(work, "require_movable", lambda *a: None)
    monkeypatch.setattr(work, "recorded_disk", lambda *a: (row, {"machine_id": "d"}))
    held = dict(containers=["box"] if case == "container" else [], missed=[])
    monkeypatch.setattr(compute_fleet_end, "holdings", lambda *a: (held, None))
    monkeypatch.setattr(work.compute_copy, "command", lambda *a: ({}, 0))

    def on_machine(manager, asked, argv, limit):
        sudo = argv[0] == "sudo"
        verb, args = (argv[7:] if sudo else argv[4:])[0], (argv[7:] if sudo else argv[4:])[4:]
        assert sudo == (verb == "aside" and guest)
        sent.append(verb)
        out = f"/home/user/.cache/dot-bridge/replace-op/{args[-1] if args else ''}.tar"
        if verb == "inventory":
            out = dest if sent.count("inventory") % 2 == 0 else source
            if case == "closed" and out is dest and "app" in dest:
                return {"exit_code": 1}  # The login user cannot list it.
        if verb == "survey":
            out = dict(entries=[dict(path=f"/workspace/{name}/x") for name in ("app", "tools")])
        if verb == "aside" and case == "refused":
            return {"exit_code": 1}
        if verb == "aside":
            out = case != "used"
            if out:
                del dest[args[0]]
        if verb == "install":
            dest[args[0]] = args[1]
        return {"exit_code": 0, "stdout": json.dumps(out)}

    monkeypatch.setattr(compute_fleet_look, "on_machine", on_machine)
    manager = SimpleNamespace(record=lambda h: row)
    if case in ("root", "clone", "closed", "extra"):
        work.copy(manager, item, lambda: None)
        assert dest == {**source, "app": source.get("app", "c" * 64), "tools": "d" * 64}  # The rest of the setup stays.
        assert item.get("set_aside", []) == ([] if case == "extra" else ["app"])
        return
    with pytest.raises(BridgeError) as caught:
        work.copy(manager, item, lambda: None)
    assert caught.value.code == "replacement_conflict" and dest["app"] == "c" * 64 and "install" not in sent


@linux
def test_a_rename_keeps_what_was_set_aside_and_waits_for_no_program(tmp_path):
    import subprocess

    for turn in (1, 2):
        (tmp_path / "app").mkdir()
        (tmp_path / "app/file").write_text(str(turn))
        assert files.aside(tmp_path / "app", tmp_path)
        assert (tmp_path / f"setup-{turn}/file").read_text() == str(turn) and not (tmp_path / "app").exists()
    (tmp_path / "app").mkdir()
    with subprocess.Popen(["sleep", "60"], cwd=tmp_path / "app") as child:
        try:
            assert not files.aside(tmp_path / "app", tmp_path) and (tmp_path / "app").is_dir()
        finally:
            child.kill()


def broken_swap(tmp_path, monkeypatch, stage="copy", winner="slot"):
    """The journal of dev stands open, with a paid new machine, and the registry has all of them."""
    names = ["slot", "b", "c", "e"]
    rows = {
        h: dict(state="running", compute=dict(alias=h, fleet="op", replacement_id="op"))
        for h in ("n1", "n2", "n3", "n4")
    }
    rows["old"] = dict(state="running", compute=dict(alias="dev"))
    receipts, ended = {}, []
    manager = SimpleNamespace(home=tmp_path, path=tmp_path / "leases.json", records=lambda: rows, record=rows.get)
    manager.released_status = receipts.get

    def end(manager, fleet, handle):
        rows.pop(handle)
        receipts[handle] = dict(status="released", replacement_id="op")
        ended.append(handle)

    monkeypatch.setattr(swap.candidates.compute_fleet, "end_one", end)
    slots = {n: {"handle": f"n{i + 1}"} for i, n in enumerate(names)}
    if winner:
        for name in names[1:]:
            slots[name]["ended"] = bool(rows.pop(slots[name]["handle"]))
    item = dict(
        id="op", handle="old", alias="dev", generation="old", stage=stage, names=names, candidates=slots, trial_id="0"
    )
    item.update({"winner": winner} if winner else {})
    plan = swap.Plan(tmp_path)
    plan.save(dict(schema="compute-replace/1", target="dev", scope=None, sources=[item]))
    return SimpleNamespace(manager=manager, rows=rows, receipts=receipts, ended=ended, plan=plan)


@pytest.mark.parametrize("winner,confirmed", [("slot", True), ("slot", False), (None, True)])
def test_the_end_of_the_new_machine_gives_the_replacement_up(tmp_path, monkeypatch, winner, confirmed):
    """Seen live: it took three commands, the second said that no record confirms an end that the service had confirmed."""
    s = broken_swap(tmp_path, monkeypatch, "copy" if winner else "measure", winner)
    s.rows.pop("n1")
    if confirmed:
        s.receipts["n1"] = dict(status="released", replacement_id="op")
    said = []
    swap.after_end(s.manager, "n1", said.append)
    data = json.loads(s.plan.path.read_text())
    first = data["sources"][0]["candidates"]["slot"]
    assert data["finished"] and "given up" in said[0] and "dev stays as it is" in said[0]
    assert bool(first.get("ended")) == confirmed and bool(first.get("unconfirmed")) != confirmed
    assert s.ended == ([] if winner else ["n2", "n3", "n4"]) and set(s.rows) == {"old"}
    assert s.plan.open("another", lambda: [])["sources"] == []


@pytest.mark.parametrize("case", ["spare", "after", "running"])
def test_nothing_else_gives_a_replacement_up(tmp_path, monkeypatch, case):
    s = broken_swap(tmp_path, monkeypatch, "publish" if case == "after" else "copy")
    if case != "spare":
        s.rows.pop("n1")
    before = s.plan.path.read_text()
    if case == "running":
        with swap.Plan(tmp_path).lock:
            swap.after_end(s.manager, "n1", pytest.fail)
    else:
        swap.after_end(s.manager, "n2", pytest.fail)
    assert s.plan.path.read_text() == before


def test_compute_down_reaches_it(monkeypatch):
    from dot_bridge import compute_lifecycle as life

    seen = []
    monkeypatch.setattr(life, "command", lambda *a, **k: (dict(handle="n1"), 0))
    monkeypatch.setattr(swap, "after_end", lambda m, handle, say: seen.append(handle))
    life.down(None, "slot", lambda text: None)
    assert seen == ["n1"]


@pytest.mark.parametrize("stage,way", [("copy", True), ("doors", False)])
def test_another_machine_gets_both_ways_word_for_word(tmp_path, monkeypatch, stage, way):
    s = broken_swap(tmp_path, monkeypatch, stage)
    with pytest.raises(BridgeError) as caught:
        s.plan.open("another", lambda: [])
    text = str(caught.value)
    assert caught.value.code == "replacement_pending" and "dot_bridge compute replace dev --yes" in text
    assert ("dot_bridge compute down slot --yes" in text and "dev stays as it is" in text) == way


@pytest.mark.parametrize("unspent", [False, True])
def test_a_replacement_without_its_machine_lets_the_next_command_in(tmp_path, monkeypatch, unspent):
    s = broken_swap(tmp_path, monkeypatch)
    s.rows.pop("n1")
    if unspent:  # Killed before anything was bought.
        data = json.loads(s.plan.path.read_text())
        data["sources"][0].update(stage="reserve", candidates={})
        s.plan.save(data)
    started = []
    monkeypatch.setattr(swap, "snapshot", lambda m, target, v: [dict(handle="old", alias=target, generation="old")])
    monkeypatch.setattr(
        swap, "reserve", lambda m, item: started.append(item["alias"]) or item.update(outcome="no_free_configuration")
    )
    swap.command(s.manager, "another", yes=True)
    assert started == ["another"]


@pytest.mark.parametrize("lost", ["ended", "ending", "new disk", "other disk"])
def test_a_paid_machine_is_free_when_its_source_is_lost(tmp_path, monkeypatch, lost):
    """After a crash of the PC the source can end first. The paid machine then has the only copy of the workspace."""
    from dot_bridge import compute_fleet_look, compute_fleet_mark as mark

    old, new = ("env-" + c * 32 for c in "ab")
    rows = {
        old: dict(state="running", compute=dict(alias="dev", generation=old, workspace_id="d")),
        new: dict(state="running", compute=dict(alias="swap-1", generation=new, fleet="op", replacement_id="op")),
    }
    manager = SimpleNamespace(
        home=tmp_path, path=tmp_path / "leases.json", records=lambda **k: rows, record=lambda h, **k: rows.get(h)
    )
    monkeypatch.setattr(compute_fleet_look, "change", lambda m, h, edit: edit(rows[h]["compute"]))
    item = dict(id="op", alias="dev", handle=old, disk="d", stage="copy", winner="swap-1", names=["swap-1"] * 4)
    item["candidates"] = {"swap-1": {"handle": new}}
    plan = swap.Plan(tmp_path)
    plan.save(dict(schema="compute-replace/1", target="dev", sources=[item]))
    with pytest.raises(BridgeError):
        mark.refuse_open_replacement(manager, rows[new]["compute"], "swap-1")
    if lost == "ended":
        rows.pop(old)
    elif lost == "ending":
        rows[old]["state"] = "cleanup_pending"
    else:
        rows[old]["compute"].update({"replaced": {"reason": "x"}} if lost == "new disk" else {"workspace_id": "e"})
    mark.refuse_open_replacement(manager, rows[new]["compute"], "swap-1")
    report, code = swap.command(manager, "dev", yes=True)
    machine = report["machines"][0]
    assert code == 1 and (machine["state"], machine["reason"]) == ("kept", "source_gone")
    assert "compute ssh swap-1" in machine["detail"] and "fleet" not in rows[new]["compute"]
    assert json.loads(plan.path.read_text())["finished"]  # Nothing holds back the next replacement.


@linux
@pytest.mark.parametrize("kind", ["folder", "file"])
def test_an_earlier_copy_waits_until_the_newer_one_is_here(tmp_path, monkeypatch, kind):
    """The source can end in the minutes between. With one folder in /workspace that was all the work there is."""
    home, root = tmp_path / "home", tmp_path / "workspace"
    folder = home / ".cache/dot-bridge" / ("replace-" + "a" * 24)
    folder.mkdir(parents=True)
    root.mkdir()
    (tmp_path / "mark").write_text("d")

    def make(text):
        if kind == "folder":
            (root / "app").mkdir()
        (root / "app/file" if kind == "folder" else root / "app").write_text(text)

    import pwd

    monkeypatch.setattr(pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(home)))
    paths = {"/workspace": root, "/etc/machine-id": tmp_path / "mark"}
    monkeypatch.setattr(files, "Path", lambda path: paths.get(path) or Path(path))
    monkeypatch.setattr(files, "in_use", lambda path: False)
    run = lambda verb, *args: files.main(verb, "a" * 24, "machine_id", "d", "app", *args)  # noqa: E731
    for text in ("first", "second"):
        make(text)
        assert run("aside", "own") and not (root / "app").exists()
        waiting = files.older(folder, "app")
        assert (waiting / "file" if kind == "folder" else waiting).read_text() == text
        assert len(list(folder.iterdir())) == 1
    assert run("forget") and not list(folder.iterdir())


def test_a_source_that_ends_during_the_new_copy_leaves_the_earlier_one(monkeypatch):
    new, sent = {"app": "a" * 64}, []
    monkeypatch.setattr(work, "require_movable", lambda *a: None)
    monkeypatch.setattr(work, "inventory", lambda m, i, w, names=(): {"app": "b" * 64} if w == "old" else dict(new))

    def away(m, item, names, own=False, delete=False):
        item["away"] = list(names) or item.get("away", [])
        return list(names)

    def remote(manager, item, worker, verb, *args):
        sent.append(verb)
        raise BridgeError("The machine is gone.", code="replacement_unverified")

    monkeypatch.setattr(work, "set_aside", away)
    monkeypatch.setattr(work, "remote", remote)
    item = dict(id="op", handle="old", alias="dev", winner="slot", candidates={"slot": {"handle": "new"}})
    item["copied"] = dict(new)
    with pytest.raises(BridgeError):
        work.copy(None, item, lambda: None)
    assert sent == ["pack"] and item["away"] == ["app"] and "replace-op" in work.also_there(item)


def test_a_source_that_lost_its_files_empties_nothing(monkeypatch):
    """The machine answers and its workspace is empty. The paid machine can have the only copy then."""
    monkeypatch.setattr(work, "require_movable", lambda *a: None)
    dest = {"app": "a" * 64, "db": "b" * 64}
    monkeypatch.setattr(work, "inventory", lambda m, i, worker, names=(): {} if worker == "old" else dict(dest))
    monkeypatch.setattr(work, "remote", lambda *a: pytest.fail("touched the only copy"))
    item = dict(
        id="op", handle="old", alias="dev", winner="slot", candidates={"slot": {"handle": "new"}}, files=dict(dest)
    )
    with pytest.raises(BridgeError, match="only copy"):
        work.copy(None, item, lambda: None)
    assert item["files"] == dest


@pytest.mark.parametrize("case", ["lost", "silent", "emptied", "forced", "alive", "nothing copied", "given out"])
def test_the_only_copy_is_never_ended_without_a_word(tmp_path, monkeypatch, case):
    from dot_bridge import compute_lifecycle as life, compute_session, compute_unsaved

    s = broken_swap(tmp_path, monkeypatch)
    data = json.loads(s.plan.path.read_text())
    data["sources"][0].update({} if case == "nothing copied" else {"copied": {"app": "a" * 64, "a-link": "b" * 64}})
    s.plan.save(data)
    if case in ("lost", "nothing copied", "given out"):
        s.rows.pop("old")
    monkeypatch.setattr(swap, "answers", lambda m, row: case not in ("silent", "forced"))

    def remote(m, i, h, verb, name):
        if name == "a-link":
            raise BridgeError("A link.", code="replacement_unverified")
        return name if case == "emptied" else None

    monkeypatch.setattr(work, "remote", remote)
    if case == "given out":
        s.rows["n1"]["compute"].pop("fleet")
    monkeypatch.setattr(compute_session, "resolve_handle", lambda m, name, **k: "n1")
    monkeypatch.setattr(
        compute_unsaved, "refusal", lambda m, r, w, reason, detail, step: (dict(reason=reason, detail=detail), 1)
    )
    ended = []
    monkeypatch.setattr(life, "command", lambda *a, **k: ended.append(1) or (dict(handle="n1"), 0))
    monkeypatch.setattr(swap, "after_end", lambda *a: None)
    report, code = life.down(s.manager, "slot", lambda text: None, skip_copy=case == "forced")
    kept = case in ("lost", "silent", "emptied")
    assert bool(ended) != kept and code == int(kept)
    if kept:
        way = "compute ssh slot" if case == "lost" else "compute down slot --yes --skip-copy"
        assert "only copy" in report["detail"] and way in report["detail"]


def test_another_command_leaves_the_only_copy_to_its_user(tmp_path, monkeypatch):
    from dot_bridge import compute_fleet_look

    s = broken_swap(tmp_path, monkeypatch)
    s.rows.pop("old")
    monkeypatch.setattr(compute_fleet_look, "change", lambda m, h, edit: edit(s.rows[h]["compute"]))
    with s.plan.lock:
        assert swap.give_up(s.manager, s.plan, beside="another") == ["dev"]
    assert "n1" in s.rows and "fleet" not in s.rows["n1"]["compute"] and not s.ended
    assert json.loads(s.plan.path.read_text())["finished"]


def test_no_words_of_a_replacement_send_a_person_to_both_machines():
    """Seen live: "Inspect both workspaces" led to a login on the new machine. The registry prints such words too."""
    import re
    from dot_bridge import registry

    bad = re.compile(r"(?i)inspect both|both disks|both workspaces|both leases remain\. inspect|source and candidate")
    for path in sorted(Path(work.__file__).parent.glob("compute_replace*.py")):
        for line in path.read_text(encoding="utf-8").splitlines():
            assert not bad.search(line), (path.name, line)
    text = Path(registry.__file__).read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if re.search(r'"(replacement|setup|trial)_\w+": Failure', line)]
    assert len(lines) > 5 and not [line for line in lines if bad.search(line)]


def test_what_waited_lies_in_the_workspace_when_the_source_is_lost(tmp_path, monkeypatch):
    """The only copy lay in a cache that no look counts, and the message named compute down."""
    from dot_bridge import compute_fleet_look

    folder, root = tmp_path / "cache", tmp_path / "workspace"
    folder.mkdir()
    root.mkdir()
    for name in ("app", "db", "web"):
        files.older(folder, name).mkdir()
        (files.older(folder, name) / "file").write_text("old " + name)
    for name in ("db", "web", "web.before-swap"):  # These names are taken by now.
        (root / name).write_text("newer")
    s = broken_swap(tmp_path, monkeypatch)
    s.rows.pop("old")
    item = json.loads(s.plan.path.read_text())["sources"][0]
    item["away"] = ["app", "db", "gone", "web"]
    monkeypatch.setattr(compute_fleet_look, "change", lambda m, h, edit: edit(s.rows[h]["compute"]))
    asked = []

    def remote(m, i, handle, verb, name):
        assert (handle, verb) == ("n1", "back") and "fleet" in s.rows["n1"]["compute"]  # While it still may.
        asked.append(name)
        return files.back(root, folder, name)

    monkeypatch.setattr(work, "remote", remote)
    swap.leave_the_new_one(s.manager, item)
    assert (root / "app/file").read_text() == "old app" and (root / "db.before-swap/file").read_text() == "old db"
    assert (root / "web.before-swap-2/file").read_text() == "old web" and (root / "db").read_text() == "newer"
    assert not list(folder.iterdir()) and item["away"] == ["gone"] and "fleet" not in s.rows["n1"]["compute"]
    assert "replace-op" in item["detail"]  # An entry that could not come back is still named with its place.


@linux
def test_the_shutdown_look_counts_what_a_replacement_put_away(tmp_path):
    import subprocess
    from dot_bridge import compute_unsaved

    home, empty, shm = (tmp_path / name for name in ("home", "work", "shm"))
    place = home / ".cache/dot-bridge/replace-x"
    for folder in (empty, shm, place / "older-1", place / "setup-1", home / ".cache/pip"):
        folder.mkdir(parents=True)
    for path in (
        place / "older-1/thesis.txt",
        place / "setup-1/tool",
        place / "older-2",
        place / ("a" * 64 + ".tar"),
        place / "left.tar",
        home / ".cache/pip/x",
    ):
        path.write_text("1234")
    argv = [sys.executable, "-IB", "-c", compute_unsaved.LOOK, "[]", "30", "none", str(empty), str(shm)]
    done = subprocess.run(argv, env=dict(os.environ, HOME=str(home)), capture_output=True, text=True)
    found = json.loads(done.stdout)
    assert {Path(e["path"]).name: (e["files"], e["bytes"]) for e in found["data"]} == {
        n: (1, 4) for n in ("older-1", "older-2", "setup-1")
    }


@pytest.mark.parametrize(
    "size,largest,free,fits", [(10, 9, 40, True), (30, 20, 30, False), (30, 2, 1, False), (48, 0.1, 9, True)]
)
def test_a_workspace_that_cannot_fit_is_refused_with_numbers(monkeypatch, size, largest, free, fits):
    gb = 10**9
    survey = dict(size=size * gb, largest=["model", largest * gb], disk=[57 * gb, free * gb], count=0)
    monkeypatch.setattr(work, "remote", lambda *a: survey)
    if fits:
        assert work.require_movable(None, {"handle": "old"}) is None
        return
    with pytest.raises(BridgeError) as caught:
        work.require_movable(None, {"handle": "old"})
    text = str(caught.value)
    assert (
        f"{largest} GB" in text
        and "model" in text
        and "Nothing was leased" in text
        and ("57 GB" in text) == (size == 30 and largest == 20)
    )
    assert work.require_movable(None, {"handle": "old", "winner": "slot"}) is None  # Paid already: the disk decides.


def test_the_tool_names_the_command_line_for_what_it_cannot_do(monkeypatch):
    from dot_bridge import compute_calls, compute_unsaved

    monkeypatch.setattr(compute_unsaved, "guard", lambda *a, **k: None)
    for detail, said in (
        ("To end it: dot_bridge compute down slot --yes --skip-copy", True),
        ("Not confirmed.", False),
    ):
        monkeypatch.setattr(compute_calls.compute_lifecycle, "down", lambda *a, d=detail: (dict(detail=d), 1))
        report, code = compute_calls.down(None, "slot", lambda text: None, yes=True)
        assert code == 1 and ("This tool has no such switch" in report["detail"]) == said
