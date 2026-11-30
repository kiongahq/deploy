"""The secrets profile of compose.yaml: OpenBao and its Agent deliver secrets as
files, and each such secret has one source.

One table, COMPOSE_SECRETS in scripts/openbao_agent.py, lists the secrets OpenBao
owns. These tests hold the overlay (compose.secrets.yaml), the Agent configuration,
the public preflight, local-up.sh and public-up.sh to it: the service reads the
file, the variable that carried the value is gone, and a value left in .env or the
shell stops the start with a message that names the variable and never its value."""

import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess

import pytest
import yaml

from test_sso import PUBLIC_ENV, ROOT, compose_config

spec = importlib.util.spec_from_file_location("openbao_agent", ROOT / "scripts/openbao_agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)

PREFLIGHT = ROOT / "scripts" / "public-preflight.sh"
SECRET_VALUE = "value-that-must-never-be-printed-0123456789"
OWNED = agent.compose_names()
# In public mode these four are what .env calls the owned secrets; the other two
# names (the local Dex variable and the credential key) are optional there.
PUBLIC_OWNED = ("DEX_CLIENT_SECRET", "KIONGA_LOCAL_PASSWORD", "KIONGA_SANDBOX_TOKEN", "KIONGA_DESIGNER_RUNNER_TOKEN")
# A new install's .env: .env.example sets KIONGA_SECRETS=openbao and leaves the owned secrets out.
OPENBAO_ENV = {**{k: v for k, v in PUBLIC_ENV.items() if k not in OWNED}, "KIONGA_SECRETS": "openbao"}
# The variable each reader took the value from before, and the one that names the file now.
READS = {
    ("gateway", "OIDC_CLIENT_SECRET"): ("OIDC_CLIENT_SECRET", "OIDC_CLIENT_SECRET_FILE"),
    ("dex", "OIDC_CLIENT_SECRET"): ("DEX_KIONGA_CLIENT_SECRET", "DEX_KIONGA_CLIENT_SECRET_FILE"),
    ("gateway", "KIONGA_LOCAL_PASSWORD"): ("KIONGA_LOCAL_PASSWORD", "KIONGA_LOCAL_PASSWORD_FILE"),
    ("gateway", "KIONGA_CREDENTIAL_KEY"): ("KIONGA_CREDENTIAL_KEY", "KIONGA_CREDENTIAL_KEY_FILE"),
    ("gateway", "KIONGA_SANDBOX_TOKEN"): ("KIONGA_SANDBOX_TOKEN", "KIONGA_SANDBOX_TOKEN_FILE"),
    ("sandbox-manager", "KIONGA_SANDBOX_TOKEN"): ("KIONGA_SANDBOX_TOKEN", "KIONGA_SANDBOX_TOKEN_FILE"),
    ("gateway", "KIONGA_AGENT_DESIGNER_RUNNER_TOKEN"): ("KIONGA_AGENT_DESIGNER_RUNNER_TOKEN", "KIONGA_AGENT_DESIGNER_RUNNER_TOKEN_FILE"),
    ("agent-designer-runner", "KIONGA_DESIGNER_RUNNER_TOKEN"): ("KIONGA_DESIGNER_RUNNER_TOKEN", "KIONGA_DESIGNER_RUNNER_TOKEN_FILE"),
}


def load(name):
    return yaml.safe_load((ROOT / name).read_text())


def readers():
    return [(service, name) for secret in agent.COMPOSE_SECRETS for service, name in secret.readers.items()]


def versions():
    text = (ROOT / "helm/prerequisites/versions.env").read_text()
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#"))


# The table and the files that follow it ------------------------------------------

def test_the_table_covers_every_reader_this_file_knows():
    assert set(readers()) == set(READS)


def test_openbao_is_the_pinned_image_and_never_dev_mode():
    pins = versions()
    image = f"quay.io/openbao/openbao:{pins['OPENBAO_VERSION']}@{pins['OPENBAO_IMAGE_DIGEST']}"
    services = load("compose.yaml")["services"]
    assert services["openbao"]["image"] == services["openbao-agent"]["image"] == image
    dev = re.compile(r"(^|[\s\"'\[,])-dev\b|BAO_DEV_|tls_disable|tls_skip_verify|BAO_SKIP_VERIFY")
    for name in ("compose.secrets.yaml", "vm/compose.openbao.yaml", "config/openbao/server.hcl", "config/openbao/server-entrypoint.sh"):
        assert not dev.search((ROOT / name).read_text()), name
    for name in ("openbao", "openbao-agent"):
        assert not dev.search(json.dumps(services[name])), name
    server = (ROOT / "config/openbao/server.hcl").read_text()
    assert 'storage "raft"' in server and "tls_cert_file" in server and "tls_key_file" in server
    assert 'api_addr     = "https://' in server and "http://" not in server


def test_openbao_and_its_agent_are_confined_and_off_by_default():
    compose = load("compose.yaml")
    for name in ("openbao", "openbao-agent"):
        service = compose["services"][name]
        assert service["profiles"] == ["secrets"], name
        assert "ports" not in service and service["networks"] == ["openbao"], name
        assert service["read_only"] is True and service["cap_drop"] == ["ALL"], name
        assert service["security_opt"] == ["no-new-privileges:true"], name
        assert not any("docker.sock" in str(volume) for volume in service["volumes"]), name
    assert compose["networks"]["openbao"] == {"internal": True}
    assert compose["services"]["openbao"]["cap_add"] == ["CHOWN", "DAC_OVERRIDE", "SETUID", "SETGID"]
    assert compose["services"]["openbao-agent"]["cap_add"] == ["DAC_OVERRIDE"]
    assert "openbao-data:/openbao/data" in compose["services"]["openbao"]["volumes"]
    assert compose["volumes"]["openbao-data"] is None  # a named volume on disk: Raft storage
    entrypoint = (ROOT / "config/openbao/server-entrypoint.sh").read_text()
    assert "exec su-exec openbao bao server -config=/etc/openbao/server.hcl" in entrypoint
    # Restoring a snapshot spools it to TMPDIR: the data volume, not the 16 MiB /tmp.
    exec_at = entrypoint.index("exec su-exec")
    assert "mkdir -p /openbao/data/.tmp" in entrypoint[:exec_at]
    assert "TMPDIR=/openbao/data/.tmp\nexport TMPDIR" in entrypoint[:exec_at]
    assert entrypoint.index("mkdir -p /openbao/data/.tmp") < entrypoint.index("chown -R openbao:openbao /run/openbao /openbao/data")


def test_each_reader_gets_its_own_tmpfs_volume_and_only_that():
    compose, overlay = load("compose.yaml"), load("compose.secrets.yaml")
    consumers = {service for service, _ in readers()}
    assert set(overlay["services"]) == consumers
    mounted = [volume for volume in compose["services"]["openbao-agent"]["volumes"] if volume.startswith("openbao-secrets-")]
    assert sorted(mounted) == sorted(f"openbao-secrets-{service}:/run/kionga/secrets/{service}" for service in consumers)
    for service in consumers:
        volume = compose["volumes"][f"openbao-secrets-{service}"]
        assert volume["driver_opts"]["type"] == "tmpfs" and "noexec" in volume["driver_opts"]["o"], service
        assert overlay["services"][service]["volumes"] == [f"openbao-secrets-{service}:/run/kionga/secrets:ro"], service
        assert overlay["services"][service]["depends_on"] == {"openbao-agent": {"condition": "service_healthy"}}, service
    # No other service of either file can see a secrets volume.
    for name, service in compose["services"].items():
        if name != "openbao-agent":
            assert not any("openbao-secrets-" in str(volume) for volume in service.get("volumes", [])), name


def test_only_the_reader_can_read_its_secret_files():
    # Regression: files were 0444 on a 0755 volume, so any user in a reader's
    # container could read them. Now the volume is root with the reader's group,
    # setgid 2750, and every rendered file is 0440.
    compose, overlay = load("compose.yaml"), load("compose.secrets.yaml")
    assert agent.COMPOSE_PERMS == "0440"
    assert set(agent.READER_USERS) == {service for service, _ in readers()}
    for service, user in agent.READER_USERS.items():
        options = dict(item.split("=", 1) for item in compose["volumes"][f"openbao-secrets-{service}"]["driver_opts"]["o"].split(",") if "=" in item)
        assert (options["uid"], options["gid"], options["mode"]) == ("0", user.split(":")[1], "2750"), service
        # The reader runs as exactly that user, pinned in one of the two files.
        pinned = overlay["services"][service].get("user") or compose["services"][service].get("user")
        assert pinned == user, service
    assert 'o: "size=1m,mode=0755' not in (ROOT / "compose.yaml").read_text()


def test_the_rendered_files_are_0440(tmp_path):
    result = subprocess.run(["python3", str(ROOT / "scripts/openbao_agent.py"), "render", "--out", str(tmp_path / "agent")],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    config = (tmp_path / "agent" / "agent.hcl").read_text()
    assert config.count('perms                = "0440"') == len(readers()) and '"0444"' not in config


@pytest.mark.parametrize("service,name", sorted(READS))
def test_the_reader_takes_the_file_and_loses_the_variable(service, name):
    # Regression: a local default left beside <NAME>_FILE stops the gateway ("set only one of").
    variable, file_variable = READS[(service, name)]
    base = load("compose.yaml")["services"][service]["environment"]
    overlay = load("compose.secrets.yaml")["services"][service]["environment"]
    # The variable exists in compose.yaml (a rename there must show up here) and is removed.
    assert variable in base, f"{service} no longer sets {variable} in compose.yaml"
    assert overlay[variable] == ""  # empty: every reader treats it as unset
    assert overlay[file_variable] == f"/run/kionga/secrets/{name}"
    assert len(overlay) == 2 * sum(1 for key in READS if key[0] == service)


def test_dex_reads_its_client_secret_from_the_file_when_one_is_named():
    command = load("compose.yaml")["services"]["dex"]["command"][0]
    assert command.startswith('if [ -n "$${DEX_KIONGA_CLIENT_SECRET_FILE:-}" ]; then '
                              'DEX_KIONGA_CLIENT_SECRET="$$(cat "$$DEX_KIONGA_CLIENT_SECRET_FILE")" && export DEX_KIONGA_CLIENT_SECRET; fi && gomplate')
    script = command.replace("$$", "$").split("gomplate")[0] + 'printf %s "$DEX_KIONGA_CLIENT_SECRET"'
    path = ROOT / "tests" / "conftest.py"  # any readable file
    result = subprocess.run(["sh", "-c", script], capture_output=True, text=True,
                            env={"PATH": os.environ["PATH"], "DEX_KIONGA_CLIENT_SECRET_FILE": str(path)})
    assert result.stdout == path.read_text().rstrip("\n")
    result = subprocess.run(["sh", "-c", script], capture_output=True, text=True,
                            env={"PATH": os.environ["PATH"], "DEX_KIONGA_CLIENT_SECRET": "from-the-environment"})
    assert result.stdout == "from-the-environment"


# The Agent configuration ---------------------------------------------------------

def test_agent_configuration_renders_one_file_per_reader_and_holds_no_value(tmp_path):
    result = subprocess.run(["python3", str(ROOT / "scripts/openbao_agent.py"), "render", "--out", str(tmp_path / "agent"), "--interval", "45"],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    config = (tmp_path / "agent" / "agent.hcl").read_text()
    expected = (tmp_path / "agent" / "expected-files").read_text().splitlines()
    assert sorted(expected) == sorted(f"/run/kionga/secrets/{service}/{name}" for service, name in readers())
    assert config.count("template {") == len(expected) and config.count("error_on_missing_key = true") == len(expected)
    for file in expected:
        assert f'destination          = "{file}"' in config
    assert r'{{ with secret \"kionga/data/gateway\" }}{{ .Data.data.OIDC_CLIENT_SECRET }}{{ end }}' in config
    assert r'{{ with secret \"kionga/data/agent-designer\" }}{{ .Data.data.KIONGA_DESIGNER_RUNNER_TOKEN }}{{ end }}' in config
    assert 'static_secret_render_interval = "45s"' in config and "exit_on_retry_failure         = true" in config
    assert 'method "approle"' in config and "remove_secret_id_file_after_reading = false" in config
    assert 'address = "https://openbao:8200"' in config and 'ca_cert = "/kionga/tls/ca.crt"' in config
    assert "sink" not in config.replace("no sink", "") and "tls_skip_verify" not in config
    for path in (tmp_path / "agent").iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_the_agent_policy_paths_are_exactly_the_paths_it_renders():
    assert agent.compose_paths() == sorted({entry.path for entry in agent.compose_entries()}) == ["agent-designer", "gateway", "sandbox"]
    # The operator chooses the break-glass password; nothing generates it.
    assert agent.compose_seeds() == ["gateway/OIDC_CLIENT_SECRET=hex:24", "gateway/KIONGA_CREDENTIAL_KEY=base64:32",
                                     "sandbox/KIONGA_SANDBOX_TOKEN=hex:24", "agent-designer/KIONGA_DESIGNER_RUNNER_TOKEN=hex:24"]


@pytest.mark.parametrize("entries,perms,interval,message", [
    ([], "0444", 60, "nothing to render"),
    ([agent.Entry("gateway/X", "gateway", "X")], "444", 60, "octal mode"),
    ([agent.Entry("gateway/X", "gateway", "X")], "0444", 0, "render interval"),
    ([agent.Entry("../X", "gateway", "X")], "0444", 60, "invalid or repeated file"),
    ([agent.Entry("gateway/X", "gateway", "X"), agent.Entry("gateway/X", "sandbox", "X")], "0444", 60, "invalid or repeated file"),
    ([agent.Entry("gateway/X", 'gateway" }}{{ secret "sys', "X")], "0444", 60, "invalid KV location"),
    ([agent.Entry("gateway/X", "gateway", "X }}{{ .Data")], "0444", 60, "invalid KV location"),
])
def test_agent_configuration_refuses_names_that_could_change_a_template(entries, perms, interval, message):
    with pytest.raises(ValueError, match=message):
        agent.agent_config(entries, perms, interval)


def test_the_health_check_passes_only_when_every_file_has_content(tmp_path):
    script = (ROOT / "config/openbao/agent-healthcheck.sh").read_text().replace("/etc/openbao/expected-files", str(tmp_path / "expected"))
    (tmp_path / "expected").write_text(f"{tmp_path}/a\n{tmp_path}/b\n")
    run = lambda: subprocess.run(["sh", "-c", script]).returncode
    assert run() == 1
    (tmp_path / "a").write_text("x")
    (tmp_path / "b").write_text("")
    assert run() == 1
    (tmp_path / "b").write_text("y")
    assert run() == 0


# The public preflight --------------------------------------------------------------

def run_preflight(env, shell="sh"):
    # The keys tests/conftest.py provides for rendering; the preflight requires them too.
    clean = {"PATH": os.environ["PATH"], **{name: os.environ[name] for name in (
        "TRACE_PROXY_PROJECT_KEY", "TRACE_PROXY_KEYS", "SERVING_OBJECTSTORE_ACCESS_KEY", "SERVING_OBJECTSTORE_SECRET_KEY",
        "BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY", "BLOG_MEDIA_OBJECTSTORE_SECRET_KEY")}}
    return subprocess.run([shell, str(PREFLIGHT)], capture_output=True, text=True, env={**clean, **env})


def test_preflight_and_the_table_name_the_same_secrets():
    listed = subprocess.run(["sh", str(PREFLIGHT), "--list-openbao"], capture_output=True, text=True, check=True).stdout.split()
    assert sorted(listed) == sorted(OWNED)
    assert set(PUBLIC_OWNED) <= set(OWNED)


def test_preflight_in_openbao_mode_passes_without_the_secrets_it_owns():
    result = run_preflight(OPENBAO_ENV)
    assert result.returncode == 0, result.stderr
    assert "public preflight: ok (secrets: openbao)" in result.stdout


def test_an_env_without_kionga_secrets_keeps_every_secret_in_env():
    # Regression: a .env written before OpenBao was bundled switched to OpenBao on
    # upgrade. Unset means env; only .env.example (new installs) chooses openbao.
    old = {k: v for k, v in PUBLIC_ENV.items() if k != "KIONGA_SECRETS"}
    result = run_preflight(old)
    assert result.returncode == 0, result.stderr
    assert "public preflight: ok (secrets: env)" in result.stdout
    result = run_preflight({k: v for k, v in old.items() if k != "KIONGA_LOCAL_PASSWORD"})
    assert result.returncode == 1 and "KIONGA_LOCAL_PASSWORD is not set" in result.stderr
    example = dict(line.split("=", 1) for line in (ROOT / ".env.example").read_text().splitlines()
                   if "=" in line and not line.startswith("#"))
    assert example["KIONGA_SECRETS"] == "openbao"


@pytest.mark.parametrize("name", OWNED)
def test_preflight_refuses_a_secret_openbao_owns_and_never_prints_it(name):
    result = run_preflight({**OPENBAO_ENV, name: SECRET_VALUE})
    assert result.returncode == 1
    assert f"{name} is set, but with the secrets profile it comes from OpenBao" in result.stderr
    assert SECRET_VALUE not in result.stdout + result.stderr


def test_preflight_still_refuses_everything_else_in_openbao_mode():
    result = run_preflight({**OPENBAO_ENV, "LANGFUSE_SALT": "kionga-local-salt"})
    assert result.returncode == 1 and "LANGFUSE_SALT uses a built-in local default" in result.stderr
    env = {k: v for k, v in OPENBAO_ENV.items() if k != "POSTGRES_PASSWORD"}
    result = run_preflight(env)
    assert result.returncode == 1 and "POSTGRES_PASSWORD is not set" in result.stderr


def test_preflight_env_mode_requires_the_same_secrets_in_env():
    assert run_preflight(PUBLIC_ENV).returncode == 0
    for name in PUBLIC_OWNED:
        env = {k: v for k, v in PUBLIC_ENV.items() if k != name}
        result = run_preflight(env)
        assert result.returncode == 1 and f"{name} is not set" in result.stderr, name
    result = run_preflight({**PUBLIC_ENV, "KIONGA_SECRETS": "vault"})
    assert result.returncode == 1 and "KIONGA_SECRETS must be openbao or env" in result.stderr


# Compose rendering (needs the Compose CLI) -----------------------------------------

LOCAL_FILES = ("compose.yaml", "compose.secrets.yaml")
PUBLIC_FILES = ("compose.yaml", "compose.public.yaml", "compose.secrets.yaml", "compose.public.secrets.yaml")


def render(files, env, profile=True):
    return compose_config(*files, env={**env, **({"COMPOSE_PROFILES": "secrets"} if profile else {})})


@pytest.mark.parametrize("files,env", [(LOCAL_FILES, {}), (PUBLIC_FILES, {**OPENBAO_ENV, "KIONGA_SECRETS_IN_OPENBAO": ""})])
def test_rendered_readers_have_the_file_and_not_the_variable(files, env):
    services = render(files, env)
    for (service, name), (variable, file_variable) in READS.items():
        environment = services[service]["environment"]
        assert environment[variable] == "", f"{service} still gets {variable}"
        assert environment[file_variable] == f"/run/kionga/secrets/{name}"
        mounts = [v for v in services[service]["volumes"] if v["target"] == "/run/kionga/secrets"]
        assert [(v["source"], v.get("read_only")) for v in mounts] == [(f"openbao-secrets-{service}", True)]
        assert services[service]["depends_on"]["openbao-agent"]["condition"] == "service_healthy"
    assert {"openbao", "openbao-agent"} <= set(services)
    assert "ports" not in services["openbao"] and "ports" not in services["openbao-agent"]


def test_without_the_profile_the_stack_has_no_openbao():
    services = render(("compose.yaml",), {}, profile=False)
    assert "openbao" not in services and "openbao-agent" not in services
    assert "KIONGA_LOCAL_PASSWORD" in services["gateway"]["environment"]
    assert "KIONGA_LOCAL_PASSWORD_FILE" not in services["gateway"]["environment"]


def test_public_preflight_gets_the_openbao_rules_only_from_the_overlay():
    env = {**OPENBAO_ENV, "KIONGA_SECRETS_IN_OPENBAO": ""}
    assert render(PUBLIC_FILES, env)["public-preflight"]["environment"]["KIONGA_SECRETS"] == "openbao"
    # Without compose.public.secrets.yaml the preflight requires every secret,
    # whatever .env says: it fails, and every service that waits for it stays down.
    services = compose_config("compose.yaml", "compose.public.yaml", env={**env, "KIONGA_SECRETS": "openbao"})
    preflight = services["public-preflight"]["environment"]
    assert preflight["KIONGA_SECRETS"] == "env" and preflight["KIONGA_LOCAL_PASSWORD"] == ""
    result = run_preflight({k: str(v) for k, v in preflight.items()})
    assert result.returncode == 1 and "KIONGA_LOCAL_PASSWORD is not set" in result.stderr


@pytest.mark.parametrize("name", PUBLIC_OWNED)
def test_public_config_still_fails_when_an_owned_secret_is_missing_without_openbao(name):
    env = {k: v for k, v in PUBLIC_ENV.items() if k != name}
    with pytest.raises(AssertionError, match=name):
        compose_config("compose.yaml", "compose.public.yaml", env=env)


def test_the_preflight_container_refuses_an_owned_secret_left_in_env():
    services = render(PUBLIC_FILES, {**OPENBAO_ENV, "KIONGA_SECRETS_IN_OPENBAO": "", "KIONGA_LOCAL_PASSWORD": SECRET_VALUE})
    result = run_preflight({k: str(v) for k, v in services["public-preflight"]["environment"].items()})
    assert result.returncode == 1 and "KIONGA_LOCAL_PASSWORD is set, but" in result.stderr
    assert SECRET_VALUE not in result.stdout + result.stderr


# local-up.sh and scripts/container.sh ----------------------------------------------

@pytest.fixture
def checkout(tmp_path):
    (tmp_path / "scripts").mkdir()
    for name in ("local-up.sh", "container.sh", "openbao_agent.py"):
        shutil.copy(ROOT / "scripts" / name, tmp_path / "scripts" / name)
    for name in ("compose.yaml", "compose.secrets.yaml", "compose.podman.yaml"):
        shutil.copy(ROOT / name, tmp_path / name)
    return tmp_path


def source(checkout, script, **environment):
    env = {"PATH": os.environ["PATH"], "HOME": str(checkout), **environment}
    return subprocess.run(["bash", "-c", f"source scripts/local-up.sh && {script}"], cwd=checkout, env=env,
                          capture_output=True, text=True, timeout=60)


def test_local_up_keeps_generated_secrets_by_default_and_remembers_openbao(checkout):
    result = source(checkout, 'select_secrets_mode ""; echo "$SECRETS_MODE"')
    assert result.returncode == 0 and result.stdout.strip() == "local", result.stderr
    assert source(checkout, 'select_secrets_mode openbao; echo "$SECRETS_MODE $KIONGA_SECRETS"').stdout.strip() == "openbao openbao"
    assert (checkout / ".local-state/secrets-mode").read_text() == "openbao\n"
    # Remembered for the next start; the flag or the variable changes it again.
    assert source(checkout, 'select_secrets_mode ""; echo "$SECRETS_MODE"').stdout.strip() == "openbao"
    assert source(checkout, 'select_secrets_mode ""; echo "$SECRETS_MODE"', KIONGA_SECRETS="local").stdout.strip() == "local"
    result = source(checkout, "select_secrets_mode vault")
    assert result.returncode != 0 and "--secrets takes local or openbao" in result.stderr


@pytest.mark.parametrize("mode,has_sandbox_token", [("local", True), ("openbao", False)])
def test_local_secrets_keep_no_copy_of_what_openbao_owns(checkout, mode, has_sandbox_token):
    bin_dir = checkout / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text("#!/bin/sh\nexit 1\n")  # no engine, no existing volume
    (bin_dir / "docker").chmod(0o755)
    result = source(checkout, f"select_secrets_mode {mode} && ensure_local_secrets",
                    PATH=f"{bin_dir}:{os.environ['PATH']}", KIONGA_ENGINE="docker")
    assert result.returncode == 0, result.stderr
    names = [line.split("=", 1)[0] for line in (checkout / ".local-state/secrets.env").read_text().splitlines()]
    assert ("KIONGA_SANDBOX_TOKEN" in names) == has_sandbox_token
    assert "POSTGRES_PASSWORD" in names and "TRACE_PROXY_KEYS" in names


def test_local_up_parses_the_secrets_flag_before_touching_the_engine(checkout):
    result = subprocess.run(["bash", "scripts/local-up.sh", "--secrets", "vault"], cwd=checkout, capture_output=True, text=True,
                            env={"PATH": os.environ["PATH"], "HOME": str(checkout)}, timeout=60)
    assert result.returncode != 0 and "--secrets takes local or openbao" in result.stderr
    result = subprocess.run(["bash", "scripts/local-up.sh", "--bogus"], cwd=checkout, capture_output=True, text=True,
                            env={"PATH": os.environ["PATH"], "HOME": str(checkout)}, timeout=60)
    assert result.returncode != 0 and "unknown argument" in result.stderr


@pytest.mark.parametrize("name", OWNED)
@pytest.mark.parametrize("where", ["shell", "dotenv"])
def test_local_up_refuses_a_secret_openbao_owns(checkout, name, where):
    environment = {}
    if where == "shell":
        environment[name] = SECRET_VALUE
    else:
        (checkout / ".env").write_text(f"OTHER=1\n{name}={SECRET_VALUE}\n")
    result = source(checkout, "refuse_openbao_names", **environment)
    assert result.returncode != 0
    assert f"{name} is set in the shell or .env, but with --secrets openbao it comes from OpenBao" in result.stderr
    assert SECRET_VALUE not in result.stdout + result.stderr


def test_local_up_accepts_a_clean_environment(checkout):
    (checkout / ".env").write_text("KIONGA_DOMAIN=example.com\nPOSTGRES_PASSWORD=x\n")
    assert source(checkout, "refuse_openbao_names").returncode == 0


def wrapper(checkout, *args, **environment):
    stubs = checkout / "stubs"
    stubs.mkdir(exist_ok=True)
    for name in ("docker", "podman"):
        tool = stubs / name
        tool.write_text(f'#!/bin/sh\necho "{name} $*"\necho "profiles=${{COMPOSE_PROFILES:-}}"\n')
        tool.chmod(0o755)
    env = {"PATH": f"{stubs}:{os.environ['PATH']}", "KIONGA_ENGINE": "docker", **environment}
    return subprocess.run(["bash", "scripts/container.sh", *args], cwd=checkout, env=env, capture_output=True, text=True,
                          timeout=30).stdout.splitlines()


def test_every_compose_call_takes_the_overlay_once_openbao_is_selected(checkout):
    base, overlay = str(checkout / "compose.yaml"), str(checkout.resolve() / "compose.secrets.yaml")
    assert wrapper(checkout, "compose", "-f", base, "up", "-d") == [f"docker compose -f {base} up -d", "profiles="]
    (checkout / ".local-state").mkdir()
    (checkout / ".local-state/secrets-mode").write_text("openbao\n")
    assert wrapper(checkout, "compose", "-f", base, "up", "-d") == [f"docker compose -f {base} -f {overlay} up -d", "profiles=secrets"]
    assert wrapper(checkout, "compose", "-f", base, "ps", COMPOSE_PROFILES="ide")[1] == "profiles=ide,secrets"
    # The variable wins over the remembered choice, in both directions.
    assert wrapper(checkout, "compose", "-f", base, "ps", KIONGA_SECRETS="local") == [f"docker compose -f {base} ps", "profiles="]
    # Calls that do not name compose.yaml are passed through: the bootstrap's `compose -p`.
    assert wrapper(checkout, "compose", "-p", "kionga", "ps") == ["docker compose -p kionga ps", "profiles="]
    assert wrapper(checkout, "ps") == ["docker ps", "profiles="]


def test_podman_takes_its_own_overlay_first_then_the_secrets_overlay(checkout):
    base, root = str(checkout / "compose.yaml"), checkout.resolve()
    assert wrapper(checkout, "compose", "-f", base, "up", KIONGA_ENGINE="podman") == [
        f"podman compose -f {base} -f {root}/compose.podman.yaml up", "profiles="]
    assert wrapper(checkout, "compose", "-f", base, "up", KIONGA_ENGINE="podman", KIONGA_SECRETS="openbao") == [
        f"podman compose -f {base} -f {root}/compose.podman.yaml -f {root}/compose.secrets.yaml up", "profiles=secrets"]
    assert wrapper(checkout, "compose", "-p", "kionga", "ps", KIONGA_ENGINE="podman") == ["podman compose -p kionga ps", "profiles="]


# public-up.sh (legacy overlay) -----------------------------------------------------

def public_up(tmp_path, env, status="openbao initialized=true sealed=false", approle=True):
    shutil.copy(ROOT / "public-up.sh", tmp_path / "public-up.sh")
    (tmp_path / "scripts").mkdir()
    for name in ("public-preflight.sh", "container.sh", "openbao_agent.py"):
        shutil.copy(ROOT / "scripts" / name, tmp_path / "scripts" / name)
    (tmp_path / "scripts/check-sandbox-runtime.sh").write_text("exit 0\n")
    (tmp_path / "scripts/local-topics.sh").write_text("exit 0\n")
    (tmp_path / "scripts/local-topics.sh").chmod(0o755)
    # The bootstrap is covered by tests/test_openbao_compose.py; here it only reports.
    (tmp_path / "scripts/openbao-bootstrap.sh").write_text(
        f'echo "bootstrap $* compose=$KIONGA_COMPOSE" >>"{tmp_path}/calls"\n[ "$1" = status ] && echo "{status}"\nexit 0\n')
    keys = {name: os.environ[name] for name in ("TRACE_PROXY_PROJECT_KEY", "TRACE_PROXY_KEYS",
                                                "SERVING_OBJECTSTORE_ACCESS_KEY", "SERVING_OBJECTSTORE_SECRET_KEY",
                                                "BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY", "BLOG_MEDIA_OBJECTSTORE_SECRET_KEY")}
    (tmp_path / ".env").write_text("".join(f"{k}='{v}'\n" for k, v in {**env, **keys}.items()))
    if approle:
        (tmp_path / ".local-state/openbao/approle").mkdir(parents=True)
        for name in ("role-id", "secret-id"):
            (tmp_path / ".local-state/openbao/approle" / name).write_text("x")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(f'#!/bin/sh\necho "docker $* marker=${{KIONGA_SECRETS_IN_OPENBAO-unset}}" >>"{tmp_path}/calls"\nexit 0\n')
    (bin_dir / "docker").chmod(0o755)
    result = subprocess.run(["bash", str(tmp_path / "public-up.sh")], capture_output=True, text=True,
                            env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "KIONGA_LEGACY_PUBLIC_DEPLOY": "1"})
    calls = (tmp_path / "calls").read_text().splitlines() if (tmp_path / "calls").exists() else []
    return result, calls


SECRET_FILES = "-f compose.yaml -f compose.public.yaml -f compose.secrets.yaml -f compose.public.secrets.yaml --profile secrets"


def test_public_up_defaults_to_openbao_and_starts_it_before_anything_else(tmp_path):
    result, calls = public_up(tmp_path, OPENBAO_ENV)
    assert result.returncode == 0, result.stderr
    assert "public preflight: ok (secrets: openbao)" in result.stdout
    assert calls[0].startswith(f"bootstrap tls --tls-dir {tmp_path}/.local-state/openbao/tls")
    assert calls[1] == f"docker compose {SECRET_FILES} up -d openbao marker="
    assert calls[2] == "bootstrap status --compose kionga compose=docker compose"
    assert calls[3:6] == [f"docker compose {SECRET_FILES} {step} marker=" for step in ("config --quiet", "build", "up -d")]
    assert (tmp_path / ".local-state/openbao/agent/agent.hcl").exists()


@pytest.mark.parametrize("status,approle", [("openbao initialized=false sealed=true", True), ("openbao initialized=true sealed=true", True),
                                            ("openbao initialized=true sealed=false", False)])
def test_public_up_stops_until_openbao_is_bootstrapped_and_unsealed(tmp_path, status, approle):
    result, calls = public_up(tmp_path, OPENBAO_ENV, status=status, approle=approle)
    assert result.returncode == 1
    assert "OpenBao is not ready" in result.stderr and "Nothing else was started" in result.stderr
    for line in ("openbao-bootstrap.sh all --compose kionga --key-file KEYS", "--agent-path gateway", "--agent-path sandbox",
                 "--generate gateway/OIDC_CLIENT_SECRET=hex:24", "DIR/gateway/KIONGA_LOCAL_PASSWORD",
                 "openbao-bootstrap.sh unseal --compose kionga --key-file KEYS", "KIONGA_SECRETS=env"):
        assert line in result.stderr, line
    assert not any(call.endswith(("build marker=", "up -d marker=")) for call in calls)


def test_public_up_refuses_an_owned_secret_in_env_before_starting_anything(tmp_path):
    result, calls = public_up(tmp_path, {**OPENBAO_ENV, "DEX_CLIENT_SECRET": SECRET_VALUE})
    assert result.returncode == 1
    assert "DEX_CLIENT_SECRET is set, but with the secrets profile it comes from OpenBao" in result.stderr
    assert SECRET_VALUE not in result.stdout + result.stderr and calls == []


@pytest.mark.parametrize("unset", [False, True])
def test_public_up_env_mode_never_touches_openbao(tmp_path, unset):
    # PUBLIC_ENV has no KIONGA_SECRETS line, like a .env from before OpenBao was bundled.
    env = PUBLIC_ENV if unset else {**PUBLIC_ENV, "KIONGA_SECRETS": "env"}
    result, calls = public_up(tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert "public preflight: ok (secrets: env)" in result.stdout
    assert calls[:3] == [f"docker compose -f compose.yaml -f compose.public.yaml {step} marker=unset" for step in ("config --quiet", "build", "up -d")]
    assert not any("openbao" in call or "bootstrap" in call for call in calls)


def test_readme_names_the_commands_that_exist():
    readme = (ROOT / "README.md").read_text()
    for text in ("make local-up SECRETS=openbao", "compose.secrets.yaml", "scripts/openbao-bootstrap.sh unseal --compose"):
        assert text in readme, text
