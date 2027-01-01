# SPDX-License-Identifier: 0BSD
"""A config.toml that could not be read is not the same as one without the setting."""

import pytest

from dot_bridge import compute_lifecycle as life
from dot_bridge import fileio


def test_a_failed_read_is_not_remembered(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text('[dot_bridge.compute]\nkeep_lead = "5h"\n')
    read = fileio.read_shared

    def busy(path, *args, **options):
        raise PermissionError(13, "busy", str(path))

    monkeypatch.setattr(fileio, "read_shared", busy)
    assert life.keep_lead({}, tmp_path) == life.KEEP_LEAD_S
    assert "config.toml" in life.profile_lead(tmp_path)[1]
    monkeypatch.setattr(fileio, "read_shared", read)
    assert life.keep_lead({}, tmp_path) == 18000
    assert life.profile_lead(tmp_path)[1] is None


@pytest.mark.parametrize("text", ["[dot_bridge.compute\n", 'keep_lead = "5h\n'], ids=["table", "string"])
def test_bad_toml_warns_like_a_bad_value(tmp_path, text):
    (tmp_path / "config.toml").write_text(text)
    assert life.keep_lead({}, tmp_path) == life.KEEP_LEAD_S
    warning = life.profile_lead(tmp_path)[1]
    for word in ("config.toml", "keep_lead", "30m to 330m"):
        assert word in (warning or ""), warning
