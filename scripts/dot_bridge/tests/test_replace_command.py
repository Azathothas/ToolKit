from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("words", [["dev"], ["--unfit"]])
def test_cli_replace_requires_explicit_target(words):
    from dot_bridge.cli import _build_parser

    parser = _build_parser()
    args = parser.parse_args(["compute", "replace", *words, "--json"])
    assert args.compute_action == "replace" and args.as_json
    for invalid in ([], ["dev", "--unfit"]):
        with pytest.raises(SystemExit):
            parser.parse_args(["compute", "replace", *invalid])


def test_no_capacity_calls_no_admission(monkeypatch, tmp_path):
    from dot_bridge import compute_replace as replace

    manager = SimpleNamespace(path=tmp_path / "leases.json")
    monkeypatch.setattr(replace, "snapshot", lambda *a, **kw: [dict(handle="old", alias="dev", generation="old")])
    monkeypatch.setattr(replace, "reserve", lambda m, item: item.update(outcome="no_free_configuration"))
    monkeypatch.setattr(replace.candidates, "admit", lambda *a: pytest.fail("allocated"))
    report, code = replace.command(manager, "dev")
    assert code == 1
    assert report["machines"][0]["reason"] == "no_free_configuration"
    assert not report["machines"][0]["candidates"][0].get("handle")
