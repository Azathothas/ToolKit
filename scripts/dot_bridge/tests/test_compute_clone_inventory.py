# SPDX-License-Identifier: 0BSD
import hashlib
import json

from dot_bridge import compute_clone_guest as guest


def put(root, name, data):
    path = root / name.lstrip("/")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data, encoding="utf-8")


def test_inventory_names_files_and_uses_package_evidence(tmp_path):
    put(tmp_path, "/workspace/work/data", "abc")
    put(tmp_path, "/home/user/note", "hello")
    put(tmp_path, "/etc/passwd", "user:x:1000:1000:hidden field:/home/user:/bin/sh\n")
    put(tmp_path, "/etc/group", "staff:x:1001:user\n")
    put(tmp_path, "/var/spool/cron/crontabs/user", "never display this")
    put(tmp_path, "/etc/sample", "changed")
    put(tmp_path, "/etc/unchanged", "same")
    put(tmp_path, "/opt/mine", "data")
    put(tmp_path, "/var/lib/dpkg/info/sample.list", "/etc/sample\n/etc/unchanged\n")
    put(
        tmp_path,
        "/var/lib/dpkg/info/sample.md5sums",
        "0" * 32 + f"  etc/sample\n{hashlib.md5(b'same', usedforsecurity=False).hexdigest()}  etc/unchanged\n",
    )
    result = guest.inventory(tmp_path, run=lambda *args: None, privileged=False)
    rows = {r["path"]: r for r in result["files"]}
    assert rows["/workspace/work/data"]["bytes"] == 3
    assert rows["/home/user/note"]["bytes"] == 5
    assert rows["/etc/sample"]["reason"] == "differs from installed package"
    assert "/etc/unchanged" not in rows
    assert rows["/opt/mine"]["reason"] == "unowned by dpkg"
    assert result["users"] == [{"name": "user", "uid": 1000, "gid": 1000, "home": "/home/user"}]
    assert result["groups"] == [{"name": "staff", "gid": 1001, "members": ["user"]}]
    assert "/var/spool/cron/crontabs/user" in result["crontabs"]
    assert "never display this" not in json.dumps(result)
    assert "hidden field" not in json.dumps(result)
    assert result["access"] == "Only paths writable by the destination login can be restored."


def test_manual_packages_and_read_only_observations(tmp_path):
    replies = {
        "apt-mark": "work\n",
        "dpkg-query": "work\t1.2\tii \nbase\t1\tii \n",
        "pip": '[{"name":"lib","version":"2"}]',
        "npm": '{"dependencies":{"tool":{"version":"3","resolved":"private"}}}',
        "uv": "runner v1.0\n- runner\n",
        "cargo": "thing v0.8 (/private):\n    thing\n",
        "brew": "widget 2.1\n",
        "snap": "Name Version Rev Tracking Publisher Notes\ns 1.0 1 stable somebody -\n",
        "systemctl": "work.timer enabled enabled\nother.service disabled enabled\n",
    }
    result = guest.inventory(tmp_path, run=lambda tool, *args: replies.get(tool), privileged=True)
    assert result["packages"] == {
        k: [{"name": name, "version": version, **({"revision": "1"} if k == "snap" else {})}]
        for k, name, version in [
            ("apt", "work", "1.2"),
            ("pip", "lib", "2"),
            ("npm", "tool", "3"),
            ("uv", "runner", "1.0"),
            ("cargo", "thing", "0.8"),
            ("brew", "widget", "2.1"),
            ("snap", "s", "1.0"),
        ]
    }
    assert result["units"] == ["work.timer"]
    assert "private" not in json.dumps(result)
    assert result["unknown"]


def test_compare_to_fresh_detects_same_size_edits_without_hashing_secrets(tmp_path):
    from dot_bridge import compute_clone

    for name in ("fresh", "old"):
        put(tmp_path / name, "/workspace/equal", "shared")
        put(tmp_path / name, "/workspace/edit", name[:2])
        put(tmp_path / name, "/home/user/.env", "private")
    put(tmp_path / "fresh", "/workspace/removed", "gone")

    def read(name):
        return guest.inventory(tmp_path / name, run=lambda *args: None, compare=True)

    before, current = read("fresh"), read("old")
    assert all("fingerprint" not in row for row in current["files"] if row["path"] == "/home/user/.env")
    result = compute_clone.differences(current, before)
    assert result["files_changed"] == ["/workspace/edit"]
    assert result["files_removed"] == ["/workspace/removed"]
    assert "/home/user/.env" in result["files_uncompared"]
    assert "/workspace/equal" not in result["files_changed"]


def test_requested_python_dependencies_and_installed_formula_receipts(tmp_path):
    def probe(tool, *args):
        if tool == "pip" and "inspect" in args:
            return json.dumps(
                {
                    "installed": [
                        {"requested": True, "metadata": {"name": "lib", "version": "1"}},
                        {"requested": False, "metadata": {"name": "dep", "version": "3"}},
                    ]
                }
            )
        if tool == "brew" and "info" in args:
            return json.dumps(
                {
                    "formulae": [
                        {"name": "widget", "installed": [{"version": "2", "installed_on_request": True}]},
                        {"name": "dep", "installed": [{"version": "3", "installed_on_request": False}]},
                    ],
                    "casks": [],
                }
            )
        return None

    result = guest.inventory(tmp_path, run=probe)
    assert result["packages"]["pip"] == [dict(name="lib", version="1")]
    assert result["packages"]["brew"] == [dict(name="widget", version="2")]


def test_malformed_package_output_does_not_hide_readable_files(tmp_path):
    put(tmp_path, "/workspace/note", "hi")
    result = guest.inventory(tmp_path, run=lambda tool, *args: "broken" if tool == "npm" else None)
    assert result["files"][0]["path"] == "/workspace/note"
    assert "npm metadata" in result["unknown"]


def test_empty_container_store_is_not_initialized_by_preview(tmp_path):
    calls = []

    def probe(*args):
        calls.append(args)

    guest.inventory(tmp_path, run=probe)
    assert not any(call[0] in {"docker", "podman"} for call in calls)


def test_nested_mount_is_named_without_entering_it(tmp_path):
    put(tmp_path, "/workspace/external/hidden", "from another volume")
    put(
        tmp_path,
        "/proc/self/mountinfo",
        "5 1 0:1 / / rw - ext4 root rw\n6 5 0:1 /other /workspace/external rw - ext4 root rw\n",
    )
    seen = guest.inventory(tmp_path, run=lambda *args: None)
    rows = {r["path"]: r for r in seen["files"]}
    assert rows["/workspace/external"]["reason"] == "external mount excluded"
    assert "/workspace/external/hidden" not in rows


def test_snapshot_reports_the_scope_that_was_examined(tmp_path):
    put(tmp_path, "/data/work/result", "result")
    seen = guest.inventory(tmp_path, run=lambda *args: None)
    assert "/data" in seen["scope"] and "/data/work/result" in {r["path"] for r in seen["files"]}
    assert seen["outside_scope"]


def test_preview_totals_include_descendants_and_separate_allocation(tmp_path):
    put(tmp_path, "/workspace/tree/a", "abc")
    put(tmp_path, "/workspace/tree/deeper/b", "xy")
    result = guest.inventory(tmp_path, run=lambda *args: None)
    tree = next(r for r in result["files"] if r["path"] == "/workspace/tree")
    assert tree["bytes"] == 5
    assert result["root_sizes"]["/workspace"]["logical_bytes"] == 5
    assert result["root_sizes"]["/workspace"]["files"] == 2


def test_manual_package_changes_against_image_build_receipt(tmp_path):
    put(tmp_path, "/etc/dot-bridge-guest-packages", "base 1\nprevious 3\n")

    def query(tool, *args):
        return {
            "apt-mark": "base\nprevious\nadded\n",
            "dpkg-query": "base\t1\tii \nprevious\t4\tii \nadded\t1.2\tii \n",
        }.get(tool)

    seen = guest.inventory(tmp_path, run=query)
    assert seen["apt_image_changes"] == [
        {"name": "added", "version": "1.2", "image_versions": []},
        {"name": "previous", "version": "4", "image_versions": ["3"]},
    ]


def test_volume_sizes_ignore_file_contents_and_return_unknown_on_missing_data(tmp_path):
    put(tmp_path, "/home/user/.local/share/containers/storage/volumes/work/_data/data", "hello")
    put(tmp_path, "/etc/passwd", "user:x:1000:1000::/home/user:/bin/sh\n")

    def query(tool, *args):
        if tool == "podman" and "inspect" in args:
            return "work\t/home/user/.local/share/containers/storage/volumes/work/_data\nlost\t/missing\n"
        if tool == "podman" and "volume" in args:
            return "work\nlost\n"
        return None

    from unittest.mock import patch

    with patch.object(guest, "login_ids", return_value=(1000, {1000})):
        seen = guest.inventory(tmp_path, run=query)
    assert seen["volume_sizes"]["podman"] == {"work": 5, "lost": None}
    assert "hello" not in json.dumps(seen)


def test_user_mounts_count_work_beyond_home_filesystem(tmp_path):
    from dot_bridge import compute_clone, compute_clone_files as files

    put(tmp_path, "/etc/passwd", "user:x:1000:1000::/home/user:/bin/sh\n")
    put(tmp_path, "/home/user/note", "hi")
    put(tmp_path, "/home/user/work area/nested/data", "hello")
    put(tmp_path, "/home/user/work area/more/result", "second")
    put(tmp_path, "/home/user/system/hidden", "kernel")
    put(
        tmp_path,
        "/proc/self/mountinfo",
        "5 1 0:1 / / rw - ext4 root rw\n"
        "6 5 8:2 / /home/user/work\\040area rw - ext4 disk rw\n"
        "7 6 8:3 / /home/user/work\\040area/more rw - ext4 disk rw\n"
        "8 5 0:8 / /home/user/system rw - proc proc rw\n",
    )
    seen = guest.inventory(tmp_path, run=lambda *_: None, privileged=True)
    rows = {r["path"]: r for r in seen["files"]}
    assert rows["/home/user"]["bytes"] == 13
    assert seen["root_sizes"]["/home"]["logical_bytes"] == 13
    volumes = {m["path"]: m for m in seen["mounts"]}
    assert volumes["/home/user/work area"]["followed"] and volumes["/home/user/work area"]["logical_bytes"] == 5
    assert volumes["/home/user/work area/more"]["logical_bytes"] == 6
    assert not volumes["/home/user/system"]["followed"] and "/home/user/system/hidden" not in rows
    assert "/home/user/work area/more/result" in files.snapshot(tmp_path, seen)
    assert compute_clone.inventory_receipt(seen)
    assert "/home/user/work area/more" in compute_clone.display(dict(source="old", inventory=seen))


def test_recursive_bind_of_user_ancestor_is_reported_and_pruned(tmp_path):
    put(tmp_path, "/home/user/tree/self/unreachable", "no")
    put(tmp_path, "/etc/passwd", "user:x:1000:1000::/home/user:/bin/sh\n")
    put(
        tmp_path,
        "/proc/self/mountinfo",
        "5 1 8:1 / / rw - ext4 root rw\n6 5 8:1 /home/user /home/user/tree/self rw - ext4 root rw\n",
    )
    seen = guest.inventory(tmp_path, run=lambda *_: None)
    (mount,) = seen["mounts"]
    assert not mount["followed"] and "recursive" in mount["reason"]
    assert "/home/user/tree/self/unreachable" not in {r["path"] for r in seen["files"]}
