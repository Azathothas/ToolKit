# SPDX-License-Identifier: 0BSD
import hashlib
import io
import zlib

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


def test_unknown_publication_status_never_offers_a_git_tag(monkeypatch):
    from dot_bridge import updater

    monkeypatch.setattr(
        updater, "release_metadata", lambda url: (_ for _ in ()).throw(archive.ReleaseLimit("Retry at reset."))
    )
    for pin in (None, "dot-bridge-v0.2.3"):
        with pytest.raises(ValueError, match="Cannot confirm a published stable release"):
            updater.release(pin)


@pytest.mark.parametrize("ref", ["main", "topic/release", "refs/heads/topic/release"])
def test_branch_fallback_uses_exact_advertised_head(monkeypatch, ref):
    head = ref.removeprefix("refs/heads/")
    refs = advertisement(("2" * 40, "refs/tags/" + head), (COMMIT, "refs/heads/" + head))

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
def test_hash_selector_rejects_an_unrelated_api_commit(ref):
    row = {"sha": "4" * 40, "commit": {"tree": {"sha": TREE}}}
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
