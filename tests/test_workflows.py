"""Workflows that boot compose.yaml must provide what it requires: it has no
PostgreSQL default, and the nightly Pressure run failed on every job without one."""

import re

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
