"""`compute up` uses the first free configuration, and adds one only when it is told to."""

import contextlib
import hashlib
import json
import os
import threading
import time
from datetime import UTC, datetime
from queue import Queue
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from filelock import FileLock, Timeout
from test_cloud_worker_env import ready_config
from test_fix34_h3b import services as services

from dot_bridge import cli, compute_capacity, compute_draft, compute_record, compute_repeat, container_lock
from dot_bridge import cloud_worker_env as cwe
from dot_bridge import compute_admission as admission
from dot_bridge import compute_configurations as configurations
from dot_bridge.compute_errors import ConfirmedRefusal
from dot_bridge.errors import AsbRpcError, BridgeError, CloudEnvBusyError, CommandTooLong

BASE = cwe.COMPUTE_CONFIG_NAME
HANDLES = ["env-" + letter * 32 for letter in "abcdef"]


def held(name="x"):
    return ConfirmedRefusal(f"Configuration {name!r} already has a lease.", code="compute_slot_held")


@pytest.fixture
def account(tmp_path, monkeypatch):
    """Published configurations and leases of one profile. `starts` is what the service was asked for."""
    root = tmp_path / "account"
    (tmp_path / ".dot_bridge").mkdir()
    monkeypatch.setattr(container_lock, "compute_root", lambda home, asb: root)
    monkeypatch.setattr(compute_capacity, "compute_root", container_lock.compute_root)
    state = SimpleNamespace(home=tmp_path, asb=None, rows={}, starts=[], said=[], created=[], refuse={}, names={})

    def publish(*names):
        state.names.update({name: "asenvcfg_" + hashlib.sha256(name.encode()).hexdigest()[:8] for name in names})
        receipts = {ident: {"config": ident, "name": name} for name, ident in state.names.items()}
        path = tmp_path / ".dot_bridge/cloud-readiness.json"
        path.write_text(json.dumps({"account": root.name, "publications": receipts}))

    def lease(name, grant=9000):
        handle = HANDLES[len(state.rows)]
        ident = state.names[name]
        container_lock.ContainerLock.compute(root, ident).acquire(client="env", worker=handle, session=handle)
        grant += time.time()
        state.rows[handle] = {
            "environment_config_id": ident,
            "state": "running",
            "compute": {"schema": compute_draft.SCHEMA, "grant": grant},
        }

    def start(*, draft, compute_config, compute_request):
        state.starts.append(compute_config)
        if error := state.refuse.get(compute_config):
            raise error
        raise BridgeError("started", code="stand_in")

    def configuration(asb, home, verb, *, config_name, timeout_s):
        state.created.append((verb, config_name, len(state.said)))
        publish(config_name)
        return {"created": True}, 0

    service = SimpleNamespace(list=lambda: [{"name": name} for name in (*state.names, *state.elsewhere)])
    state.elsewhere = []
    monkeypatch.setattr(configurations, "ConfigService", lambda asb: service)
    monkeypatch.setattr(configurations, "cloudenv_command", configuration)
    monkeypatch.setattr(admission, "allocation_recovery", lambda manager, name: ["configuration", name])
    state.records = lambda **options: state.rows
    state.publish, state.lease, state.start, state.root = publish, lease, start, root

    def up(*argv, progress=None):
        args = cli._build_parser().parse_args(["compute", "up", "--plain", *argv])
        args.progress = progress or state.said.append
        return admission.launch(state, args)

    state.up = up
    return state


def test_up_takes_the_first_configuration_without_a_lease(account):
    account.publish(f"{BASE} 10", f"{BASE} 2", BASE, f"{BASE} 3")
    account.lease(BASE)
    account.up()
    account.lease(f"{BASE} 2")
    account.up()
    account.lease(f"{BASE} 3")
    account.up()
    assert account.starts == [f"{BASE} 2", f"{BASE} 3", f"{BASE} 10"]


def test_an_image_with_the_setup_of_an_earlier_version_comes_last(account):
    """Seen live on 1 January: a start and a replacement took the first one and were refused, with others free."""
    account.publish(BASE, f"{BASE} 2", f"{BASE} 3")
    path = account.home / ".dot_bridge/cloud-readiness.json"
    saved = json.loads(path.read_text())
    now = hashlib.sha256(cwe.build_spec().install_script.encode()).hexdigest()
    for name, recipe in ((BASE, "0" * 64), (f"{BASE} 2", "0" * 64), (f"{BASE} 3", now)):
        saved["publications"][account.names[name]]["recipe"] = recipe
    path.write_text(json.dumps(saved))
    account.up()
    account.lease(f"{BASE} 3")
    account.up()  # Nothing else is free: its own refusal says how to make it current.
    assert account.starts == [f"{BASE} 3", BASE]


def test_an_expired_lease_does_not_hold_its_configuration(account):
    account.publish(BASE, f"{BASE} 2")
    account.lease(BASE, grant=-5)
    account.up()
    assert account.starts == [BASE]


def test_a_paused_configuration_is_passed_over(account):
    account.publish(BASE, f"{BASE} 2")
    slot = container_lock.ContainerLock.compute(account.root, account.names[BASE])
    slot.dir.mkdir(parents=True)
    slot.note_refused(90)
    account.up()
    assert account.starts == [f"{BASE} 2"]


@pytest.mark.parametrize(
    "refusal", [held(), CloudEnvBusyError("It waits.", details={"reason": "local_cooldown"})], ids=["lease", "pause"]
)
def test_a_configuration_that_was_just_taken_leads_to_the_next(account, refusal):
    account.publish(BASE, f"{BASE} 2")
    account.refuse[BASE] = refusal
    out, _ = account.up()
    assert account.starts == [BASE, f"{BASE} 2"] and out["reason"] == "stand_in"


def test_another_error_does_not_try_the_other_configurations(account):
    account.publish(BASE, f"{BASE} 2")
    account.refuse[BASE] = BridgeError("Stale publication.", code="environment_unverified")
    out, code = account.up()
    assert code == 1 and account.starts == [BASE] and out["next_argv"] == ["configuration", BASE]


def test_a_named_configuration_is_the_only_one(account):
    account.publish(BASE, f"{BASE} 2")
    account.refuse[f"{BASE} 2"] = held(f"{BASE} 2")
    out, code = account.up("--compute-configuration", f"{BASE} 2")
    assert code == 1 and account.starts == [f"{BASE} 2"] and out["reason"] == "compute_slot_held"


def test_without_the_option_nothing_is_added_and_the_refusal_names_it(account):
    account.publish(BASE, f"{BASE} 2")
    account.lease(BASE)
    account.lease(f"{BASE} 2")
    account.refuse[BASE] = held(BASE)
    out, code = account.up()
    assert code == 1 and out["reason"] == "compute_slot_held" and not account.created
    assert "No compute configuration of this profile is free. " in out["detail"]
    assert "--add-configuration" in out["detail"]


def failing_checks(account, monkeypatch, fault):
    """The start makes a machine, and then its checks fail each time."""

    def start(*, draft, compute_config, compute_request):
        account.lease(compute_config)
        worker = list(account.rows)[-1]
        account.rows[worker]["compute"].update(
            alias="box", admission="allocating", publication={"name": compute_config}
        )
        return {"worker": worker}

    account.start = start
    account.record = lambda worker: account.rows.get(worker)
    monkeypatch.setattr(admission, "resume", lambda *a: None)
    tries = []
    monkeypatch.setattr(admission, "ADMIT_WAITS", (0, 0))
    monkeypatch.setattr(admission, "publish_names", lambda manager: None)
    monkeypatch.setattr(admission, "check_row", lambda *a: None)
    monkeypatch.setattr(admission, "end_certification", lambda *a: None)
    monkeypatch.setattr(admission, "operation", lambda *a: contextlib.nullcontext())
    monkeypatch.setattr(admission.compute_lifecycle, "warn_during_command", lambda *a: contextlib.nullcontext())
    monkeypatch.setattr("dot_bridge.compute_maintenance.spawn", lambda home: None)

    def admit(*a):
        tries.append(1)
        raise fault

    monkeypatch.setattr(admission, "admit", admit)
    return tries


def test_a_failed_start_says_what_stays_and_how_to_end_it(account, monkeypatch):
    account.publish(BASE)
    tries = failing_checks(account, monkeypatch, AsbRpcError("Something went wrong.", rpc_code="13", status_code=500))
    out, code = account.up("--compute-configuration", BASE)
    assert code == 1 and len(tries) == 3 and out["error_class"] == "transient"
    assert f"The machine box exists and occupies the configuration '{BASE}'." in out["detail"]
    assert "dot_bridge compute down box" in out["detail"] and "configuration delete" not in out["detail"]


def test_a_failed_start_with_a_new_configuration_names_that_too(account, monkeypatch):
    account.publish(BASE)
    account.lease(BASE)
    monkeypatch.setattr(configurations, "candidates", lambda manager, default, blocked: ([], 1))
    failing_checks(account, monkeypatch, AsbRpcError("Something went wrong.", rpc_code="13", status_code=500))
    out, _ = account.up("--add-configuration")
    assert f"occupies the configuration '{BASE} 2'" in out["detail"]
    assert f"dot_bridge configuration delete '{BASE} 2'" in out["detail"]


def test_a_refused_resume_says_once_how_to_end_the_machine(account, monkeypatch):
    account.publish(BASE)
    failing_checks(account, monkeypatch, BridgeError("Another key.", code="environment_unverified"))
    first, _ = account.up()
    assert first["next_argv"][-3:-1] == ["up", "--resume"]
    member = account.rows[first["handle"]]["compute"]
    for admitted in (False, True):
        member.update({"admitted_at": 1.0} if admitted else {})
        out, code = account.up("--resume", first["handle"])
        assert code == 1 and out["next_argv"][-2:] == ["status", first["handle"]]
        assert (
            out["detail"].count("compute down") == int(not admitted)
            and ("exists and occupies" in out["detail"]) is not admitted
        )


def test_a_command_that_can_never_run_is_not_tried_again(account, monkeypatch):
    account.publish(BASE)
    fault = CommandTooLong("Argument 5 of this command has 178,239 bytes.")
    tries = failing_checks(account, monkeypatch, fault)
    out, code = account.up()
    assert code == 1 and len(tries) == 1 and not [text for text in account.said if "Trying again" in text]
    assert out["reason"] == "command_too_long" and out["error_class"] == "definitive_refusal"
    assert out["next_argv"][-2:] == ["down", out["handle"]] and "178,239" in out["detail"]
    # Nobody is told to end a machine that somebody could work on already.
    account.rows[out["handle"]]["compute"]["admitted_at"] = 1.0
    out, _ = account.up("--resume", out["handle"])
    assert out["next_argv"][-2] == "status" and "compute down" not in out["detail"]


def test_the_option_adds_one_configuration_and_says_first_that_it_stays(account):
    account.publish(BASE, f"{BASE} 2")
    account.elsewhere = [f"{BASE} 3", "dot-bridge cloud worker"]  # another PC of the account has number 3
    account.lease(BASE)
    account.lease(f"{BASE} 2")
    account.refuse[BASE] = held(BASE)
    out, _ = account.up("--add-configuration")
    (verb, name, said) = account.created[0]
    assert len(account.created) == 1 and (verb, name) == ("create", f"{BASE} 4") and account.starts[-1] == name
    before = " ".join(account.said[:said])
    assert (
        "stays until you delete it with dot_bridge configuration delete" in before
        and "30 minutes" in before
        and f"{BASE} 4" in before
    )


def service_has(account, monkeypatch, *names):
    """The service has only these configurations. A receipt of another one is old: somebody deleted it."""
    begin, there = account.start, set(names)
    make = configurations.cloudenv_command

    def start(**options):
        name = options["compute_config"]
        if name in there:
            return begin(**options)
        account.starts.append(name)
        text = f"Expected exactly one owned config named {name!r}, found 0."
        raise BridgeError(text, code="cloud_env_config_error", details={"count": 0})

    def create(asb, home, verb, *, config_name, timeout_s):
        there.add(config_name)
        return make(asb, home, verb, config_name=config_name, timeout_s=timeout_s)

    account.start = start
    monkeypatch.setattr(configurations, "cloudenv_command", create)
    listed = SimpleNamespace(list=lambda: [{"name": name} for name in there])
    monkeypatch.setattr(configurations, "ConfigService", lambda asb: listed)


@pytest.mark.parametrize("old", [(), (BASE,), (f"{BASE} 9",), (BASE, f"{BASE} 2")], ids=["none", "1", "9", "two"])
def test_the_option_makes_the_first_configuration_of_a_profile(account, monkeypatch, old):
    """Seen live: `compute up NAME --add-configuration` started nothing on a profile without a configuration."""
    if old:
        account.publish(*old)
    service_has(account, monkeypatch)
    out, _ = account.up("--add-configuration")
    name = next(n for n in (BASE, f"{BASE} 2", f"{BASE} 3") if n not in old)
    assert [made[:2] for made in account.created] == [("create", name)]
    assert account.starts[-1] == name and out["reason"] == "stand_in"
    said = " ".join(account.said)
    assert "This profile has no compute configuration yet." in said and "taken" not in said


def test_a_deleted_configuration_beside_a_taken_one_is_no_first_one(account, monkeypatch):
    account.publish(BASE, f"{BASE} 2")
    service_has(account, monkeypatch, BASE)
    account.refuse[BASE] = held(BASE)
    out, _ = account.up("--add-configuration")
    assert [made[1] for made in account.created] == [f"{BASE} 3"] and out["reason"] == "stand_in"
    said = " ".join(account.said)
    assert "No compute configuration is free." in said and "taken" not in said  # One of the two is gone.


def test_a_lease_beside_a_deleted_configuration_is_not_called_none(account, monkeypatch):
    """One with a lease is not tried, so only the deleted one refuses."""
    account.publish(BASE, f"{BASE} 2")
    account.lease(BASE)
    service_has(account, monkeypatch, BASE)
    account.up("--add-configuration")
    said = " ".join(account.said)
    assert BASE not in account.starts and account.starts[-1] == f"{BASE} 3"
    assert "No compute configuration is free." in said


@pytest.mark.parametrize("begun", [2, 7])
def test_an_interrupted_addition_is_finished_before_a_lower_free_number_is_used(account, monkeypatch, begun):
    service_has(account, monkeypatch)
    cwe._snapshot_pending(account.home, f"{BASE} {begun}").write_text("{}")
    account.up("--add-configuration")
    assert [made[1] for made in account.created] == [f"{BASE} {begun}"]


@pytest.mark.parametrize("where", ["image", "start"])
def test_a_time_limit_of_the_work_is_not_called_another_start(account, monkeypatch, where):
    """The new configuration stays. Without its name in the report the next try adds another one."""
    account.publish(BASE)
    account.lease(BASE)
    if where == "image":
        monkeypatch.setattr(configurations, "cloudenv_command", Mock(side_effect=Timeout("cloud-config.lock")))

    def start(name):
        raise held(BASE) if name == BASE else Timeout("draft.lock")

    options = dict(name=BASE, named=False, adding=True, say=account.said.append)
    with pytest.raises(Timeout) as failed:
        configurations.allocate(account, start, **options)
    assert failed.value.compute_config == f"{BASE} 2"
    assert getattr(failed.value, "build_failed" if where == "image" else "configuration_added")


def test_a_start_that_waits_too_long_for_another_addition_says_so(account, monkeypatch):
    account.publish(BASE)
    account.lease(BASE)
    account.refuse[BASE] = held(BASE)
    monkeypatch.setattr(configurations, "ADD_WAIT_S", 0.1)
    with taken(account.home / ".dot_bridge/env/compute-configuration.lock"):
        out, code = account.up("--add-configuration")
    assert code == 1 and "Another start still adds a configuration" in out["detail"] and not account.created


def test_a_free_configuration_comes_before_a_new_one(account, monkeypatch):
    account.publish(BASE, f"{BASE} 2")
    service_has(account, monkeypatch, f"{BASE} 2")
    out, _ = account.up("--add-configuration")
    assert not account.created and account.starts == [BASE, f"{BASE} 2"] and out["reason"] == "stand_in"


@pytest.mark.parametrize("old", [(), (f"{BASE} 9",)], ids=["none", "9"])
def test_without_the_option_a_profile_without_a_configuration_is_told_what_helps(account, monkeypatch, old):
    if old:
        account.publish(*old)
    service_has(account, monkeypatch)
    out, code = account.up()
    assert code == 1 and not account.created and out["reason"] == "cloud_env_config_error"
    assert "Or let compute up --add-configuration make one." in out["detail"] and "taken" not in out["detail"]


@pytest.fixture
def progress_tick(monkeypatch):
    """Drive the real reporter thread one tick at a time."""
    ticks = Queue()

    def timer():
        nonlocal ticks
        ticks = Queue()
        previous = None

        def wait(interval):
            nonlocal previous
            if previous is not None:
                previous.set()
            previous = ticks.get()
            return previous is None

        return SimpleNamespace(wait=wait, set=lambda: ticks.put(None))

    monkeypatch.setattr(compute_repeat, "threading", SimpleNamespace(Thread=threading.Thread, Event=timer))

    def tick():
        # The next wait acknowledges that the reporter finished this tick.
        done = threading.Event()
        ticks.put(done)
        return done

    return tick


def test_a_line_each_minute_says_what_a_start_does_while_one_call_waits(account, monkeypatch, progress_tick):
    """Seen live: 5 minutes for the image and 7 for the guest without one word."""
    account.publish(BASE)
    account.lease(BASE)
    account.refuse[BASE] = held(BASE)
    make, begin = configurations.cloudenv_command, account.start
    reporters = set()

    def say(text):
        account.said.append(text)
        if text.startswith("Still "):
            reporters.add(threading.current_thread())

    def slowly(*args, **options):
        what = (compute_record.waiting.get().get("phase") or ("",))[0]
        if what and (what() if callable(what) else what) == "making the image":
            assert progress_tick().wait(10)
        return make(*args, **options)

    def start(**options):
        if options["compute_config"] != BASE:
            compute_record.step("checking the portal route")
            assert progress_tick().wait(10)
        return begin(**options)

    monkeypatch.setattr(configurations, "cloudenv_command", slowly)
    account.start = start
    account.up("--add-configuration", progress=say)
    waited = [line for line in account.said if line.startswith("Still ")]
    assert waited[0] == "Still making the image, 1 min so far (usually 6 to 10)"
    assert waited[-1] == "Still starting the machine: checking the portal route, 1 min so far (usually 4 to 6)"
    assert reporters and all(not thread.is_alive() for thread in reporters)


def test_the_line_counts_the_minutes_and_needs_somebody_who_reads(monkeypatch, progress_tick):
    now = 0
    monkeypatch.setattr(compute_repeat, "time", SimpleNamespace(monotonic=lambda: now))
    said = []
    with compute_repeat.minutes(said.append):
        assert progress_tick().wait(10)  # The first tick sees no phase.
        assert not said
        compute_repeat.phase("starting the machine", admission.start_time(guest=True))
        now = 180
        assert progress_tick().wait(10)
    assert said == ["Still starting the machine, 3 min so far (usually 5 to 9)"]
    with compute_repeat.minutes(None):
        compute_repeat.phase("starting the machine", "7 to 10")
        assert compute_record.waiting.get() is None

    heard = threading.Event()

    def closed(text):
        heard.set()
        raise OSError("the terminal is gone")

    with compute_repeat.minutes(closed):
        compute_repeat.phase("starting the machine", "7 to 10")
        progress_tick()
        assert heard.wait(10)


@contextlib.contextmanager
def taken(path, note=contextlib.nullcontext()):
    """Another process has this lock, for as long as the block runs or until `free`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    began, free = threading.Event(), threading.Event()

    def hold():
        with FileLock(str(path)), note:
            began.set()
            free.wait(20)

    thread = threading.Thread(target=hold)
    thread.start()
    assert began.wait(10)
    try:
        yield free
    finally:
        free.set()
        thread.join(10)


@pytest.mark.parametrize(
    ("verb", "options"),
    [
        ("create", {}),
        ("create", {"config_name": BASE}),
        ("update", {}),
        ("update", {"config_name": BASE}),
        ("build", {}),
    ],
)
def test_a_build_that_waits_for_another_one_says_so(tmp_path, monkeypatch, verb, options):
    """Seen live: 13 minutes and 31 seconds without a word, and most of it was another build of the profile."""
    monkeypatch.setattr(compute_repeat, "EVERY_S", 0.05)
    said, service = [], MagicMock()
    lock, refused = (
        cwe._publication_lock_path(tmp_path, options.get("config_name")),
        pytest.raises((Timeout, BridgeError)),
    )
    monkeypatch.setattr(cwe, "LINE_WAIT_S", 0.4)
    with taken(lock), compute_repeat.minutes(said.append), refused:
        cwe.cloudenv_command(service, tmp_path, verb, **options)
    place = "place 1 in the line"
    assert said[0] == f"Another command of this profile is running; this one starts after it: {place}"
    assert set(said[1:]) == {f"Still waiting for another command of this profile, {place}, 1 min so far"}


def test_the_line_names_the_other_build_and_changes_to_the_image(tmp_path, monkeypatch):
    monkeypatch.setattr(compute_repeat, "EVERY_S", 0.05)
    path, said = tmp_path / ".dot_bridge/cloud-config.lock", []
    note = compute_record.note_path(path)
    with taken(path, compute_record.noted(path, "configuration")) as free, compute_repeat.minutes(said.append):
        since = f"{datetime.fromtimestamp(json.loads(note.read_text())['since'], UTC):%H:%M} UTC"
        threading.Timer(0.3, free.set).start()
        with cwe.publication_lock(path, 20, BASE):
            assert json.loads(note.read_text())["pid"] == os.getpid()
            time.sleep(0.2)
        count = len(said)
        time.sleep(0.15)
        assert len(said) == count  # The image is made. What comes now has another name.
    assert said[0] == (
        f"Another build of this profile is running (process {os.getpid()}, since {since}); this one starts after it: "
        "place 1 in the line, about 8 min to wait"
    )
    assert said[1] == (
        "Still waiting for another build of this profile, place 1 in the line, about 8 min to wait, 1 min so far"
    )
    assert said[-1] == "Still making the image, 1 min so far (usually 6 to 10)"
    assert len(set(said)) == 3 and not note.exists()


def test_a_start_says_that_it_waits_for_another_one_that_adds_a_configuration(account):
    account.publish(BASE)
    account.lease(BASE)
    account.refuse[BASE] = held(BASE)
    with taken(account.home / ".dot_bridge/env/compute-configuration.lock") as free:

        def progress(text):
            account.said.append(text)
            if text.startswith("Another command of this profile"):
                free.set()

        account.up("--add-configuration", progress=progress)
    line = account.said.index(
        "Another command of this profile is running; this one starts after it: place 1 in the line"
    )
    assert "Adding" in account.said[line + 1] and account.created


@pytest.mark.parametrize("verb", ["create", "update"])
def test_the_command_line_shows_the_minutes_beside_an_unchanged_result(tmp_path, capsys, monkeypatch, services, verb):
    monkeypatch.setattr(compute_repeat, "EVERY_S", 0.05)

    def build(asb, home, verb, **options):
        with cwe.publication_lock(home / ".dot_bridge/cloud-config.lock", 20):
            time.sleep(0.2)
        return {"changed": True}, 0

    (tmp_path / ".dot_bridge").mkdir()
    monkeypatch.setattr(cwe, "cloudenv_command", build)
    assert cli.main(["--codex-home", str(tmp_path), "--json", "configuration", verb]) == 0
    shown = capsys.readouterr()
    assert json.loads(shown.out) == {"changed": True}
    assert set(shown.err.splitlines()) == {"Still making the image, 1 min so far (usually 2 to 4)"}


@pytest.mark.parametrize("made", [True, False])
def test_after_a_failed_image_the_next_step_is_the_command_that_goes_on_with_it(account, monkeypatch, made):
    """Seen live: `compute reap` was advised, and it refuses the container of a build."""
    account.publish(BASE)
    account.lease(BASE)
    account.refuse[BASE] = held(BASE)
    name, handle = f"{BASE} 2", HANDLES[-1]

    def fail(asb, home, verb, *, config_name, timeout_s):
        journal = cwe._snapshot_pending(home, config_name)
        journal.write_text(json.dumps({"config": "asenvcfg_new"} if made else {}))
        account.rows[handle] = {"state": "cleanup_pending", "mode": "draft"}  # The container of the build.
        cleanup = {"worker": handle, "state": "cleanup_pending"}
        raise BridgeError("The file is in use.", code="local_io", details={"cleanup": cleanup})

    monkeypatch.setattr(configurations, "cloudenv_command", fail)
    account.record = lambda worker: account.rows.get(worker)
    out, code = account.up("--add-configuration")
    assert code == 1 and "The file is in use" in out["detail"], out
    assert out["next_argv"][3:] == [
        "configuration",
        "update" if made else "create",
        "--compute-configuration",
        name,
        "--json",
    ]


def test_the_option_adds_nothing_while_one_is_free(account):
    account.publish(BASE, f"{BASE} 2")
    account.lease(BASE)
    account.up("--add-configuration")
    assert account.starts == [f"{BASE} 2"] and not account.created


def test_one_start_adds_one_configuration_at_most(account):
    account.publish(BASE)
    account.lease(BASE)
    account.refuse = {BASE: held(BASE), f"{BASE} 2": held(f"{BASE} 2")}
    out, code = account.up("--add-configuration")
    assert code == 1 and len(account.created) == 1 and out["reason"] == "compute_slot_held"


def test_an_interrupted_addition_is_finished_before_another_one(account, monkeypatch):
    account.publish(BASE)
    account.lease(BASE)
    account.refuse[BASE] = held(BASE)

    def interrupted(*args, **options):
        account.elsewhere.append(options["config_name"])  # it exists, but its image was never published
        raise BridgeError("The image could not be prepared.", code="cloud_env_config_error")

    working = configurations.cloudenv_command
    monkeypatch.setattr(configurations, "cloudenv_command", interrupted)
    out, code = account.up("--add-configuration")
    assert code == 1 and out["next_argv"][-4:] == ["create", "--compute-configuration", f"{BASE} 2", "--json"], out
    assert account.starts == [BASE, BASE]
    monkeypatch.setattr(configurations, "cloudenv_command", working)
    account.up("--add-configuration")
    assert [name for _, name, _ in account.created] == [f"{BASE} 2"] and account.starts[-1] == f"{BASE} 2"


def test_the_intent_that_is_written_first_fits_the_real_creation(tmp_path, monkeypatch):
    """The real create command finds the journal of the addition, creates the configuration and publishes it."""
    from test_compute_config import converge

    name = f"{BASE} 2"
    cfg = ready_config(id="asenvcfg_new", name=name, version_revision=1)
    service, publish = converge(monkeypatch, cfg)
    service.configs, created = [], []

    def create(self, spec):
        created.append(spec.name)
        service.configs.append(cfg)
        return cfg

    monkeypatch.setattr(cwe.ConfigService, "create", create)
    monkeypatch.setattr(configurations, "published", lambda manager: {BASE: "x"})
    (tmp_path / ".dot_bridge").mkdir()
    pending = cwe._snapshot_pending(tmp_path, name)
    seen = []

    def finish(*args):
        seen.append(json.loads(pending.read_text()))
        pending.unlink()
        return cfg, {}

    publish.side_effect = finish
    manager = SimpleNamespace(home=tmp_path, asb=service)
    assert configurations.add(manager, lambda text: None) == name
    assert created == [name] and set(seen[0]) == {"fingerprint", "guest_inbox"} and not pending.exists()


@pytest.mark.parametrize("other", [["--compute-configuration", BASE], ["--resume", HANDLES[0]]])
def test_the_option_does_not_go_with_a_given_configuration_or_lease(account, other):
    account.publish(BASE)
    out, code = account.up("--add-configuration", *other)
    assert code == 1 and out["reason"] == "invalid_input" and other[0] in out["detail"] and not account.starts


def test_a_configuration_that_the_user_deleted_is_passed_over(account):
    account.publish(BASE, f"{BASE} 2")
    account.refuse[BASE] = cwe.CloudEnvConfigError("found 0", details={"count": 0})
    account.up()
    assert account.starts == [BASE, f"{BASE} 2"]
    account.refuse[f"{BASE} 2"] = cwe.CloudEnvConfigError("found 0", details={"count": 0})
    out, code = account.up()
    assert code == 1 and out["next_argv"] == ["configuration", f"{BASE} 2"]


def test_refusal_includes_the_local_observation_for_each_configuration(account):
    account.publish(BASE, f"{BASE} 2", f"{BASE} 3")
    account.lease(BASE)
    account.lease(f"{BASE} 2")
    slot = container_lock.ContainerLock.compute(account.root, account.names[f"{BASE} 3"])
    slot.dir.mkdir(parents=True)
    slot.note_refused(60)
    account.refuse[BASE] = held(BASE)
    out, code = account.up()
    assert code == 1 and account.starts == [BASE]
    assert out["configurations"][BASE] == f"held by {HANDLES[0]}"
    assert out["configurations"][f"{BASE} 2"] == f"held by {HANDLES[1]}"
    assert out["configurations"][f"{BASE} 3"].startswith("local cooldown, ")


def test_configuration_guide_includes_numbered_names():
    from dot_bridge import reference

    paragraph = reference.COMPUTE.split("Create and publish it once with", 1)[1].split("\n\n", 1)[0]
    assert "dot-bridge compute 2" in paragraph


def test_a_temporary_cooldown_does_not_recommend_a_permanent_configuration(account):
    account.publish(BASE)
    account.refuse[BASE] = CloudEnvBusyError("Wait 10 seconds.", details={"reason": "local_cooldown"})
    out, code = account.up()
    assert code == 1 and not account.created and "10 seconds" in out["detail"]
    assert "--add-configuration" not in out["detail"]


def test_stale_reservation_does_not_name_a_lease_on_another_configuration(account):
    other = f"{BASE} 2"
    account.publish(BASE, other)
    account.lease(other)
    slot = container_lock.ContainerLock.compute(account.root, account.names[BASE])
    slot.acquire(client="env", worker=HANDLES[0], session=HANDLES[0])
    account.refuse[BASE] = held(BASE)
    out, code = account.up()
    assert code and HANDLES[0] not in out["configurations"][BASE]
    assert HANDLES[0] in out["configurations"][other]


def test_creator_has_first_use_after_publication(account):
    account.publish(BASE)
    second = f"{BASE} 2"
    calls = []

    def say(line):
        if line.endswith("is ready."):
            with pytest.raises(BridgeError, match="reserved"):
                configurations.allocate(
                    account, calls.append, name=second, named=True, adding=False, say=lambda _: None
                )

    def start(name):
        if name == BASE:
            raise held(name)
        return {"name": name}

    assert configurations.allocate(account, start, name=BASE, named=False, adding=True, say=say)[0] == second
    assert not calls


def test_compute_refusal_reports_whether_routing_can_retry(tmp_path, monkeypatch):
    from dot_bridge import compute_calls
    from dot_bridge.compute_errors import ConfirmedRefusal
    from dot_bridge.env_access import Environments
    from dot_bridge.errors import BridgeError

    manager = Environments(tmp_path, None, None)

    def refuse(**kwargs):
        raise ConfirmedRefusal("Reserved before admission", code="compute_slot_held")

    monkeypatch.setattr(manager, "start", refuse)
    for routing in (True, False):
        report, code = compute_calls.up(manager, plain=True, profile_routing=routing)
        assert code and bool(report.get("before_dispatch")) == routing and not report.get("handle")

    def uncertain(**kwargs):
        raise BridgeError("Missing reply to create", code="upstream_unavailable")

    monkeypatch.setattr(manager, "start", uncertain)
    report, code = compute_calls.up(manager, plain=True, profile_routing=True)
    assert code and not report.get("before_dispatch")
