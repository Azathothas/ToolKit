# SPDX-License-Identifier: 0BSD
"""Released retry records: completeness without a manifest, and legacy path spellings in migration."""

import hashlib
from types import SimpleNamespace

import pytest

from dot_bridge import retained_inputs
from dot_bridge.input_files import InputFileError


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _item(path, text):
    return SimpleNamespace(path=path, sha256=_digest(text))


def _released_row(*, shared_digest):
    """A released keyed batch: turn 2 rejected member 'right', with no per-member manifest recorded."""
    origin = dict(turn=2, action="spawn", members={})
    fields = {"files": shared_digest} if shared_digest else {}
    return dict(
        request_origins={"k": origin},
        request_fields={"k": fields},
        input_text={"2": {"right": {"shared.txt": dict(path="shared.txt", bytes=4, sha256=_digest("text"))}}},
    )


def test_partial_checkpoint_alone_cannot_prove_a_complete_manifest():
    # Released persistence kept only the text half of the shared inputs. Without a member manifest or
    # the original shared digest, that partial checkpoint must not stand in for the complete set.
    row = _released_row(shared_digest=None)
    with pytest.raises(InputFileError):
        retained_inputs.verify_legacy_retry(row, 2, "right", [_item("shared.txt", "text")], None, set(), False)


def test_original_shared_digest_still_verifies_a_member_without_private_files():
    files = [_item("shared.txt", "text"), _item("shared.bin", "binary")]
    whole = "shared-digest"
    row = _released_row(shared_digest=whole)
    retained_inputs.verify_legacy_retry(row, 2, "right", files, whole, {"shared.txt", "shared.bin"}, False)
    with pytest.raises(InputFileError):
        retained_inputs.verify_legacy_retry(row, 2, "right", files, "changed", {"shared.txt", "shared.bin"}, False)


def test_migration_canonicalizes_a_released_backslash_spelling():
    # Released admission accepted dir\\file.txt and stored the attachment as dir/file.txt.
    row = dict(
        retry_inputs=dict(
            name="job",
            files=[],
            assignments=[dict(name="right", prompt="p", files=[dict(path="dir\\file.txt", content="BODY")])],
        )
    )
    assert retained_inputs.scrub_retry_inputs(row)
    (descriptor,) = row["retry_inputs"]["assignments"][0]["files"]
    assert descriptor["path"] == "dir/file.txt"
    assert descriptor["sha256"] == _digest("BODY") and "content" not in descriptor
