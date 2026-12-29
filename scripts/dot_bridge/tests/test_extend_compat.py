# SPDX-License-Identifier: 0BSD
import json

import pytest

from dot_bridge import cli


@pytest.mark.parametrize(("handles", "argument"), [(["dev"], "--ttl"), ([], "handle, --ttl")])
def test_extend_missing_lifetime_keeps_structured_error(tmp_path, capsys, handles, argument):
    assert cli.main(["--codex-home", str(tmp_path), "--json", "compute", "extend", *handles]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["reason"] == "validation_error"
    assert result["expected"] == {"required": True, "type": "string"}
    assert result["argument"] == argument
    assert "--to-most" in result["error"] and "--ttl" in result["error"]
