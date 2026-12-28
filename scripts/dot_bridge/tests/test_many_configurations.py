# SPDX-License-Identifier: 0BSD
"""Several configurations are made side by side, each with its own image and its own proofs."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_cloud_worker_env import ready_config
from test_fix34_h3b import invoke
from test_fix34_h3b import services as services
from test_w3_c import FakeBackend

from dot_bridge import cloud_worker_env as cwe
from dot_bridge import compute_configurations as configurations
from dot_bridge import compute_guest_bake, compute_repeat
from dot_bridge import env_access as env
from dot_bridge.errors import BridgeError, CloudEnvBusyError

BASE = cwe.COMPUTE_CONFIG_NAME
MEET_S = 30  # Only a program that does not work side by side waits as long as this.


class Cloud:
    """The service with real operations of a build: each one is bound to its configuration, draft, machine and thread."""

    def __init__(self, home, *names):
        self.auth = SimpleNamespace(codex_home=home, read=lambda **kw: SimpleNamespace(account_id="fixture"))
        self.lock = threading.RLock()
        self.begun = threading.Condition(self.lock)
        self.together = 1  # No build ends before so many ran at the same time.
        self.may_end = threading.Event()
        self.may_end.set()
        self.configs = {}
        self.drafts, self.archived, self.approved, self.calls = {}, set(), {}, []
        self.now = self.most = 0
        for name in names:
            self.make(name)

    def make(self, name):
        with self.lock:  # A test calls this beside the builds. Two at once would get the same id.
            ident = f"asenvcfg_c{len(self.configs)}"
            self.configs[ident] = ready_config(id=ident, name=name, version_id=f"{ident}-v1", version_revision=1)
            self.configs[ident]["latest_ready_version_id"] = f"{ident}-v1"
            return self.configs[ident]

    def baked(self, machine):
        """The long part: the machine of this build installs."""
        with self.begun:
            self.now += 1
            self.most = max(self.most, self.now)
            self.begun.notify_all()
            met = self.begun.wait_for(lambda: self.most >= self.together, timeout=MEET_S)
        try:
            assert met, f"Only {self.most} of {self.together} builds ran side by side."
            assert self.may_end.wait(MEET_S), "Nobody let the build end."
            time.sleep(0.02)  # So that one build too many is seen. No test needs it to pass.
        finally:
            with self.lock:
                self.now -= 1

    def archive_thread(self, thread):
        self.archived.add(thread)

    def read_thread(self, thread):
        machine = thread.replace("thread", "env")
        return {
            "thread": {"id": thread, "environments": [{"environment_id": machine}]},
            "archived": thread in self.archived,
        }

    def unary(self, method, request=None, **kw):
        name = method.split("/")[-1]
        with self.lock:
            self.calls.append((name, dict(request or {})))
            return getattr(self, name)(request or {})

    def ListConfigs(self, request):
        return {"data": {"values": [dict(cfg) for cfg in self.configs.values()]}}

    def ReadConfig(self, request):
        return {"config": dict(self.configs[request["environment_config_id"]])}

    def CreateConfig(self, request):
        return {"config": dict(self.make(request["name"]))}

    def CreateOnboardingDraft(self, request):
        n = len(self.drafts) + 1
        self.drafts[f"d{n}"] = request["environment_config_id"]
        return {"draft_id": f"d{n}", "environment_id": f"env{n}", "thread_id": f"thread{n}"}

    def ReadOnboardingDraft(self, request):
        cfg = self.configs[self.drafts[request["draft_id"]]]
        assert cfg["id"] == request["environment_config_id"]
        return {
            "config": dict(cfg, draft={"id": request["draft_id"], "revision": 1, "base_version_id": cfg["version_id"]})
        }

    def ReadEnvironmentStatuses(self, request):
        (machine,) = request["environment_ids"]["values"]
        gone = machine.replace("env", "thread") in self.archived
        seen = {"phase": "deleted" if gone else "running"}
        return {"data": {"values": [{"status": "ENVIRONMENT_REGISTRY_STATUS_CONNECTED", "observations": seen}]}}

    def ExecuteCommand(self, request):
        return {"exit_code": 0, "stdout": "a" * 64}

    def BeginOnboardingDraftApproval(self, request):
        ident = self.drafts[request["draft_id"]]
        assert ident == request["environment_config_id"] and ident not in self.approved
        self.approved[ident] = request["draft_id"]
        self.configs[ident].update(version_id=f"{ident}-v2", latest_ready_version_id=f"{ident}-v2", version_revision=2)
        return {"operation": {"id": "op-" + request["draft_id"]}}

    def ReadEnvironmentOperation(self, request):
        op = request["operation_id"]
        return {"id": op, "environment_id": op.replace("op-d", "env"), "state": "SUCCEEDED"}

    def CompleteOnboardingDraftApproval(self, request):
        return {"config": dict(self.configs[request["environment_config_id"]])}

    def DiscardOnboardingDraft(self, request):
        return {}


@pytest.fixture
def cloud(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    monkeypatch.setattr("dot_bridge.backend.DotsBackendClient", lambda *a, **kw: nullcontext(FakeBackend()))
    monkeypatch.setattr(env, "_verified_computers", lambda backend: set())
    monkeypatch.setattr(cwe, "CLEANUP_LOOKS_S", ())
    home = tmp_path / "home"
    (home / ".dot_bridge").mkdir(parents=True)
    asb = Cloud(home)

    def bootstrap(service, machine, **options):
        asb.baked(machine)
        setup = dict(steps_ok=cwe.REQUIRED_STEPS.split(), steps_failed=[], as_root=True)
        return dict(exit_code=0, setup=setup)

    monkeypatch.setattr(cwe, "bootstrap", bootstrap)
    monkeypatch.setattr(compute_guest_bake, "inject", lambda *a: None)
    asb.manager = env.Environments(home, FakeBackend(), asb)
    return asb


def names(first, last):
    return [BASE if n == 1 else f"{BASE} {n}" for n in range(first, last + 1)]


def proved(cloud, name):
    """The strict proof of one configuration: exactly this one, with its own version, recipe, manifest and guest kit."""
    spec = cwe.replace(cwe.build_spec(), name=name)
    (cfg,) = [cfg for cfg in cloud.configs.values() if cfg["name"] == name]
    with configurations._guest_inputs(name):
        receipt = cwe.published_manifest(cloud, cloud.manager.home, cfg, spec)
        assert receipt and receipt["guest_inbox"] == cwe._desired_inbox()
    assert cwe.verify(cfg, spec)["ok"] and receipt["version"] == cfg["version_id"] == cfg["id"] + "-v2"
    return receipt["config"]


def test_six_configurations_take_the_time_of_one(cloud):
    """Seen live: six creates at once, one built and five waited, 6 to 10 minutes each."""
    said, cloud.together = [], 6
    report, code = configurations.create_many(cloud.manager, 6, said.append)
    assert code == 0, report
    assert report["status"] == "ready" and report["ready"] == 6 and report["next_call"] is None
    assert [row["name"] for row in report["configurations"]] == names(1, 6)
    assert cloud.most == 6 and len(cloud.approved) == 6
    assert len({proved(cloud, name) for name in names(1, 6)}) == 6  # No proof stands for two of them.
    assert "6 at a time" in said[0] and "stays until you delete it" in said[0]
    assert configurations.places(cloud.manager) == {"free": 6, "configurations": 6}
    assert not cloud.manager.records() and not list((cloud.manager.home / ".dot_bridge").glob("*.pending"))


def test_more_than_the_limit_go_on_as_places_get_free(cloud):
    cloud.together = 2
    report, code = configurations.create_many(cloud.manager, 5, lambda text: None, at_once=2)
    assert code == 0 and cloud.most == 2 and len(cloud.approved) == 5


def test_creates_of_several_processes_choose_different_names(cloud):
    """Each has a manager of its own and no lock in common but the files."""
    cloud.together = 6

    def one(_):
        manager = env.Environments(cloud.manager.home, FakeBackend(), cloud)
        return configurations.create_many(manager, 2, lambda text: None)[0]["configurations"]

    with ThreadPoolExecutor(3) as pool:
        made = [row["name"] for rows in pool.map(one, range(3)) for row in rows]
    assert len(set(made)) == 6 and cloud.most == 6


def test_a_refusal_for_lack_of_room_is_tried_again(cloud, monkeypatch):
    waits = []
    make, seen = configurations.cloudenv_command, set()

    def busy(*args, **options):
        if options["config_name"] == f"{BASE} 2" and not seen:
            seen.add(1)
            raise CloudEnvBusyError("Cloud session limit reached.", retry_after=40)
        return make(*args, **options)

    monkeypatch.setattr(configurations, "cloudenv_command", busy)
    clock = SimpleNamespace(monotonic=time.monotonic, sleep=waits.append)
    monkeypatch.setattr(configurations, "time", clock)
    said = []
    report, code = configurations.create_many(cloud.manager, 2, said.append)
    assert code == 0 and waits == [40] and any("no room" in line and "40 s (2 of 5)" in line for line in said)
    first, second = report["configurations"]
    assert (first["tries"], second["tries"], second["waited_seconds"]) == (1, 2, 40)
    assert "waited_seconds" not in first and any(line.endswith(", 2 tries") for line in said)


def test_a_slow_build_says_where_its_time_went(cloud, monkeypatch):
    """Seen live: one of six took 951 s and the others 333 to 518 s, and nothing said why."""
    monkeypatch.setattr(compute_repeat, "EVERY_S", 0.05)
    clock, passed = time.monotonic, [0]
    monkeypatch.setattr(time, "monotonic", lambda: clock() + passed[0])
    setup, said = cwe.bootstrap, []
    cloud.may_end.clear()

    def slow(*args, **options):
        passed[0] += 600
        return setup(*args, **options)

    def say(text):
        said.append(text)
        if "installing the tools for 10 min" in text:
            cloud.may_end.set()

    monkeypatch.setattr(cwe, "bootstrap", slow)
    with compute_repeat.minutes(say):
        report, code = configurations.create_many(cloud.manager, 1, say)
    (row,) = report["configurations"]
    assert code == 0 and row["tries"] == 1 and row["stages"]["installing the tools"] >= 600
    assert sum(row["stages"].values()) <= row["seconds"] + 1
    assert any(f"longest wait: '{BASE}', installing the tools for 10 min" in line for line in said)


def test_a_configuration_that_was_deleted_is_no_place(cloud):
    """Seen live: 11 of 13 were said to be free, and five of them had been deleted."""
    configurations.create_many(cloud.manager, 3, lambda text: None)
    gone = next(ident for ident, cfg in cloud.configs.items() if cfg["name"] == f"{BASE} 2")
    del cloud.configs[gone]
    assert configurations.places(cloud.manager) == {"free": 2, "configurations": 2}
    cloud.ListConfigs = None  # The service does not answer. Then the receipts of this PC count.
    assert configurations.places(cloud.manager) == {"free": 3, "configurations": 3}


def test_one_that_fails_stops_no_other_one_and_the_next_call_finishes_it(cloud, monkeypatch):
    make = configurations.cloudenv_command

    def fail(*args, **options):
        if options["config_name"] == f"{BASE} 2":
            cloud.make(options["config_name"])  # It exists, but its image was never published.
            raise BridgeError("The image could not be prepared.", code="cloud_env_config_error")
        return make(*args, **options)

    monkeypatch.setattr(configurations, "cloudenv_command", fail)
    report, code = configurations.create_many(cloud.manager, 3, lambda text: None)
    states = {row["name"]: row["state"] for row in report["configurations"]}
    assert code == 1 and report["status"] == "partial"
    assert states == {BASE: "ready", f"{BASE} 2": "failed", f"{BASE} 3": "ready"}
    assert report["next_call"].endswith("configuration create --count 1")
    monkeypatch.setattr(configurations, "cloudenv_command", make)
    report, code = configurations.create_many(cloud.manager, 1, lambda text: None)
    assert code == 0 and [row["name"] for row in report["configurations"]] == [f"{BASE} 2"]
    assert proved(cloud, f"{BASE} 2")


def test_two_failures_in_a_row_begin_nothing_more(cloud, monkeypatch):
    def fail(*args, **options):
        raise BridgeError("The sign-in ended.", code="auth_error")

    monkeypatch.setattr(configurations, "cloudenv_command", fail)
    report, code = configurations.create_many(cloud.manager, 5, lambda text: None, at_once=1)
    states = [row["state"] for row in report["configurations"]]
    assert code == 1 and states == ["failed", "failed", "not_started", "not_started", "not_started"]
    for name in names(3, 5):  # Nothing of them exists, so nothing of them is left.
        assert not cwe._snapshot_pending(cloud.manager.home, name).exists()


def test_an_interrupt_finishes_what_runs_and_begins_nothing_more(cloud, monkeypatch):
    real, seen = configurations.wait, []

    def wait(jobs, timeout):
        if not seen and cloud.now:  # The first build runs.
            seen.append(1)
            raise KeyboardInterrupt
        return real(jobs, timeout=0.02)

    monkeypatch.setattr(configurations, "wait", wait)
    said = []
    cloud.may_end.clear()

    def say(text):
        said.append(text)
        if text.startswith("Stopping."):
            cloud.may_end.set()

    report, code = configurations.create_many(cloud.manager, 3, say, at_once=1)
    states = [row["state"] for row in report["configurations"]]
    assert code == 130 and seen and states == ["ready", "not_started", "not_started"]
    assert proved(cloud, BASE) and len(cloud.approved) == 1 and any(line.startswith("Stopping.") for line in said)
    assert report["next_call"].endswith("--count 2")


@pytest.mark.parametrize("made", [False, True])
def test_an_addition_of_another_version_does_not_block_the_next_one(cloud, made):
    """After an upgrade the guest inputs differ. `create` refuses to go on with such a build, and it was chosen first."""
    pending = cwe._snapshot_pending(cloud.manager.home, BASE)
    record = {"fingerprint": cwe.build_spec().fingerprint, "guest_inbox": "0" * 64}
    if made:
        record.update(config=cloud.make(BASE)["id"], name=BASE)
    pending.write_text(json.dumps(record))
    report, code = configurations.create_many(cloud.manager, 1, lambda text: None)
    assert code == 0 and report["configurations"][0]["name"] == (f"{BASE} 2" if made else BASE)
    assert pending.exists() is made  # The begun one is left as it is, for `configuration verify` and `update`.


def test_the_one_line_each_minute_speaks_for_all(cloud, monkeypatch):
    monkeypatch.setattr(compute_repeat, "EVERY_S", 0.1)
    said = []
    cloud.may_end.clear()

    def say(text):
        said.append(text)
        if text.startswith("Still "):
            cloud.may_end.set()

    with compute_repeat.minutes(say):
        assert configurations.create_many(cloud.manager, 3, say)[1] == 0
    lines = {line for line in said if line.startswith("Still ")}
    assert lines and all(line.startswith("Still making 3 configurations, ") for line in lines)


def test_the_command_line_makes_several(tmp_path, capsys, monkeypatch, services):
    asked = []

    def many(manager, count, say, **options):
        asked.append((count, options))
        return {"status": "ready", "ready": count}, 0

    monkeypatch.setattr(configurations, "create_many", many)
    (tmp_path / ".dot_bridge").mkdir()
    code, out = invoke(tmp_path, capsys, "configuration", "create", "--count", "6")
    assert code == 0 and out["ready"] == 6 and asked == [(6, {"at_once": 8, "limit_s": 1800.0})]
    for more in (["--compute-configuration", BASE], ["--no-wait"]):
        code, out = invoke(tmp_path, capsys, "configuration", "create", "--count", "2", *more)
        assert code and more[0] in json.dumps(out) and len(asked) == 1
    code, out = invoke(tmp_path, capsys, "configuration", "create", "--at-once", "2")
    assert code and "--count" in json.dumps(out)
