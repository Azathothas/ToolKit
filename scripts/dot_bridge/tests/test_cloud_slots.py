# SPDX-License-Identifier: 0BSD
"""Numbered configurations: update their setup, delete them, name one for a draft. A stop is never lost (issue 192)."""

import json
import os
import time
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_config_listing import FOREIGN, config
from test_config_listing import isolate as isolate
from test_draft_slot_refusal import Listed
from test_fix22_g7 import Snapshot
from test_fix22_g7 import snapshot as one_snapshot  # noqa: F401
from test_fix34_h3b import invoke
from test_fix34_h3b import services as services
from test_setup_recipe import releases as releases
from test_w3_c import FakeBackend

from dot_bridge import cloud_slots as slots
from dot_bridge import cloud_worker_env as cloud
from dot_bridge import compute_repeat
from dot_bridge import env_access as env
from dot_bridge.container_lock import ContainerLock, compute_root
from dot_bridge.errors import AsbRpcError, BridgeError, CloudEnvBusyError, ValidationError

POOL = "dot-bridge vm-pool"


class Service(Snapshot):
    """The service with several configurations. Each request goes to the one that it names."""

    asb_url = "https://service.invalid/grpc"

    def __init__(self, home, *configs):
        super().__init__(home)
        self.configs = [dict(cfg, version_revision=1) for cfg in configs]
        self.addressed = None
        self.gone = set()
        self.fail = {}
        self.deleted, self.answers = [], []
        self._client = SimpleNamespace(request=self.rest)
        self.auth.refresh = lambda **kw: None

    def unary(self, method, request=None, **kw):
        name = method.split("/")[-1]
        self.addressed = (request or {}).get("environment_config_id") or self.addressed
        if name == "ReadConfig":
            self.calls.append((name, request))
            return {"config": next(cfg for cfg in self.configs if cfg["id"] == self.addressed)}
        if name == "ListConfigs":
            return super().unary(method, request, **kw)
        if failure := self.fail.pop((name, self.addressed), None):
            raise failure
        if name == "ReadEnvironmentStatuses":
            self.phase = "deleted" if any(f'"{one}"' in json.dumps(request) for one in self.gone) else "running"
        order = self.configs
        target = next(cfg for cfg in order if cfg["id"] == self.addressed)
        kept = {key: target[key] for key in ("id", "name")}
        self.configs = [target, *(cfg for cfg in order if cfg is not target)]
        try:
            return super().unary(method, request, **kw)
        finally:
            target.update(kept)
            self.configs = order

    def _headers(self, accept):
        return {}, "token"

    def rest(self, verb, url, **kw):
        self.deleted.append((verb, url.removeprefix("https://service.invalid")))
        answer = self.answers.pop(0) if self.answers else 204
        ident = url.rsplit("/", 1)[1]
        if answer in (204, "lost", "gone"):
            self.configs = [cfg for cfg in self.configs if cfg["id"] != ident]
        if answer == "gone":
            answer = 404
        if isinstance(answer, str):
            raise httpx.ReadError("gone")
        return httpx.Response(answer, request=httpx.Request(verb, url))


@pytest.fixture
def make(one_snapshot, monkeypatch):  # noqa: F811
    home = one_snapshot.home
    cloud._snapshot_pending(home).unlink()

    def build(*configs):
        asb = Service(home, *configs)
        for cfg in configs:
            record = cloud.made_here(asb, home, cfg["id"])
            record.parent.mkdir(parents=True, exist_ok=True)
            record.touch()
        return home, asb

    return build


def actions(report):
    return {row["name"]: row["action"] for row in report["configurations"]}


def setups(asb):
    present = cloud.build_spec().fingerprint
    return {cfg["name"]: cloud.config_view(cfg)["fingerprint"] == present for cfg in asb.configs if cfg["is_owner"]}


def builds(asb):
    return asb.names().count("BeginOnboardingDraftApproval")


@pytest.fixture
def pool(make, releases):
    old = releases["older"]
    return make(
        config(cloud.CONFIG_NAME, "main", **old),
        config(f"{POOL} 2", "two", **old),
        config(f"{POOL} 3", "three", draft={"id": "somebody"}, **old),
        config(f"{POOL} 4", "four"),
        config(f"{POOL} 5", "five", start_skill="my own"),
        config(f"{POOL} 6", "six", **old),
        config(f"{POOL} 7", "seven", is_owner=False, **old),
        config("dot-bridge compute 2", "compute2", **old),
        FOREIGN,
    )


@pytest.fixture
def elsewhere(pool, tmp_path, monkeypatch):
    """The same account on another computer. The service shows no machine, although one can run on each of them."""
    away = tmp_path / "another computer"
    (away / ".codex" / ".dot_bridge").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: away)
    return away / ".codex", pool[1]


PLAN = {
    f"{POOL} 2": "update",
    f"{POOL} 3": "skip",
    f"{POOL} 4": "current",
    f"{POOL} 5": "skip",
    f"{POOL} 6": "update",
}


def test_dry_run_names_each_step_and_changes_nothing(pool):
    home, asb = pool
    report, code = slots.update(asb, home, dry_run=True)
    assert code == 0 and report["to_update"] == 2 and report["build_time"] == "usually 2 to 4 minutes for each"
    assert actions(report) == PLAN and "cannot use" in report["warning"]
    assert [row["reason"] for row in report["configurations"]][:4] == [
        "has an older setup",
        "has a draft",
        "has the setup of this version",
        "setup of an unknown version",
    ]
    assert set(asb.names()) == {"ListConfigs"}


def test_without_a_name_the_question_names_every_one(pool):
    home, asb = pool
    asked = []
    report, code = slots.update(asb, home, ask=lambda text: asked.append(text) or False)
    assert code == 1 and report["status"] == "declined" and actions(report) == PLAN
    (question,) = asked
    assert f"'{POOL} 2', '{POOL} 6'?" in question and f"{POOL} 3" not in question
    assert "usually 2 to 4 minutes" in question and "cannot use" in question
    assert "whether another computer runs a machine" in question and "keeps the setup of its start" in question
    # Nobody can answer.
    report, code = slots.update(asb, home)
    assert code == 11 and report["next_call"] == f"{slots.UPDATE} --yes" and set(asb.names()) == {"ListConfigs"}


def test_all_updates_one_after_the_other_and_only_what_it_may(pool):
    home, asb = pool
    said = []
    report, code = slots.update(asb, home, ask=lambda text: True, say=said.append)
    assert code == 0 and report["updated"] == 2 and builds(asb) == 2
    assert [text.split(":")[0] for text in said] == ["1 of 2", "2 of 2"]
    assert actions(report) == {name: action.replace("update", "updated") for name, action in PLAN.items()}
    done = {name for name, present in setups(asb).items() if present}
    assert done == {f"{POOL} 2", f"{POOL} 4", f"{POOL} 6"}
    # Nothing is left to do, so nothing is asked.
    assert slots.update(asb, home)[0]["to_update"] == 0 and builds(asb) == 2


def slow(asb, monkeypatch, method):
    """Each call of this method takes some of the short minutes of the test."""
    monkeypatch.setattr(compute_repeat, "EVERY_S", 0.05)
    answer = asb.unary

    def unary(name, *args, **kw):
        if name.endswith(method):
            time.sleep(0.2)
        return answer(name, *args, **kw)

    asb.unary = unary


def test_each_build_of_an_update_has_its_own_minutes(pool, monkeypatch):
    home, asb = pool
    said = []
    slow(asb, monkeypatch, "ExecuteCommand")
    with compute_repeat.minutes(said.append):
        report, code = slots.update(asb, home, yes=True, say=said.append)
    assert code == 0 and report["updated"] == 2
    waited = "Still making the image, 1 min so far (usually 2 to 4)"
    first, second = (
        said.index(f"1 of 2: '{POOL} 2', usually 2 to 4 minutes"),
        len(said) - 1 - said[::-1].index(f"2 of 2: '{POOL} 6', usually 2 to 4 minutes"),
    )
    assert set(said[first + 1 : second]) == set(said[second + 1 :]) == {waited}


def test_an_update_ends_its_machine_in_spite_of_one_failed_lookup(pool, monkeypatch):
    home, asb = pool
    monkeypatch.setattr(cloud, "CLEANUP_LOOKS_S", (0, 0))
    answer, failed = asb.unary, []

    def unary(name, *args, **kw):
        if name.endswith("ReadEnvironmentStatuses") and "ReadEnvironmentOperation" in asb.names() and not failed:
            failed.append(name)
            asb.gone.add("env1")
            raise TimeoutError
        return answer(name, *args, **kw)

    asb.unary = unary
    report, code = slots.update(asb, home, [f"{POOL} 2"], yes=True)
    assert code == 0 and report["updated"] == 1 and failed
    assert report["configurations"][0]["cleanup"] == "released", report
    assert not env.Environments(home, FakeBackend(), asb).records()


def test_an_addition_says_which_configuration_it_waits_for(tmp_path, monkeypatch):
    asb, said = Listed(), []
    asb.auth = SimpleNamespace(codex_home=tmp_path, read=lambda **kw: SimpleNamespace(account_id="fixture"))
    slow(asb, monkeypatch, "ReadConfig")
    with compute_repeat.minutes(said.append):
        assert cloud.cloudenv_command(asb, tmp_path, "pool", value=2)[1] == 0
    lines = [f"Still waiting until configuration {n} of 2 is ready, 1 min so far" for n in (1, 2)]
    assert [line for line in dict.fromkeys(said) if "ready" in line] == lines


def test_a_name_updates_exactly_that_one(pool):
    home, asb = pool
    # The name says which one. It does not say that no other computer uses it.
    report, code = slots.update(asb, home, [f"{POOL} 6"])
    assert code == 11 and report["next_call"] == f'{slots.UPDATE} "{POOL} 6" --yes' and builds(asb) == 0
    report, code = slots.update(asb, home, [f"{POOL} 6"], yes=True)
    assert code == 0 and actions(report) == {f"{POOL} 6": "updated"}
    report, code = slots.update(asb, home, [f"{POOL} 3"])
    assert code == 1 and actions(report) == {f"{POOL} 3": "skip"} and builds(asb) == 1


def test_another_computer_changes_nothing(elsewhere):
    """The service never says which configuration a running machine uses. Only a record of this computer counts."""
    home, asb = elsewhere
    old = [f"{POOL} {n}" for n in (2, 6)]
    for options in ({"dry_run": True}, {"yes": True}, {"names": old, "yes": True}):
        report, code = slots.update(asb, home, **options)
        assert report["to_update"] == 0 and code == int("names" in options)
        reasons = {row["name"]: row["reason"] for row in report["configurations"]}
        assert all("no record that it made it" in reasons[name] for name in old)
        assert "whether another computer runs a machine" in reasons[old[0]]
        assert "--not-in-use" in report["suggested_action"] and "pool add" not in report["suggested_action"]
        assert actions(report).get(f"{POOL} 4", "current") == "current"
    for options in ({"dry_run": True}, {"yes": True}, {"ask": lambda text: pytest.fail("nothing to ask")}):
        report, code = slots.delete(asb, home, [f"{POOL} 4"], **options)
        assert code == 1 and report["status"] == "refused" and "no record" in report["configurations"][0]["reason"]
    assert slots.delete(asb, home, [cloud.CONFIG_NAME], default=True, yes=True)[1] == 1
    assert set(asb.names()) == {"ListConfigs"} and not asb.deleted


@pytest.fixture
def left_by_0_1_19(elsewhere):
    """Configurations with the setup of an earlier release, which kept no record of what it made."""
    home, asb = elsewhere
    asb.auth.codex_home = home  # A build looks there for its journal.
    assert not any(cloud.made_here(asb, home, cfg["id"]).exists() for cfg in asb.configs)
    return home, asb


def test_what_the_user_knows_updates_a_configuration_without_a_record(left_by_0_1_19):
    home, asb = left_by_0_1_19
    name = f"{POOL} 2"
    refused, code = slots.update(asb, home, [name])
    assert code == 1 and not builds(asb) and refused["configurations"][0]["reason"] == slots.NO_RECORD
    assert f'configuration pool update "{name}" --not-in-use' in refused["suggested_action"]
    asked = []
    report, code = slots.update(asb, home, [name], not_in_use=True, ask=lambda text: asked.append(text) or True)
    assert code == 0 and actions(report) == {name: "updated"} and setups(asb)[name], report
    assert "whether another computer runs a machine there. Such a machine keeps the setup" in asked[0]
    # Nobody can answer: the next call keeps the word of the user.
    report, code = slots.update(asb, home, [f"{POOL} 6"], not_in_use=True)
    assert code == 11 and report["next_call"] == f'{slots.UPDATE} "{POOL} 6" --not-in-use --yes'
    with pytest.raises(ValidationError, match="Name the configurations"):
        slots.update(asb, home, not_in_use=True)


def test_what_the_user_knows_deletes_a_configuration_without_a_record(left_by_0_1_19):
    home, asb = left_by_0_1_19
    name = "dot-bridge compute 2"
    refused, code = slots.delete(asb, home, [name], yes=True)
    assert code == 1 and not asb.deleted and refused["configurations"][0]["reason"] == slots.NO_RECORD
    assert f'configuration delete "{name}" --not-in-use' in refused["suggested_action"]
    asked = []
    report, code = slots.delete(asb, home, [name], not_in_use=True, ask=lambda text: asked.append(text) or True)
    assert code == 0 and report["deleted"] == 1 and len(asb.deleted) == 1
    assert "could no longer be used or stopped" in asked[0]
    report, code = slots.delete(asb, home, [cloud.CONFIG_NAME], default=True, not_in_use=True)
    assert code == 11 and report["next_call"].endswith("--default-configuration --not-in-use --yes")


def test_the_advice_comes_only_if_the_word_of_the_user_would_help(left_by_0_1_19, monkeypatch):
    """Seen live: a lease of this computer used the configuration, and --not-in-use was advised."""
    home, asb = left_by_0_1_19
    name, handle = f"{POOL} 2", "env-" + "a" * 32
    ident = next(cfg["id"] for cfg in asb.configs if cfg["name"] == name)
    row = {"mode": "draft", "state": "running", "environment_config_id": ident}
    monkeypatch.setattr(env.Environments, "records", lambda self, **options: {handle: row})
    ContainerLock.compute(compute_root(home, asb), ident).acquire(client="env", session=handle, worker=handle)
    for call in (slots.delete, slots.update):
        report, code = call(asb, home, [name], yes=True)
        assert code == 1 and handle in report["configurations"][0]["reason"], report
        assert "suggested_action" not in report
    # The setup of this one is unknown, so the option would change nothing either.
    report, _ = slots.update(asb, home, [f"{POOL} 5"], yes=True)
    assert "unknown" in report["configurations"][0]["reason"] and "suggested_action" not in report


@pytest.mark.parametrize("why", ["shown", "lease", "held", "build", "unknown setup"])
def test_the_word_of_the_user_never_beats_what_this_computer_sees(left_by_0_1_19, monkeypatch, why):
    home, asb = left_by_0_1_19
    name = f"{POOL} 2"
    cfg = next(cfg for cfg in asb.configs if cfg["name"] == name)
    ident = cfg["id"]
    if why == "shown":
        cfg["environment_id"] = "somebody"
    elif why == "lease":
        row = {"mode": "draft", "state": "running", "environment_config_id": ident}
        monkeypatch.setattr(env.Environments, "records", lambda self, **options: {"env-" + "a" * 32: row})
    elif why == "held":
        ContainerLock.compute(compute_root(home, asb), ident).acquire(client="env", session="other", worker="other")
    elif why == "build":
        pending = cloud._snapshot_pending(home, name)
        pending.parent.mkdir(parents=True, exist_ok=True)
        pending.write_text(json.dumps({"config": ident, "generation": "1"}))
    else:
        cfg["start_skill"] = "my own"
    report, code = slots.delete(asb, home, [name], yes=True, not_in_use=True)
    assert code == 1 and not asb.deleted, report
    assert report["configurations"][0]["reason"] != slots.NO_RECORD
    if why in ("shown", "held", "unknown setup"):
        report, _ = slots.update(asb, home, [name], yes=True, not_in_use=True)
        assert actions(report) == {name: "skip"} and not builds(asb), report


def test_a_configuration_made_here_has_a_record_until_it_is_deleted(tmp_path):
    asb = Listed()
    asb.asb_url, asb.deleted = "https://service.invalid/grpc", []

    def rest(verb, url, **kw):
        asb.configs = [cfg for cfg in asb.configs if not url.endswith(cfg["id"])]
        return httpx.Response(204, request=httpx.Request(verb, url))

    asb._client, asb._headers = SimpleNamespace(request=rest), lambda accept: ({}, "token")
    asb.auth = SimpleNamespace(codex_home=tmp_path, read=lambda **kw: SimpleNamespace(account_id="fixture"))
    assert cloud.cloudenv_command(asb, tmp_path, "pool", value=2)[1] == 0
    one, two = asb.configs
    record = cloud.made_here(asb, tmp_path, one["id"])
    assert record.exists() and cloud.made_here(asb, tmp_path, two["id"]).exists()
    assert slots.delete(asb, tmp_path, [one["name"]], yes=True)[0]["deleted"] == 1
    assert not record.exists() and [cfg["id"] for cfg in asb.configs] == [two["id"]]


@pytest.mark.parametrize("shown", ["environment_id", "threadId"])
def test_a_machine_that_the_service_shows_counts(pool, shown):
    home, asb = pool
    next(cfg for cfg in asb.configs if cfg["id"] == "asenvcfg_two")[shown] = "machine"
    assert slots.update(asb, home, [f"{POOL} 2"], yes=True)[0]["configurations"][0]["reason"] == "has a machine"
    assert slots.delete(asb, home, [f"{POOL} 2"], yes=True)[0]["configurations"][0]["reason"] == "has a machine"


@pytest.mark.parametrize("name", [cloud.CONFIG_NAME, "dot-bridge compute 2", "my own"])
def test_other_names_are_refused_before_any_request(pool, name):
    home, asb = pool
    with pytest.raises(ValidationError):
        slots.update(asb, home, [name])
    assert not asb.names()


def test_a_shared_configuration_is_not_found(pool):
    home, asb = pool
    with pytest.raises(cloud.CloudEnvConfigError, match="of yours is named"):
        slots.update(asb, home, [f"{POOL} 7"])


def test_an_unconfirmed_container_is_left_to_the_cleanup(pool):
    home, asb = pool
    asb.fail["CreateOnboardingDraft", "asenvcfg_two"] = KeyboardInterrupt()
    assert slots.update(asb, home, yes=True)[1] == 130
    report, code = slots.update(asb, home, [f"{POOL} 2"])
    assert code == 1 and "env gc" in report["configurations"][0]["reason"] and builds(asb) == 0


@pytest.mark.parametrize("step", ["ApproveConfigDraft", "ReadOnboardingDraft", "ReadEnvironmentOperation"])
def test_a_break_costs_one_build_and_the_next_call_goes_on(pool, step):
    home, asb = pool
    asb.fail[step, "asenvcfg_two"] = KeyboardInterrupt()
    report, code = slots.update(asb, home, yes=True)
    assert code == 130 and report["status"] == "stopped" and report["next_call"] == f"{slots.UPDATE} --yes"
    assert actions(report)[f"{POOL} 2"] == "stopped" and actions(report)[f"{POOL} 6"] == "not started"
    # The default configuration and the managed workers on it are not held up.
    assert cloud.resolve(asb, home, use_cache=False).name == cloud.CONFIG_NAME
    next(cfg for cfg in asb.configs if cfg["id"] == "asenvcfg_two").pop("draft", None)
    asb.gone = {f"env{n}" for n in range(1, asb.count + 1)}
    report, code = slots.update(asb, home, yes=True)
    assert code == 0, report
    assert report["updated"] == 2, report["configurations"]
    assert all(setups(asb)[f"{POOL} {n}"] for n in (2, 6))
    assert not list((home / ".dot_bridge").glob("cloud-snapshot.*"))


BUILDS = ["CreateOnboardingDraft", "ReadEnvironmentOperation"]


def stop_build(home, asb, step):
    """A build of "vm-pool 2" that ends at this step, and later its container too."""
    asb.fail[step, "asenvcfg_two"] = KeyboardInterrupt()
    assert slots.update(asb, home, [f"{POOL} 2"], yes=True)[1] == 130
    next(cfg for cfg in asb.configs if cfg["id"] == "asenvcfg_two").pop("draft", None)
    asb.gone = {f"env{n}" for n in range(1, asb.count + 1)}


def forget_start(home, asb):
    """The start whose answer was lost made nothing. The cleanup sees that after its waiting time."""
    manager = env.Environments(home, FakeBackend(), asb)
    for handle, row in manager.records().items():
        manager._store(handle, {**row, "create_at": 1.0, "created": 1.0})
    assert not manager.gc()["pending"]


@pytest.mark.parametrize("step", BUILDS)
def test_a_build_that_this_computer_began_is_finished_without_a_record(pool, step):
    """The setup is already written, so only the end of the build is missing."""
    home, asb = pool
    name = f"{POOL} 2"
    stop_build(home, asb, step)
    cloud.made_here(asb, home, "asenvcfg_two").unlink()
    if step == "CreateOnboardingDraft":
        row = slots.update(asb, home, [name], yes=True)[0]["configurations"][0]
        assert row["action"] == "skip" and "on this computer holds it" in row["reason"]
        forget_start(home, asb)
    report, code = slots.update(asb, home, [name], yes=True)
    assert code == 0 and report["updated"] == 1 and setups(asb)[name], report
    assert not cloud._snapshot_pending(home, name).exists()


def test_a_build_that_wrote_nothing_needs_the_record(pool):
    home, asb = pool
    stop_build(home, asb, "UpdateConfigDraft")
    cloud.made_here(asb, home, "asenvcfg_two").unlink()
    row = slots.update(asb, home, [f"{POOL} 2"], yes=True)[0]["configurations"][0]
    assert (row["action"], row["reason"]) == ("skip", slots.NO_RECORD)


@pytest.mark.parametrize("setup", ["older", "present"])
@pytest.mark.parametrize("recorded", [True, False], ids=["made here", "made elsewhere"])
@pytest.mark.parametrize("step", BUILDS)
def test_the_journal_of_an_earlier_configuration_says_nothing_about_the_next(pool, releases, step, recorded, setup):
    """The first one was deleted, and the next one has its name. Each update failed for ever, and so did a deletion."""
    home, asb = pool
    name = f"{POOL} 2"
    stop_build(home, asb, step)
    over = releases["older"] if setup == "older" else {}
    asb.configs = [cfg for cfg in asb.configs if cfg["id"] != "asenvcfg_two"] + [
        config(name, "later", version_revision=1, **over)
    ]
    record = cloud.made_here(asb, home, "asenvcfg_later")
    if recorded:
        record.touch()
    journal = cloud._snapshot_pending(home, name)
    before = len(asb.names())
    for options in ({"dry_run": True}, {"yes": True}):
        row = slots.update(asb, home, [name], **options)[0]["configurations"][0]
        if setup == "present":
            assert row["action"] == "current"
        else:  # Also without a record: the file stands in the way first, whatever the user says.
            assert row["action"] == "skip" and row["reason"].endswith(f"delete the file {journal}")
    assert set(asb.names()[before:]) <= {"ListConfigs", "ReadConfig", "ReadEnvironmentStatuses"}
    if recorded:
        assert slots.delete(asb, home, [name], dry_run=True)[1] == 0
        if setup == "older":  # The way out that the reason names.
            journal.unlink()
            report = slots.update(asb, home, [name], yes=True)[0]
            assert report["updated"] == 1, report


@pytest.mark.parametrize("fault", [AsbRpcError("broken", status_code=500), httpx.ConnectError("refused")])
def test_one_that_fails_each_time_keeps_no_other_from_its_update(pool, fault):
    home, asb = pool
    asb.fail["UpdateConfigDraft", "asenvcfg_two"] = fault
    report, code = slots.update(asb, home, yes=True)
    assert code == 1 and actions(report)[f"{POOL} 2"] == "failed" and actions(report)[f"{POOL} 6"] == "updated"
    assert report["status"] == "failed" and "configuration update" not in json.dumps(report)


def test_two_faults_in_a_row_end_the_run(make, releases):
    home, asb = make(*[config(f"{POOL} {n}", f"p{n}", **releases["older"]) for n in (2, 3, 4)])
    for n in (2, 3):
        asb.fail["UpdateConfigDraft", f"asenvcfg_p{n}"] = AsbRpcError("broken", status_code=500)
    report, code = slots.update(asb, home, yes=True)
    assert code == 1 and list(actions(report).values()) == ["failed", "failed", "not started"]


def test_a_draft_that_appears_meanwhile_is_left_alone(pool, monkeypatch):
    home, asb = pool
    listed = slots._owned

    def then_a_draft(service):
        out = listed(service)
        out = [dict(cfg) for cfg in out]
        next(cfg for cfg in asb.configs if cfg["id"] == "asenvcfg_two")["draft"] = {"id": "new"}
        return out

    monkeypatch.setattr(slots, "_owned", then_a_draft)
    report, code = slots.update(asb, home, [f"{POOL} 2"], yes=True)
    assert code == 1 and actions(report)[f"{POOL} 2"] == "skip" and "UpdateConfigDraft" not in asb.names()


def test_delete_asks_and_then_deletes(pool):
    home, asb = pool
    asked = []
    report, code = slots.delete(asb, home, [f"{POOL} 2"], ask=lambda text: asked.append(text) or False)
    assert code == 1 and report["status"] == "declined" and not asb.deleted
    report, code = slots.delete(asb, home, [f"{POOL} 2", f"{POOL} 6"], ask=lambda text: asked.append(text) or True)
    assert code == 0 and report["deleted"] == 2 and "cannot be restored" in asked[1] and f"'{POOL} 6'" in asked[1]
    assert "whether another computer runs a machine" in asked[1] and "no longer be used or stopped" in asked[1]
    assert asb.deleted == [("DELETE", f"/v1/environment-configs/asenvcfg_{one}") for one in ("two", "six")]


def test_one_that_is_taken_during_the_question_keeps_all(pool):
    home, asb = pool

    def ask(text):
        next(cfg for cfg in asb.configs if cfg["id"] == "asenvcfg_six")["draft"] = {"id": "new"}
        return True

    report, code = slots.delete(asb, home, [f"{POOL} 2", f"{POOL} 6"], ask=ask)
    assert code == 1 and not asb.deleted and report["deleted"] == 0 and report["detail"] == "Nothing was deleted."
    assert report["configurations"][1] == {"name": f"{POOL} 6", "action": "keep", "reason": "has a draft"}
    assert cloud.made_here(asb, home, "asenvcfg_two").exists()


def test_one_that_is_taken_while_another_goes_is_kept(pool):
    """A deletion can take a minute, and nothing keeps another computer or a fork away meanwhile."""
    home, asb = pool
    request = asb._client.request

    def delete(verb, url, **kw):
        reply = request(verb, url, **kw)
        next(cfg for cfg in asb.configs if cfg["id"] == "asenvcfg_six")["draft"] = {"id": "new"}
        return reply

    asb._client.request = delete
    report, code = slots.delete(asb, home, [f"{POOL} 2", f"{POOL} 6"], yes=True)
    assert code == 1 and [url.rsplit("_", 1)[1] for _, url in asb.deleted] == ["two"]
    assert report["status"] == "stopped" and report["deleted"] == 1 and "detail" not in report
    assert actions(report) == {f"{POOL} 2": "deleted", f"{POOL} 6": "keep"}


@pytest.mark.parametrize("options", [{"dry_run": True}, {}])
def test_nothing_is_deleted_without_a_yes(pool, options):
    home, asb = pool
    report, code = slots.delete(asb, home, [f"{POOL} 2"], **options)
    assert not asb.deleted and actions(report) == {f"{POOL} 2": "delete"}
    assert code == (0 if options else 11)
    assert options or report["next_call"] == f'dot_bridge configuration delete "{POOL} 2" --yes'


@pytest.mark.parametrize(
    "name, reason",
    [
        (f"{POOL} 3", "has a draft"),
        (f"{POOL} 7", "you own none with this name"),
        (f"{POOL} 9", "you own none with this name"),
        (f"{POOL} 4", "this profile selected it"),
        (f"{POOL} 5", "another profile on this computer holds it"),
        (f"{POOL} 6", "the lease env-"),
    ],
)
def test_one_that_must_stay_keeps_all(pool, name, reason):
    home, asb = pool
    cloud.write_selection(home, f"{POOL} 4")
    root = compute_root(home, asb)
    ContainerLock.compute(root, "asenvcfg_five").acquire(client="env", session="other", worker="other")
    manager = env.Environments(home, FakeBackend(), asb)
    row = dict(mode="draft", state="running", created=1.0, account=root.name, environment_config_id="asenvcfg_six")
    manager._store("env-" + "a" * 32, dict(row, owner=None))
    report, code = slots.delete(asb, home, [f"{POOL} 2", name], yes=True)
    assert code == 1 and report["status"] == "refused" and not asb.deleted
    (kept,) = [row for row in report["configurations"] if row["action"] == "keep"]
    assert kept["name"] == name and reason in kept["reason"]


def test_an_update_without_a_slot_for_its_image_does_not_say_skip(pool, monkeypatch):
    """Measured on 2026-12-26: "skip, updated 0", and the configuration had the new setup already."""
    home, asb = pool

    def written(asb, home, service, ident, name, *args):
        pending = cloud._snapshot_pending(home, name)
        cloud._bind_pending(pending, replace(cloud.build_spec(), name=name), ident)
        raise CloudEnvBusyError("The draft slot is occupied.", retry_after=120)

    monkeypatch.setattr(slots, "_update_one", written)
    report, code = slots.update(asb, home, [f"{POOL} 2"], yes=True, not_in_use=True)
    (row,) = report["configurations"]
    assert code == 1 and row["action"] == "unfinished" and report["updated"] == 0
    assert "new setup is written" in row["reason"] and "slot is occupied" in row["reason"]
    assert report["status"] == "failed" and f'"{POOL} 2"' in report["next_call"]


def test_the_default_needs_its_own_word(pool):
    home, asb = pool
    with pytest.raises(ValidationError, match="--default-configuration"):
        slots.delete(asb, home, [cloud.CONFIG_NAME], yes=True)
    with pytest.raises(ValidationError, match="no configuration of this program"):
        slots.delete(asb, home, ["private project"], default=True, yes=True)
    assert not asb.names()
    assert slots.delete(asb, home, [cloud.CONFIG_NAME], default=True, yes=True)[0]["deleted"] == 1


def test_the_default_of_compute_can_go_with_the_same_word(make, releases):
    """It could never be deleted: its use as a default was named as the reason, and no option helped."""
    name = cloud.COMPUTE_CONFIG_NAME
    home, asb = make(config(name, "compute", **releases["older"]))
    with pytest.raises(ValidationError, match="default compute configuration. Add --default-configuration"):
        slots.delete(asb, home, [name], yes=True)
    report, code = slots.delete(asb, home, [name], default=True)
    assert code == 11 and "--default-configuration" in report["next_call"] and not asb.deleted
    assert slots.delete(asb, home, [name], default=True, yes=True)[0]["deleted"] == 1


def test_the_offline_default_needs_the_same_word(make):
    name = cloud.OFFLINE_CONFIG_NAME
    home, asb = make(config(name, "offline", network_policy={"disabled": {}}))
    with pytest.raises(ValidationError, match="default offline worker configuration. Add --default-configuration"):
        slots.delete(asb, home, [name], yes=True)
    report, code = slots.delete(asb, home, [name], default=True)
    assert code == 11 and "--default-configuration" in report["next_call"] and not asb.deleted
    assert slots.delete(asb, home, [name], default=True, yes=True)[0]["deleted"] == 1


def test_a_name_alone_is_no_proof_that_it_is_ours(pool):
    """vm-pool 5 has a setup that no release made. Only a person who reads that can delete it."""
    home, asb = pool
    for options in ({"yes": True}, {}):
        report, code = slots.delete(asb, home, [f"{POOL} 2", f"{POOL} 5"], **options)
        assert code == 1 and "setup is unknown" in report["configurations"][1]["reason"] and not asb.deleted
    asked = []
    report, code = slots.delete(asb, home, [f"{POOL} 5"], ask=lambda text: asked.append(text) or True)
    assert code == 0 and report["deleted"] == 1 and f"The setup of '{POOL} 5' is unknown" in asked[0]


@pytest.mark.parametrize("yes", [True, False])
@pytest.mark.parametrize("ident, before", [("two", "a known setup"), ("five", "an unknown one")])
def test_a_setup_that_somebody_edits_after_the_decision_stays(pool, monkeypatch, yes, ident, before):
    """Another person or computer works on it at the service, under the same name."""
    home, asb = pool
    if yes and before == "an unknown one":
        return  # Refused before, see above.
    mutex = slots.draft_mutex

    def edited(root):
        work = {"start_skill": "the work of today"}
        asb.configs = [cfg | work if cfg["id"] == f"asenvcfg_{ident}" else cfg for cfg in asb.configs]
        return mutex(root)

    monkeypatch.setattr(slots, "draft_mutex", edited)
    name = f"{POOL} {2 if ident == 'two' else 5}"
    report, code = slots.delete(asb, home, [name], yes=yes, ask=None if yes else lambda text: True)
    assert code == 1 and report["status"] == "refused" and not asb.deleted and report["deleted"] == 0
    assert "changed after the decision" in report["configurations"][0]["reason"]


@pytest.mark.parametrize("name, ident", [(f"{POOL} 2", "asenvcfg_two"), ("dot-bridge compute 2", "asenvcfg_compute2")])
@pytest.mark.parametrize("binding, code", [("target", 1), (None, 1), ("asenvcfg_main", 0)])
def test_a_managed_container_keeps_the_configuration_that_it_runs_on(pool, name, ident, binding, code):
    runs_on = ident if binding == "target" else binding
    home, asb = pool
    ContainerLock.compute(compute_root(home, asb)).acquire(client="one", session="s" * 32, worker="w" * 64)
    if runs_on:
        row = {"confirmed": {"environment_config": {"config": slots.short_hash(runs_on)}}}
        slots.WorkerRegistry(home / ".dot_bridge/workers").update("w" * 64, lambda old: row)
    report, found = slots.delete(asb, home, [name], yes=True)
    assert found == code and len(asb.deleted) == 1 - code
    assert not code or "managed container" in report["configurations"][0]["reason"]


def test_a_fault_after_the_first_deletion_keeps_the_report(pool):
    home, asb = pool
    asb.answers = [204, 500]
    report, code = slots.delete(asb, home, [f"{POOL} 2", f"{POOL} 6"], yes=True)
    assert code == 1 and report["deleted"] == 1 and actions(report) == {f"{POOL} 2": "deleted", f"{POOL} 6": "failed"}


@pytest.mark.parametrize(
    "answers, gone", [(["gone"], True), ([404], False), (["lost"], True), (["silent"], False), ([500], False)]
)
def test_a_delete_is_believed_only_with_proof(pool, answers, gone):
    home, asb = pool
    asb.answers = answers
    if gone:
        assert slots.delete(asb, home, [f"{POOL} 2"], yes=True)[0]["deleted"] == 1
    else:
        with pytest.raises(AsbRpcError):
            slots.delete(asb, home, [f"{POOL} 2"], yes=True)
        assert f"{POOL} 2" in setups(asb)


def test_the_command_line_reaches_both(tmp_path, capsys, monkeypatch, services):
    seen = {}
    monkeypatch.setattr(slots, "update", lambda asb, home, names, **kw: (seen.update(kw, names=names) or {}, 0))
    monkeypatch.setattr(slots, "delete", lambda asb, home, names, **kw: (seen.update(kw, names=names) or {}, 0))
    assert invoke(tmp_path, capsys, "configuration", "pool", "update", "--yes", "--dry-run")[0] == 0
    assert seen["yes"] and seen["dry_run"] and seen["names"] == [] and seen["timeout_s"] == 1800
    assert not seen["not_in_use"]
    assert invoke(tmp_path, capsys, "configuration", "pool", "update", f"{POOL} 2", "--not-in-use")[0] == 0
    assert seen["not_in_use"] and seen["names"] == [f"{POOL} 2"]
    assert invoke(tmp_path, capsys, "configuration", "delete", f"{POOL} 2", "--yes")[0] == 0
    assert seen["names"] == [f"{POOL} 2"] and seen["yes"] and not seen["default"] and not seen["not_in_use"]
    assert (
        invoke(tmp_path, capsys, "configuration", "delete", f"{POOL} 2", "--not-in-use")[0] == 0 and seen["not_in_use"]
    )


# --- a draft on a named configuration, and the end of a lease ---


@pytest.fixture
def leased(tmp_path):
    asb = Listed(config(f"{POOL} 2", "two"), config(f"{POOL} 3", "three"))
    manager = env.Environments(tmp_path, FakeBackend(), asb)
    return manager, manager.start(draft=True, config_name=f"{POOL} 3")


def test_the_lease_names_its_configuration(leased):
    manager, started = leased
    worker = started["worker"]
    assert started["configuration"]["name"] == f"{POOL} 3"
    assert manager.records()[worker]["environment_config_id"] == "asenvcfg_three"
    target = env.open_target(manager.home, manager.backend, manager.asb, worker=worker)
    assert target.status()["target"]["configuration"] == f"{POOL} 3"


@pytest.mark.parametrize("then", ["gc", "gateway"])
def test_a_stop_during_a_probe_is_never_lost(leased, monkeypatch, then):
    """The gateway probes each lease under its lock. A stop in that moment said cleanup_pending and stored nothing."""
    manager, started = leased
    worker = started["worker"]
    monkeypatch.setattr(env, "STOP_WAIT_S", {"stop": 0.05, "close": 0.05})
    other = env.Environments(manager.home, manager.backend, manager.asb)
    with other._operation(worker):
        with pytest.raises(BridgeError) as error:
            manager.stop(worker)
        assert error.value.code == "cleanup_pending" and "The stop is stored" in str(error.value)
    with pytest.raises(BridgeError, match="not running"):
        manager.target(worker)
    if then == "gc":
        assert manager.gc()["released"] == [worker]
    else:
        assert other._recheck("lease", worker, other.records()[worker])
    assert worker not in manager.records() and not list(manager.path.parent.glob("*.stop"))


def test_a_stop_during_the_start_ends_the_lease(tmp_path, monkeypatch):
    asb = Listed(config(f"{POOL} 2", "two"))
    manager, other = (env.Environments(tmp_path, FakeBackend(), asb) for _ in range(2))
    monkeypatch.setattr(env, "STOP_WAIT_S", {"stop": 0.05, "close": 0.05})
    wait = env.Environments._wait

    def stopped(self, *args, **kw):
        (worker,) = other.records()
        with pytest.raises(BridgeError, match="The stop is stored"):
            other.stop(worker)
        return wait(self, *args, **kw)

    monkeypatch.setattr(env.Environments, "_wait", stopped)
    with pytest.raises(BridgeError, match="stopped by env stop"):
        manager.start(draft=True)
    assert not manager.records() and not list(manager.path.parent.glob("*.stop")) and asb.stopped


def test_a_stop_waits_for_a_probe(leased):
    import threading

    manager, started = leased
    held, done = threading.Event(), threading.Event()

    def probe():
        with env.Environments(manager.home, manager.backend, manager.asb)._operation(started["worker"]):
            held.set()
            done.wait(1)

    thread = threading.Thread(target=probe)
    thread.start()
    assert held.wait(5)
    assert manager.stop(started["worker"])["phase"] == "deleted"
    thread.join()


def test_a_stranger_cannot_store_a_stop(leased, monkeypatch):
    manager, started = leased
    monkeypatch.setattr(env, "STOP_WAIT_S", {"stop": 0.05, "close": 0.05})
    other = env.Environments(manager.home, manager.backend, manager.asb)
    with other._operation(started["worker"]), pytest.raises(BridgeError):
        manager.stop(started["worker"], owner="somebody else")
    assert manager.gc()["active"] == [started["worker"]]


# --- a machine at work is no cleanup ---


@pytest.mark.parametrize("fault", ["busy", "no answer"])
@pytest.mark.parametrize("automatic", [True, False], ids=["doctor", "gc"])
def test_a_machine_at_work_is_never_a_cleanup(leased, monkeypatch, fault, automatic):
    """The doctor sent people to `env gc` while another process worked on the machine."""
    manager, started = leased
    worker = started["worker"]
    other = env.Environments(manager.home, manager.backend, manager.asb)
    if fault == "busy":
        with other._operation(worker):
            report = manager.gc(automatic=automatic)
    else:
        row = dict(manager.records()[worker], guarded=False)
        manager._store(worker, row)
        monkeypatch.setattr(manager, "_leaving", lambda *a: (_ for _ in ()).throw(BridgeError("no answer")))
        report = manager.gc(automatic=automatic)
    assert report["active"] == [worker] and report["pending"] == [] and "status" not in report
    assert "env gc" not in json.dumps(report)


def test_a_start_in_another_process_is_no_cleanup_but_a_killed_one_is(leased):
    manager, started = leased
    worker = started["worker"]
    path = manager.path
    rows = json.loads(path.read_text(encoding="utf8"))
    rows[worker]["state"] = "starting"
    path.write_text(json.dumps(rows), encoding="utf8")
    offline = SimpleNamespace(local_only=True)
    with env.Environments(manager.home, manager.backend, manager.asb)._operation(worker):
        assert manager.gc()["active"] == [worker]
        report = env.doctor_cleanup(manager.home, offline)
        assert report["active"] == [worker] and not report["pending"]
    assert env.doctor_cleanup(manager.home, offline)["pending"] == [worker]
    assert manager.gc()["released"] == [worker]


def test_a_stored_stop_stays_a_cleanup(leased, monkeypatch):
    manager, started = leased
    worker = started["worker"]
    monkeypatch.setattr(env, "STOP_WAIT_S", {"stop": 0.05, "close": 0.05})
    other = env.Environments(manager.home, manager.backend, manager.asb)
    with other._operation(worker):
        with pytest.raises(BridgeError):
            manager.stop(worker)
        report = manager.gc()
    assert report["pending"] == [worker] and not report["active"]


# --- a configuration that somebody deleted under a draft ---


def test_a_draft_ends_with_its_machine_if_its_configuration_was_deleted(leased, monkeypatch):
    manager, started = leased
    worker, asb = started["worker"], manager.asb
    answer, gone = asb.unary, AsbRpcError("environment config not found", rpc_code="5", status_code=404)

    def deleted(method, request=None, **kw):
        if method.split("/")[-1] in ("ReadConfig", "ReadOnboardingDraft", "DiscardOnboardingDraft"):
            raise gone
        return answer(method, request, **kw)

    monkeypatch.setattr(asb, "unary", deleted)
    with pytest.raises(BridgeError, match="Its configuration was deleted") as error:
        manager.stop(worker)
    assert error.value.details["cleanup"]["next_call"] is None
    # The machine ends with its grant. Until then the lease stays on record, and then it is settled.
    assert manager.records()[worker]["state"] == "cleanup_pending"
    asb.stopped.add("machine1")
    assert manager.gc()["released"] == [worker] and worker not in manager.records()


def test_an_old_copy_never_makes_an_ending_lease_run_again(leased):
    manager, started = leased
    worker = started["worker"]
    before = dict(manager.records()[worker])
    manager._store(worker, {**before, "state": "cleanup_pending"})
    manager._store(worker, dict(before))
    assert manager.records()[worker]["state"] == "cleanup_pending"


def test_delete_compute_template_after_its_machine_finished(pool, capsys, monkeypatch):
    from dot_bridge import cli

    home, asb = pool
    cfg = next(cfg for cfg in asb.configs if cfg["name"] == "dot-bridge compute 2")
    worker = "env-" + "a" * 32
    slot = ContainerLock.compute(compute_root(home, asb), cfg["id"])
    slot.acquire(client="env", session=worker, worker=worker)
    assert slot.release(session=worker, worker=worker, stopped=True) == "released"
    manager = env.Environments(home, None, asb)
    manager.path.parent.mkdir(parents=True, exist_ok=True)
    manager.path.write_text(
        json.dumps(
            {
                worker: dict(
                    mode="draft", state="unverified_stopped", environment_config_id=cfg["id"], reservation_released=True
                )
            }
        )
    )
    monkeypatch.setattr(cli, "AsbClient", lambda *args, **kwargs: nullcontext(asb))
    code, report = invoke(home, capsys, "configuration", "delete", cfg["name"], "--yes")
    assert code == 0 and report["deleted"] == 1, report
    assert asb.names() == ["ListConfigs", "ReadConfig", "ReadConfig"]
    assert asb.deleted == [("DELETE", "/v1/environment-configs/" + cfg["id"])]


def test_fork_cannot_claim_during_delete(pool):
    home, asb = pool
    request = asb._client.request

    def deleting(*args, **kwargs):
        fork = ContainerLock.compute(compute_root(home, asb))
        with pytest.raises(CloudEnvBusyError):
            fork.acquire(client="env", session="s", worker="w", timeout=0)
        return request(*args, **kwargs)

    asb._client.request = deleting
    assert slots.delete(asb, home, [f"{POOL} 2"], yes=True)[1] == 0


def test_delete_forgets_only_the_deleted_publication(pool):
    home, asb = pool
    path = home / ".dot_bridge/cloud-readiness.json"
    publications = {cfg["id"]: {"name": cfg["name"]} for cfg in asb.configs}
    record = {"account": compute_root(home, asb).name, "publications": publications, "managed": True}
    path.write_text(json.dumps(record))
    assert slots.delete(asb, home, ["dot-bridge compute 2"], yes=True)[1] == 0
    del publications["asenvcfg_compute2"]
    assert json.loads(path.read_text()) == record


def test_delete_rechecks_managed_container(pool, monkeypatch):
    from test_reservation_recovery import registered

    home, asb = pool
    slot, held, _ = registered(home, asb)
    monkeypatch.setattr(env.EnvService, "status", lambda *a, **kw: {"phase": "deleted"})
    assert slots.delete(asb, home, [f"{POOL} 2"], yes=True)[1] == 0
    assert not slot.holder()


# A reservation that its own worker cannot end any more ---

HELD = dict(session="v2-" + "5" * 48, worker="c" * 64)


@pytest.fixture
def stranded(pool, tmp_path, monkeypatch):
    """A worker of another profile holds the container of this account since a week, and its profile has another
    sign-in now. `answer` is what the service says about the container."""
    home, asb = pool
    other = tmp_path / "other"
    root = compute_root(home, asb)
    slot = ContainerLock.compute(root)
    slot.clock = lambda: time.time() - 7 * 86400
    slot.acquire(client="managed", **HELD)
    for cfg in asb.configs:
        if (record := cloud.made_here(asb, home, cfg["id"])).exists():
            os.utime(record, (time.time() - 30 * 86400,) * 2)
    row = dict(status="idle", compute_owner=HELD["session"], compute_account=root.name, stop_environment_id="env-gone")
    f = SimpleNamespace(home=home, asb=asb, other=other, root=root, slot=slot, row=row, asked=[])
    f.answer = AsbRpcError("environment not found", rpc_code="5", status_code=404)
    f.store = lambda: slots.WorkerRegistry(other / ".dot_bridge/workers").update(HELD["worker"], lambda old: f.row)
    f.store()
    monkeypatch.setattr("dot_bridge.slot_holders._profiles", lambda: {home: "mine", other: "second"})
    unary = asb.unary

    def asks(method, request=None, **options):
        if not method.endswith("/ReadEnvironmentSpec"):
            return unary(method, request, **options)
        f.asked.append(request)
        if isinstance(f.answer, Exception):
            raise f.answer
        return f.answer

    asb.unary = asks
    f.delete = lambda **options: slots.delete(asb, home, [f"{POOL} 2"], **{"yes": True, **options})
    return f


DELETED = {"spec": {"environment_id": "env-gone", "phase": "PHASE_DELETED"}}


@pytest.mark.parametrize("answer", ["not found", DELETED])
def test_another_profiles_deleted_worker_is_recovered(stranded, answer):
    f = stranded
    if answer != "not found":
        f.answer = answer
    report, code = f.delete()
    assert code == 0 and report["deleted"] == 1 and f.slot.holder() is None
    assert f.asked == [{"environment_id": "env-gone"}]


LOST = AsbRpcError("no answer", method="ReadEnvironmentSpec")
REFUSED = AsbRpcError("not yours", rpc_code="7", status_code=403)
RUNNING = {"spec": {"environment_id": "env-gone", "phase": "PHASE_RUNNING"}}
ANOTHER = {"spec": {"environment_id": "env-else", "phase": "PHASE_DELETED"}}


@pytest.mark.parametrize("answer", [LOST, REFUSED, RUNNING, ANOTHER, {"spec": {}}, {}, None, httpx.ReadError("lost")])
def test_any_other_answer_keeps_the_reservation_and_names_its_holder(stranded, answer):
    f = stranded
    f.answer = answer
    report, code = f.delete()
    reason = report["configurations"][0]["reason"]
    assert code == 1 and f.slot.holder() and not f.asb.deleted and len(f.asked) == 1 and "released" not in report
    assert HELD["worker"][:12] in reason


@pytest.mark.parametrize("answer, code", [("not found", 1), (DELETED, 0)])
def test_not_found_is_no_proof_while_another_member_shares_the_reservation(stranded, answer, code):
    """The service can hide the container of another member behind "not found"."""
    f = stranded
    (f.root.parent / "members" / ("a" * 64) / f.root.name).mkdir(parents=True)
    if answer != "not found":
        f.answer = answer
    assert f.delete()[1] == code and bool(f.slot.holder()) == bool(code)


def test_a_reservation_that_changes_during_the_question_stays(stranded, monkeypatch):
    f = stranded
    gone = slots._container_gone

    def changed(*args):
        f.row = {**f.row, "stop_environment_id": "env-next"}
        f.store()
        return gone(*args)

    monkeypatch.setattr(slots, "_container_gone", changed)
    assert f.delete()[1] == 1 and f.slot.holder()


@pytest.mark.parametrize("after", [-60, 60, 3660])
def test_the_time_of_a_configuration_proves_nothing_about_its_use(stranded, after):
    """A start makes the configuration of its container after it took the reservation, and nobody measured how long
    after. So no time frees it. `compute reservations` names the way out."""
    f = stranded
    f.answer = RUNNING
    taken = f.slot.holder()["since"]
    os.utime(cloud.made_here(f.asb, f.home, "asenvcfg_two"), (taken + after,) * 2)
    f.slot.release(**HELD, stopped=False)  # The time of this change is not the start.
    report, found = f.delete()
    assert found == 1 and f.slot.holder() and not f.asb.deleted and "compute" in str(report)
