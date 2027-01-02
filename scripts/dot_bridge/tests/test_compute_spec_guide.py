# SPDX-License-Identifier: 0BSD
import re
from dot_bridge.reference import COMPUTE
from dot_bridge.compute_spec import load


def test_both_machine_file_examples_pass_check(tmp_path):
    guide = COMPUTE.split("### Machine files", 1)[1].split("\n### ", 1)[0]
    samples = re.findall(r"\x60{3}toml\n(.*?)\n\x60{3}", guide, re.S)
    assert len(samples) == 2
    (tmp_path / "project.env").write_text("MODE=dev")
    for i, text in enumerate(samples):
        p = tmp_path / f"{i}.toml"
        p.write_text(text)
        assert load(tmp_path, p)["spec"]["version"] == 1
