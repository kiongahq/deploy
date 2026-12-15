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
    assert "platform v0.2.6 " in (RELEASE / "images.yaml").read_text()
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


def test_release_stage_uses_only_verified_pins_and_isolated_credentials():
    workflow = yaml.safe_load((ROOT / '.github/workflows/release-rehearsal.yml').read_text())
    stage = workflow['jobs']['stage']
    assert stage['needs'] == 'pull'
    assert stage['if'] == workflow['jobs']['pull']['if']
    assert 'head.repo.full_name == github.repository' in stage['if']
    assert stage['env']['REHEARSE'] == 'true' and stage['env']['PUBLISHED_IMAGES'] == 'true'
    commands = '\n'.join(step.get('run', '') for step in stage['steps'])
    for required in ['sha256sum -c', 'scripts/kind-ci-up.sh', 'scripts/rehearse-release.sh', 'function-schedule']:
        assert required in commands
    assert 'docker push' not in commands and 'upload-artifact' not in str(stage)
    assert all('GH_TOKEN' not in step.get('env', {}) or 'docker login' in step['run'] for step in stage['steps'])
    script = (ROOT / 'scripts/kind-ci-up.sh').read_text()
    assert 'pull_secret kionga-system' in script and 'pull_secret kionga-workloads' in script
    assert 'imagePullSecrets: [{name: ghcr-pull}]' in script
    assert 'kind/ci/release/images.yaml' in script and 'kind/ci/release/previous.yaml' in script
    assert '"$OUT/previous-operator"' in script


def test_pull_credentials_are_not_platform_secrets():
    helper = (RELEASE / 'registry.sh').read_text()
    assert 'github-hosted' in helper and 'kind-kionga-e2e' in helper
    assert 'PUBLISHED_IMAGES' in helper and 'REHEARSE' in helper
    assert 'kionga-system || $1 == kionga-workloads' in helper
    assert 'create secret docker-registry ghcr-pull' in helper
    assert 'create secret generic' not in helper and '--docker-password' not in helper
    assert '--from-file=".dockerconfigjson=$RUNNER_TEMP/registry/config.json"' in helper
