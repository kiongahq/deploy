"""Check the release rehearsal inputs without a cluster."""
from pathlib import Path
import re

import yaml

ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / "kind/ci/release"


def test_rehearsal_pulls_every_chart_image_by_digest():
    required = set(yaml.safe_load((ROOT / "helm/kionga/values.yaml").read_text())["images"])
    for name in ("images.yaml", "previous.yaml"):
        pins = yaml.safe_load((RELEASE / name).read_text())["images"]
        assert set(pins) == required
        for key, image in pins.items():
            assert re.fullmatch(rf"ghcr[.]io/kiongahq/{key}@sha256:[0-9a-f]{{64}}", image)
    assert "platform v0.2.5 " in (RELEASE / "images.yaml").read_text()
    workflow = yaml.safe_load((ROOT / ".github/workflows/release-rehearsal.yml").read_text())
    assert workflow["permissions"] == {"contents": "read", "packages": "read"}
    assert "pull_request_target" not in workflow[True]
    groups = workflow["jobs"]["pull"]["strategy"]["matrix"]["images"]
    keys = [key for group in groups for key in group.split()]
    assert sorted(keys) == sorted(required)
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            if "uses" in step:
                assert re.search(r"@[0-9a-f]{40}$", step["uses"])
