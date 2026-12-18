"""Workflows that boot compose.yaml must provide what it requires: it has no
PostgreSQL default, and the nightly Pressure run failed on every job without one."""

import os
import re
import subprocess

import yaml

from test_production_deploy import ROOT


def test_every_compose_job_in_pressure_generates_a_postgres_password():
    workflow = yaml.safe_load((ROOT / ".github/workflows/pressure.yml").read_text())
    required = set(re.findall(r"\$\{(POSTGRES_PASSWORD):\?", (ROOT / "compose.yaml").read_text()))
    assert required == {"POSTGRES_PASSWORD"}
    for name, job in workflow["jobs"].items():
        scripts = "\n".join(step.get("run", "") for step in job["steps"])
        if "docker compose" not in scripts:
            continue
        assert re.search(r'postgres_password="\$\(openssl rand -hex \d+\)"', scripts), name
        assert 'echo "POSTGRES_PASSWORD=$postgres_password"' in scripts and '::add-mask::$postgres_password' in scripts, name
        assert scripts.index("POSTGRES_PASSWORD=") < scripts.index("docker compose"), name


def test_the_compose_secrets_lane_runs_the_live_smoke_with_pinned_actions():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    job = workflow["jobs"]["compose-secrets"]
    assert job["runs-on"] == "ubuntu-latest" and job["env"]["KIONGA_ENGINE"] == "docker"
    runs = [step.get("run", "") for step in job["steps"]]
    assert "bash scripts/compose-secrets-smoke.sh" in runs
    for step in job["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", step["uses"]), step["uses"]
    smoke = (ROOT / "scripts/compose-secrets-smoke.sh").read_text()
    # The same code as make local-up SECRETS=openbao, run twice, then the gateway and a rotation.
    assert smoke.count("ensure_openbao ||") == 2 and '[[ "$before" != "$after" ]]' in smoke
    assert "--rotate gateway/KIONGA_LOCAL_PASSWORD" in smoke and "--force-recreate gateway" in smoke


def test_the_gateway_transit_keyring_stays_off_outside_the_chart():
    # KIONGA_KEY_PROVIDER=openbao is not in a platform release yet: opt-in on the
    # chart only, never set by Compose, the single-server install or a CI lane.
    names = ["compose.yaml", "compose.secrets.yaml", "compose.public.yaml", "compose.public.secrets.yaml",
             *[str(path.relative_to(ROOT)) for path in (ROOT / "vm").glob("compose*.yaml")],
             *[str(path.relative_to(ROOT)) for path in (ROOT / ".github/workflows").glob("*.yml")],
             "scripts/compose-secrets-smoke.sh", "scripts/local-up.sh", "public-up.sh", "vm/up.py"]
    for name in names:
        text = (ROOT / name).read_text()
        assert "KIONGA_KEY_PROVIDER" not in text and "OPENBAO_TRANSIT_KEY" not in text, name


def test_the_configure_policy_lane_runs_against_the_pinned_openbao_and_cannot_skip():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    job = workflow["jobs"]["openbao-configure-policy"]
    pins = dict(line.split("=", 1) for line in (ROOT / "helm/prerequisites/versions.env").read_text().splitlines()
                if line and not line.startswith("#"))
    assert job["env"]["OPENBAO_CLI_VERSION"] == pins["OPENBAO_VERSION"]
    assert re.fullmatch(r"[0-9a-f]{64}", job["env"]["OPENBAO_CLI_SHA256"])
    runs = "\n".join(step.get("run", "") for step in job["steps"])
    assert "sha256sum -c" in runs and "tests/test_openbao_configure_policy_live.py" in runs
    live = next(step for step in job["steps"] if "test_openbao_configure_policy_live" in step.get("run", ""))
    assert live["env"]["KIONGA_REQUIRE_BAO"] == "1" and live["env"]["KIONGA_TEST_POSTGRES"]
    for step in job["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", step["uses"]), step["uses"]


def test_pressure_can_validate_an_exact_runner_revision_with_strict_training_evidence():
    workflow = yaml.safe_load((ROOT / ".github/workflows/pressure.yml").read_text())
    for name in ("stack", "build"):
        steps = workflow["jobs"][name]["steps"]
        pin = next(step for step in steps if "RUNNER_SHA" in step.get("env", {}))
        assert pin["env"]["RUNNER_SHA"] == "${{ inputs.pipeline_runner_sha }}"
        assert pin["env"]["WORKSPACE_SHA"] == "${{ inputs.workspace_sha }}"
        script = pin["run"]
        assert 'bash scripts/pressure-revisions.sh' in script
        assert 'echo "REQUIRE_RUNNER_LOGS=1" >> "$GITHUB_ENV"' in script
        assert steps.index(pin) < next(i for i, step in enumerate(steps) if "docker compose" in step.get("run", ""))

def test_pressure_refuses_skewed_mlflow_or_non_sha_revisions(tmp_path):
    src = tmp_path / "src"
    (src / "pipeline-runner").mkdir(parents=True)
    (src / "workspace/jupyter").mkdir(parents=True)
    version = re.search(r"^ARG MLFLOW_VERSION=v(\S+)$", (ROOT / "mlflow/Dockerfile").read_text(), re.M)[1]
    assert f"mlflow=={version}" in (ROOT / "CONTRIBUTING.md").read_text()
    req = src / "pipeline-runner/requirements.txt"
    image = src / "workspace/jupyter/Dockerfile"
    req.write_text(f"mlflow=={version}\n")
    image.write_text(f'    "mlflow=={version}"\n')

    def check(runner="", workspace=""):
        env = dict(os.environ, KIONGA_SRC=str(src), RUNNER_SHA=runner, WORKSPACE_SHA=workspace)
        return subprocess.run(["bash", "scripts/pressure-revisions.sh"], cwd=ROOT, env=env, capture_output=True, text=True)

    assert check().returncode == 0
    for bad in [check(runner="main"), check(workspace="--help")]:
        assert bad.returncode and "full commit SHA" in bad.stderr
    image.write_text('    "mlflow==0.0.0"\n')
    assert check().returncode
    image.write_text(f'    "mlflow=={version}"\n')
    req.write_text("mlflow==0.0.0\n")
    assert check().returncode
