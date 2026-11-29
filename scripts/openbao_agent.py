#!/usr/bin/env python3
"""What the OpenBao Agent renders on a Compose or single-server install, and its configuration.

One table (COMPOSE_SECRETS) says which secrets the `secrets` profile of compose.yaml
takes from OpenBao, where each lives in KV and which service reads it. The Agent
configuration, its health check, the AppRole policy paths and the names refused in
.env all come from that table. vm/up.py builds its own entries from deployment.json
and uses the same writer.

  openbao_agent.py render --out DIR [--interval SECONDS]   agent.hcl and expected-files for compose.yaml
  openbao_agent.py paths                                   KV paths the Agent reads, one per line
  openbao_agent.py names                                   variables OpenBao owns; refused in .env and the shell
  openbao_agent.py seeds                                   PATH/KEY=SPEC for values safe to generate
"""
import argparse
import json
import os
from pathlib import Path
import re
import sys
from typing import NamedTuple

KV_MOUNT = "kionga"
SECRETS_ROOT = "/run/kionga/secrets"
NAME = re.compile(r"[A-Z][A-Z0-9_]*")
KV_PATH = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(/[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")


class Entry(NamedTuple):
    file: str   # path under the secrets root, for example gateway/OIDC_CLIENT_SECRET
    path: str   # KV path under kionga/, for example gateway
    key: str    # field at that path; equals the variable name on Kubernetes


class ComposeSecret(NamedTuple):
    path: str        # KV path
    key: str         # KV field
    readers: dict    # service -> the file name that service reads
    variables: tuple  # names that carried this value in .env before; refused once OpenBao owns it
    generate: str    # hex:N or base64:N when a random value is right, else ""


# Only secrets whose every reader in compose.yaml can read a file: the gateway and
# sandbox-manager through <NAME>_FILE, the Agent Designer runner through its own
# _FILE variable, and Dex through the shell line that starts it. A secret that any
# service can only take from its environment stays where it was, so no value has
# two sources. tests/test_compose_secrets.py holds this table to compose.secrets.yaml.
COMPOSE_SECRETS = (
    ComposeSecret("gateway", "OIDC_CLIENT_SECRET", {"gateway": "OIDC_CLIENT_SECRET", "dex": "OIDC_CLIENT_SECRET"},
                  ("DEX_KIONGA_CLIENT_SECRET", "DEX_CLIENT_SECRET"), "hex:24"),
    # The break-glass password is chosen by the operator, never generated.
    ComposeSecret("gateway", "KIONGA_LOCAL_PASSWORD", {"gateway": "KIONGA_LOCAL_PASSWORD"}, ("KIONGA_LOCAL_PASSWORD",), ""),
    ComposeSecret("gateway", "KIONGA_CREDENTIAL_KEY", {"gateway": "KIONGA_CREDENTIAL_KEY"}, ("KIONGA_CREDENTIAL_KEY",), "base64:32"),
    ComposeSecret("sandbox", "KIONGA_SANDBOX_TOKEN", {"gateway": "KIONGA_SANDBOX_TOKEN", "sandbox-manager": "KIONGA_SANDBOX_TOKEN"},
                  ("KIONGA_SANDBOX_TOKEN",), "hex:24"),
    ComposeSecret("agent-designer", "KIONGA_DESIGNER_RUNNER_TOKEN",
                  {"gateway": "KIONGA_AGENT_DESIGNER_RUNNER_TOKEN", "agent-designer-runner": "KIONGA_DESIGNER_RUNNER_TOKEN"},
                  ("KIONGA_DESIGNER_RUNNER_TOKEN",), "hex:24"),
)


# The user each reader runs as in compose.yaml (its image's user, pinned in
# compose.yaml or compose.secrets.yaml). Each reader's tmpfs volume is owned by
# root with this group, mode 2750 (setgid, so every rendered file takes the
# group), and files are 0440: the reader's group can read its own files and no
# other user in that container can. tests/test_compose_secrets.py holds the
# Compose files to this table.
READER_USERS = {
    "gateway": "65532:65532",                # distroless nonroot
    "dex": "1001:1001",                      # the dex image's user
    "sandbox-manager": "0:0",                # root, every capability dropped
    "agent-designer-runner": "65534:65534",  # nobody (python slim)
}
COMPOSE_PERMS = "0440"


def compose_entries():
    return [Entry(f"{service}/{name}", secret.path, secret.key)
            for secret in COMPOSE_SECRETS for service, name in sorted(secret.readers.items())]


def compose_paths():
    return sorted({secret.path for secret in COMPOSE_SECRETS})


def compose_names():
    return [name for secret in COMPOSE_SECRETS for name in secret.variables]


def compose_seeds():
    return [f"{secret.path}/{secret.key}={secret.generate}" for secret in COMPOSE_SECRETS if secret.generate]


def quote(text):
    # HCL strings take the same escapes as JSON.
    return json.dumps(text)


def agent_config(entries, perms, interval_seconds, root=SECRETS_ROOT):
    """The Agent configuration as HCL. It holds names and paths, never a value."""
    if not entries:
        raise ValueError("the Agent has nothing to render")
    if not re.fullmatch(r"0[0-7]{3}", perms):
        raise ValueError("perms must be an octal mode such as 0640")
    if type(interval_seconds) is not int or not 1 <= interval_seconds <= 86400:
        raise ValueError("the render interval must be 1 to 86400 seconds")
    seen = set()
    blocks = []
    for entry in entries:
        if not all(NAME.fullmatch(part) or KV_PATH.fullmatch(part) for part in entry.file.split("/")) or entry.file in seen:
            raise ValueError(f"invalid or repeated file {entry.file}")
        if not KV_PATH.fullmatch(entry.path) or not NAME.fullmatch(entry.key):
            raise ValueError(f"invalid KV location {entry.path} {entry.key}")
        seen.add(entry.file)
        # Field access, not index: with error_on_missing_key a missing field stops
        # the render instead of writing "<no value>" into a secret file.
        contents = '{{ with secret "%s/data/%s" }}{{ .Data.data.%s }}{{ end }}' % (KV_MOUNT, entry.path, entry.key)
        blocks.append("template {\n"
                      f"  destination          = {quote(root + '/' + entry.file)}\n"
                      f"  contents             = {quote(contents)}\n"
                      f"  perms                = {quote(perms)}\n"
                      "  error_on_missing_key = true\n"
                      "}\n")
    head = f"""# Written by scripts/openbao_agent.py; edits are overwritten. Names and paths only.
vault {{
  address = "https://openbao:8200"
  ca_cert = "/kionga/tls/ca.crt"
}}

# AppRole: the two files scripts/openbao-bootstrap.sh approle writes. The token
# stays in memory; there is no sink.
auto_auth {{
  method "approle" {{
    mount_path = "auth/approle"
    config = {{
      role_id_file_path                   = "/kionga/approle/role-id"
      secret_id_file_path                 = "/kionga/approle/secret-id"
      remove_secret_id_file_after_reading = false
    }}
  }}
}}

# KV values have no lease, so the Agent rereads them on this interval: a rotated
# value reaches its file within it. A render that keeps failing stops the Agent.
template_config {{
  static_secret_render_interval = "{interval_seconds}s"
  exit_on_retry_failure         = true
}}

"""
    return head + "\n".join(blocks)


def expected_files(entries, root=SECRETS_ROOT):
    return "".join(f"{root}/{entry.file}\n" for entry in entries)


def write_private(path, text):
    """Replace path with text, mode 600, through a neighbouring temporary file."""
    path = Path(path)
    temporary = path.with_name(path.name + ".new")
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as output:
        output.write(text)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def write_agent_files(directory, entries, perms, interval_seconds, root=SECRETS_ROOT):
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private(directory / "agent.hcl", agent_config(entries, perms, interval_seconds, root))
    write_private(directory / "expected-files", expected_files(entries, root))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    render = commands.add_parser("render")
    render.add_argument("--out", required=True)
    render.add_argument("--interval", type=int, default=60)
    for name in ("paths", "names", "seeds"):
        commands.add_parser(name)
    args = parser.parse_args()
    if args.command == "render":
        # Owner root (the Agent), group the reader's (the setgid volume), 0440.
        write_agent_files(args.out, compose_entries(), COMPOSE_PERMS, args.interval)
    else:
        print("\n".join({"paths": compose_paths, "names": compose_names, "seeds": compose_seeds}[args.command]()))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as error:
        print(f"openbao_agent: {error}", file=sys.stderr)
        sys.exit(1)
