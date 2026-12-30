"""Timing sites inherited from a fixture must appear under the consuming test."""

from timing_cases import cases


def test_imported_fixture_and_helper_are_attributed(tmp_path):
    (tmp_path / "harness.py").write_text(
        "def ready():\n    while pending():\n        time.sleep(.1)\n@pytest.fixture\ndef remote():\n    ready()\n"
    )
    (tmp_path / "test_sample.py").write_text(
        "from harness import remote as connection\ndef test_slow(connection): pass\ndef test_fast(): pass\n"
    )
    assert list(cases(tmp_path)) == [("test_sample.py::test_slow", "harness.py", 3, "ready", 0.1, "while pending()")]
