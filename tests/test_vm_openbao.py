"""The single-server install with the bundled OpenBao, the default for new installs: vm/up.py starts
OpenBao and its Agent, the Agent fills secrets_directory, and the file checks that
gate files an operator delivers gate these too. Nothing created the files before:
the install expected them in /run/kionga/secrets and stopped when they were missing.

The engine is a recording stand-in; the real containers run in the Compose secrets
workflow."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from test_production_deploy import ROOT, vm, vm_inputs
from test_vm_agent_teams import TOKEN, FakeReady, enabled, files

READY = "openbao initialized=true sealed=false"
SERVICES = "gateway\ncaddy\nopenbao\nopenbao-agent\n"


def inputs(tmp_path, teams=None, references=None, openbao=None, make_directory=False):
    """A deployment that chooses the bundled OpenBao, and no secret files."""
    path, data = vm_inputs(tmp_path)
    shutil.rmtree(data["secrets_directory"])
    if make_directory:
        Path(data["secrets_directory"]).mkdir()
    data.pop("secrets", None)
    state = tmp_path / "state"
    data["secrets"] = {"provider": "openbao", "openbao": {"state_directory": str(state), "wait_seconds": 1, **(openbao or {})}}
    if teams is not None:
        data["agent_teams"] = teams
    if references is not None:
        data["secret_references"] = references
    path.write_text(json.dumps(data))
    return path, data


def logged_in(data):
    approle = Path(data["secrets"]["openbao"]["state_directory"]) / "approle"
    approle.mkdir(parents=True)
    for name in ("role-id", "secret-id"):
        (approle / name).write_text("x")
        (approle / name).chmod(0o600)


class Engine:
    """Records every command. `up ... openbao-agent` renders the files, as the Agent would."""

    def __init__(self, monkeypatch, data, status=READY, render=None, mode=0o640, content=TOKEN):
        self.commands, self.status, self.mode, self.content = [], status, mode, content
        self.directory = Path(data["secrets_directory"])
        self.render = vm.secret_names(data) if render is None else render
        self.present_at_agent_start = None
        monkeypatch.setattr(vm.subprocess, "run", self.run)
        monkeypatch.setattr(vm.time, "sleep", lambda _: None)
        monkeypatch.setattr(vm.urllib.request, "urlopen", lambda *a, **k: FakeReady())

    def run(self, command, **kwargs):
        self.commands.append(command)
        text = " ".join(command)
        stdout = ""
        if "openbao-bootstrap.sh status" in text:
            stdout = self.status + "\n"
        elif text.endswith("config --services"):
            stdout = SERVICES
        elif text.endswith("--no-deps openbao-agent"):
            self.present_at_agent_start = sorted(path.name for path in self.directory.iterdir())
            for name in self.render:
                (self.directory / name).write_text(self.content)
                (self.directory / name).chmod(self.mode)
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    def index(self, text):
        return next(i for i, command in enumerate(self.commands) if text in " ".join(command))

    def ran(self, text):
        return any(text in " ".join(command) for command in self.commands)


def run_main(monkeypatch, path, *flags):
    monkeypatch.setattr("sys.argv", ["up.py", str(path), *flags])
    vm.main()


# Settings ------------------------------------------------------------------------

def test_an_omitted_secrets_block_keeps_delivered_files(tmp_path):
    # Regression: a deployment file written before OpenBao was bundled switched to
    # OpenBao on upgrade and stopped until someone bootstrapped it.
    path, data = vm_inputs(tmp_path)
    data.pop("secrets", None)
    path.write_text(json.dumps(data))
    assert vm.secret_settings(data) == {"provider": "files"}
    assert vm.secret_settings({"secrets": {}}) == {"provider": "files"}
    assert files(vm.compose_command(path)) == ["compose.yaml"]
    assert not [name for name in vm.deployment_environment(path) if "OPENBAO" in name]


def test_openbao_uses_the_shared_image_pin(tmp_path):
    path, data = inputs(tmp_path)
    data["secrets"] = {"provider": "openbao"}
    settings = vm.secret_settings(data)
    pins = dict(line.split("=", 1) for line in (ROOT / "helm/prerequisites/versions.env").read_text().splitlines()
                if "=" in line and not line.startswith("#"))
    assert settings["provider"] == "openbao"
    assert settings["image"] == f"quay.io/openbao/openbao:{pins['OPENBAO_VERSION']}@{pins['OPENBAO_IMAGE_DIGEST']}"
    assert settings["image"] == yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]["openbao"]["image"]
    assert settings["state_directory"] == "/etc/kionga/openbao" and settings["render_interval_seconds"] == 60
    assert files(vm.compose_command(path))[-1] == "compose.openbao.yaml"


def test_the_files_provider_leaves_openbao_out(tmp_path):
    path, data = vm_inputs(tmp_path)
    assert vm.secret_settings(data) == {"provider": "files"}
    assert files(vm.compose_command(path)) == ["compose.yaml"]
    assert not [name for name in vm.deployment_environment(path) if "OPENBAO" in name]


@pytest.mark.parametrize("block,message", [
    ({"provider": "vault"}, "secrets.provider must be openbao or files"),
    ({"backend": "openbao"}, "secrets accepts only"),
    ({"provider": "openbao", "openbao": {"image": "quay.io/openbao/openbao:latest"}}, "pinned to a verified SHA256"),
    ({"provider": "openbao", "openbao": {"state_directory": "relative/path"}}, "absolute path"),
    ({"provider": "openbao", "openbao": {"dev_mode": True}}, "secrets.openbao accepts only"),
    ({"provider": "openbao", "openbao": {"render_interval_seconds": 0}}, "whole number from 1 to 86400"),
    ({"provider": "openbao", "openbao": {"wait_seconds": "60"}}, "whole number from 1 to 3600"),
    ({"provider": "files", "openbao": {"state_directory": "/etc/kionga/openbao"}}, "needs secrets.provider openbao"),
    ("openbao", "secrets accepts only"),
])
def test_unsafe_secret_settings_are_refused(block, message):
    with pytest.raises(ValueError, match=message):
        vm.secret_settings({"secrets": block})


def test_the_example_chooses_openbao_for_new_installs_and_every_key_is_known():
    data = json.loads((ROOT / "vm/deployment.example.json").read_text())
    assert set(data["secrets"]) <= vm.SECRET_KEYS and set(data["secrets"]["openbao"]) <= vm.OPENBAO_KEYS
    assert data["secrets"]["provider"] == "openbao"
    assert vm.secret_settings({"secrets": data["secrets"]})["provider"] == "openbao"


def test_each_file_comes_from_its_place_in_kv(tmp_path):
    references = {"files": ["KIONGA_KB_SECRET_SEARCH", "MLFLOW_TOKEN"]}
    _, data = inputs(tmp_path, enabled(), references)
    entries = {entry.file: (entry.path, entry.key) for entry in vm.openbao_entries(vm.secret_names(data))}
    assert entries == {
        "DATABASE_URL": ("gateway", "DATABASE_URL"), "OIDC_CLIENT_SECRET": ("gateway", "OIDC_CLIENT_SECRET"),
        "KIONGA_CREDENTIAL_KEY": ("gateway", "KIONGA_CREDENTIAL_KEY"), "KIONGA_INTERNAL_TOKEN": ("shared", "KIONGA_INTERNAL_TOKEN"),
        "KIONGA_DESIGNER_RUNNER_TOKEN": ("agent-designer", "KIONGA_DESIGNER_RUNNER_TOKEN"),
        "TRACE_PROXY_PROJECT_KEY": ("tracing", "TRACE_PROXY_PROJECT_KEY"), "TRACE_PROXY_KEYS": ("tracing", "TRACE_PROXY_KEYS"),
        "LLM_UPSTREAM_API_KEY": ("tracing", "LLM_UPSTREAM_API_KEY"), "KIONGA_SANDBOX_TOKEN": ("sandbox", "KIONGA_SANDBOX_TOKEN"),
        "KIONGA_KB_SECRET_SEARCH": ("secret-references", "KIONGA_KB_SECRET_SEARCH"), "MLFLOW_TOKEN": ("secret-references", "MLFLOW_TOKEN"),
    }
    assert set(vm.KV_PATHS) == {*vm.REQUIRED_SECRETS, *vm.TEAM_SECRETS, *vm.SANDBOX_SECRETS}


# The file checks stay the gate ------------------------------------------------------

def test_missing_files_still_stop_a_deployment_that_is_checked(tmp_path):
    path, _ = inputs(tmp_path)
    with pytest.raises(ValueError, match="secrets_directory .* does not exist"):
        vm.deployment_environment(path)
    path, _ = inputs(tmp_path, make_directory=True)
    with pytest.raises(ValueError, match="missing or empty secret file: DATABASE_URL"):
        vm.deployment_environment(path)
    env = vm.deployment_environment(path, check_secrets=False)
    assert env["KIONGA_OPENBAO_STATE_DIR"] == str(tmp_path / "state") and "sha256:" in env["KIONGA_OPENBAO_IMAGE"]


def test_the_agent_fills_an_empty_directory_and_the_platform_starts(tmp_path, monkeypatch):
    # Regression: nothing used to create these files, so this start stopped at
    # "missing or empty secret file" (or at the missing directory after a reboot).
    path, data = inputs(tmp_path)
    logged_in(data)
    engine = Engine(monkeypatch, data)
    run_main(monkeypatch, path)
    directory = Path(data["secrets_directory"])
    assert sorted(p.name for p in directory.iterdir()) == sorted(vm.REQUIRED_SECRETS)
    order = [engine.index(text) for text in ("openbao-bootstrap.sh tls", "compose.openbao.yaml pull --quiet openbao",
                                              "--pull never openbao", "openbao-bootstrap.sh status --compose kionga-public",
                                              "--no-deps openbao-agent")]
    order += [next(i for i, command in enumerate(engine.commands) if command[-1] == "pull"), engine.index("--no-deps gateway caddy")]
    assert order == sorted(order)
    # OpenBao is never recreated: that would seal it on every deploy.
    recreated = [command for command in engine.commands if "--force-recreate" in command]
    assert [command[-1] for command in recreated] == ["openbao-agent", "caddy"]
    assert all("openbao" not in command[command.index("--no-deps") + 1:] for command in recreated[1:])
    state = tmp_path / "state"
    config = (state / "agent" / "agent.hcl").read_text()
    assert config.count("template {") == 4 and 'perms                = "0640"' in config
    assert f'destination          = "/run/kionga/secrets/DATABASE_URL"' in config
    assert (state / "agent" / "expected-files").read_text().splitlines() == [f"/run/kionga/secrets/{name}" for name in vm.REQUIRED_SECRETS]


@pytest.mark.parametrize("status", ["openbao initialized=false sealed=true", "openbao initialized=true sealed=true", ""])
def test_a_sealed_or_new_openbao_stops_the_start_and_says_what_to_run(tmp_path, monkeypatch, status):
    path, data = inputs(tmp_path, enabled(sandbox=False))
    logged_in(data)
    engine = Engine(monkeypatch, data, status=status)
    with pytest.raises(RuntimeError) as failure:
        run_main(monkeypatch, path)
    message = str(failure.value)
    state = tmp_path / "state"
    assert "OpenBao is not ready" in message and "The platform was not started or changed" in message
    assert (f"scripts/openbao-bootstrap.sh all --compose kionga-public --key-file KEYS --approle-dir {state}/approle "
            "--agent-path agent-designer --agent-path gateway --agent-path shared --agent-path tracing") in message
    assert "scripts/openbao-bootstrap.sh unseal --compose kionga-public --key-file KEYS" in message
    assert "kionga/tracing LLM_UPSTREAM_API_KEY" in message and '"secrets": {"provider": "files"}' in message
    assert not engine.ran("openbao-agent") and not engine.ran("--force-recreate")


def test_the_agent_runs_as_the_deploy_user_in_the_platform_group(tmp_path):
    path, _ = inputs(tmp_path)
    env = vm.deployment_environment(path, check_secrets=False)
    assert env["KIONGA_OPENBAO_AGENT_USER"] == f"{os.getuid()}:65532"


@pytest.mark.parametrize("problem,message", [("owner", "belongs to another user"), ("mode", "readable by group or others")])
def test_login_files_the_agent_could_not_read_or_others_could_stop_the_start(tmp_path, monkeypatch, problem, message):
    # The Agent has no capability, so a login file another user owns would leave it
    # unable to log in, and the platform would wait for files that never come.
    path, data = inputs(tmp_path)
    logged_in(data)
    if problem == "owner":
        other = os.getuid() + 1
        monkeypatch.setattr(vm.os, "getuid", lambda: other)
    else:
        (Path(data["secrets"]["openbao"]["state_directory"]) / "approle" / "secret-id").chmod(0o640)
    engine = Engine(monkeypatch, data)
    with pytest.raises(RuntimeError, match=message):
        run_main(monkeypatch, path)
    assert not engine.ran("openbao-agent") and not engine.ran("--force-recreate")


def test_an_agent_without_its_login_files_stops_the_start(tmp_path, monkeypatch):
    path, data = inputs(tmp_path)
    engine = Engine(monkeypatch, data)
    with pytest.raises(RuntimeError, match="the Agent has no role-id and secret-id"):
        run_main(monkeypatch, path)
    assert not engine.ran("--force-recreate")


def test_a_secret_missing_in_openbao_stops_the_start_and_names_where_it_goes(tmp_path, monkeypatch):
    path, data = inputs(tmp_path)
    logged_in(data)
    engine = Engine(monkeypatch, data, render=["DATABASE_URL", "OIDC_CLIENT_SECRET"])
    with pytest.raises(RuntimeError) as failure:
        run_main(monkeypatch, path)
    message = str(failure.value)
    assert "did not render: KIONGA_INTERNAL_TOKEN, KIONGA_CREDENTIAL_KEY" in message
    assert "kionga/shared KIONGA_INTERNAL_TOKEN, kionga/gateway KIONGA_CREDENTIAL_KEY" in message
    assert "docker compose -p kionga-public logs openbao-agent" in message
    assert not engine.ran("--no-deps gateway")


def test_files_from_an_earlier_render_are_never_accepted(tmp_path, monkeypatch):
    # A stale file would pass the checks although OpenBao no longer serves it.
    path, data = inputs(tmp_path, make_directory=True)
    logged_in(data)
    directory = Path(data["secrets_directory"])
    for name in vm.REQUIRED_SECRETS:
        (directory / name).write_text("stale")
        (directory / name).chmod(0o640)
    (directory / "DATABASE_URL").unlink()
    (directory / "DATABASE_URL").mkdir()  # left by an engine that found no bind source
    (directory / "operator-notes").write_text("kept")
    engine = Engine(monkeypatch, data, render=[])
    with pytest.raises(RuntimeError, match="did not render: DATABASE_URL, OIDC_CLIENT_SECRET"):
        run_main(monkeypatch, path)
    assert engine.present_at_agent_start == ["operator-notes"]


@pytest.mark.parametrize("mode,content,message", [
    (0o644, TOKEN, "secret files must not be world-accessible"),
    (0o640, "short", "must be at least 32 characters"),
])
def test_rendered_files_pass_the_same_checks_as_delivered_ones(tmp_path, monkeypatch, mode, content, message):
    path, data = inputs(tmp_path, enabled())
    logged_in(data)
    engine = Engine(monkeypatch, data, mode=mode, content=content)
    with pytest.raises(ValueError, match=message):
        run_main(monkeypatch, path)
    assert not engine.ran("--no-deps gateway") and not engine.ran("check-sandbox-runtime")


def test_secrets_only_renders_checks_and_stops(tmp_path, monkeypatch, capsys):
    path, data = inputs(tmp_path)
    logged_in(data)
    engine = Engine(monkeypatch, data)
    run_main(monkeypatch, path, "--secrets-only")
    out = capsys.readouterr().out
    assert f"OpenBao rendered and the installer accepted {len(vm.secret_names(data))} secret files" in out
    assert "DATABASE_URL" not in out
    assert engine.ran("--no-deps openbao-agent") and not engine.ran("--no-deps gateway")
    (tmp_path / "files").mkdir()
    path, _ = vm_inputs(tmp_path / "files")
    with pytest.raises(ValueError, match="--secrets-only needs the bundled OpenBao"):
        run_main(monkeypatch, path, "--secrets-only")


def test_validate_only_and_stop_start_nothing(tmp_path, monkeypatch, capsys):
    path, data = inputs(tmp_path)
    engine = Engine(monkeypatch, data)
    run_main(monkeypatch, path, "--validate-only")
    assert "checked when OpenBao has rendered them" in capsys.readouterr().out
    assert [command[-2:] for command in engine.commands] == [["config", "--quiet"]]
    run_main(monkeypatch, path, "--stop")
    assert engine.commands[-1][-1] == "stop" and not engine.ran(" up ")
    assert not Path(data["secrets_directory"]).exists() and not (tmp_path / "state").exists()


def test_a_directory_that_cannot_be_created_is_explained(tmp_path, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root can create any directory")
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    path, data = inputs(tmp_path, openbao={"state_directory": str(locked / "openbao")})
    engine = Engine(monkeypatch, data)
    with pytest.raises(RuntimeError, match="cannot create .*locked/openbao; create it as root"):
        run_main(monkeypatch, path)
    assert not engine.ran(" up ")


# Compose ----------------------------------------------------------------------------

def test_the_openbao_file_never_enables_dev_mode_or_publishes_a_port():
    services = yaml.safe_load((ROOT / "vm/compose.openbao.yaml").read_text())
    assert set(services["services"]) == set(vm.OPENBAO_SERVICES) and services["name"] == vm.PROJECT
    for name, service in services["services"].items():
        assert "ports" not in service and service["networks"] == ["openbao"], name
        assert service["read_only"] is True and service["cap_drop"] == ["ALL"], name
        assert service["security_opt"] == ["no-new-privileges:true"], name
        assert service["image"].startswith("${KIONGA_OPENBAO_IMAGE:?"), name
        assert "docker.sock" not in json.dumps(service), name
    assert services["networks"] == {"openbao": {"internal": True}}
    agent = services["services"]["openbao-agent"]
    # The deploy user in the platform group, with no capability at all: it owns
    # what the Agent reads and writes, so root is never needed.
    assert agent["user"] == "${KIONGA_OPENBAO_AGENT_USER:?supply through vm/up.py}" and "cap_add" not in agent
    assert "${KIONGA_SECRETS_DIR:?supply through vm/up.py}:/run/kionga/secrets" in agent["volumes"]
    assert yaml.safe_load((ROOT / "vm/compose.yaml").read_text())["services"]["gateway"]["networks"] == ["backend"]


def rendered(command, env):
    if not shutil.which("docker"):
        pytest.skip("Docker Compose is required for VM configuration validation")
    result = subprocess.run([*command, "config", "--format", "json"], capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_compose_resolves_before_any_secret_file_exists(tmp_path):
    path, data = inputs(tmp_path, enabled())
    env = vm.deployment_environment(path, check_secrets=False)
    full = rendered(vm.compose_command(path), env)
    assert full["name"] == vm.PROJECT and set(vm.OPENBAO_SERVICES) < set(full["services"])
    for name, service in full["services"].items():
        assert ("openbao" in service.get("networks", {})) == (name in vm.OPENBAO_SERVICES), name
        assert "ports" not in service or name == "caddy", name
    agent = full["services"]["openbao-agent"]
    mounts = {volume["target"]: volume["source"] for volume in agent["volumes"]}
    assert mounts["/run/kionga/secrets"] == data["secrets_directory"]
    assert mounts["/kionga/approle"] == str(tmp_path / "state" / "approle")
    assert mounts["/kionga/agent-healthcheck.sh"] == str(ROOT / "config/openbao/agent-healthcheck.sh")
    server = full["services"]["openbao"]
    assert {volume["target"]: volume["source"] for volume in server["volumes"]}["/etc/openbao/server.hcl"] == str(ROOT / "config/openbao/server.hcl")
    # The file vm/up.py starts first, by itself, is the same project and the same two services.
    alone = rendered(vm.openbao_compose(), env)
    assert alone["name"] == vm.PROJECT and set(alone["services"]) == set(vm.OPENBAO_SERVICES)
    assert alone["services"]["openbao"]["image"] == server["image"] == env["KIONGA_OPENBAO_IMAGE"]
