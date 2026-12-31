# SPDX-License-Identifier: 0BSD
from copy import deepcopy

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_repair import running  # noqa: F401

from dot_bridge import cli, compute_lifecycle as life, compute_maintenance as timer


def test_profile_and_override(running):  # noqa: F811
    manager = running.m
    config = manager.home / "config.toml"
    config.write_text('[dot_bridge.compute]\nkeep_lead = "4h"\n')
    assert life.keep(manager, HANDLE)[1] == 0
    row = manager.record(HANDLE)
    assert life.renewal_due(row, 24_400, 10_000, home=manager.home)
    assert not life.renewal_due(row, 24_401, 10_000, home=manager.home)
    args = cli._build_parser().parse_args(["compute", "keep", HANDLE, "--renew-below", "5h"])
    assert life.keep(manager, HANDLE, renew_below=args.renew_below)[1] == 0
    row = manager.record(HANDLE)
    assert row["compute"]["keep"]["lead_seconds"] == 18000
    assert life.renewal_due(row, 28_000, 10_000, home=manager.home)


@pytest.mark.parametrize("bad", ["1799s", "331m", "soon", "6h", False])
def test_invalid_lead_preserves_keep(running, bad):  # noqa: F811
    manager = running.m
    (manager.home / "config.toml").write_text(f'[dot_bridge.compute]\nkeep_lead = "{bad}"\n')
    for options in ({}, {"renew_below": bad}):
        report, code = life.keep(manager, HANDLE, **options)
        assert code and all(word in report["detail"] for word in ("30m", "330m", "6 hours", "every visit"))
        assert not manager.record(HANDLE)["compute"].get("keep")


@pytest.mark.parametrize("guest", [False, True])
@pytest.mark.parametrize("lead", [1800, 10800, 18000, 19800])
def test_five_kept_for_two_days(running, monkeypatch, guest, lead):  # noqa: F811
    visits = timer.Visits(lambda: running.m)
    rows = {str(i): deepcopy(running.m.record(HANDLE)) for i in range(5)}
    start = running.now[0]
    for row in rows.values():
        member = row["compute"]
        member.update(grant=start + 21600, keep={"set_at": start})
        if lead != 10800:
            member["keep"]["lead_seconds"] = lead
        if guest:
            member["guest_options"] = {}
        else:
            member.pop("guest_options", None)
    counts = [0] * 5

    def renew(worker, row):
        counts[int(worker)] += 1
        row["compute"]["grant"] = running.now[0] + 21600

    monkeypatch.setattr(visits, "renew", renew)
    monkeypatch.setattr(timer, "_in_timer", True)
    lowest = 21600
    for elapsed in range(0, 48 * 3600 + 1, timer.PASS_S):
        now = running.now[0] = start + elapsed
        lowest = min(lowest, *(row["compute"]["grant"] - now for row in rows.values()))
        visits.begin_renewals(rows, now)
    print(f"{guest=} {lead=} {lowest=} {counts=}")
    assert lead - timer.PASS_S <= lowest <= lead + timer.CALM_GAP_S * 6
    assert max(counts) <= 48 * 3600 // (21600 - lead - 60)


def test_invalid_profile_setting_is_refused_before_allocation(running):  # noqa: F811
    from dot_bridge.compute_up import check_start
    from dot_bridge.errors import BridgeError

    manager = running.m
    (manager.home / "config.toml").write_text('[dot_bridge.compute]\nkeep_lead = "6h"\n')
    args = cli._build_parser().parse_args(["compute", "up", "--plain", "--keep", "48h"])
    with pytest.raises(BridgeError, match="330m"):
        check_start(manager, args)
    manager.backend.list_computers.assert_not_called()
