# SPDX-License-Identifier: 0BSD
import hashlib
import io
import zlib
from pathlib import Path

import pytest

from dot_bridge import release_archive as archive


TAG = "dot-bridge-v1.2.3"
TREE = "1" * 40
OBJECT = f"tree {TREE}\n\nfixture\n".encode()
COMMIT = hashlib.sha1(b"commit " + str(len(OBJECT)).encode() + b"\0" + OBJECT).hexdigest()


def packet(data):
    return f"{len(data) + 4:04x}".encode() + data


def advertisement(*refs):
    records = [(COMMIT, "HEAD"), *refs]
    return (
        packet(b"# service=git-upload-pack\n")
        + b"0000"
        + b"".join(
            packet(f"{oid} {name}".encode() + (b"\0shallow filter" if name == "HEAD" else b"") + b"\n")
            for oid, name in records
        )
        + b"0000"
    )


def pack(oid, body):
    assert 16 <= len(body) < 128
    data = b"PACK\0\0\0\2\0\0\0\1" + bytes((0x90 + len(body) % 16, len(body) // 16)) + zlib.compress(body)
    return packet(b"shallow " + oid.encode()) + b"0000" + packet(b"NAK\n") + data + hashlib.sha1(data).digest()


@pytest.mark.parametrize("annotated", [True, False])
def test_git_verifies_tree_of_exact_advertised_tag(monkeypatch, annotated):
    name = "refs/tags/" + TAG
    refs = [("2" * 40, name), (COMMIT, name + "^{}")] if annotated else [(COMMIT, name)]

    def fetch(request, timeout):
        if isinstance(request, str):
            return io.BytesIO(advertisement(*refs))
        assert request.full_url == archive.REPOSITORY + "/git-upload-pack"
        assert packet(b"want " + COMMIT.encode() + b" filter\n") in request.data
        return io.BytesIO(pack(COMMIT, OBJECT))

    monkeypatch.setattr(archive, "open_release", fetch)
    assert archive.git_tag_commit(TAG) == COMMIT
    assert archive.git_commit_tree(COMMIT) == TREE


@pytest.mark.parametrize(
    "response",
    [
        advertisement((COMMIT, "refs/heads/" + TAG)),
        advertisement((COMMIT, "refs/tags/" + TAG + "^{}")),
        b"<html>",
        advertisement()[:-1],
    ],
)
def test_missing_wrong_or_incomplete_tag_ref_fails(monkeypatch, response):
    monkeypatch.setattr(archive, "open_release", lambda *_a, **_kw: io.BytesIO(response))
    with pytest.raises(ValueError):
        archive.git_tag_commit(TAG)


def test_pack_with_different_commit_cannot_supply_a_tree(monkeypatch):
    wrong = "3" * 40
    monkeypatch.setattr(archive, "open_release", lambda *_a, **_kw: io.BytesIO(pack(wrong, OBJECT)))
    with pytest.raises(ValueError, match="commit"):
        archive.git_commit_tree(wrong)


def test_resolve_under_typed_limit_uses_git_without_changing_pin(monkeypatch):
    monkeypatch.setattr(archive, "git_tag_commit", lambda ref: COMMIT if ref == TAG else pytest.fail(ref))
    monkeypatch.setattr(archive, "git_commit_tree", lambda oid: TREE if oid == COMMIT else pytest.fail(oid))

    def limited(url):
        raise archive.ReleaseLimit("quota")

    expected = archive.REPOSITORY + f"/archive/{COMMIT}.zip#subdirectory=scripts/dot_bridge", "tree-" + TREE
    for ref in (TAG, COMMIT):
        assert archive.resolve_archive(ref, read=limited) == expected
        assert (
            archive.resolve_archive(ref, read=lambda url: {"sha": COMMIT, "commit": {"tree": {"sha": TREE}}})
            == expected
        )


def unavailable(url):
    raise archive.ReleaseUnavailable("API unavailable")


def test_moved_tag_aborts_before_download(monkeypatch):
    monkeypatch.setattr(archive, "_observations", {}, raising=False)
    monkeypatch.setattr(archive, "git_commit_tree", lambda commit: TREE)
    monkeypatch.setattr(archive, "git_tag_commit", lambda tag: "4" * 40)
    archive.resolve_archive(TAG, read=unavailable)
    with pytest.raises(ValueError, match="tag.*differs"):
        archive.resolve_archive(TAG, read=lambda url: {"sha": COMMIT, "commit": {"tree": {"sha": TREE}}})


RELEASES = [
    ("5" * 40, "refs/tags/dot-bridge-v0.2.2"),
    ("6" * 40, "refs/tags/dot-bridge-v0.2.3"),
    ("7" * 40, "refs/tags/dot-bridge-v0.2.4"),
    (COMMIT, "refs/tags/dot-bridge-v0.2.4^{}"),
    ("8" * 40, "refs/tags/wsl-toolkit-v9.0.0"),
]


def limited_release_api(monkeypatch, refs):
    from dot_bridge import updater

    asked = []

    def fetch(request, timeout):
        asked.append(request)
        if request == archive.REPOSITORY + "/info/refs?service=git-upload-pack" and refs is not None:
            return io.BytesIO(refs)
        raise archive.ReleaseLimit("Retry at 07:15.")

    monkeypatch.setattr(archive, "open_release", fetch)
    return updater, asked


def test_a_named_release_goes_on_through_git_at_the_api_limit(monkeypatch, capsys):
    updater, asked = limited_release_api(monkeypatch, advertisement(*RELEASES))
    assert updater.release("dot-bridge-v0.2.4") == "dot-bridge-v0.2.4"
    said = capsys.readouterr()
    assert not said.out and "cannot tell a withdrawn release" in said.err
    assert len(asked) == 2


def test_without_a_name_the_api_limit_installs_nothing_and_names_the_way(monkeypatch):
    updater, _ = limited_release_api(monkeypatch, advertisement(*RELEASES))
    with pytest.raises(ValueError, match="Cannot confirm a published stable release. Retry at 07:15.") as error:
        updater.release(None)
    assert "/releases/tag/dot-bridge-v0.2.4" in str(error.value)
    assert str(error.value).endswith("run dot_bridge update --to dot-bridge-v0.2.4.")


@pytest.mark.parametrize(
    "pin, refs, why",
    [
        ("dot-bridge-v0.2.3", advertisement(*RELEASES), "It was withdrawn"),
        ("dot-bridge-v0.2.9", advertisement(*RELEASES), "Git does not list this tag"),
        ("dot-bridge-v0.2.4", b"<html>", "Git does not list this tag"),
        ("dot-bridge-v0.2.4", None, "Retry at 07:15"),
        (None, None, "Retry at 07:15"),
    ],
)
def test_an_unconfirmed_release_is_never_installed_at_the_api_limit(monkeypatch, pin, refs, why):
    updater, _ = limited_release_api(monkeypatch, refs)
    with pytest.raises(ValueError, match="Cannot confirm a published stable release") as error:
        updater.release(pin)
    assert why in str(error.value)

@pytest.mark.parametrize("ref", ["main", "topic/release", "refs/heads/topic/release"])
def test_branch_fallback_uses_exact_advertised_head(monkeypatch, ref):
    head = ref.removeprefix("refs/heads/")
    other = [("2" * 40, "refs/tags/" + head)] if ref.startswith("refs/") else []
    refs = advertisement(*other, (COMMIT, "refs/heads/" + head))

    def fetch(request, timeout):
        return io.BytesIO(refs if isinstance(request, str) else pack(COMMIT, OBJECT))

    def unavailable(url):
        raise archive.ReleaseUnavailable("API unavailable")

    monkeypatch.setattr(archive, "open_release", fetch)
    assert archive.resolve_archive(ref, read=unavailable) == archive.archive_identity(COMMIT, TREE)


def test_api_success_can_finish_while_git_is_blocked(monkeypatch):
    from threading import Event, Thread

    release_git, finished = Event(), Event()
    results = []

    def blocked(tag):
        release_git.wait()
        raise archive.ReleaseUnavailable("Git unavailable")

    def resolve():
        results.append(
            archive.resolve_archive(TAG, read=lambda url: {"sha": COMMIT, "commit": {"tree": {"sha": TREE}}})
        )
        finished.set()

    monkeypatch.setattr(archive, "git_tag_commit", blocked)
    thread = Thread(target=resolve)
    thread.start()
    try:
        assert finished.wait(3), "A successful API lookup waited for Git"
    finally:
        release_git.set()
        thread.join(5)
    assert results == [archive.archive_identity(COMMIT, TREE)]


def test_api_success_survives_block_page_in_git_response(monkeypatch):
    monkeypatch.setattr(archive, "open_release", lambda *args, **kwargs: io.BytesIO(b"<html>blocked</html>"))
    row = {"sha": COMMIT, "commit": {"tree": {"sha": TREE}}}
    assert archive.resolve_archive(TAG, read=lambda url: row) == archive.archive_identity(COMMIT, TREE)


def test_disagreeing_completed_tree_lookups_abort(monkeypatch):
    monkeypatch.setattr(archive, "_observations", {}, raising=False)

    def fetch(request, timeout):
        if isinstance(request, str):
            return io.BytesIO(advertisement((COMMIT, "refs/tags/" + TAG)))
        return io.BytesIO(pack(COMMIT, OBJECT))

    monkeypatch.setattr(archive, "open_release", fetch)
    archive.resolve_archive(TAG, read=unavailable)
    with pytest.raises(ValueError, match="tree differs"):
        archive.resolve_archive(TAG, read=lambda url: {"sha": COMMIT, "commit": {"tree": {"sha": "2" * 40}}})


@pytest.mark.parametrize("ref", [TAG, "main", "feature/release", COMMIT])
def test_healthy_api_needs_one_request(monkeypatch, ref):
    import json

    urls = []

    def fetch(request, timeout):
        urls.append(request)
        return io.BytesIO(json.dumps({"sha": COMMIT, "commit": {"tree": {"sha": TREE}}}).encode())

    monkeypatch.setattr(archive, "open_release", fetch)
    assert archive.resolve_archive(ref) == archive.archive_identity(COMMIT, TREE)
    selector = "refs/tags/" + ref if ref == TAG else ref
    assert urls == [archive.COMMIT_API + selector + "?per_page=1"]


@pytest.mark.parametrize("ref", [COMMIT[:9], COMMIT[:9].upper(), COMMIT.upper()])
def test_hash_selector_rejects_an_unrelated_api_commit(monkeypatch, ref):
    row = {"sha": "4" * 40, "commit": {"tree": {"sha": TREE}}}
    refs = advertisement(("4" * 40, "refs/heads/main"), ("4" * 40, "refs/heads/" + COMMIT[:8]))
    monkeypatch.setattr(archive, "open_release", lambda *_a, **_kw: io.BytesIO(refs))
    with pytest.raises(ValueError, match="commit"):
        archive.resolve_archive(ref, read=lambda _: row)


def test_abbreviated_commit_does_not_fall_back_to_a_branch_with_that_name(monkeypatch):
    def offline(url):
        raise archive.ReleaseUnavailable("API unavailable")

    def fetch(request, timeout):
        if isinstance(request, str):
            return io.BytesIO(advertisement((COMMIT, "refs/heads/123abcd")))
        return io.BytesIO(pack(COMMIT, OBJECT))

    monkeypatch.setattr(archive, "open_release", fetch)
    with pytest.raises(ValueError, match="full.*commit"):
        archive.resolve_archive("123abcd", read=offline)


@pytest.mark.parametrize(
    "failure", ["body-timeout", "connect-reset", "disconnect", "secondary-limit", "503", "429", "connect-timeout"]
)
def test_transport_failure_uses_advertised_commit_without_git_program(monkeypatch, failure):
    from urllib.error import HTTPError
    from http.client import RemoteDisconnected

    class TimedOut(io.BytesIO):
        def read(self, *args):
            raise TimeoutError()

    def open_url(request, timeout):
        if request == archive.COMMIT_API + "main?per_page=1":
            if failure == "body-timeout":
                return TimedOut()
            if failure == "connect-reset":
                raise ConnectionResetError()
            if failure == "disconnect":
                raise RemoteDisconnected()
            if failure == "connect-timeout":
                raise TimeoutError()
            code, headers = (403, {"Retry-After": "20"}) if failure == "secondary-limit" else (int(failure), {})
            raise HTTPError(request, code, "", headers, None)
        if request == archive.REPOSITORY + "/info/refs?service=git-upload-pack":
            return io.BytesIO(advertisement((COMMIT, "refs/heads/main")))
        assert request.full_url == archive.REPOSITORY + "/git-upload-pack"
        return io.BytesIO(pack(COMMIT, OBJECT))

    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(archive.release_opener, "open", open_url)
    assert archive.resolve_archive("main") == archive.archive_identity(COMMIT, TREE)


@pytest.mark.parametrize("reply", [b"<html>", pack(COMMIT, OBJECT)[:60], b"refused"])
def test_failed_upload_after_quota_stops_resolution(monkeypatch, reply):
    from urllib.error import HTTPError, URLError

    def open_url(request, timeout):
        if isinstance(request, str):
            raise HTTPError(request, 403, "", {"X-RateLimit-Remaining": "0"}, None)
        if reply == b"refused":
            raise URLError("refused")
        return io.BytesIO(reply)

    monkeypatch.setattr(archive.release_opener, "open", open_url)
    with pytest.raises(ValueError, match="rate limit.*Git verification failed"):
        archive.resolve_archive(COMMIT)


def test_plain_forbidden_is_terminal(monkeypatch):
    from urllib.error import HTTPError

    def forbidden(url, timeout):
        assert url == archive.COMMIT_API + "main?per_page=1"
        raise HTTPError(url, 403, "", {}, None)

    monkeypatch.setattr(archive.release_opener, "open", forbidden)
    with pytest.raises(ValueError, match="HTTP 403"):
        archive.resolve_archive("main")


@pytest.mark.parametrize("git", ["hung", "refused", "html"])
def test_update_request_budget_matches_released_api_path(monkeypatch, git):
    import json
    from threading import Event
    from urllib.error import URLError
    from dot_bridge import updater

    stop = Event()
    replies = {
        updater.API + "/tags/" + TAG: json.dumps(dict(tag_name=TAG, draft=False, prerelease=False)).encode(),
        archive.COMMIT_API + "refs/tags/" + TAG + "?per_page=1": json.dumps(
            {"sha": COMMIT, "commit": {"tree": {"sha": TREE}}}
        ).encode(),
    }
    calls = []

    def open_url(url, timeout):
        calls.append(url)
        if url in replies:
            return io.BytesIO(replies[url])
        assert url == archive.REPOSITORY + "/info/refs?service=git-upload-pack"
        if git == "hung":
            stop.wait(timeout)
            raise TimeoutError()
        if git == "refused":
            raise URLError("refused")
        return io.BytesIO(b"<html>blocked</html>")

    monkeypatch.setattr(archive.release_opener, "open", open_url)
    try:
        assert updater.pinned_archive(updater.release(TAG)) == archive.archive_identity(COMMIT, TREE)
        assert calls == list(replies)
    finally:
        stop.set()


def test_api_unavailable_peels_a_named_tag_with_a_slash(monkeypatch):
    name = "release/stable"
    tag = "refs/tags/" + name
    refs = advertisement(("2" * 40, tag), (COMMIT, tag + "^{}"))

    def fetch(request, timeout):
        return io.BytesIO(refs if isinstance(request, str) else pack(COMMIT, OBJECT))

    def offline(url):
        raise archive.ReleaseUnavailable("API unavailable")

    monkeypatch.setattr(archive, "open_release", fetch)
    assert archive.resolve_archive(name, read=offline) == archive.archive_identity(COMMIT, TREE)


@pytest.mark.parametrize(
    "ref,refs,said",
    [
        ("v2", [(COMMIT, "refs/tags/v2")], None),
        ("v2", [("2" * 40, "refs/tags/v2"), (COMMIT, "refs/tags/v2^{}")], None),
        ("refs/tags/v2", [(COMMIT, "refs/tags/v2"), ("2" * 40, "refs/heads/v2")], None),
        ("refs/heads/cafe123", [(COMMIT, "refs/heads/cafe123")], None),
        ("cafe123", [(COMMIT, "refs/heads/cafe123")], "the full commit, refs/heads/cafe123 or refs/tags/cafe123"),
        ("v2", [("2" * 40, "refs/tags/v2"), (COMMIT, "refs/heads/v2")], "refs/heads/v2 or refs/tags/v2"),
        ("cafe123", [(COMMIT, "refs/heads/main")], "Write the full commit"),
    ],
)
def test_a_bare_name_without_the_api_means_a_branch_or_a_tag(monkeypatch, ref, refs, said):
    def fetch(request, timeout):
        return io.BytesIO(advertisement(*refs) if isinstance(request, str) else pack(COMMIT, OBJECT))

    def unavailable(url):
        raise archive.ReleaseUnavailable("API unavailable")

    monkeypatch.setattr(archive, "open_release", fetch)
    if said:
        with pytest.raises(ValueError, match=said):
            archive.resolve_archive(ref, read=unavailable)
    else:
        assert archive.resolve_archive(ref, read=unavailable) == archive.archive_identity(COMMIT, TREE)


def release_page(state):
    label = '<span data-view-component="true" class="Label Label--warning Label--large">Pre-release</span>'
    by = {"tagged": "tagged this", "unknown": ""}.get(state, "released this")
    return f"<html>{label if state == 'withdrawn' else ''}<a>owner</a>\n {by} <p>No Pre-release here</p></html>".encode()


@pytest.mark.parametrize(
    ("pages", "newest"),
    [
        ({"1.2.3": "released", "1.2.2": "released"}, "1.2.3"),
        ({"1.2.3": "withdrawn", "1.2.2": "released"}, "1.2.2"),
        # A release pushes its tag some minutes before it publishes.
        ({"1.2.3": "tagged", "1.2.2": "released"}, "1.2.2"),
        ({"1.2.3": "unknown", "1.2.2": "released"}, None),
        ({"1.2.3": "released", "0.2.3": "released"}, None),
        ({"1.2.3": "released", "0.2.3": "unknown"}, None),
        ({"1.2.3": "tagged", "1.2.2": "withdrawn"}, None),
    ],
)
def test_plain_update_at_the_limit_of_the_api_reads_the_release_pages(monkeypatch, capsys, pages, newest):
    from dot_bridge import updater

    pages = {"0.2.3": "withdrawn", **pages}

    def fetch(url, timeout):
        if url.startswith("https://api.github.com/"):
            raise archive.ReleaseLimit("The release site rate limit was reached.")
        if url.endswith("/info/refs?service=git-upload-pack"):
            return io.BytesIO(advertisement(*((COMMIT, f"refs/tags/dot-bridge-v{v}") for v in pages)))
        return io.BytesIO(release_page(pages[url.removeprefix(updater.REPO + "/releases/tag/dot-bridge-v")]))

    monkeypatch.setattr(archive, "open_release", fetch)
    if newest:
        assert updater.release(None) == "dot-bridge-v" + newest
        assert newest in capsys.readouterr().err
    else:
        with pytest.raises(ValueError, match="rate limit.*update --to dot-bridge-v1.2.3"):
            updater.release(None)


@pytest.mark.parametrize("answer", ["found", "merge", "missing"])
def test_a_short_commit_without_the_api_is_read_from_its_public_page(monkeypatch, answer):
    short = COMMIT[:9]

    def fetch(request, timeout):
        if not isinstance(request, str):
            return io.BytesIO(pack(COMMIT, OBJECT))
        if request.endswith("/info/refs?service=git-upload-pack"):
            return io.BytesIO(advertisement((COMMIT, "refs/heads/main")))
        assert request == f"{archive.REPOSITORY}/commit/{short}.patch"
        if answer == "missing":
            raise ValueError("The release site returned HTTP 404.")
        first = COMMIT if answer == "found" else "4" * 40
        return io.BytesIO(f"From {first} Mon Sep 17 00:00:00 2001\n".encode())

    def offline(url):
        raise archive.ReleaseUnavailable("API unavailable")

    monkeypatch.setattr(archive, "open_release", fetch)
    if answer == "found":
        assert archive.resolve_archive(short, read=offline) == archive.archive_identity(COMMIT, TREE)
    else:
        with pytest.raises(ValueError, match="Write the full commit"):
            archive.resolve_archive(short, read=offline)


OTHER = "4" * 40
PEELED = "^" + "{" * 2 + "}" * 2  # After format(): the commit that a tag names.


@pytest.mark.parametrize("ref", ["beef", "2024", "cafe123", "BEEF"])
@pytest.mark.parametrize(
    "refs,right",
    [
        ([(COMMIT, "refs/heads/{}")], True),
        ([(COMMIT, "refs/tags/{}")], True),
        ([("2" * 40, "refs/tags/{}"), (COMMIT, "refs/tags/{}" + PEELED)], True),
        ([(OTHER, "refs/heads/{}"), (COMMIT, "refs/tags/{}")], True),
        ([(OTHER, "refs/heads/{}")], False),
        ([(COMMIT, "refs/tags/{}"), (OTHER, "refs/tags/{}" + PEELED)], False),
        ([(COMMIT, "refs/heads/{}-2"), (COMMIT, "refs/heads/topic/{}")], False),
    ],
)
def test_a_short_hex_word_can_name_a_branch_or_a_tag_of_the_commit(monkeypatch, ref, refs, right):
    asked = []

    def fetch(request, timeout):
        asked.append(request)
        return io.BytesIO(advertisement(*((oid, name.format(ref)) for oid, name in refs)))

    monkeypatch.setattr(archive, "open_release", fetch)
    row = {"sha": COMMIT, "commit": {"tree": {"sha": TREE}}}
    if right:
        assert archive.resolve_archive(ref, read=lambda _: row) == archive.archive_identity(COMMIT, TREE)
    else:
        with pytest.raises(ValueError, match="Cannot verify the commit"):
            archive.resolve_archive(ref, read=lambda _: row)
    assert asked == [archive.REPOSITORY + "/info/refs?service=git-upload-pack"]


def test_a_full_commit_is_never_the_name_of_a_branch(monkeypatch):
    monkeypatch.setattr(archive, "open_release", lambda *_a, **_kw: pytest.fail("asked for the refs"))
    row = {"sha": COMMIT, "commit": {"tree": {"sha": TREE}}}
    with pytest.raises(ValueError, match="Cannot verify the commit"):
        archive.resolve_archive(OTHER, read=lambda _: row)
    for ref in (COMMIT, COMMIT[:7]):
        assert archive.resolve_archive(ref, read=lambda _: row) == archive.archive_identity(COMMIT, TREE)


@pytest.mark.parametrize("fault", [archive.ReleaseUnavailable("away"), TimeoutError()])
def test_a_short_hex_word_is_refused_while_the_refs_cannot_be_read(monkeypatch, fault):
    def away(request, timeout):
        raise fault

    monkeypatch.setattr(archive, "open_release", away)
    with pytest.raises(ValueError, match="Cannot verify the commit"):
        archive.resolve_archive("beef", read=lambda _: {"sha": COMMIT, "commit": {"tree": {"sha": TREE}}})


@pytest.mark.parametrize("name", ["install.sh", "install.ps1"])
def test_the_installers_carry_the_same_program(name):
    root = Path(archive.__file__).parents[2]
    text = (root / name).read_text(encoding="utf-8-sig")
    assert Path(archive.__file__).read_text(encoding="utf-8") in text


@pytest.mark.parametrize("before_body", [False, True])
def test_truncated_commit_api_uses_git(monkeypatch, before_body):
    from http.client import IncompleteRead

    class Truncated(io.BytesIO):
        def read(self):
            raise IncompleteRead(b"{", 30)

    def fetch(request, timeout):
        if isinstance(request, str) and request.startswith(archive.COMMIT_API):
            if before_body:
                raise IncompleteRead(b"", 30)
            return Truncated()
        if isinstance(request, str):
            return io.BytesIO(advertisement((COMMIT, "refs/tags/" + TAG)))
        return io.BytesIO(pack(COMMIT, OBJECT))

    monkeypatch.setattr(archive.release_opener, "open", fetch)
    assert archive.resolve_archive(TAG) == archive.archive_identity(COMMIT, TREE)
