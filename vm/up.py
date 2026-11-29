#!/usr/bin/env python3
"""Deploy pinned VM images using non-secret JSON and secret files.

With "secrets": {"provider": "openbao"} (what deployment.example.json sets for new
installs) the bundled OpenBao's Agent renders the files in secrets_directory, and
this script waits for them. Without it you deliver the files yourself, as before. Either way the same file checks decide whether the
platform starts."""
import argparse
import atexit
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

REQUIRED_SECRETS = ("DATABASE_URL", "OIDC_CLIENT_SECRET", "KIONGA_INTERNAL_TOKEN", "KIONGA_CREDENTIAL_KEY")
TEAM_SECRETS = ("KIONGA_DESIGNER_RUNNER_TOKEN", "TRACE_PROXY_PROJECT_KEY", "TRACE_PROXY_KEYS", "LLM_UPSTREAM_API_KEY")
SANDBOX_SECRETS = ("KIONGA_SANDBOX_TOKEN",)
# Shared bearer tokens: long enough that guessing them is not an option.
MIN_TOKEN_LENGTH = {"KIONGA_DESIGNER_RUNNER_TOKEN": 32, "KIONGA_SANDBOX_TOKEN": 32, "TRACE_PROXY_PROJECT_KEY": 32}
# The gateway refuses development values for its own secrets at startup, but it never
# checks these tokens. Same rule as runtimeconfig.ValidateGateway.
DEVELOPMENT_MARKERS = ("local", "change-me")
TEAM_KEYS = {"enabled", "agent_runtime_image", "trace_proxy_image", "llm_upstream_url", "llm_model",
             "llm_upstream_auth_header", "llm_upstream_auth_scheme", "sandbox", "tuning"}
# Positive whole numbers. config.json cannot carry these: it refuses names with TOKEN.
TEAM_TUNING = {"turn_timeout_seconds": "KIONGA_AGENT_TURN_TIMEOUT_SECONDS",
               "compact_threshold_tokens": "KIONGA_TEAM_COMPACT_THRESHOLD_TOKENS",
               "worker_pool": "KIONGA_TEAM_WORKER_POOL",
               "sandbox_retention_seconds": "KIONGA_TEAM_SANDBOX_RETENTION_SECONDS",
               "trace_proxy_write_timeout_seconds": "TRACE_PROXY_WRITE_TIMEOUT_SECONDS"}
# The rules in platform's runtimeconfig/secret_refs.go; a test compares them.
REFERENCE_ALLOWLISTS = {"knowledge_allowlist": "KIONGA_KB_SECRET_REFS", "connection_allowlist": "KIONGA_CONNECTION_SECRET_REFS",
                        "feature_allowlist": "KIONGA_FEATURE_SECRET_REFS", "storage_allowlist": "KIONGA_STORAGE_SECRET_REFS",
                        "platform_allowlist": "KIONGA_PLATFORM_SECRET_REFS"}
REFERENCE_KEYS = {"files", *REFERENCE_ALLOWLISTS}
REFERENCE_PREFIXES = ("KIONGA_KB_SECRET_", "KIONGA_CONNECTION_SECRET_", "KIONGA_FEATURE_SECRET_",
                      "KIONGA_STORAGE_SECRET_", "KIONGA_PLATFORM_SECRET_")
REFERENCE_NAMES = ("KIONGA_QDRANT_KEY", "KIONGA_KNOWLEDGE_DSN", "KIONGA_AGENT_API_TOKEN", "FEAST_TOKEN", "LAKE_CREDENTIALS")
# Gateway secrets that a platform connection of the matching type may use. They can
# be delivered as files, but never allowlisted.
REFERENCE_EXEMPT = ("OPENFAAS_PASSWORD", "MLFLOW_TOKEN")
# Mirrors runtimeconfig.SecretNames in platform; the gateway refuses these too. A test
# compares the two when platform is checked out beside this repository.
GATEWAY_OWN_SECRETS = ("DATABASE_URL", "OIDC_CLIENT_SECRET", "KIONGA_INTERNAL_TOKEN", "KIONGA_CREDENTIAL_KEY",
                       "S3_ACCESS_KEY", "S3_SECRET_KEY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "REDIS_URL",
                       "KAFKA_REST_TOKEN", "MLFLOW_TOKEN", "OPENFAAS_PASSWORD", "LANGFUSE_SECRET_KEY",
                       "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "LLM_UPSTREAM_API_KEY", "KIONGA_JUPYTER_TOKEN",
                       "KIONGA_IDE_PASSWORD", "TRACE_SINK_TOKEN", "KIONGA_LOCAL_PASSWORD",
                       "KIONGA_AGENT_DESIGNER_RUNNER_TOKEN", "KIONGA_DESIGNER_RUNNER_TOKEN", "KIONGA_SANDBOX_TOKEN")
# There is deliberately no key for a runtime or the unsafe flag.
SANDBOX_KEYS = {"enabled", "manager_image", "images", "git_hosts"}
DIGEST = r"[^\s]+@sha256:[a-f0-9]{64}"
HOST = r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?"
ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("openbao_agent", ROOT / "scripts/openbao_agent.py")
openbao_agent = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(openbao_agent)

PROJECT = "kionga-public"  # the name in vm/compose.yaml
PLATFORM_GID = 65532  # the group every platform container in vm/compose*.yaml runs with
SECRET_KEYS = {"provider", "openbao"}
OPENBAO_KEYS = {"image", "state_directory", "render_interval_seconds", "wait_seconds"}
OPENBAO_SERVICES = ("openbao", "openbao-agent")
# Where each secret file's value lives in OpenBao, under kionga/. The field has
# the file's name, as on Kubernetes. Reference secrets live at REFERENCE_KV_PATH.
KV_PATHS = {"DATABASE_URL": "gateway", "OIDC_CLIENT_SECRET": "gateway", "KIONGA_CREDENTIAL_KEY": "gateway",
            "KIONGA_INTERNAL_TOKEN": "shared", "KIONGA_DESIGNER_RUNNER_TOKEN": "agent-designer",
            "TRACE_PROXY_PROJECT_KEY": "tracing", "TRACE_PROXY_KEYS": "tracing", "LLM_UPSTREAM_API_KEY": "tracing",
            "KIONGA_SANDBOX_TOKEN": "sandbox"}
REFERENCE_KV_PATH = "secret-references"


def default_openbao_image():
    """The pin every install shares: helm/prerequisites/versions.env."""
    pins = dict(line.split("=", 1) for line in (ROOT / "helm/prerequisites/versions.env").read_text().splitlines()
                if "=" in line and not line.startswith("#"))
    return f"quay.io/openbao/openbao:{pins['OPENBAO_VERSION']}@{pins['OPENBAO_IMAGE_DIGEST']}"


def secret_settings(data):
    """Validated secrets block: {"provider": "files"} or the bundled OpenBao's settings.
    No block, or no provider, means files: a deployment file written before OpenBao was
    bundled keeps working. New installs set "provider": "openbao" (deployment.example.json)."""
    block = data.get("secrets", {})
    if not isinstance(block, dict) or set(block) - SECRET_KEYS:
        raise ValueError(f"secrets accepts only: {', '.join(sorted(SECRET_KEYS))}")
    provider = block.get("provider", "files")
    if provider not in ("openbao", "files"):
        raise ValueError("secrets.provider must be openbao or files")
    openbao = block.get("openbao", {})
    if not isinstance(openbao, dict) or set(openbao) - OPENBAO_KEYS:
        raise ValueError(f"secrets.openbao accepts only: {', '.join(sorted(OPENBAO_KEYS))}")
    if provider == "files":
        if openbao:
            raise ValueError("secrets.openbao needs secrets.provider openbao")
        return {"provider": "files"}
    image = openbao.get("image", default_openbao_image())
    if not re.fullmatch(DIGEST, str(image)):
        raise ValueError("secrets.openbao.image must be pinned to a verified SHA256 image digest")
    state = str(openbao.get("state_directory", "/etc/kionga/openbao"))
    if not state.startswith("/") or any(character.isspace() for character in state):
        raise ValueError("secrets.openbao.state_directory must be an absolute path")
    limits = {"render_interval_seconds": (60, 86400), "wait_seconds": (120, 3600)}
    values = {}
    for key, (default, maximum) in limits.items():
        value = openbao.get(key, default)
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError(f"secrets.openbao.{key} must be a whole number from 1 to {maximum}")
        values[key] = value
    return {"provider": "openbao", "image": image, "state_directory": state, **values}


def secret_names(data):
    """Every secret file this deployment needs, in the order they are checked."""
    teams, sandbox = team_settings(data)
    return [*REQUIRED_SECRETS, *(TEAM_SECRETS if teams else ()), *(SANDBOX_SECRETS if sandbox else ()),
            *reference_settings(data)[0]]


def secrets_directory(data, settings):
    """With OpenBao the directory may not exist yet: /run is empty after a reboot."""
    return Path(data["secrets_directory"]).resolve(strict=settings["provider"] == "files")


def check_secret_file(directory, name):
    secret = directory / name
    if not secret.is_file() or secret.stat().st_size == 0:
        raise ValueError(f"missing or empty secret file: {name}")
    if secret.stat().st_mode & 0o007:
        raise ValueError(f"{name}: secret files must not be world-accessible")
    if not os.access(secret, os.R_OK):
        raise ValueError(f"{name}: deploy user cannot read secret file")
    minimum = MIN_TOKEN_LENGTH.get(name)
    if minimum:
        value = secret.read_bytes().rstrip(b"\r\n")
        if len(value) < minimum:
            raise ValueError(f"{name} must be at least {minimum} characters")
        if any(marker.encode() in value.lower() for marker in DEVELOPMENT_MARKERS):
            raise ValueError(f"{name} looks like a development value; generate a new one")


def pinned(block, label, key):
    if not re.fullmatch(DIGEST, str(block.get(key, ""))):
        raise ValueError(f"{label}.{key} must be pinned to a verified SHA256 image digest")
    return block[key]


def team_settings(data):
    """Validated agent_teams block as (teams, sandbox), each empty when off."""
    teams = data.get("agent_teams", {})
    if not isinstance(teams, dict):
        raise ValueError("agent_teams must be an object")
    sandbox = teams.get("sandbox", {})
    if not isinstance(sandbox, dict):
        raise ValueError("agent_teams.sandbox must be an object")
    for label, block, known in (("agent_teams", teams, TEAM_KEYS), ("agent_teams.sandbox", sandbox, SANDBOX_KEYS)):
        unknown = set(block) - known
        if unknown:
            raise ValueError(f"{label} has unknown settings: {', '.join(sorted(unknown))}")
        if block.get("enabled", False) not in (True, False):
            raise ValueError(f"{label}.enabled must be true or false")
    if not teams.get("enabled"):
        if sandbox.get("enabled"):
            raise ValueError("agent_teams.sandbox.enabled needs agent_teams.enabled")
        return {}, {}
    pinned(teams, "agent_teams", "agent_runtime_image")
    pinned(teams, "agent_teams", "trace_proxy_image")
    upstream = urllib.parse.urlparse(str(teams.get("llm_upstream_url", "")))
    if upstream.scheme not in ("http", "https") or not upstream.hostname or upstream.username or upstream.password:
        raise ValueError("agent_teams.llm_upstream_url must be an http(s) URL without credentials")
    if not re.fullmatch(r"[A-Za-z0-9._:/-]+", str(teams.get("llm_model", ""))):
        raise ValueError("agent_teams.llm_model is required")
    tuning = teams.get("tuning", {})
    if not isinstance(tuning, dict) or set(tuning) - set(TEAM_TUNING) - {"scheduler"}:
        raise ValueError(f"agent_teams.tuning accepts only: {', '.join(sorted({*TEAM_TUNING, 'scheduler'}))}")
    for key in TEAM_TUNING:
        value = tuning.get(key, 1)
        if type(value) is not int or value < 1:
            raise ValueError(f"agent_teams.tuning.{key} must be a positive whole number")
    if tuning.get("trace_proxy_write_timeout_seconds", 1) > 3600:
        raise ValueError("agent_teams.tuning.trace_proxy_write_timeout_seconds must be from 1 to 3600")
    if tuning.get("scheduler", "off") != "off":
        raise ValueError("agent_teams.tuning.scheduler can only be off")
    if not sandbox.get("enabled"):
        return teams, {}
    pinned(sandbox, "agent_teams.sandbox", "manager_image")
    images = sandbox.get("images")
    if not isinstance(images, list) or not images or not all(re.fullmatch(DIGEST, str(image)) for image in images):
        raise ValueError("agent_teams.sandbox.images must list images pinned to a verified SHA256 digest")
    hosts = sandbox.get("git_hosts", [])
    if not isinstance(hosts, list) or not all(re.fullmatch(HOST, str(host)) for host in hosts):
        raise ValueError("agent_teams.sandbox.git_hosts must list DNS hostnames")
    return teams, sandbox


def deployment_environment(path, check_secrets=True):
    """The environment for Compose. check_secrets=False skips the secret file checks
    for the moment before the OpenBao Agent has rendered them; main runs them after."""
    data = json.loads(Path(path).read_text())
    for name in ("gateway_image", "caddy_image"):
        if not re.fullmatch(r"[^\s]+@sha256:[a-f0-9]{64}", data.get(name, "")):
            raise ValueError(f"{name} must be pinned to a verified SHA256 image digest")
    if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?", data.get("domain", "")):
        raise ValueError("domain must be a DNS hostname, without a scheme or port")
    if data["domain"].endswith(".example.com") or data["domain"] == "example.com":
        raise ValueError("replace the example domain")
    if not re.fullmatch(r"[^\s@{}]+@[^\s@{}]+", data.get("acme_email", "")):
        raise ValueError("acme_email is required")
    config = Path(data["config_file"]).resolve(strict=True)
    values = json.loads(config.read_text())
    if values.get("KIONGA_ALLOWED_ORIGIN") != "https://" + data["domain"]:
        raise ValueError("config public origin must match the deployment domain")
    if any(key.startswith("KIONGA_SANDBOX_") for key in values):
        raise ValueError("sandbox settings belong in agent_teams.sandbox in the deployment file, not the config file")
    teams, sandbox = team_settings(data)
    settings = secret_settings(data)
    directory = secrets_directory(data, settings)
    names = secret_names(data)
    if check_secrets:
        check_secret_files(directory, names)
    # Do not allow repository .env or inherited Kionga variables to change a release.
    env = {k: v for k, v in os.environ.items() if k in (
        "PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "SSH_AUTH_SOCK",
        "SSL_CERT_FILE", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")}
    env.update(KIONGA_DOMAIN=data["domain"], KIONGA_ACME_EMAIL=data["acme_email"],
               KIONGA_GATEWAY_IMAGE=data["gateway_image"], KIONGA_CADDY_IMAGE=data["caddy_image"],
               KIONGA_CONFIG_PATH=str(config), KIONGA_SECRETS_DIR=str(directory))
    if teams:
        env.update(KIONGA_AGENT_RUNTIME_IMAGE=teams["agent_runtime_image"], KIONGA_TRACE_PROXY_IMAGE=teams["trace_proxy_image"],
                   KIONGA_LLM_UPSTREAM_URL=teams["llm_upstream_url"], KIONGA_LLM_MODEL=teams["llm_model"],
                   KIONGA_LLM_UPSTREAM_AUTH_HEADER=teams.get("llm_upstream_auth_header", ""),
                   KIONGA_LLM_UPSTREAM_AUTH_SCHEME=teams.get("llm_upstream_auth_scheme", ""))
        tuning = teams.get("tuning", {})
        env.update({variable: str(tuning[key]) for key, variable in TEAM_TUNING.items() if key in tuning})
        if "scheduler" in tuning:
            env["KIONGA_TEAM_SCHEDULER"] = tuning["scheduler"]
    if sandbox:
        env.update(KIONGA_SANDBOX_MANAGER_IMAGE=sandbox["manager_image"], KIONGA_SANDBOX_IMAGES=",".join(sandbox["images"]),
                   KIONGA_SANDBOX_GIT_HOSTS=",".join(sandbox.get("git_hosts", [])))
    if settings["provider"] == "openbao":
        # The Agent runs as this user in the platform group, without capabilities.
        env.update(KIONGA_OPENBAO_IMAGE=settings["image"], KIONGA_OPENBAO_STATE_DIR=settings["state_directory"],
                   KIONGA_OPENBAO_AGENT_USER=f"{os.getuid()}:{PLATFORM_GID}")
    return env


def check_secret_files(directory, names):
    if not directory.is_dir():
        raise ValueError(f"secrets_directory {directory} does not exist")
    for name in names:
        check_secret_file(directory, name)


def compose_command(deployment):
    """The Compose command for this deployment. With everything optional off, only the base file."""
    data = json.loads(Path(deployment).read_text())
    teams, sandbox = team_settings(data)
    here = Path(__file__).parent
    files = ["compose.yaml", *(["compose.teams.yaml"] if teams else []), *(["compose.sandbox.yaml"] if sandbox else []),
             *(["compose.sandbox-egress.yaml"] if sandbox.get("git_hosts") else []),
             *(["compose.openbao.yaml"] if secret_settings(data)["provider"] == "openbao" else [])]
    command = ["docker", "compose", "--env-file", "/dev/null"]
    for name in files:
        command += ["-f", str(here / name)]
    overlay = reference_overlay(data)
    if overlay:
        command += ["-f", overlay]
    return command


def reference_settings(data):
    """Validated secret_references block as (files, {allowlist setting: names})."""
    block = data.get("secret_references", {})
    if not isinstance(block, dict) or set(block) - REFERENCE_KEYS:
        raise ValueError(f"secret_references accepts only: {', '.join(sorted(REFERENCE_KEYS))}")
    own = {*GATEWAY_OWN_SECRETS, *TEAM_SECRETS, *REFERENCE_ALLOWLISTS.values()}
    files = block.get("files", [])
    allowlists = {key: block.get(key, []) for key in REFERENCE_ALLOWLISTS}
    for key, names in (("files", files), *allowlists.items()):
        if not isinstance(names, list) or not all(re.fullmatch(r"[A-Z][A-Z0-9_]*", str(name)) for name in names):
            raise ValueError("secret_references entries must be environment variable names")
        refused = own & set(names) - (set(REFERENCE_EXEMPT) if key == "files" else set())
        refused |= {name for name in names if name.endswith("_FILE")}
        if refused:
            raise ValueError(f"secret_references cannot name {', '.join(sorted(refused))}")
    listed = {name for names in allowlists.values() for name in names}
    for name in files:
        if not (name.startswith(REFERENCE_PREFIXES) or name in REFERENCE_NAMES or name in REFERENCE_EXEMPT or name in listed):
            raise ValueError(f"secret_references.files: {name} needs a scope prefix such as "
                             "KIONGA_KB_SECRET_, or an entry in an allowlist")
    return files, allowlists


def reference_overlay(data):
    """Write a Compose file that gives the gateway these secret files, and return its path.
    The names are only known here, and the file holds names and paths, never a value."""
    files, allowlists = reference_settings(data)
    if not (files or any(allowlists.values())):
        return None
    directory = secrets_directory(data, secret_settings(data))
    environment = {f"{name}_FILE": f"/run/secrets/{name}" for name in files}
    for key, names in allowlists.items():
        if names:
            environment[REFERENCE_ALLOWLISTS[key]] = ",".join(names)
    overlay = {"services": {"gateway": {"environment": environment}}}
    if files:
        overlay["services"]["gateway"]["secrets"] = list(files)
        overlay["secrets"] = {name: {"file": str(directory / name)} for name in files}
    handle, path = tempfile.mkstemp(prefix="kionga-secret-references-", suffix=".json")
    with os.fdopen(handle, "w") as output:
        json.dump(overlay, output)  # JSON is valid YAML
    atexit.register(lambda: Path(path).unlink(missing_ok=True))
    return path


def openbao_entries(names):
    """One file per secret, named as the installer expects it, from its place in KV."""
    return [openbao_agent.Entry(name, KV_PATHS.get(name, REFERENCE_KV_PATH), name) for name in names]


def openbao_compose():
    return ["docker", "compose", "--env-file", "/dev/null", "-f", str(Path(__file__).parent / "compose.openbao.yaml")]


def bootstrap_command():
    return ["bash", str(ROOT / "scripts/openbao-bootstrap.sh")]


def openbao_help(settings, names, status):
    state = settings["state_directory"]
    paths = sorted({entry.path for entry in openbao_entries(names)})
    agent_paths = " ".join(f"--agent-path {path}" for path in paths)
    where = ", ".join(f"kionga/{entry.path} {entry.key}" for entry in openbao_entries(names))
    return (
        f"OpenBao is not ready ({status}). The platform was not started or changed.\n\n"
        "First time, initialize it and create the Agent's login. KEYS is a private file that will hold the "
        "unseal keys and the root token; keep it off this server:\n"
        f"  scripts/openbao-bootstrap.sh all --compose {PROJECT} --key-file KEYS --approle-dir {state}/approle {agent_paths}\n"
        "Then write each secret this deployment needs, from files at DIR/<path>/<NAME> or as random values:\n"
        f"  scripts/openbao-bootstrap.sh seed --compose {PROJECT} --key-file KEYS --from-dir DIR\n"
        f"  ({where})\n\n"
        "After a restart OpenBao is sealed. Open it, then run this command again:\n"
        f"  scripts/openbao-bootstrap.sh unseal --compose {PROJECT} --key-file KEYS\n\n"
        'To deliver the secret files yourself instead, set "secrets": {"provider": "files"} in the deployment file.')


def start_openbao(data, env):
    """Start OpenBao and its Agent, and return once every secret file is rendered.
    The files are removed first, so what the checks then read came from OpenBao now."""
    settings = secret_settings(data)
    names = secret_names(data)
    directory = secrets_directory(data, settings)
    state = Path(settings["state_directory"])
    bootstrap_env = {**env, "KIONGA_COMPOSE": "docker compose"}
    compose = openbao_compose()
    try:
        for path in (state, state / "approle"):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.mkdir(mode=0o750, parents=True, exist_ok=True)
    except PermissionError as error:
        raise RuntimeError(f"cannot create {error.filename}; create it as root, or point secrets_directory and "
                           "secrets.openbao.state_directory at directories this user can write") from None
    subprocess.run([*bootstrap_command(), "tls", "--tls-dir", str(state / "tls")], env=bootstrap_env, check=True)
    openbao_agent.write_agent_files(state / "agent", openbao_entries(names), "0640", settings["render_interval_seconds"])
    if subprocess.run([*compose, "pull", "--quiet", "openbao"], env=env).returncode != 0:
        raise SystemExit(PULL_HELP)
    subprocess.run([*compose, "up", "-d", "--no-build", "--pull", "never", "openbao"], env=env, check=True)
    result = subprocess.run([*bootstrap_command(), "status", "--compose", PROJECT], env=bootstrap_env, capture_output=True, text=True)
    status = result.stdout.strip() or "no answer from the openbao service"
    ready = result.returncode == 0 and status.endswith("initialized=true sealed=false")
    if not ready or not all((state / "approle" / name).is_file() for name in ("role-id", "secret-id")):
        raise RuntimeError(openbao_help(settings, names, status if not ready else "the Agent has no role-id and secret-id"))
    check_login_files(state / "approle")
    for name in names:
        target = directory / name
        if target.is_dir() and not target.is_symlink():
            target.rmdir()  # an engine creates an empty directory where a bind source was missing
        elif target.exists() or target.is_symlink():
            target.unlink()
    subprocess.run([*compose, "up", "-d", "--no-build", "--pull", "never", "--force-recreate", "--no-deps", "openbao-agent"],
                   env=env, check=True)
    deadline = time.monotonic() + settings["wait_seconds"]
    while True:
        missing = [name for name in names if not (directory / name).is_file() or (directory / name).stat().st_size == 0]
        if not missing:
            return
        if time.monotonic() >= deadline:
            where = ", ".join(f"kionga/{entry.path} {entry.key}" for entry in openbao_entries(missing))
            raise RuntimeError(
                f"the OpenBao Agent did not render: {', '.join(missing)}. Write the missing values ({where}) with "
                f"scripts/openbao-bootstrap.sh seed --compose {PROJECT}, and check: docker compose -p {PROJECT} logs openbao-agent. "
                "The platform was not started or changed.")
        time.sleep(2)


def check_login_files(directory):
    """The Agent runs as this user without capabilities, so this user must own the
    two login files, and nobody else may read them."""
    for name in ("role-id", "secret-id"):
        info = (directory / name).stat()
        if info.st_uid != os.getuid():
            raise RuntimeError(f"{directory / name} belongs to another user. Run scripts/openbao-bootstrap.sh approle as the "
                               "user that runs vm/up.py, or give that user the file (chown). The platform was not started or changed.")
        if info.st_mode & 0o077:
            raise RuntimeError(f"{directory / name} is readable by group or others; chmod 600 it. "
                               "The platform was not started or changed.")


def platform_services(compose, env):
    """Every service but OpenBao and its Agent: recreating OpenBao would seal it."""
    result = subprocess.run([*compose, "config", "--services"], env=env, check=True, capture_output=True, text=True)
    return [name for name in result.stdout.split() if name not in OPENBAO_SERVICES]


def check_sandbox_runtime(env):
    """Start a real container under gVisor; an engine's runtime list proves nothing."""
    result = subprocess.run(["bash", str(ROOT / "scripts/check-sandbox-runtime.sh")], env={**env, "KIONGA_ENGINE": "docker"})
    if result.returncode != 0:
        raise RuntimeError("Sandboxes are enabled, but this host cannot run a container under gVisor. Nothing was started.")


def pull_sandbox_images(env):
    # The manager has no registry login, so private images must already be here.
    for image in filter(None, env.get("KIONGA_SANDBOX_IMAGES", "").split(",")):
        if subprocess.run(["docker", "pull", image], env=env).returncode != 0:
            raise SystemExit(PULL_HELP)


PULL_HELP = (
    "Could not pull the pinned images. Kionga's ghcr.io/kiongahq images are private: as the user "
    "running this script, log in once with a GitHub token that has read:packages:\n"
    "  echo \"$GHCR_TOKEN\" | docker login ghcr.io -u <github-user> --password-stdin\n"
    "Docker keeps the credential in ~/.docker/config.json (or $DOCKER_CONFIG). Also check the "
    "digests and the VM's network access to the registry."
)


def pull_images(compose, env):
    result = subprocess.run([*compose, "pull"], env=env)
    if result.returncode != 0:
        raise SystemExit(PULL_HELP)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deployment", help="non-secret deployment JSON")
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--stop", action="store_true", help="stop services without deleting data (OpenBao too: it is sealed when it starts again)")
    parser.add_argument("--secrets-only", action="store_true",
                        help="with the bundled OpenBao: start it and its Agent, render and check the secret files, and stop there")
    args = parser.parse_args()
    data = json.loads(Path(args.deployment).read_text())
    openbao = secret_settings(data)["provider"] == "openbao"
    if args.secrets_only and not openbao:
        raise ValueError("--secrets-only needs the bundled OpenBao (secrets.provider openbao)")
    # With OpenBao the secret files do not exist until its Agent has rendered them.
    env = deployment_environment(args.deployment, check_secrets=not openbao)
    compose = compose_command(args.deployment)
    subprocess.run([*compose, "config", "--quiet"], env=env, check=True)
    if args.stop:
        subprocess.run([*compose, "stop"], env=env, check=True)
        return
    if args.validate_only:
        print("VM deployment inputs and Compose configuration validated" +
              ("; the secret files are checked when OpenBao has rendered them" if openbao else ""))
        return
    if openbao:
        start_openbao(data, env)
        # The same gate as files you deliver yourself.
        check_secret_files(secrets_directory(data, secret_settings(data)), secret_names(data))
        if args.secrets_only:
            print(f"OpenBao rendered and the installer accepted {len(secret_names(data))} secret files")
            return
    if env.get("KIONGA_SANDBOX_IMAGES"):
        check_sandbox_runtime(env)
    pull_images(compose, env)
    pull_sandbox_images(env)
    up = [*compose, "up", "-d", "--no-build", "--pull", "never", "--force-recreate"]
    if openbao:
        up += ["--no-deps", *platform_services(compose, env)]
    subprocess.run(up, env=env, check=True)
    url = "https://" + env["KIONGA_DOMAIN"] + "/api/v1/ready"
    for _ in range(60):
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                if response.status == 200:
                    print("Kionga is ready at https://" + env["KIONGA_DOMAIN"])
                    return
        except OSError:
            pass
        time.sleep(3)
    raise RuntimeError("Readiness failed; check DNS, TLS, secrets, database and container logs. No automatic data rollback was attempted.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Deployment failed: {error}", file=sys.stderr)
        sys.exit(1)
