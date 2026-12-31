# SPDX-License-Identifier: 0BSD
"""Compare persisted profile data at both boundaries of one installed downgrade and return."""

import hashlib
import json
import os
import re
import sqlite3
import tomllib
from contextlib import closing
from pathlib import Path

import pytest
from conftest import write_auth_json
from test_open_clients_022 import exercise, installed, pytestmark as requirements
from test_update_from_022 import TAG, pc as pc

pytestmark = requirements
OLD = "dot-bridge-v0.2.2"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def content(value):
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode())


def capture(roots):
    """Store hashes only. Compare database records with their multiplicities, independent of page layout."""
    records = {}
    for label, root in roots.items():
        manifests = {path: json.loads(path.read_bytes()) for path in root.rglob(".dot_bridge/docs.json")}
        documents = {
            manifest.parent.parent / rel: receipt
            for manifest, rows in manifests.items()
            for rel, receipt in rows.items()
        }
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root).as_posix()
            key = label + "/" + rel
            if path.is_symlink():
                records[key] = content(os.readlink(path))
                continue
            if not path.is_file():
                continue
            if path.name.endswith((".lock", "-shm", "-wal", "-journal")):
                continue  # Read the transactionally committed view via SQLite below.
            if path.suffix == ".sqlite3":
                with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
                    assert list(db.execute("PRAGMA integrity_check")) == [("ok",)]
                    for table, sql in db.execute("SELECT name,sql FROM sqlite_master WHERE type='table'"):
                        safe = '"' + table.replace('"', '""') + '"'
                        rows = sorted(digest(repr(tuple(row)).encode()) for row in db.execute("SELECT * FROM " + safe))
                        records[f"{key}/{table}"] = content([sql, rows])
                continue
            if path in manifests:
                for document, row in manifests[path].items():
                    # The packaged document and its digest change together when switching releases.
                    records[f"{key}/{document}"] = content(
                        {k: v for k, v in row.items() if k not in ("raw", "content")}
                    )
                continue
            if path.name in ("backup-index.json", "backup-index.good.json"):
                for backup, entry in json.loads(path.read_bytes()).items():
                    records[f"{key}/{backup}"] = content(entry)
                continue
            if path.name == "config.toml":
                records[key] = content(tomllib.loads(path.read_text(encoding="utf-8-sig")))
                continue
            with path.open("rb") as stream:
                checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            if path in documents and path.name in ("AGENTS.md", "CLAUDE.md"):
                # The operator can keep their own instructions on either side of the managed block.
                body = re.sub(
                    rb"(?ms)^<!-- dot_bridge:begin -->.*?^<!-- dot_bridge:end -->", b"MANAGED", path.read_bytes()
                )
                records[key] = digest(body)
            elif documents.get(path, {}).get("raw") == checksum:
                records[key] = "matches installed document receipt"
            else:
                records[key] = checksum  # Also protects locally edited documentation.
    return records


def changes(before, after):
    return [key for key in before if before[key] != after.get(key)]


def seed_new_data(pc, home, python):
    members = {n: pc.home / n for n in ("left", "right")}
    for name, member in members.items():
        write_auth_json(member, account_id="test-workspace", user_id=name)
    Path(pc.env["CG_PROFILES_CONFIG"]).write_text(
        json.dumps({"profiles": {name: {"codexHomeDir": str(member)} for name, member in members.items()}})
    )
    pc.run(pc.launcher, "install-mcp", "--target", "codex", "--tool-set", "full")
    pc.run(
        pc.launcher,
        "install-mcp",
        "--target",
        "claude-code",
        "--scope",
        "user",
        "--claude-config-dir",
        pc.home / ".claude",
        "--tool-set",
        "full",
    )
    pc.run(pc.launcher, "pool", "create", "team", "--members", "left,right", "--same-workspace", "--share-history")
    installed(
        pc,
        python,
        """
import sys
from pathlib import Path
from dot_bridge import __version__, affinity, compute_group
from dot_bridge.compute_guest_bake import inputs
from dot_bridge.profiles import load_dot_pool, resolve_profile, MANAGED_PRINCIPAL
assert __version__ == "0.2.3"
home = Path(sys.argv[1])
inbox = home / "guest-inbox"
inbox.mkdir()
assets = inputs()
for name in ("setup.sh","kit.pin"):
    (inbox / name).write_bytes(assets[name])
assert compute_group.podnet()["sha256"] in inputs(inbox)["kit.pin"].decode()
pool = load_dot_pool(resolve_profile(codex_home=home), "team")
with affinity.Affinity(pool.root).lock(scope=MANAGED_PRINCIPAL, deadline=None, revision=pool.revision,
        explicit="before-return", fallback="before-return", previous="", prefixes=[], outputs=[]) as turn:
    turn.save(affinity.Route(pool.revision, account=pool.members[0].account, binding="pinned", replayable=True),
              response="receipt-before-return")
""",
        home,
    )
    keep = home / "skills/local-notes/SKILL.md"
    keep.parent.mkdir(parents=True)
    keep.write_text("Preserve this independently maintained instruction.\n", encoding="utf-8")
    with (home / "AGENTS.md").open("ab") as stream:
        stream.write(b"\nKeep this operator-owned paragraph.\n")
    with (home / "config.toml").open("a", encoding="utf-8") as stream:
        stream.write('\n[mcp_servers.dot_bridge.client_extension]\nretain = ["one", "two"]\n')
        stream.write('\n[mcp_servers.local-observer]\ncommand = "local-observer"\nargs = ["--local"]\n')
    return {"profile": home, "user": pc.home}


def test_manifest_detects_missing_records(tmp_path):
    roots = {"profile": tmp_path}
    path = tmp_path / "ledger.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE turns(id, tokens)")
        db.executemany("INSERT INTO turns VALUES(?,?)", [(1, 5), (2, 5)])
    field = tmp_path / "extension.json"
    field.write_text('{"new": true}')
    before = capture(roots)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM turns WHERE id=2")
    field.write_text("{}")
    assert set(changes(before, capture(roots))) == {"profile/ledger.sqlite3/turns", "profile/extension.json"}


@pytest.mark.skipif(
    os.environ.get("DOT_BRIDGE_TEST_ROUND_TRIP") != "once", reason="explicit single installed round trip"
)
def test_installed_return_preserves_the_populated_home(pc):
    home, python = exercise(pc)
    roots = seed_new_data(pc, home, python)
    before = capture(roots)
    assert any("/mcp-front/" in k for k in before) and any(k.endswith("/codex_pauses") for k in before)
    assert len([k for k in before if k.endswith("/podssh")]) == 2

    # Preserve evidence from both boundaries even if an older reader refuses a new record.
    def move(tag):
        result = pc.run(pc.launcher, "update", "--to", tag, "--json", expected=None)
        report = json.loads(result.stdout)
        version = json.loads(pc.run(pc.launcher, "version", "--json").stdout)["version"]
        return dict(exit=result.returncode, version=version, path_version=report.get("path_version"))

    try:
        back = move(OLD)
        intermediate = capture(roots)
    finally:
        forward = move(TAG)
    final = capture(roots)
    lost_back = changes(before, intermediate)
    lost_forward = changes(before, final)
    proof = {
        "back": back,
        "forward": forward,
        "entries": len(before),
        "changed_on_return": lost_back,
        "changed_after_forward": lost_forward,
    }
    (pc.tmp / "round-trip-evidence.json").write_text(json.dumps(proof, indent=2))
    assert (
        back["version"] == back["path_version"] == "0.2.2" and forward["version"] == forward["path_version"] == "0.2.3"
    ), proof
    assert not lost_back and not lost_forward, proof
