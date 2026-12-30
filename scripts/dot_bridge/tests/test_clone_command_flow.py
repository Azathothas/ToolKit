# SPDX-License-Identifier: 0BSD
import pytest

from dot_bridge import compute_replace_candidates as candidates
from dot_bridge.errors import BridgeError


def sample(seconds, rate, failed=0):
    return dict(
        seconds=seconds,
        network=dict(asked=8, failed=failed, slow=0),
        download=dict(state="complete", mb_s=rate, target="sample"),
        boot="seen",
    )


def test_clone_selects_fastest_clean_candidate_even_when_source_is_faster():
    speeds = dict(slow=sample(9, 10), quick=sample(6, 20), broken=sample(2, 50, 1))
    assert candidates.select(sample(4, 10), speeds, {}, clone=True) == "quick"
    assert candidates.select(sample(4, 10), speeds, {}) is None


def test_clone_requires_release_receipts_for_every_spare():
    from dot_bridge import compute_clone_operation as operation

    item = dict(
        names=["a", "b", "c", "d"],
        winner="c",
        candidates={name: dict(handle=name, ready=True, ended=name != "c") for name in "abcd"},
    )
    operation.require_spares(item)
    item["candidates"]["d"].update(ended=False, unconfirmed=True)
    with pytest.raises(BridgeError) as caught:
        operation.require_spares(item)
    assert caught.value.code == "cleanup_pending"
