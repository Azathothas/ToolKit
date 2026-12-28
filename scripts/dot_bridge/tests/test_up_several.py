# SPDX-License-Identifier: 0BSD
"""`compute up a b c`: how many fit is said first, and the missing configurations are made side by side."""

import json
import threading
from contextlib import nullcontext

import pytest
from test_many_configurations import BASE
from test_many_configurations import cloud as cloud
from test_w3_c import FakeBackend

from dot_bridge import cli, compute_admission, compute_up
from dot_bridge import cloud_worker_env as cwe
from dot_bridge import compute_configurations as configurations
from dot_bridge.compute_errors import ConfirmedRefusal


@pytest.fixture
def up(cloud, monkeypatch, capsys):
    """The command line with the real choice of a configuration. Only the machine itself is a stand-in."""
    taken, guard = {}, threading.Lock()

    def launch(manager, args):
        def start(name):
            if not any(cfg["name"] == name for cfg in cloud.configs.values()):
                raise cwe.CloudEnvConfigError(f"No {name}.", details={"count": 0})
            with guard:
                if name in taken:
                    raise ConfirmedRefusal(f"{name} already has a lease.", code="compute_slot_held")
                taken[name] = args.lease_name
            return {"worker": args.lease_name}

        name, _ = configurations.allocate(
            manager, start, name=BASE, named=False, adding=args.add_configuration, say=args.progress
        )
        return {"state": "ready", "handle": args.lease_name, "configuration": name}, 0

    monkeypatch.setattr(cli, "DotsBackendClient", lambda *a, **kw: nullcontext(FakeBackend()))
    monkeypatch.setattr(cli, "AsbClient", lambda *a, **kw: nullcontext(cloud))
    monkeypatch.setattr(compute_admission, "launch", launch)
    monkeypatch.setattr(compute_up, "manager_for", lambda home, args: nullcontext(cloud.manager))

    def run(*argv):
        code = cli.main(["--codex-home", str(cloud.manager.home), "compute", "up", *argv, "--json"])
        shown = capsys.readouterr()
        return code, json.loads(shown.out)["machines"], shown.err.splitlines()

    return run


def test_the_missing_configurations_are_made_side_by_side(cloud, up):
    configurations.create_many(cloud.manager, 2, lambda text: None)
    cloud.most, cloud.together = 0, 3
    code, machines, said = up("a", "b", "c", "d", "e", "--add-configuration")
    assert code == 0 and len({row["configuration"] for row in machines}) == 5
    assert cloud.most == 3 and len(cloud.approved) == 5  # Three were missing, and none was made for nothing.
    assert said[0].startswith("dot_bridge compute up: 5 machines are wanted, and 2 of 2 configurations are free. ")
    assert "3 more will be made first, up to 8 side by side" in said[0] and "stays until you delete it" in said[0]


def test_without_the_option_it_says_first_how_many_fit(cloud, up):
    configurations.create_many(cloud.manager, 2, lambda text: None)
    code, machines, said = up("a", "b", "c")
    assert code == 1 and sorted(row["state"] for row in machines) == ["ready", "ready", "refused"]
    assert "2 of 2 configurations are free. So 2 of them fit, and 1 will be refused." in said[0]
    assert "--add-configuration" in said[0] and len(cloud.approved) == 2


def test_a_profile_without_a_configuration_gets_one_for_each_name(cloud, up):
    cloud.together = 3
    code, machines, said = up("a", "b", "c", "--add-configuration")
    assert code == 0 and cloud.most == 3 and len({row["configuration"] for row in machines}) == 3
    assert "3 machines are wanted, and 0 of 0 configurations are free. 3 more" in said[0]


def test_all_that_fit_are_said_to_fit(cloud, up):
    configurations.create_many(cloud.manager, 2, lambda text: None)
    code, _, said = up("a", "b")
    assert code == 0 and said[0].endswith("2 of 2 configurations are free. All of them fit.")


def test_the_forecast_never_stops_a_start(cloud, monkeypatch):
    def broken(manager):
        raise OSError("unreadable")

    monkeypatch.setattr(configurations, "published", broken)
    assert configurations.places(cloud.manager) is None and configurations.forecast(cloud.manager, 3) is None
