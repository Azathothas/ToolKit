# SPDX-License-Identifier: 0BSD
import json
import time
import pytest

from test_compute_fleet import cloud  # noqa: F401
from dot_bridge import cli, compute_fleet, compute_fleet_look as look, events


@pytest.mark.parametrize("flag, field", [("--probe-url", "probe_urls"), ("--download-url", "download_url")])
def test_private_endpoint_is_retained_only_in_private_fleet_and_lease_state(cloud, monkeypatch, caplog, flag, field):  # noqa: F811
    from dot_bridge import compute_autostart, compute_lifecycle, compute_top, mcp_compute

    marker = "fixture-private-object"
    url = look.network.DEFAULT[0] + marker
    if flag == "--probe-url":
        cloud.bad["batch-1"] = {"web": {"probe_1": 200}}
    result, code = cloud.up("batch", "--count", "1", "--over", "1", flag, url)
    assert code == 0
    plan = json.loads((compute_fleet.folder(cloud.home) / (result["id"] + ".json")).read_text())
    handle = result["machines"][0]["handle"]
    record = cloud.manager.record(handle)
    for obj in (plan, record["compute"]):
        assert obj[field] == ([url] if flag == "--probe-url" else url)
    record["create_at"] = time.time()
    cloud.manager._store(handle, record)
    look.change(
        cloud.manager, handle, lambda m: m.update(slow_cpu={"boot": "b", "at": time.time(), "seconds": 4, "ratio": 2})
    )
    record = cloud.manager.record(handle)
    status = compute_lifecycle.projection(cloud.home, handle, record)
    monkeypatch.setattr(compute_autostart, "leases", lambda home: cloud.manager.records())
    surfaces = [
        result,
        compute_fleet.table(result),
        status,
        mcp_compute.compact(status, 0, verbose=True),
        mcp_compute.compact(status, 0, http=True),
        compute_autostart.timer_health(cloud.home),
        compute_top.machine(cloud.home, "test", handle, record, time.time()),
        events.read(cloud.home, None, fitness=True),
    ]
    assert marker not in json.dumps(surfaces, default=str) + caplog.text


@pytest.mark.parametrize("flag", ["--probe-url", "--download-url"])
def test_reflected_rpc_error_cannot_log_the_private_path(cloud, monkeypatch, caplog, flag):  # noqa: F811
    from dot_bridge import asb, compute_repeat

    key = cloud.lease("sample")
    marker = "fixture-private-object"
    url = look.network.DEFAULT[0] + marker

    def execute(*args):
        raise asb._unwrap_asb_error(
            "ExecuteCommand", 503, {"error": {"code": "UNKNOWN", "message": f"failed command for {url}"}}
        )

    monkeypatch.setattr(look, "on_machine", execute)
    monkeypatch.setattr(compute_repeat, "WAITS", ())
    args = cli._build_parser().parse_args(["compute", "measure", key, flag, url, "--json"])
    result, code = look.measure_command(cloud.manager, args)
    assert code == 1 and marker not in json.dumps(result)
    assert marker not in caplog.text


def test_custom_readiness_never_returns_a_reflected_address_from_the_guest(cloud, monkeypatch):  # noqa: F811
    from dot_bridge import compute_calls
    from test_compute_fleet import GOOD

    key = cloud.lease("sample")
    url = look.network.DEFAULT[0] + "private-path-marker"

    def run(*args, **kwargs):
        seen = dict(GOOD, web={"probe_1": url, "echo": url})
        return {"stdout": json.dumps(seen), "exit_code": 0}, 0

    monkeypatch.setattr(compute_calls, "run", run)
    result = look.check(cloud.manager, key, [], urls=[url])
    assert not result["ok"] and "private-path-marker" not in json.dumps(result)


def test_private_urls_are_never_written_when_owner_only_storage_is_unavailable(cloud, monkeypatch):  # noqa: F811
    from dot_bridge import fileio

    key = cloud.lease("sample")
    row = cloud.manager.record(key)
    marker = "fixture-private-path"
    endpoint = look.network.DEFAULT[0] + marker
    row["compute"]["probe_urls"] = [endpoint]
    fleet = compute_fleet.Fleet.new(cloud.home, "sample", {"download_url": endpoint})
    monkeypatch.setattr(fileio, "restrict_to_owner", lambda path: False)
    for write, path in ((lambda: cloud.manager._store(key, row), cloud.manager.path), (fleet.save, fleet.path)):
        with pytest.raises(PermissionError):
            write()
        assert not path.exists() or marker not in path.read_text()


def test_reflected_custom_url_in_success_payload_is_not_published(cloud, monkeypatch):  # noqa: F811
    key = cloud.lease("sample")
    marker = "private-object-marker"
    url = look.network.DEFAULT[0] + marker

    def execute(*args):
        return {"exit_code": 0, "stdout": json.dumps(dict(rounds=[1, 1], cpus=1, cpu=url, boot="b"))}

    monkeypatch.setattr(look, "on_machine", execute)
    args = cli._build_parser().parse_args(["compute", "measure", key, "--download-url", url, "--json"])
    result, _ = look.measure_command(cloud.manager, args)
    assert marker not in json.dumps(result)
