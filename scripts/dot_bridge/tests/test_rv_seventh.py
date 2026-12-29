# SPDX-License-Identifier: 0BSD
"""Seventh review of `compute save`: secrets by content, Git settings, long histories, and machines that stay for nothing."""

import base64
import json
import os
import subprocess
import sys
import time

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_save import machine as machine
from test_lease_locks import live  # noqa: F401
from test_rv_sixth import everything, files, many, out, restored
from test_rv_third import end as end
from test_rv_third import pushed
from test_safe_stop import git, repository

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs the programs of the machine")

KEY = base64.b64encode(b"-----BEGIN RSA " + b"PRIVATE KEY-----\n" + bytes(range(200))).decode()
SECRETS = {
    "env": "DB_HOST=db\nDB_PASSWORD=Xk29vTqLm\n",
    "env lower": "db_password=Xk29vTqLm\n",
    "database url": "DATABASE_URL=postgres://app:Xk29vTqLm@db/app\n",
    "private key": "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nXk29vTqLm\n-----END OPENSSH " + "PRIVATE KEY-----\n",
    "json token": '{\n  "user": "me",\n  "access_token": "Xk29vTqLm"\n}\n',
    "json one line": '{"auths":{"ghcr.io":{"auth":"bWU6Xk29vTqLm"}}}',
    "kubeconfig token": "apiVersion: v1\nkind: Config\nusers:\n- name: me\n  user:\n    token: Xk29vTqLm\n",
    "kubeconfig key": f"apiVersion: v1\nkind: Config\nusers:\n- name: me\n  user:\n    client-key-data: Xk29vTqLm{KEY}\n",
    "yaml password": "db:\n  host: db\n  password: Xk29vTqLm\n",
    "yaml with comment": "db:\n  password: Xk29vTqLm  # for the test system\n",
    "toml": '[db]\npassword = "Xk29vTqLm"\n',
    "maven": "<server><id>x</id><username>me</username><password>Xk29vTqLm</password></server>\n",
    "pgpass": "db.example.invalid:5432:app:me:Xk29vTqLm\n",
    "azure": "AzureWebJobsStorage=DefaultEndpointsProtocol=https;AccountName=me;AccountKey=Xk29vTqLm==;EndpointSuffix=x\n",
    "stripe": 'client = Client("sk_" "live_Xk29vTqLm")\n'.replace('" "', ""),
    "netrc": "machine example.invalid\nlogin me\npassword Xk29vTqLm\n",
    "npmrc": "//registry.npmjs.org/:_authToken=Xk29vTqLmXk29vTqLm\n",
    "word alone": "Xk29vTqLmXk29vTqLm\n",
}
MARK = b"Xk29vTqLm"


def marked(names, faults, why):
    """The cases, with those that are known faults marked: a repair turns them red."""
    mark = pytest.mark.xfail(strict=True, reason=f"known fault {why}")
    return [pytest.param(name, marks=mark if name in faults else (), id=name) for name in names]


def lost(app, text):
    return out(app, "hash-object", "-w", "--stdin", data=text.encode()).decode().strip()


# --- (1) contents without a name --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind", marked(SECRETS, ("json one line", "kubeconfig key", "yaml with comment", "maven", "azure", "stripe"), "Y1")
)
def test_a_secret_without_a_name_is_named_and_not_saved(machine, end, tmp_path, kind):
    app = pushed(machine.work / "app")
    lost(app, SECRETS[kind])
    ended, saved, rows = end()
    assert MARK not in everything(restored(machine, tmp_path)) and not ended
    assert any("credential" in reason and partial for _, reason, partial in rows)


def test_with_the_word_of_the_user_all_of_it_is_saved(machine, end, tmp_path):
    app = pushed(machine.work / "app")
    ids = [lost(app, text) for text in SECRETS.values()]
    ended, saved, rows = end("--include-credentials")
    there = restored(machine, tmp_path) / "workspace/app"
    assert ended and [out(there, "cat-file", "-p", oid).decode() for oid in ids] == list(SECRETS.values())


@pytest.mark.parametrize("how", ["deleted branch", "amended", "dropped stash", "submodule", "worktree"])
def test_a_named_credential_that_only_git_still_has(machine, end, tmp_path, how):
    app = pushed(machine.work / "app")
    if how == "submodule":
        other = repository(tmp_path / "other")
        git(app, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(other), "sub")
        git(app, "commit", "-qm", "sub")
        git(app, "update-ref", "refs/remotes/origin/main", "HEAD")
        app = app / "sub"
        git(app, "config", "user.name", "me")
        git(app, "config", "user.email", "me@example.invalid")
    elif how == "worktree":
        git(app, "worktree", "add", "-q", "-b", "side", str(machine.work / "tree"))
        app = machine.work / "tree"
    if how == "dropped stash":
        (app / ".env").write_text("odd " + MARK.decode())
        git(app, "stash", "-u", "-q")
        git(app, "stash", "drop", "-q")
    else:
        git(app, "checkout", "-q", "-B", "try")
        (app / ".env").write_text("odd " + MARK.decode())
        git(app, "add", ".env")
        git(app, "commit", "-qm", "with")
        if how == "amended":
            git(app, "rm", "-q", "--cached", ".env")
            git(app, "commit", "-q", "--amend", "--allow-empty", "-m", "without")
        else:
            git(app, "checkout", "-q", "--detach", "HEAD~1")
            git(app, "branch", "-q", "-D", "try")
        (app / ".env").unlink(missing_ok=True)
    ended, saved, rows = end()
    assert not ended and MARK not in everything(restored(machine, tmp_path))
    assert any("credential" in reason and partial for _, reason, partial in rows)


@pytest.mark.xfail(strict=True, reason="known fault Y5")
def test_a_credential_that_only_another_folder_of_this_machine_has(machine, end, tmp_path):
    """The remote is a clone on the same machine. "What a remote has is saved as it is there" gives it away."""
    origin = repository(machine.work / "origin")
    (origin / ".env").write_text("odd " + MARK.decode())
    git(origin, "add", ".env")
    git(origin, "commit", "-qm", "with")
    subprocess.run(["git", "clone", "-q", str(origin), str(machine.work / "app")], check=True)
    ended, saved, rows = end()
    assert not ended and MARK not in everything(restored(machine, tmp_path))


ORDINARY = {
    "python test": 'def test_login():\n    assert login("me", password="wrong one") is None\n    assert len(password) > 8\n',
    "python hint": "class Login:\n    password: str\n    token: Optional[str] = None\n",
    "go struct": "type Login struct {\n\tUser string\n\tAccessToken string\n}\n",
    "typescript": "interface Login {\n  user: string\n  accessToken: string\n}\n",
    "sql": "create table login (\n  id int,\n  password text\n);\n",
    "package lock": '{\n  "dependencies": {\n    "js-tokens": "^4.0.0",\n    "loose-envify": "^1.1.0"\n  }\n}\n',
    "yarn lock": 'loose-envify@^1.1.0:\n  version "1.4.0"\n  dependencies:\n    js-tokens "^3.0.0 || ^4.0.0"\n',
    "integrity": '{"node_modules/a": {"integrity": "sha512-' + base64.b64encode(bytes(range(64))).decode() + '"}}\n',
    "go sum": "example.invalid/a v1.0.0 h1:" + base64.b64encode(bytes(range(32))).decode() + "\n",
    "picture": "data:image/png;base64," + base64.b64encode(bytes(range(256)) * 4).decode() + "\n",
    "docs": "Login\n=====\nThe token bucket\nfills up again. Set DB_PASSWORD in your shell.\n",
    "workflow": "steps:\n  - uses: x\n    with:\n      token: ${{ secrets.GITHUB_TOKEN }}\n",
    "compose": "environment:\n  POSTGRES_PASSWORD: ${DB_PASSWORD}\n",
    "fetch": 'fetch(url, {\n  method: "POST",\n  credentials: "include",\n})\n',
    "hash alone": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08\n",
    "i18n": '{\n  "password": "Password",\n  "forgotPassword": "Forgot?"\n}\n',
}


@pytest.mark.parametrize(
    "kind", marked(ORDINARY, ("go struct", "typescript", "sql", "package lock", "fetch", "hash alone", "i18n"), "Y3")
)
def test_ordinary_text_without_a_name_keeps_no_machine(machine, end, tmp_path, kind):
    """An earlier version of a source file, staged once and written anew since."""
    app = pushed(machine.work / "app")
    oid = lost(app, ORDINARY[kind])
    ended, saved, rows = end()
    assert ended, [row for row in rows if row[2]]
    assert out(restored(machine, tmp_path) / "workspace/app", "cat-file", "-p", oid).decode() == ORDINARY[kind]


# --- (2) settings -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "value"),
    [
        pytest.param("sendemail.smtpPass", "Xk29vTqLm", marks=pytest.mark.xfail(strict=True, reason="known fault Y2")),
        pytest.param("imap.pass", "Xk29vTqLm", marks=pytest.mark.xfail(strict=True, reason="known fault Y2")),
        pytest.param(
            "sendemail.work.smtpPass", "Xk29vTqLm", marks=pytest.mark.xfail(strict=True, reason="known fault Y2")
        ),
        ("url.ssh://me:Xk29vTqLm@example.invalid/.pushInsteadOf", "https://example.invalid/"),
        ("remote.origin.proxy", "socks5://me:Xk29vTqLm@proxy.invalid"),
        pytest.param(
            "alias.up",
            "!curl -u me:Xk29vTqLm https://example.invalid",
            marks=pytest.mark.xfail(strict=True, reason="known fault Y2"),
        ),
        pytest.param(
            "filter.crypt.clean",
            "openssl enc -aes-256-cbc -pass pass:Xk29vTqLm",
            marks=pytest.mark.xfail(strict=True, reason="known fault Y2"),
        ),
        ("credential.helper", "!echo password=Xk29vTqLm #"),
        ("github.oauthtoken", "Xk29vTqLm"),
        ("remote.origin.url", "https://Xk29vTqLm@example.invalid/a.git"),
        ("core.gitProxy", "nc-proxy --password Xk29vTqLm"),
    ],
    ids=lambda value: value.split(" ")[0][:18],
)
def test_every_place_for_a_secret_in_the_settings(machine, end, tmp_path, key, value):
    app = pushed(machine.work / "app")
    git(app, "config", key, value)
    git(app, "config", "alias.st", "status -sb")
    git(app, "config", "pull.rebase", "true")
    ended, saved, rows = end()
    after = restored(machine, tmp_path)
    assert MARK not in everything(after) and not ended
    kept = (after / "patches/workspace/app/.saved/git-config").read_bytes()
    assert b"alias.st\nstatus -sb" in kept and b"(taken out)" in kept
    assert out(after / "workspace/app", "config", "pull.rebase") == b"true\n"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("core.sshCommand", "ssh -i ~/.ssh/work -o IdentitiesOnly=yes"),
        ("credential.helper", "store"),
        ("credential.https://example.invalid.username", "me"),
        ("url.git@github.com:.insteadOf", "https://github.com/"),
        ("remote.origin.url", "git@github.com:me/a.git"),
        ("http.sslCAInfo", "/etc/ssl/certs/ca.pem"),
        ("user.signingkey", "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIB me@example.invalid"),
        pytest.param(
            "alias.graph",
            "log --graph --format='%h %an: %s @%ar'",
            marks=pytest.mark.xfail(strict=True, reason="known fault Y3"),
        ),
        pytest.param(
            "branch.main.description",
            "waits for the token service",
            marks=pytest.mark.xfail(strict=True, reason="known fault Y3"),
        ),
        ("lfs.https://example.invalid/a.git/info/lfs.access", "basic"),
    ],
    ids=lambda value: value.split(" ")[0][:18],
)
def test_a_setting_without_a_secret_keeps_no_machine(machine, end, key, value):
    git(pushed(machine.work / "app"), "config", key, value)
    ended, saved, rows = end()
    assert ended, [row for row in rows if row[2]]


# --- (4) long histories -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["pushed", "own"])
def test_thirty_thousand_commits(machine, end, tmp_path, state):
    app = machine.work / "app"
    app.mkdir()
    out(app, "init", "-q", "-b", "main")
    many(app, 0, 30_000)
    git(app, "reset", "-q", "--hard")
    if state == "pushed":
        git(app, "update-ref", "refs/remotes/origin/main", "HEAD")
    (app / "new").write_text("work")
    began = time.monotonic()
    ended, saved, rows = end()
    spent = time.monotonic() - began
    print("SPENT", state, round(spent))
    assert ended and spent < 60 and "workspace/app/new" in files(saved)
    assert out(app, "rev-list", "--count", "HEAD") == out(
        restored(machine, tmp_path) / "workspace/app", "rev-list", "--count", "HEAD"
    )


def test_when_the_time_ends_the_changed_files_are_there(machine, end, tmp_path):
    app = pushed(machine.work / "app")
    (app / "a").write_text("changed")
    (app / "new").write_text("work")
    (machine.work / "loose").write_text("work")
    machine.instrument.program = "def late(*a): raise subprocess.TimeoutExpired('git', 1)\nCollection.history = late"
    ended, saved, rows = end()
    assert not ended and {"workspace/app/new", "workspace/app/a", "workspace/loose"} <= files(saved)
    assert any(path == str(app) and "time limit" in reason and partial for path, reason, partial in rows)


def test_a_history_over_the_limit_begins_at_the_remote(machine, end, tmp_path):
    app = pushed(machine.work / "app")
    git(app, "tag", "v1")
    (app / "big").write_bytes(os.urandom(300_000))
    git(app, "add", "big")
    git(app, "commit", "-qm", "big")
    git(app, "update-ref", "refs/remotes/origin/main", "HEAD")
    (app / "big").unlink()
    git(app, "commit", "-qam", "gone")
    git(app, "update-ref", "refs/remotes/origin/main", "HEAD")
    (app / "mine").write_text("work")
    git(app, "add", "mine")
    git(app, "commit", "-qm", "mine")
    (app / "a").write_text("changed")
    git(app, "worktree", "add", "-q", "-b", "side", str(machine.work / "tree"))
    machine.instrument.program = "FILE_LIMIT = 250_000"
    ended, saved, rows = end()
    there = restored(machine, tmp_path) / "workspace/app"
    assert ended and any("remote" in reason for _, reason, _ in rows)
    assert out(app, "status", "--porcelain") == out(there, "status", "--porcelain")
    assert out(there, "log", "-1", "--format=%H") == out(app, "log", "-1", "--format=%H")
    assert out(there, "show", "HEAD:mine") == b"work"


# --- (5) machines that stay for nothing -------------------------------------------------------------------------------

EXCLUDE = (
    "# File patterns to ignore; see `git help ignore` for more information.\n"
    "# Lines that start with '#' are comments.\n"
)


@pytest.mark.xfail(strict=True, reason="known fault Y4")
def test_a_git_dependency_that_cargo_made(machine, end):
    """Cargo makes its clones with libgit2 1.9, which has other templates than git: info/exclude and hooks/README.sample.
    A checkout has no branch of a remote, its folder has the name of the commit, and .cargo-ok lies in it."""
    source = repository(machine.home / "source")
    (source / "auth.rs").write_text("pub fn login() {}\n")
    git(source, "add", "-A")
    git(source, "commit", "-qm", "dependency")
    commit = out(source, "rev-parse", "HEAD").decode().strip()
    checkout = machine.home / ".cargo/git/checkouts/web-0a1b" / commit[:7]
    checkout.parent.mkdir(parents=True)
    source.rename(checkout)
    git(checkout, "checkout", "-q", "--detach")
    git(checkout, "branch", "-q", "-D", "main")
    (checkout / ".cargo-ok").write_text('{"v":1}')
    for path in (checkout / ".git/hooks").glob("*"):
        path.unlink()
    for name, text in {"info/exclude": EXCLUDE, "hooks/README.sample": "#!/bin/sh\n#\n# Place appropriately\n"}.items():
        (checkout / ".git" / name).parent.mkdir(exist_ok=True)
        (checkout / ".git" / name).write_text(text)
    ended, saved, rows = end()
    assert ended, [row for row in rows if row[2]]


@pytest.mark.parametrize("name", ["src/auth/login.py", ".env.example", "docs/secrets.md", "test/key/a.txt"])
@pytest.mark.parametrize("state", ["pushed", "own"])
def test_ordinary_names_in_a_project(machine, end, name, state):
    """`own`: committed here and not pushed yet, the usual state of a machine at work."""
    app = pushed(machine.work / "app")
    (app / name).parent.mkdir(parents=True, exist_ok=True)
    (app / name).write_text("x\n")
    git(app, "add", "-A")
    git(app, "commit", "-qm", "one")
    if state == "pushed":
        git(app, "update-ref", "refs/remotes/origin/main", "HEAD")
    ended, saved, rows = end()
    print("KEPT", state, name, not ended)
    assert ended or any("credential" in reason for _, reason, _ in rows)
    assert json.dumps(rows)


def test_the_time_of_an_ordinary_save(machine, end):
    app = pushed(machine.work / "app")
    many(app, 0, 300)
    git(app, "reset", "-q", "--hard")
    for number in range(400):
        (app / f"src/n{number}.py").write_text(f"value = {number}\n" * 50)
        lost(app, f"earlier {number}\n") if number < 100 else None
    began = time.monotonic()
    ended, saved, rows = end()
    print("SPENT ordinary", round(time.monotonic() - began, 1))
    assert ended
