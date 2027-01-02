# SPDX-License-Identifier: 0BSD
import pytest

from dot_bridge.errors import ValidationError


def test_snapshot(tmp_path):
    from dot_bridge.compute_spec import load, differs

    p = tmp_path / ".dot_bridge/specs/demo.toml"
    p.parent.mkdir(parents=True)
    p.write_text('version=1\n[[file]]\nfrom="sample"\nto="~/example"\n')
    src = p.with_name("sample")
    src.write_text("first")
    saved = load(tmp_path, "demo")
    assert not differs(saved)
    src.write_text("second")
    assert differs(saved)
    assert saved["files"][0] == "Zmlyc3Q="


@pytest.mark.parametrize(
    "extra,fragment",
    [
        ("[[secret]]", "comes with a later version"),
        ("[replace]", "comes with a later version"),
        ("[system]\npakages=[]", "line 3.*packages"),
        ("[git]\nname=4", "name"),
        ("[[repo]]\nurl='ext::foo'\npath='/tmp/a'", "url"),
        ("[system]\npackages=['-y']", "packages"),
        ("[system]\npackages=['editor-']", "packages"),
    ],
)
def test_invalid(tmp_path, extra, fragment):
    from dot_bridge.compute_spec import load

    p = tmp_path / "m.toml"
    p.write_text("version=1\n" + extra)
    with pytest.raises(ValidationError, match=fragment):
        load(tmp_path, p)


def test_secret_never_echoed(tmp_path):
    from dot_bridge.compute_spec import load

    value = "ghp_" + "Z" * 30
    p = tmp_path / "s.toml"
    p.write_text("version=1\n# " + value)
    with pytest.raises(ValidationError) as error:
        load(tmp_path, p)
    assert value not in str(error.value)


def test_check_through_parser(tmp_path):
    from types import SimpleNamespace
    from dot_bridge.cli import _build_parser
    from dot_bridge.compute_spec import command

    p = tmp_path / "machine.toml"
    p.write_text('version=1\n[machine]\nttl="1h"')
    args = _build_parser().parse_args(["compute", "spec", "check", str(p), "--json"])
    report, code = command(SimpleNamespace(home=tmp_path), args)
    assert code == 0 and report["valid"]


def test_repository_timeout(tmp_path):
    from dot_bridge.compute_spec import load

    path = tmp_path / "m.toml"
    path.write_text("version=1\n[[repo]]\nurl='/source'\npath='checkout'\ntimeout='5m'")
    assert load(tmp_path, path)["spec"]["repo"][0]["timeout"] == "5m"


def test_check_reports_external_inputs(tmp_path):
    from types import SimpleNamespace
    from dot_bridge.compute_spec import command

    folder = tmp_path / "project"
    folder.mkdir()
    source = tmp_path / "sample"
    source.write_text("contents")
    path = folder / "machine.toml"
    path.write_text("version=1\n[[file]]\nfrom='../sample'\nto='sample'")
    args = SimpleNamespace(spec_action="check", source=path, as_json=True)
    output, code = command(SimpleNamespace(home=tmp_path), args)
    assert code == 0 and output["external_files"] == [str(source)]
    args.as_json = False
    assert str(source) in command(SimpleNamespace(home=tmp_path), args)[0]


@pytest.mark.parametrize("kind", ["comment", "escaped", "included"])
def test_credential_location(tmp_path, kind):
    from dot_bridge.compute_spec import load

    token = "ghp_" + "Z" * 30
    path = tmp_path / "machine.toml"
    expected = path
    if kind == "comment":
        path.write_text("version=1\n\n# " + token)
    elif kind == "escaped":
        path.write_text('version=1\n[note]\npurpose="\\u0067' + token[1:] + '"')
    else:
        path.write_text("version=1\n[[file]]\nfrom='input'\nto='dest'")
        expected = tmp_path / "input"
        expected.write_text("first\nsecond\n" + token)
    with pytest.raises(ValidationError) as error:
        load(tmp_path, path)
    assert expected.name in str(error.value) and "line 3" in str(error.value)
    assert token not in str(error.value)


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-32"])
def test_wide_text_checked_before_snapshot(tmp_path, encoding):
    from dot_bridge.compute_spec import load

    value = "ghp_" + "Z" * 30
    (tmp_path / "input").write_bytes(("line\n" + value).encode(encoding))
    path = tmp_path / "machine.toml"
    path.write_text("version=1\n[[file]]\nfrom='input'\nto='dest'")
    with pytest.raises(ValidationError, match="input, line 2") as error:
        load(tmp_path, path)
    assert value not in str(error.value)


def test_status_does_not_revalidate_machine_options(tmp_path, monkeypatch):
    from dot_bridge import compute_spec

    path = tmp_path / "m.toml"
    path.write_text("version=1\n[machine]\nttl='2h'")
    saved = compute_spec.load(tmp_path, path)
    monkeypatch.setattr(compute_spec, "machine_actions", lambda: pytest.fail("status rebuilt the CLI"))
    assert not compute_spec.differs(saved)
    path.write_text("version=1\n[machine]\nttl='3h'")
    assert compute_spec.differs(saved)


def test_status_handles_replaced_input(tmp_path):
    import os
    import json
    import subprocess
    import sys
    from dot_bridge.compute_spec import load

    if not hasattr(os, "mkfifo"):
        pytest.skip("POSIX FIFO")
    source = tmp_path / "data"
    source.write_text("initial")
    path = tmp_path / "m.toml"
    path.write_text("version=1\n[[file]]\nfrom='data'\nto='config'")
    saved = load(tmp_path, path)
    source.unlink()
    os.mkfifo(source)
    script = "import sys,json; from dot_bridge.compute_spec import differs; sys.exit(not differs(json.load(sys.stdin)))"
    subprocess.run([sys.executable, "-c", script], input=json.dumps(saved), text=True, check=True, timeout=3)
