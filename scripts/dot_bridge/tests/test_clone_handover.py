# SPDX-License-Identifier: 0BSD
from copy import deepcopy

import pytest
from test_replace_handover import records, receipt
from dot_bridge import compute_replace_end as end
from dot_bridge.errors import BridgeError


@pytest.mark.parametrize("name", [None, "branch"])
def test_verified_clone_moves_or_forks_without_shortening_the_source(name):
    rows, item = records(), receipt()
    item.update(operation="clone", destination=name, activation=dict(state="verified", name_moved=False))
    rows["old"]["compute"]["replacement_source_claim"] = item["id"]
    before = deepcopy(rows["old"]["compute"])
    item.update(previous_keep=before.get("keep"), keep_source=dict(until=None, set_at=50))
    assert end.transfer(rows, item)
    assert rows["old"]["compute"]["alias"] == ("dev" if name else "dev-old")
    assert rows["new"]["compute"]["alias"] == (name or "dev")
    assert rows["old"]["compute"]["ttl_seconds"] == before["ttl_seconds"]
    assert rows["old"]["compute"]["keep"] == item["keep_source"]
    assert "replacement_old" not in rows["old"]["compute"]
    assert not end.transfer(rows, item)


def test_handover_needs_activation_and_owned_destination_name():
    rows, item = records(), receipt()
    before = deepcopy(rows)
    item.update(operation="clone", destination="branch")
    with pytest.raises(BridgeError):
        end.transfer(rows, item)
    assert rows == before
    item["activation"] = dict(state="verified", name_moved=False)
    rows["old"]["compute"]["replacement_source_claim"] = item["id"]
    item.update(previous_keep=rows["old"]["compute"].get("keep"), keep_source=dict(until=None, set_at=50))
    rows["third"] = dict(compute=dict(alias="branch"))
    with pytest.raises(BridgeError):
        end.transfer(rows, item)


def test_source_keep_commits_with_aliases_even_if_acknowledgement_is_lost():
    rows, item = records(), receipt()
    item.update(
        operation="clone",
        activation=dict(state="verified", name_moved=False),
        previous_keep=rows["old"]["compute"]["keep"],
        keep_source=dict(until=None, set_at=50),
    )
    rows["old"]["compute"]["replacement_source_claim"] = item["id"]
    assert end.transfer(rows, item)
    assert rows["old"]["compute"]["keep"] == item["keep_source"]
    assert rows["new"]["compute"]["keep"] == item["previous_keep"]


def test_finished_fork_is_an_independent_lease_for_a_later_replace():
    from types import SimpleNamespace
    from dot_bridge.compute_replace_finish import previous

    rows, item = records(), receipt()
    item.update(
        operation="clone",
        destination="branch",
        activation=dict(state="verified", name_moved=False),
        previous_keep=rows["old"]["compute"]["keep"],
        keep_source=dict(until=None, set_at=50),
    )
    rows["old"]["compute"]["replacement_source_claim"] = item["id"]
    assert end.transfer(rows, item)
    assert previous(SimpleNamespace(records=lambda: rows), "branch") is None
