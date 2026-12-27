"""Release notes start from a commit that must exist on this branch."""

import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)


def test_last_release_sha_is_a_release_on_this_branch():
    anchor = json.loads((ROOT / "release-please-config.json").read_text()).get("last-release-sha")
    if anchor is None:
        return  # release-please falls back to the latest release tag
    assert len(anchor) == 40
    if git("rev-parse", "--is-shallow-repository").stdout.strip() != "false":
        pytest.skip("needs full history")
    assert git("merge-base", "--is-ancestor", anchor, "HEAD").returncode == 0
    assert git("log", "-1", "--format=%s", anchor).stdout.startswith("chore(main): release ")
