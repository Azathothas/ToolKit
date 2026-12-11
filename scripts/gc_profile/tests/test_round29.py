"""Round 29 (GPU/TPU runtimes, 2026-12-11), offline: up --gpu/--tpu (#50), capacity refusals that start no account
cooldown (#48), and accelerator assigns whose reply is lost, reconciled instead of left billing unnamed (#49)."""

import json
from datetime import timedelta

import pytest

from gcprofile import accelerators, cli, ledger, runtimes, throttle
from gcprofile.colab import Assignment, ColabApiError
from gcprofile.errors import GcError

from test_colab import FakeResponse, api_with
from test_lifecycle import FakeApi, colab, events, profile  # noqa: F401

RATES = {"NONE": 0.08, "T4": 1.84, "L4": 2.73, "V5E1": 3.43}


def accel_listing(endpoint, accelerator="NONE"):
    variant = {"GPU": 1, "TPU": 2}.get(accelerators.variant(accelerator), 0)
    return Assignment.from_listing({"endpoint": endpoint, "variant": variant, "machineShape": 0,
                                    "accelerator": accelerator,
                                    "runtimeProxyInfo": {"url": f"https://{endpoint}.colab.dev", "token": "T",
                                                         "tokenExpiresInSeconds": 3600}})


class AccelApi(FakeApi):
    """FakeApi that takes variant/accelerator, refuses some accelerators, and meters by what is listed."""

    def __init__(self, *endpoints, refuse=None, lost=None, **kwargs):
        super().__init__(*endpoints, **kwargs)
        self.refuse = dict(refuse or {})  # accelerator -> error to raise
        self.lost = set(lost or ())  # accelerators whose reply is lost (they land later, under the same nbh)
        self.calls, self.finds = [], []
        self.pending = {}

    def land(self):
        self.landed.update(self.pending)

    def ccu_info(self):
        rate = sum(RATES.get(item.accelerator, 0.08) for item in self.live)
        return {"currentBalance": 10.0, "consumptionRateHourly": rate, "assignmentsCount": len(self.live),
                "eligibleGpus": ["G4", "A100", "L4", "T4"], "ineligibleGpus": ["H100"],
                "eligibleTpus": ["V6E1", "V5E1"]}

    def assign(self, shape="standard", nbh=None, variant=None, accelerator=None):
        self.calls.append((shape, variant, accelerator))
        self.assign_posted, self.assign_refused = True, False
        if accelerator in self.refuse:
            self.assign_refused = True
            raise self.refuse[accelerator]
        item = accel_listing(f"m-{(accelerator or 'cpu').lower()}-{len(self.calls)}", accelerator or "NONE")
        if accelerator in self.lost:
            self.pending[nbh] = item.response()  # lands after the assign has given up (land() below)
            raise GcError("network", "POST /tun/m/assign failed: Read timed out.")
        self.assigned.append(item.endpoint)
        self.live.append(item)
        return item.response(), nbh

    def find(self, nbh, shape="standard", variant=None, accelerator=None):
        self.finds.append((nbh, variant, accelerator))
        found = self.landed.get(nbh)
        if found and not any(i.endpoint == found["endpoint"] for i in self.live):
            self.live.append(accel_listing(found["endpoint"], found["accelerator"]))
        return found


def capacity_503():
    return ColabApiError("POST", "https://colab.research.google.com/tun/m/assign", 503, "<!doctype html>",
                         headers={"Content-Type": "text/html"}, context="assign_accelerator")


@pytest.fixture
def accel(colab):
    colab["alpha"] = AccelApi()
    colab["beta"] = AccelApi()
    return colab


# ---- #50: up --gpu/--tpu -----------------------------------------------------------------------------------------

def test_up_gpu_answers_json_with_the_accelerator_and_its_rate(accel, run_cli):
    code, _, _, data = run_cli("up", "g1", "--gpu", "T4", json_out=True)
    assert code == 0, data
    assert accel["alpha"].calls == [("standard", "GPU", "T4")]
    assert data["accelerator"] == "T4" and data["variant"] == "gpu"
    assert data["cuPerHour"] == 1.84 and data["cuPerHourSource"] == "meter"
    intent = events("runtime.assigning")[-1]
    assert intent["accelerator"] == "T4" and intent["variant"] == "GPU"
    assert events("runtime.rate")[-1]["cuPerHour"] == 1.84
    # ps and a repeated up answer the rate measured at the assign, and the session is a GPU one
    code, _, _, ps = run_cli("ps", json_out=True)
    assert ps["runtimes"][0]["cuPerHour"] == 1.84 and ps["runtimes"][0]["accelerator"] == "T4"
    assert runtimes._local_sessions(profile())["g1"].variant == "GPU"
    code, _, _, again = run_cli("up", "g1", "--gpu", "T4", json_out=True)
    assert code == 0 and again["changed"] is False and again["cuPerHour"] == 1.84


def test_up_tpu_asks_the_standard_shape_and_l4_ignores_high_mem(accel, run_cli):
    code, _, _, data = run_cli("up", "t1", "--tpu", "v5e1", "--high-mem", json_out=True)
    assert code == 0 and data["shape"] == "standard" and data["variant"] == "tpu"
    assert accel["alpha"].calls == [("standard", "TPU", "V5E1")]


def test_up_refuses_bad_accelerator_words_before_anything(accel, run_cli):
    for argv in (["--gpu", "V5E1"], ["--tpu", "T4"], ["--gpu", "T4", "--tpu", "V5E1"], ["--gpu", ","],
                 ["--gpu", "T4", "--cpu", "EPYC"]):
        code, _, _, data = run_cli("up", "x1", *argv, json_out=True)
        assert code == 2 and data["error"]["reason"] == "usage", argv
    assert accel["alpha"].calls == []


def test_up_refuses_an_ineligible_accelerator_before_any_post(accel, run_cli):
    code, _, _, data = run_cli("up", "h1", "--gpu", "H100", json_out=True)
    assert code == 1 and data["error"]["reason"] == "accelerator_ineligible"
    assert accel["alpha"].calls == [] and not events("runtime.assigning")


def test_an_existing_name_with_another_accelerator_is_refused(accel, run_cli):
    assert run_cli("up", "g1", "--gpu", "T4", json_out=True)[0] == 0
    code, _, _, data = run_cli("up", "g1", "--gpu", "L4", json_out=True)
    assert code == 1 and data["error"]["reason"] == "session_exists_different_accelerator"


def test_cost_counts_a_gpu_runtime_at_its_measured_rate(accel, run_cli):
    assert run_cli("up", "g1", "--gpu", "T4", json_out=True)[0] == 0
    code, _, _, data = run_cli("cost", json_out=True)
    row = data["runtimes"][0]
    assert row["accelerator"] == "T4" and row["cuPerHour"] == 1.84


def test_shapes_lists_the_accelerators(accel, run_cli):
    _, _, _, data = run_cli("shapes", json_out=True)  # the account rows need a signed-in meter; not here
    table = {a["accelerator"]: a for a in data["accelerators"]}
    assert table["L4"]["highMemOnly"] and table["V5E1"]["variant"] == "tpu" and table["L4"]["cuPerHour"] == 2.73


# ---- #48: a capacity refusal is not the account's throttle -------------------------------------------------------

def test_tunnel_503_on_an_accelerator_assign_is_accelerator_unavailable():
    api = api_with([FakeResponse(200, {"token": "x"}), FakeResponse(503, "<!doctype html><title>Error</title>",
                                                                    {"Content-Type": "text/html"}),
                    FakeResponse(200, {})])
    with pytest.raises(ColabApiError) as caught:
        api.assign(shape="standard", nbh="n1", variant="GPU", accelerator="L4")
    assert caught.value.reason == "accelerator_unavailable" and api.assign_refused
    post = api.session.calls[1]
    assert post[0] == "POST" and post[2]["params"]["accelerator"] == "L4" and post[2]["params"]["variant"] == "GPU"
    assert post[2]["timeout"][1] >= accelerators.ACCELERATOR_READ_TIMEOUT
    # the re-read asks with the same variant and accelerator
    assert api.session.calls[2][2]["params"]["accelerator"] == "L4"
    # a CPU assign's 503 stays the account's throttle, and a 429 on an accelerator too
    cpu = ColabApiError("POST", "u", 503, "", context="assign")
    assert cpu.reason == "throttled"
    assert ColabApiError("POST", "u", 429, "", context="assign_accelerator").reason == "throttled"


def test_a_capacity_refusal_falls_back_and_starts_no_cooldown(accel, run_cli):
    accel["alpha"].refuse["L4"] = capacity_503()
    code, _, _, data = run_cli("up", "g1", "--gpu", "L4,T4", json_out=True)
    assert code == 0, data
    assert data["accelerator"] == "T4"
    assert data["acceleratorAttempts"][0]["reason"] == "accelerator_unavailable"
    state = throttle.state(profile())
    assert state["cooldownUntil"] is None and state["recentAssigns"] == 2  # both POSTs count against the budget
    assert "L4" in accelerators.backoff(profile())
    # the account still assigns a CPU runtime at once
    code, _, _, cpu = run_cli("up", "c1", json_out=True)
    assert code == 0 and cpu["accelerator"] == "NONE"
    # L4 backs off locally: no second POST for it within CAPACITY_BACKOFF
    code, _, _, again = run_cli("up", "g2", "--gpu", "L4", json_out=True)
    assert code == 1 and again["error"]["reason"] == "accelerator_unavailable"
    assert again["error"]["details"]["retryAfterSeconds"] > 0
    assert [c for c in accel["alpha"].calls if c[2] == "L4"] == [("standard", "GPU", "L4")]


def test_every_accelerator_refused_tries_the_next_profile(accel, run_cli):
    accel["alpha"].refuse.update(L4=capacity_503(), T4=capacity_503())
    code, _, _, data = run_cli("up", "g1", "--gpu", "L4,T4", "--profiles", "alpha,beta", json_out=True)
    assert code == 0 and data["profile"] == "beta" and data["accelerator"] == "L4"
    assert [a["accelerator"] for a in data["acceleratorAttempts"]] == ["L4", "T4"]
    assert data["skippedProfiles"] == [{"profile": "alpha", "reason": "accelerator_unavailable"}]
    accel["beta"].refuse.update(L4=capacity_503(), T4=capacity_503())
    code, _, _, data = run_cli("up", "g2", "--gpu", "T4", "--profiles", "alpha,beta", json_out=True)
    assert code == 1 and data["error"]["reason"] == "accelerator_unavailable"
    assert data["error"]["details"]["retryAfterSeconds"] > 0


def test_colab_new_gpu_503_starts_no_cooldown(accel, monkeypatch):
    from gcprofile import upstream

    monkeypatch.setattr("gcprofile.oauth.load_credentials", lambda p: None)
    seen = {}

    def run(p, argv, env=None, guard=None):
        seen["env"] = env
        return 1, ("[colab] Backend returned HTTP 503 while allocating L4. ... capacity for this runtime may be "
                   "temporarily unavailable; wait and retry, try another accelerator\n")

    monkeypatch.setattr(upstream, "run_teeing_stderr", run)
    assert cli.main(["colab", "--", "new", "-s", "gpu-l4", "--gpu", "L4"]) == 1
    assert seen["env"]["COLAB_CLI_REQUEST_TIMEOUT"] == "600"
    assert throttle.state(profile())["cooldownUntil"] is None
    failed = events("runtime.create_failed")[-1]
    assert failed["reason"] == "accelerator_unavailable" and failed["accelerator"] == "L4"
    # a CPU `new` still runs; the backing-off accelerator is refused locally
    assert cli.main(["colab", "--", "new", "-s", "gpu-l4b", "--gpu", "L4"]) == 1
    assert events("runtime.create_failed")[-1] == failed  # refused before the official CLI ran
    monkeypatch.setattr(upstream, "run_teeing_stderr", lambda *a, **k: (1, "Too Many Requests\n"))
    assert cli.main(["colab", "--", "new", "-s", "gpu-t4", "--gpu", "T4"]) == 1
    assert throttle.state(profile())["cooldownUntil"]  # a 429 is a throttle, accelerator or not


# ---- #49: an accelerator assign whose reply is lost ---------------------------------------------------------------

def test_a_lost_tpu_reply_is_in_doubt_then_reconciled_by_nbh(accel, run_cli, monkeypatch):
    accel["alpha"].lost.add("V5E1")
    monkeypatch.setattr(runtimes, "IN_DOUBT_POLLS", 0, raising=False)
    code, _, _, data = run_cli("up", "t1", "--tpu", "V5E1", json_out=True)
    assert code == 1 and data["error"]["reason"] == "assign_in_doubt"
    assert data["error"]["details"]["retryAfterSeconds"] >= 15 * 60
    intent = [i for i in ledger.open_items() if i.get("event") == "runtime.assigning"]
    assert intent and intent[0]["accelerator"] == "V5E1"
    # it lands; the next ps (another process: the up has ended) asks about that nbh with the same variant and
    # accelerator, and records it
    accel["alpha"].land()
    accel["alpha"].finds.clear()
    monkeypatch.setattr(runtimes, "_intent_in_progress", lambda item, age: False)
    code, _, _, ps = run_cli("ps", json_out=True)
    nbh = intent[0]["nbh"]
    assert (nbh, "TPU", "V5E1") in accel["alpha"].finds
    create = events("runtime.create")[-1]
    assert create["name"] == "t1" and create["accelerator"] == "V5E1" and create["recovered"] is True
    # and `up t1` now finds it instead of assigning a second TPU
    code, _, _, again = run_cli("up", "t1", "--tpu", "V5E1", json_out=True)
    assert code == 0 and again["changed"] is False and again["recovered"] is True


def test_an_accelerator_intent_waits_longer_than_a_cpu_one():
    assert runtimes._intent_grace({"accelerator": "V5E1"}) >= timedelta(minutes=30)
    assert runtimes._intent_grace({}) == runtimes.ASSIGN_GRACE


def test_a_timed_out_colab_new_tpu_is_watched_and_adopted_under_its_name(accel, monkeypatch, run_cli):
    from gcprofile import upstream

    monkeypatch.setattr("gcprofile.oauth.load_credentials", lambda p: None)
    monkeypatch.setattr(upstream, "run_teeing_stderr",
                        lambda *a, **k: (1, "[colab] Allocation request for V5E1 timed out\n"))
    assert cli.main(["colab", "--", "new", "-s", "tpu-v5e1", "--tpu", "V5E1"]) == 1
    intent = [i for i in ledger.open_items() if i.get("event") == "runtime.assigning"]
    assert intent and intent[0]["passthrough"] is True and intent[0]["name"] == "tpu-v5e1"
    assert not [e for e in events("runtime.create_failed") if e.get("accelerator") == "V5E1"]
    # nothing listed yet: still open
    run_cli("ps", json_out=True)
    assert [i for i in ledger.open_items() if i.get("event") == "runtime.assigning"]
    # it lands, unnamed, minutes later; a CPU runtime of a browser is listed too and left alone
    accel["alpha"].live += [accel_listing("m-tpu-late", "V5E1"), accel_listing("m-browser", "NONE")]
    code, _, _, ps = run_cli("ps", json_out=True)
    rows = {r["endpoint"]: r for r in ps["runtimes"]}
    assert rows["m-tpu-late"]["name"] == "tpu-v5e1" and rows["m-tpu-late"]["managed"]
    assert rows["m-tpu-late"]["cuPerHour"] == 3.43
    assert rows["m-browser"]["name"] is None
    assert not [i for i in ledger.open_items() if i.get("event") == "runtime.assigning"]
    create = [e for e in events("runtime.create") if e["endpoint"] == "m-tpu-late"][0]
    assert create["purpose"] == "passthrough" and create["recovered"] is True


def test_two_unknown_runtimes_of_the_accelerator_are_left_to_adopt(accel, monkeypatch, run_cli):
    from gcprofile import upstream

    monkeypatch.setattr("gcprofile.oauth.load_credentials", lambda p: None)
    monkeypatch.setattr(upstream, "run_teeing_stderr", lambda *a, **k: (1, "HTTP 502 Bad Gateway\n"))
    assert cli.main(["colab", "--", "new", "-s", "tpu1", "--tpu", "V6E1"]) == 1
    accel["alpha"].live += [accel_listing("m-a", "V6E1"), accel_listing("m-b", "V6E1")]
    code, _, err, ps = run_cli("ps", json_out=True)
    assert all(r["name"] is None for r in ps["runtimes"])
    assert [i for i in ledger.open_items() if i.get("event") == "runtime.assigning"]


def test_a_t4_with_high_mem_has_its_own_table_rate():
    assert accelerators.rate("T4", "highmem") == 2.17 and accelerators.rate("T4", "standard") == 1.32
    assert accelerators.rate("L4", "highmem") == 2.73
