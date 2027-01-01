# SPDX-License-Identifier: 0BSD
"""While the image of a configuration is made, every command says so, and none offers an update of it."""

import json
import os

import pytest
from test_cloud_worker_env import FakeAsb as ConfigAsb
from test_compute_config import compute_config
import test_config_listing
from test_config_listing import isolate as isolate
from test_fix34_h3b import invoke
from test_fix34_h3b import services as services
from test_lease_configurations import BASE, held, taken
from test_lease_configurations import account as account

from dot_bridge import cli, compute_record
from dot_bridge import cloud_worker_env as cwe
from dot_bridge import compute_admission as admission
from dot_bridge.errors import BridgeError

listing = test_config_listing.account
SECOND = f"{BASE} 2"


def no_image():
    exc = BridgeError("Stale or foreign compute publication.", code="environment_unverified")
    exc.before_dispatch = True
    return exc


def publishing(home, name, **facts):
    lock = cwe._publication_lock_path(home, name)
    return taken(lock, compute_record.noted(lock, "configuration", name=name, **facts))


def up_without_reader(account, *argv):
    """As the MCP tool and a fleet do it: nobody reads the lines of a wait."""
    args = cli._build_parser().parse_args(["compute", "up", "--plain", *argv])
    args.progress = None
    return admission.launch(account, args)


def says_who(text, name):
    return f"'{name}' is still being published by process {os.getpid()} since " in text and "6 to 10 minutes" in text


@pytest.mark.parametrize("argv", [(), ("--compute-configuration", BASE)], ids=["default", "named"])
def test_a_start_names_the_command_that_still_makes_the_image(account, argv):
    account.refuse[BASE] = no_image()
    with publishing(account.home, BASE):
        out, code = up_without_reader(account, *argv)
    assert code == 1 and says_who(out["detail"], BASE) and "Repeat compute up then." in out["detail"]
    assert out["reason"] == "cloud_env_busy" and out["cause"] == "publication_running" and out["retry_after_s"] >= 60
    assert out["next_argv"][-2:] == ["configuration", "list"] and "Stale" not in json.dumps(out)


def test_a_named_configuration_is_not_waited_for(account):
    account.refuse[BASE] = no_image()
    with publishing(account.home, BASE):
        out, _ = account.up("--compute-configuration", BASE)
    assert out["cause"] == "publication_running" and account.starts == [BASE]


@pytest.mark.parametrize("name", [BASE, SECOND], ids=["first", "another"])
def test_a_start_waits_for_the_image_if_nothing_else_is_free(account, name):
    account.refuse[BASE] = no_image() if name == BASE else held(BASE)
    if name == SECOND:
        account.publish(BASE)
        account.lease(BASE)
    with publishing(account.home, name) as free:

        def progress(text):
            account.said.append(text)
            if text.startswith("Another build of this profile"):
                account.publish(*account.names, name)
                if name == BASE:
                    account.refuse.clear()
                free.set()

        out, _ = account.up(progress=progress)
    assert out["reason"] == "stand_in" and account.starts[-1] == name and not account.created
    assert any("about 8 min to wait" in line for line in account.said)


def test_a_free_configuration_comes_before_one_that_is_published_again(account):
    account.publish(BASE, SECOND)
    account.refuse[BASE] = no_image()
    with publishing(account.home, BASE):
        out, _ = account.up()
    assert account.starts == [BASE, SECOND] and out["reason"] == "stand_in"


def test_the_image_of_another_start_is_not_waited_for(account):
    account.publish(BASE)
    account.lease(BASE)
    account.refuse[BASE] = held(BASE)
    with publishing(account.home, SECOND, for_start=True):
        out, _ = account.up()
    assert out["reason"] == "compute_slot_held"


def test_a_creation_that_ended_half_way_is_named_with_the_next_command(account):
    account.refuse[BASE] = no_image()
    cwe._snapshot_pending(account.home, BASE).write_text(json.dumps({"config": "asenvcfg_x", "fingerprint": "f"}))
    out, code = account.up()
    assert code == 1 and "is not finished" in out["detail"] and "none publishes it now" in out["detail"]
    assert out["next_argv"] == ["configuration", BASE]


def test_the_list_has_a_state_for_a_running_and_for_a_dead_publication(tmp_path, capsys, listing):
    name = f"{BASE} 3"
    pending = cwe._snapshot_pending(tmp_path, name)
    pending.write_text(json.dumps({"name": name, "config": "asenvcfg_compute1", "fingerprint": "f"}))

    def row():
        code, out = invoke(tmp_path, capsys, "configuration", "list")
        assert code == 0
        return next(r for r in out["configurations"] if r["name"] == name)

    with publishing(tmp_path, name):
        found = row()
    assert found["state"] == "publishing" and says_who(found["reason"], name) and found["action"] is None
    assert found["publishing"]["process"] == os.getpid() and found["publishing"]["usual_minutes"] == "6 to 10"
    found = row()
    assert found["state"] == "unfinished" and "no command makes it now" in found["reason"]
    assert found["action_argv"][-4:] == ["configuration", "update", "--compute-configuration", name]
    pending.unlink()
    assert row()["state"] == "ready"


@pytest.mark.parametrize("journal", [True, False])
def test_verify_offers_no_update_while_the_image_is_made(tmp_path, journal):
    cfg = compute_config()
    service = ConfigAsb([cfg])
    pending = cwe._snapshot_pending(tmp_path, BASE)
    pending.parent.mkdir(exist_ok=True)
    if journal:
        pending.write_text(json.dumps({"name": BASE, "config": cfg["id"], "fingerprint": "f"}))
    with publishing(tmp_path, BASE):
        report, code = cwe.cloudenv_command(service, tmp_path, "verify", config_name=BASE)
    assert code == 1 and report["status"] == "publishing" and says_who(report["action"], BASE)
    assert (
        report["next_call"] is None and "next_argv" not in report and "configuration update" not in json.dumps(report)
    )


def test_the_note_of_a_build_names_its_configuration(tmp_path):
    lock = cwe._publication_lock_path(tmp_path, SECOND)
    lock.parent.mkdir(parents=True)
    with cwe.publication_lock(lock, 5, SECOND):
        assert cwe.publisher(tmp_path, SECOND)["name"] == SECOND and cwe.publisher(tmp_path, BASE) is None
    assert cwe.publisher(tmp_path, SECOND) is None


def test_the_shared_lock_speaks_only_for_the_configuration_it_was_taken_for(tmp_path):
    pool = f"{cwe.POOL_PREFIX} 2"
    with publishing(tmp_path, pool):
        assert cwe.publisher(tmp_path, pool) and cwe.publisher(tmp_path, cwe.CONFIG_NAME) is None
