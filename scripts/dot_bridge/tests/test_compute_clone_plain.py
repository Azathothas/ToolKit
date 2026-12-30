# SPDX-License-Identifier: 0BSD
from types import SimpleNamespace
from dot_bridge import compute_clone_guest as guest


def test_plain_login_marks_ownership_it_cannot_preserve():
    file = SimpleNamespace(st_uid=99, st_gid=700, st_mode=0o100644)
    assert guest.owner_limit(file, 1000, {700}) == "requires another owner"
    file.st_uid = 1000
    assert guest.owner_limit(file, 1000, {1000}) == "requires another group"
    assert guest.owner_limit(file, 1000, {700}) is None


def test_inventory_preserves_each_reason_and_numeric_owner(tmp_path, monkeypatch):
    path = tmp_path / "workspace" / ".env"
    path.parent.mkdir()
    path.touch()
    monkeypatch.setattr(guest, "login_ids", lambda: (-1, set()))
    (row,) = guest.inventory(tmp_path, run=lambda *args: None)["files"]
    assert row["owner"] == path.stat().st_uid
    assert row["group"] == path.stat().st_gid
    assert row["plain_limit"] == "requires another owner"
    assert row["reason"] == "secret excluded"
