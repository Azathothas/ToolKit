import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from gcprofile import importers, ledger, measure, upstream
from gcprofile.config import Config, ensure_profile_layout, profile_home
from gcprofile.runtimes import _shell_wrapper


# ---- importers ------------------------------------------------------------------------------

AG = {
    "default": {"email": "ava@example.com", "aliases": ["ava-main", "ava-pro"]},
    "acct1": {"email": "aziz@example.com", "aliases": ["acct1-pro"], "userDataDir": "~/x", "env": {"SECRET": "no"}},
    "acct2": {"email": "acct2@example.com", "aliases": ["acct2-pro"]},
}


def test_import_plan_by_alias_and_reserved_name(isolated):
    config = Config.load()
    actions = importers.plan(config, AG, ["acct1-pro", "ava@example.com"])
    assert actions[0] == {"source": "acct1", "target": "acct1", "action": "add",
                          "email": "aziz@example.com", "aliases": ["acct1-pro"]}
    assert actions[1]["target"] == "ava-main" and actions[1]["aliases"] == ["ava-pro"]


def test_import_apply_only_identity_fields_and_is_idempotent(isolated):
    config = Config.load()
    importers.apply(config, importers.plan(config, AG, None), "ag")
    config.save("import")
    data = json.loads(isolated.read_text())
    assert set(data["profiles"]) == {"ava-main", "acct1", "acct2"}
    assert "env" not in data["profiles"]["acct1"] and "userDataDir" not in data["profiles"]["acct1"]
    again = importers.plan(Config.load(), AG, None)
    assert all(a["action"] == "unchanged" for a in again)


def test_import_unknown_name(isolated):
    with pytest.raises(Exception):
        importers.plan(Config.load(), AG, ["nobody"])


def test_import_cli_dry_run_writes_nothing(run_cli, tmp_path):
    source = tmp_path / "ag.json"
    source.write_text(json.dumps({"profiles": AG}))
    code, _, _, data = run_cli("import-ag", "acct1-pro", "--source", str(source), "--dry-run", json_out=True)
    assert code == 0 and data["dryRun"] is True and data["changed"] is False
    code, _, _, data = run_cli("import-ag", "acct1-pro", "--source", str(source), "--default", json_out=True)
    assert data["changed"] is True and data["default"] == "acct1"


# ---- ledger ---------------------------------------------------------------------------------

def test_ledger_open_items_pairs_openers_and_closers(isolated):
    ledger.record("runtime.create", endpoint="e1", key="e1")
    ledger.record("runtime.create", endpoint="e2", key="e2")
    ledger.record("runtime.release", endpoint="e1", key="e1")
    ledger.record("measure.start", run="r1", key="r1")
    open_ = ledger.open_items()
    assert {i.get("key") for i in open_} == {"e2", "r1"}


def test_ledger_rejects_unknown_event(isolated):
    with pytest.raises(ValueError):
        ledger.record("bogus")


def test_ledger_survives_torn_line(isolated):
    from gcprofile.config import ledger_path

    ledger.record("runtime.create", key="e1", endpoint="e1")
    with open(ledger_path(), "a", encoding="utf-8") as handle:
        handle.write('{"event": "runtime.rel')
    assert len(ledger.entries()) == 1


# ---- upstream isolation ---------------------------------------------------------------------

def test_profile_env_isolates_home_and_keyring(two_profiles, monkeypatch):
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/leak.json")
    monkeypatch.setenv("COLAB_CLI_PUBLIC_API", "1")
    profile = Config.load().resolve("alpha")
    env = upstream.profile_env(profile)
    assert env["HOME"] == env["USERPROFILE"] == str(profile_home("alpha"))
    assert env["PYTHON_KEYRING_BACKEND"] == "gcprofile.keyring_backend.ProfileKeyring"
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in env
    assert env["COLAB_CLI_PUBLIC_API"] == "0"


def test_official_cli_sees_isolated_home(two_profiles):
    """The child process's expanduser('~') is the profile home (USERPROFILE wins on Windows)."""
    profile = Config.load().resolve("alpha")
    env = upstream.profile_env(profile)
    out = subprocess.run([sys.executable, "-c", "import os, keyring; print(os.path.expanduser('~')); "
                          "print(type(keyring.get_keyring()).__name__)"],
                         env=env, capture_output=True, text=True, check=True).stdout.split()
    assert Path(out[0]) == profile_home("alpha")
    assert out[1] == "ProfileKeyring"


# ---- measure helpers ------------------------------------------------------------------------

def test_parse_exit():
    assert measure.parse_exit("x\nGCP_EXIT 3\n") == 3
    assert measure.parse_exit("GCP_RESULT {}") is None


def test_summarize_skips_experiments(tmp_path):
    for name, kind in (("a", "measure"), ("b", "lifetime"), ("c", "concurrency")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "manifest.json").write_text(json.dumps({"kind": kind}))
    assert [p.name for p in measure._run_dirs([str(tmp_path)])] == ["a"]


def test_unknown_measure_step_is_refused_before_anything():
    from gcprofile.errors import UsageError

    with pytest.raises(UsageError):
        measure._steps("probe,bogus")


def test_ssh_quote_and_remote_paths():
    from gcprofile.runtimes import _remote, _ssh_quote

    assert _ssh_quote("C:/Users/user/A B/key") == '"C:/Users/user/A B/key"'
    assert _ssh_quote("C:/x/key") == "C:/x/key"
    assert _remote("/content/a.txt") == "content/a.txt"
    assert _remote("out.txt") == "content/out.txt"  # where exec and sh run
    assert _remote("/tmp/x") == "tmp/x"


def test_keepalive_process_identity():
    from gcprofile import keepalive

    assert keepalive.process_started(os.getpid()) not in (None,)
    assert keepalive.process_started(0) is None
    state = {"pid": os.getpid(), "pidStarted": "definitely-not-the-start-time"}
    if keepalive.process_started(os.getpid()) != "unknown":
        assert keepalive._is_ours(state) is False


def test_keepalive_status_none(two_profiles):
    from gcprofile import keepalive

    profile = Config.load().resolve("alpha")
    assert keepalive.status(profile, "nothing")["state"] == "none"
    assert keepalive.stop(profile, "nothing")["changed"] is False


def test_parse_result_takes_last_marker():
    text = "noise\nGCP_RESULT {\"a\": 1}\nmore\nGCP_RESULT {\"a\": 2}\ntrailer"
    assert measure.parse_result(text) == {"a": 2}
    assert measure.parse_result("GCP_RESULT not-json") is None
    assert measure.parse_result("nothing") is None


def test_upload_code_writes_files(tmp_path, monkeypatch):
    monkeypatch.setattr(measure, "GUEST_DIR", str(tmp_path / "guest"))
    code = measure._upload_code({"a.py": b"print(1)\n", "b.c": bytes(range(256))})
    exec(compile(code, "<upload>", "exec"), {})
    assert (tmp_path / "guest" / "a.py").read_bytes() == b"print(1)\n"
    assert (tmp_path / "guest" / "b.c").read_bytes() == bytes(range(256))


def test_run_code_is_valid_python():
    compile(measure._run_code("probe.py", ["--x", "y z"]), "<run>", "exec")


def test_shell_wrapper_propagates_exit_code(tmp_path):
    code = _shell_wrapper("exit 7")
    if os.name == "nt":
        compile(code, "<sh>", "exec")
        return
    result = subprocess.run([sys.executable, "-c", code])
    assert result.returncode == 7


def test_summarize_run_reads_fixture(tmp_path):
    run = tmp_path / "r1"
    run.mkdir()
    (run / "manifest.json").write_text(json.dumps({"run": "r1", "shape": "standard",
                                                   "meterBefore": {"consumptionRateHourly": 0.16},
                                                   "meterUp": {"consumptionRateHourly": 0.23}}))
    (run / "probe.json").write_text(json.dumps({
        "cpu": {"cpuinfo": {"modelName": "Xeon"}, "osCpuCount": 2},
        "memory": {"meminfo": {"MemTotal": 13 * 2**30}},
        "kvm": {"exists": False},
        "gce": {"values": {"instance/zone": {"ok": True, "value": "projects/1/zones/us-east1-b"}}}}))
    (run / "bench.json").write_text(json.dumps({"tests": {
        "openssl": {"sha256": {"single": {"median": 900}, "multi": {"median": 1700}}},
        "disk": {"seqWrite": {"median": 120.5}},
        "python_cpu": {"scaling": [{"workers": 1}, {"workers": 2, "efficiency": 0.9}]}}}))
    row = measure.summarize_run(run)
    assert row["cpuModel"] == "Xeon" and row["memGiB"] == 13.0 and row["sha256_1"] == 900
    assert row["sha256_all"] == 1700 and row["diskWrite"] == 120.5 and row["pyScaling"] == 0.9
    assert row["zone"] == "us-east1-b" and row["kvm"] == "no /dev/kvm" and row["vcpus"] == 2
    assert row["ratePerHour"] == 0.07 and row["accountRatePerHour"] == 0.23
    assert measure._run_dirs([str(tmp_path)]) == [run]


def test_guest_sources_are_packaged():
    for name in measure.GUEST_FILES:
        assert measure.guest_source(name), name


def test_up_cpu_reroll_releases_mismatches(two_profiles, monkeypatch):
    from argparse import Namespace

    from gcprofile import runtimes
    from gcprofile.output import Output

    profile = Config.load().resolve("alpha")
    models = iter(["Intel(R) Xeon(R) CPU @ 2.20GHz", "Intel(R) Xeon(R) CPU @ 2.20GHz", "AMD EPYC 7B12"])
    endpoints = iter(["m-hm-1", "m-hm-2", "m-hm-3"])
    released = []
    monkeypatch.setattr(runtimes, "assign_tracked", lambda *a, **k: ({"endpoint": next(endpoints)}, "nbh", 1.0))
    monkeypatch.setattr(runtimes, "_write_session", lambda *a, **k: None)
    monkeypatch.setattr(runtimes, "_cpu_model", lambda p, n: next(models))
    def release(api, p, endpoint, name, **kw):
        released.append(endpoint)
        return {"released": True, "verifiedGone": True, "error": None}

    monkeypatch.setattr(runtimes, "release_tracked", release)
    args = Namespace(cpu="epyc", max_tries=5)
    response, _s, attempts = runtimes._assign_matching(None, profile, "dev", "highmem", args, Output(quiet=True))
    assert response["endpoint"] == "m-hm-3" and released == ["m-hm-1", "m-hm-2"]
    assert [a["cpu"] for a in attempts][-1] == "AMD EPYC 7B12"


def test_up_cpu_reroll_gives_up(two_profiles, monkeypatch):
    from argparse import Namespace

    from gcprofile import runtimes
    from gcprofile.errors import GcError
    from gcprofile.output import Output

    profile = Config.load().resolve("alpha")
    monkeypatch.setattr(runtimes, "assign_tracked", lambda *a, **k: ({"endpoint": "m-x"}, "nbh", 1.0))
    monkeypatch.setattr(runtimes, "_write_session", lambda *a, **k: None)
    monkeypatch.setattr(runtimes, "_cpu_model", lambda p, n: "Intel")
    monkeypatch.setattr(runtimes, "release_tracked",
                        lambda *a, **k: {"released": True, "verifiedGone": True, "error": None})
    with pytest.raises(GcError) as caught:
        runtimes._assign_matching(None, profile, "dev", "standard", Namespace(cpu="EPYC", max_tries=2),
                                  Output(quiet=True))
    assert caught.value.reason == "cpu_not_matched" and len(caught.value.details["attempts"]) == 2


# ---- E3: README's catalogue of error reasons matches the code -------------------------------------------------

SLUG = r"[a-z][a-z0-9_]*"


def _reasons_in_code() -> set[str]:
    """Every error.reason the code can emit, read from its source (no import-time registry to keep in step)."""
    import ast
    import re

    from gcprofile import colab

    src = Path(__file__).resolve().parents[1] / "src" / "gcprofile"
    found = {info[0] for info in colab.ERROR_INFO.values()} | set(colab.LRO_CODES.values())

    def constants(node) -> set[str]:
        """The strings an expression can evaluate to: "a", x or "b", "a" if c else "b", {..}.get(k, "d")."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return {node.value}
        if isinstance(node, ast.BoolOp):
            return set().union(*(constants(value) for value in node.values))
        if isinstance(node, ast.IfExp):
            return constants(node.body) | constants(node.orelse)
        if isinstance(node, ast.Dict):
            return set().union(set(), *(constants(value) for value in node.values))
        if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "get":
            return constants(node.func.value).union(*(constants(arg) for arg in node.args[1:]))
        return set()

    for path in src.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        found |= set(re.findall(rf"reason='({SLUG})'", text))  # results of guest code (tailscale)
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("GcError", "AuthRequired"):
                if node.func.id == "GcError" and node.args:
                    found |= constants(node.args[0])
                found |= {c for k in node.keywords if k.arg == "reason" for c in constants(k.value)}
            elif isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "__init__" and node.args:
                found |= constants(node.args[0])  # UsageError, AuthRequired: super().__init__("usage", ...)
            elif isinstance(node, ast.Dict):
                found |= {c for k, v in zip(node.keys, node.values)
                          if isinstance(k, ast.Constant) and k.value == "reason" for c in constants(v)}
            elif isinstance(node, ast.arguments):
                names = [a.arg for a in node.args + node.kwonlyargs]
                defaults = [None] * (len(node.args) - len(node.defaults)) + node.defaults + node.kw_defaults
                found |= {c for n, d in zip(names, defaults) if n == "reason" and d is not None for c in constants(d)}
            elif (isinstance(node, ast.Assign) and path.name in ("colab.py", "tailscale.py")
                  and any(getattr(t, "id", None) in ("reason", "failure") for t in node.targets)):
                found |= constants(node.value)  # ColabApiError's status map, tailscale's per-step failures
    return {r for r in found if re.fullmatch(SLUG, r)}


def test_readme_lists_every_error_reason_and_no_other():  # E3
    import re

    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    section = readme.split("### Error reasons", 1)[1].split("\n#", 1)[0]
    documented = set()
    for line in section.splitlines():
        cells = line.split("|")
        if len(cells) > 3 and not set(cells[2].strip()) <= set("-"):
            documented |= set(re.findall(rf"`({SLUG})`", cells[2]))
    code = _reasons_in_code()
    assert len(code) > 100
    assert code - documented == set(), "undocumented reasons"
    assert documented - code == set(), "documented reasons the code never emits"
