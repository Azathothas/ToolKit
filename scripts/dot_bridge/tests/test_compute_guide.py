# SPDX-License-Identifier: 0BSD
"""Check computed limits against examples in the compute guide."""

from types import SimpleNamespace

from dot_bridge import compute_fleet, reference


def test_fleet_example_with_fewer_free_configurations(monkeypatch):
    monkeypatch.setattr(compute_fleet, "places", lambda manager: (25, 25))
    args = SimpleNamespace(count=20, over=None, add_configuration=False)
    planned = compute_fleet.plan(None, args, lambda message: None)
    assert f"With 25 free configurations, it plans {planned} machines." in reference.COMPUTE


def test_upload_guide_explains_what_happens_after_waiting(monkeypatch, tmp_path):
    from dot_bridge import upload_slots

    monkeypatch.setattr(upload_slots, "folder", lambda: tmp_path)
    monkeypatch.setattr(upload_slots, "_take", lambda places: None)
    with upload_slots.upload_slot(wait_s=0) as acquired:
        assert not acquired
    assert f"waits up to {upload_slots.WAIT_S} seconds" in reference.COMPUTE
    assert "proceeds without a slot" in reference.COMPUTE


def test_configuration_build_attempts():
    from dot_bridge.compute_configurations import BUSY_TRIES

    assert f"at most {BUSY_TRIES} tries per image, including the first" in reference.COMPUTE
    assert "After two consecutive build failures, queued builds stay unstarted." in reference.COMPUTE


def test_job_wait_duration():
    from dot_bridge.compute_job import seconds_of

    assert seconds_of("9999999d") == 9_999_999 * 86400
    assert "9,999,999" in reference.COMPUTE
    assert "Without a timeout, the CLI sets no time limit." in reference.COMPUTE


def test_job_error_recovery():
    from dot_bridge.registry import FAILURES

    assert "group" in FAILURES["unsafe_folder"].recovery
    assert "compute status LEASE" in FAILURES["job_failed"].recovery
    assert "compute job list LEASE" in FAILURES["job_refused"].recovery


def test_saved_source_error_recovery():
    for code in ("saved_source_changed", "saved_source_unverified", "saved_discard_unconfirmed"):
        assert f"`{code}`" in reference.COMPUTE
    assert "dot_bridge compute status LEASE" in reference.COMPUTE.split("`saved_discard_unconfirmed`", 1)[1][:180]


def test_copy_stream_defaults():
    from dot_bridge.compute_copy import PC_STREAMS
    from dot_bridge.doc_spec import commands

    streams = commands()["compute copy"].parser._option_string_actions["--streams"].choices

    assert f"up to {max(streams)} connections by default" in reference.COMPUTE
    assert f"caps an explicit request at {PC_STREAMS} streams" in reference.COMPUTE


def test_retirement_guide_explains_save_scope():
    assert "With multiple leases, save each lease separately" in reference.COMPUTE
    assert "For retirement, `--include-credentials` requires `--save`." in reference.COMPUTE


def test_fleet_distribution_example_uploads_to_the_elected_source():
    example = reference.COMPUTE.split("**Spread your code", 1)[1].split("```powershell", 1)[1].split("```", 1)[0]
    assert example.index("$first, $rest = $names") < example.index('"${first}.dbr:/workspace/code"')


def test_setup_script_limit_appears_with_the_option():
    from dot_bridge.compute_job import SETUP_BYTES
    from dot_bridge.doc_spec import commands

    option = commands()["compute up"].parser._option_string_actions["--setup"]
    assert f"{SETUP_BYTES >> 20} MiB" in option.help
    assert "NUL" in option.help and "nonblank" in option.help


def test_job_output_units_match_cli_and_tool_limits():
    from dot_bridge import compute_job

    assert "64 KiB" in reference.COMPUTE
    assert f"{compute_job.PAGE_BYTES >> 10} KiB" in reference.COMPUTE
    assert "100 MiB" in reference.COMPUTE


def test_measurement_errors_have_a_lease_diagnostic():
    for code in ("env_command_failed", "env_bad_response"):
        assert f"`{code}`" in reference.COMPUTE.split("**Look again later.**", 1)[1]


def test_job_machine_error_has_a_directory_check():
    guide = reference.COMPUTE.split("`machine_error`", 1)
    assert len(guide) == 2 and "free space" in guide[1][:140]


def test_fleet_guide_sizes_one_measurement_for_eighteen_hosts():
    from dot_bridge.compute_download import SIZE
    from dot_bridge.compute_network import MEASURE_REQUESTS

    assert f"{18 * MEASURE_REQUESTS:,} HEAD requests" in reference.COMPUTE
    assert f"{18 * SIZE:,} measured download body bytes" in reference.COMPUTE
    assert "before staging guest inputs" in reference.COMPUTE


def test_relay_guide_explains_both_ways_and_limits():
    assert "public DERP server" in reference.COMPUTE
    assert "one extra round trip" in reference.COMPUTE
    assert "SSH tries the relay alone first" in reference.COMPUTE
    assert "large upload" in reference.COMPUTE
    assert "detached jobs" in reference.COMPUTE


def test_group_login_and_copy_paragraphs_are_short():
    import re

    for phrase in ("For the relay, the source", "SSH tries the relay alone", "A former member may still"):
        (paragraph,) = [p for p in reference.COMPUTE.split("\n\n") if phrase in p]
        sentences = re.split(r"(?<=[.?!])\s+", paragraph.strip())
        assert len(sentences) <= 6, phrase
        assert max(len(s.split()) for s in sentences) <= 25, phrase
