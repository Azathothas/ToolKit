# SPDX-License-Identifier: 0BSD
"""A busy draft slot says what to wait for or stop, then which free bridge configurations it cannot use and why."""

import re

import pytest
from test_config_listing import FOREIGN, config
from test_config_listing import isolate as isolate
from test_w3_c import Compute, FakeBackend

from dot_bridge import cloud_worker_env as cloud
from dot_bridge import env_access as env
from dot_bridge.container_lock import ContainerLock, compute_root
from dot_bridge.errors import CloudEnvBusyError, ValidationError

POOL_ADD = "dot_bridge cloudenv pool add 1"


@pytest.fixture(autouse=True)
def made_here(request, monkeypatch):
    """This profile made every configuration of these tests. Those about the others of an account use the record."""
    if "record" not in request.fixturenames:
        monkeypatch.setattr(cloud, "own_pool", lambda home, account: None)


@pytest.fixture
def record():
    """The real record of what this profile made."""


class Listed(Compute):
    """The service: it lists its configurations and creates new ones ready for use."""

    def __init__(self, *configs):
        super().__init__()
        self.configs = list(configs)
        self.drafts = 0

    def unary(self, method, request=None, **opts):
        name = method.split("/")[-1]
        if name == "ListConfigs":
            self.unary_calls.append((name, request))
            return {"data": {"values": list(self.configs)}}
        if name == "CreateConfig":
            cfg = config(request["name"], f"made{len(self.configs)}")
            self.configs.append(cfg)
            return {"config": cfg}
        if name == "ReadConfig":
            return {"config": next(c for c in self.configs if c["id"] == request["environment_config_id"])}
        if name == "CreateOnboardingDraft":
            self.drafts += 1
            return dict(draftId=f"draft{self.drafts}", environmentId=f"machine{self.drafts}")
        if name == "DiscardOnboardingDraft":
            self.stopped.add(request["draft_id"].replace("draft", "machine"))
            return {}
        return super().unary(method, request, **opts)


def refused(manager, **kw):
    """The text of one refused draft start. It reads the listing once and leaves no new lease."""
    leases = manager.records()
    manager.asb.unary_calls.clear()
    with pytest.raises(CloudEnvBusyError) as err:
        manager.start(draft=True, **kw)
    assert [name for name, _ in manager.asb.unary_calls].count("ListConfigs") == 1
    assert manager.records().keys() == leases.keys()
    assert f"Retry in {int(err.value.retry_after)} s" in str(err.value)
    return str(err.value)


def busy(home, *configs, usable="vm-pool 2", **kw):
    """A lease holds the one configuration that this version can use."""
    manager = env.Environments(home, FakeBackend(), Listed(config(usable, "usable"), *configs))
    return manager, manager.start(draft=True, **kw)["worker"]


def test_normal_step_comes_first(tmp_path):
    manager, lease = busy(tmp_path, config("dot-bridge compute", "compute1", install_script="other"))
    text = refused(manager)
    assert text.startswith("No free compute slot. Busy: 'vm-pool 2' ")
    assert text.index(f"dot_bridge env stop --worker {lease}") < text.index("Retry in") < text.index("'dot-bridge comp")


def test_free_configurations_have_a_name_and_a_reason(tmp_path):
    manager, _ = busy(
        tmp_path,
        config("dot-bridge compute 3", "compute3"),
        config("vm-pool 3", "pool3", start_skill="old"),
        config("vm-pool 4", "pool4", status="building"),
        config("vm-pool 5", "pool5", share_settings="public"),
        # Not free, or not a configuration of the bridge.
        config("dot-bridge compute 5", "compute5", draft={"id": "edit"}),
        config("odd", "odd", install_script="mine"),
        config("private project", "project", secrets={"values": ["one"]}),
        config(cloud.OFFLINE_CONFIG_NAME, "offline", network_policy={"disabled": {}}),
        FOREIGN,
    )
    text = refused(manager)
    free = text.split("Free, but not usable for a draft: ")[1]
    assert [(m[1], m[2]) for m in re.finditer(r"'([^']+)' \(([^)]+)\)", free)] == [
        ("dot-bridge compute 3", "only for compute up"),
        ("vm-pool 3", "another setup"),
        ("vm-pool 4", "not ready"),
        ("vm-pool 5", "changed access, network or secret settings"),
    ]
    assert "odd" not in text and "project" not in text and "compute 5" not in text and "offline" not in text


def test_the_advice_ends_after_it_was_followed(tmp_path):
    """Refusal, advice, refusal: a reader that always follows the text creates one configuration, not one per try."""
    manager, first = busy(tmp_path, config("dot-bridge compute", "compute1"), usable=cloud.CONFIG_NAME)
    before = refused(manager)
    advice = before[before.index("Free, but") :]
    assert advice.index("'dot-bridge compute'") < advice.index(POOL_ADD)
    assert before.endswith("That configuration is permanent. This program cannot delete it.")
    for _ in range(4):
        text = refused(manager)
        if POOL_ADD in text:
            cloud.cloudenv_command(manager.asb, tmp_path, "pool", value=1)
            second = manager.start(draft=True)["worker"]
    assert text != before and POOL_ADD not in text and "permanent" not in text
    assert first in text and second in text and "'dot-bridge vm-pool 2'" in text and "'dot-bridge compute'" in text
    assert len(manager.asb.configs) == 3


def test_a_configuration_that_is_still_building_ends_the_advice_too(tmp_path):
    building = config("dot-bridge vm-pool 2", "pool2", status="building")
    manager, _ = busy(tmp_path, building, usable=cloud.CONFIG_NAME)
    text = refused(manager)
    assert "'dot-bridge vm-pool 2' (not ready)" in text and POOL_ADD not in text


@pytest.fixture
def old(monkeypatch):
    """The default configuration with the setup of a published release."""
    cfg = config(cloud.CONFIG_NAME, "main", start_skill="old")
    monkeypatch.setitem(cloud.RELEASE_FINGERPRINTS, "test", cloud.config_view(cfg)["fingerprint"])
    return cfg


def test_update_makes_exactly_that_configuration_usable(tmp_path, old):
    manager, _ = busy(tmp_path, old)
    text = refused(manager)
    assert f"'{cloud.CONFIG_NAME}' (setup of an older release, run dot_bridge cloudenv update)" in text
    old.update(config(cloud.CONFIG_NAME, "main"))
    lease = manager.start(draft=True)["worker"]
    after = refused(manager)
    assert "cloudenv update" not in after and lease in after


def test_update_needs_a_unique_name(tmp_path, old):
    manager, _ = busy(tmp_path, old, config(cloud.CONFIG_NAME, "twin", start_skill="old"))
    text = refused(manager)
    assert "cloudenv update" not in text and text.count(f"'{cloud.CONFIG_NAME}' (another setup)") == 2


def test_update_never_replaces_custom_content(tmp_path):
    manager, _ = busy(tmp_path, config(cloud.CONFIG_NAME, "main", start_skill="my own"))
    text = refused(manager)
    assert "cloudenv update" not in text and f"'{cloud.CONFIG_NAME}' (another setup)" in text


def test_unfinished_snapshot_names_its_command(tmp_path):
    manager, _ = busy(tmp_path, config(cloud.CONFIG_NAME, "main"))
    manager.stop(next(iter(manager.records())))
    marker = cloud._snapshot_pending(tmp_path)
    marker.parent.mkdir(exist_ok=True)
    marker.touch()
    manager.start(draft=True)
    text = refused(manager)
    assert f"'{cloud.CONFIG_NAME}' (unfinished snapshot, run dot_bridge cloudenv update)" in text


@pytest.mark.parametrize(
    "journal, command",
    [
        ('{"generation":"x","worker":["a"]}', "verify"),
        ('{"generation":"x"}', "verify"),
        ("[1]", "verify"),
        ("", "update"),
    ],
)
def test_a_damaged_snapshot_journal_keeps_the_refusal(tmp_path, journal, command):
    marker = cloud._snapshot_pending(tmp_path)
    marker.parent.mkdir(parents=True)
    marker.write_text(journal)
    manager, _ = busy(tmp_path, config(cloud.CONFIG_NAME, "main"))
    assert f"(unfinished snapshot, run dot_bridge cloudenv {command})" in refused(manager)


def test_the_command_for_a_damaged_snapshot_journal_answers(tmp_path):
    marker = cloud._snapshot_pending(tmp_path)
    marker.parent.mkdir(parents=True)
    marker.write_text('{"generation":"x","worker":["a"]}')
    report, code = cloud.cloudenv_command(Listed(config(cloud.CONFIG_NAME, "main")), tmp_path, "verify")
    assert code and report["status"] == "publication_pending" and "cloud support" in report["action"]


def test_stopping_is_offered_only_with_a_named_lease(tmp_path):
    asb = Listed(config("vm-pool 2", "usable"))
    slot = ContainerLock.compute(compute_root(tmp_path, asb), "asenvcfg_usable")
    slot.acquire(client="env", session="other", worker="other")
    text = refused(env.Environments(tmp_path, FakeBackend(), asb))
    assert text == "No free compute slot. Busy: 'vm-pool 2' (until another profile releases it). Retry in 120 s."
    # A snapshot build passes no configurations.
    assert cloud.draft_refusal((), tmp_path, 120, lambda config: None) == "No free compute slot. Retry in 120 s."


def test_held_configurations_are_not_called_free(tmp_path):
    manager, _ = busy(tmp_path, *(config(f"dot-bridge compute {n}", f"compute{n}") for n in (2, 3, 4)))
    root = compute_root(tmp_path, manager.asb)
    ContainerLock.compute(root, "asenvcfg_compute2").acquire(client="env", session="other", worker="other")
    for n in (3, 4):
        ContainerLock.compute(root, f"asenvcfg_compute{n}").dir.mkdir(parents=True)
    ContainerLock.compute(root, "asenvcfg_compute3").note_refused(300)
    ContainerLock.compute(root, "asenvcfg_compute4").path.write_text("not json")
    assert "Free, but" not in refused(manager)


def test_a_lease_record_alone_holds_its_configuration(tmp_path):
    """A record can outlive its reservation file. The machine can still run."""
    manager, lease = busy(tmp_path, config("dot-bridge compute 2", "compute2"))
    rows = manager.records()
    rows["env-" + "f" * 32] = dict(rows[lease], environment_config_id="asenvcfg_compute2")
    manager._save(rows)
    assert "compute 2" not in refused(manager)


def test_busy_reasons(tmp_path):
    """Each usable configuration says until when it is busy."""
    names = {n: f"vm-pool {n}" for n in range(3, 7)}
    manager, _ = busy(tmp_path, *(config(name, f"pool{n}") for n, name in names.items()))
    root = compute_root(tmp_path, manager.asb)
    ContainerLock.compute(root, "asenvcfg_pool3").acquire(client="env", session="other", worker="other")
    ContainerLock.compute(root, "asenvcfg_pool4").dir.mkdir(parents=True)
    ContainerLock.compute(root, "asenvcfg_pool4").note_refused(300)
    manager.asb.configs[3]["draft"] = {"id": "edit"}
    rows = manager.records()
    rows["env-" + "e" * 32] = dict(
        next(iter(rows.values())), environment_config_id="asenvcfg_pool6", state="cleanup_pending"
    )
    manager._save(rows)
    text = refused(manager)
    assert "'vm-pool 3' (until another profile releases it)" in text
    assert re.search(r"'vm-pool 4' \(cooling down for (300|299) s\)", text)
    assert "'vm-pool 5' (until its open draft ends)" in text
    assert "'vm-pool 6' (until the cleanup of a stopped lease ends, run dot_bridge env gc)" in text
    assert "Free, but" not in text and POOL_ADD not in text


@pytest.mark.parametrize("caller", ["owner", "someone else", None])
def test_only_the_owner_gets_the_way_to_stop_a_lease(tmp_path, caller):
    manager, lease = busy(tmp_path, owner="owner")
    text = refused(env.Environments(tmp_path, FakeBackend(), manager.asb), owner=caller)
    if caller == "owner":
        assert f"env_stop with worker={lease}" in text
    elif caller:
        assert lease not in text and "until another session stops its lease" in text
    else:
        assert "until the MCP session that owns its lease stops it" in text
        assert f"after that session exited, run dot_bridge env stop --recover --worker {lease}" in text
    assert ("dot_bridge env stop" in text) is (caller is None)
    assert ("or stop a lease named here" in text) is (lease in text)


def test_a_strange_row_never_replaces_the_refusal(tmp_path):
    manager, _ = busy(
        tmp_path,
        config("dot-bridge compute", "compute1", install_script="\ud800"),
        config("dot-bridge compute 2", "compute2", is_owner=False, install_script="\ud800"),
        config("dot-bridge compute 3", "bad id"),
        config(None, "nameless"),
        config("dot-bridge compute 4", "compute4"),
    )
    text = refused(manager)
    assert "'dot-bridge compute 4'" in text and text.count("'dot-bridge compute") == 1


def test_a_released_setup_that_still_serves_needs_no_update(tmp_path, monkeypatch, old):
    monkeypatch.setattr(cloud, "RELEASE_WORKER", cloud.config_view(old)["fingerprint"])
    manager = env.Environments(tmp_path, FakeBackend(), Listed(old))
    lease = manager.start(draft=True)["worker"]
    text = refused(manager)
    assert f"Busy: '{cloud.CONFIG_NAME}' (until its lease ends, run dot_bridge env stop --worker {lease})" in text
    assert "cloudenv update" not in text


def test_compute_up_needs_no_listing_of_all_configurations(tmp_path, monkeypatch):
    class Claimed(Exception):
        pass

    def claim(self, pool, worker, row, root, candidates, configs=(), own=None):
        raise Claimed(candidates, configs)

    monkeypatch.setattr(cloud.ConfigService, "list", lambda *a, **k: pytest.fail("listed"))
    monkeypatch.setattr(env.Environments, "_claim", claim)
    manager = env.Environments(tmp_path, FakeBackend(), Listed())
    row = dict(mode="draft", compute={"publication": {"config": "asenvcfg_compute1"}})
    with pytest.raises(Claimed) as claimed:
        manager._launch(None, "env-" + "a" * 32, row, compute_root(tmp_path, manager.asb), None)
    assert claimed.value.args == (["asenvcfg_compute1"], [])


# --- numbered configurations of other people on the same account --------------------------------------------------

THEIRS = "dot-bridge vm-pool 2"


@pytest.mark.usefixtures("record")
def test_a_draft_never_takes_a_configuration_that_this_profile_did_not_make(tmp_path):
    """Two of these belong to machines of other people. The base took one as soon as the own one was busy."""
    theirs = config(THEIRS, "theirs"), config("vm-pool 3", "theirs3")
    manager = env.Environments(tmp_path, FakeBackend(), Listed(config(cloud.CONFIG_NAME, "main"), *theirs))
    manager.start(draft=True)
    text = refused(manager)
    assert f"'{THEIRS}' (not made by this profile, so only env start --draft --config-name takes it)" in text
    assert POOL_ADD in text  # Nothing of our own is numbered yet.
    manager.asb.configs[0]["draft"] = {"id": "somebody"}
    with pytest.raises(CloudEnvBusyError, match=f"Free, but not made by this profile: '{THEIRS}', 'vm-pool 3'."):
        manager.start(draft=True)
    assert manager.asb.drafts == 1


@pytest.mark.usefixtures("record")
def test_only_foreign_configurations_are_no_configuration(tmp_path):
    manager = env.Environments(tmp_path, FakeBackend(), Listed(config(THEIRS, "theirs")))
    with pytest.raises(cloud.CloudEnvConfigError, match="--config-name"):
        manager.start(draft=True)
    assert manager.asb.drafts == 0


@pytest.mark.usefixtures("record")
def test_a_named_configuration_is_taken_and_no_other_one(tmp_path):
    manager = env.Environments(
        tmp_path, FakeBackend(), Listed(config(cloud.CONFIG_NAME, "main"), config(THEIRS, "theirs"))
    )
    worker = manager.start(draft=True, config_name=THEIRS)["worker"]
    assert manager.records()[worker]["environment_config_id"] == "asenvcfg_theirs"
    assert f"Busy: '{THEIRS}'" in refused(manager, config_name=THEIRS)
    with pytest.raises(cloud.CloudEnvConfigError, match="is named 'vm-pool 9'"):
        manager.start(draft=True, config_name="vm-pool 9")
    for name, draft in ((THEIRS, False), ("dot-bridge compute", True), ("private project", True)):
        with pytest.raises(ValidationError, match="--config-name takes"):
            manager.start(draft=draft, config_name=name)


@pytest.mark.usefixtures("record")
@pytest.mark.parametrize("how", ["pool add", "select the name", "select the id"])
def test_what_this_profile_made_or_selected_is_its_own(tmp_path, how):
    asb = Listed(config(cloud.CONFIG_NAME, "main"), config(THEIRS, "two"))
    manager = env.Environments(tmp_path, FakeBackend(), asb)
    if how == "pool add":
        cloud.cloudenv_command(asb, tmp_path, "pool", value=1)
        mine = asb.configs[-1]["id"]
        assert asb.configs[-1]["name"] == "dot-bridge vm-pool 3"
    else:
        mine = "asenvcfg_two"
        cloud.write_selection(tmp_path, THEIRS if how == "select the name" else mine)
    workers = [manager.start(draft=True)["worker"] for _ in range(2)]
    assert [manager.records()[worker]["environment_config_id"] for worker in workers] == ["asenvcfg_main", mine]
    refused(manager)


@pytest.mark.usefixtures("record")
@pytest.mark.parametrize("text", ["", "[]", "{", '{"x": 1}'])
def test_a_damaged_record_owns_nothing_and_is_written_again(tmp_path, text):
    asb = Listed(config(cloud.CONFIG_NAME, "main"))
    account = compute_root(tmp_path, asb).name
    path = tmp_path / ".dot_bridge" / cloud.POOL_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    assert cloud.own_pool(tmp_path, account) == {None}
    cloud.remember_pool(tmp_path, account, "asenvcfg_new")
    cloud.remember_pool(tmp_path, account, "asenvcfg_new")
    assert cloud.own_pool(tmp_path, account) == {None, "asenvcfg_new"}
    assert cloud.own_pool(tmp_path, "another account") == {None}
