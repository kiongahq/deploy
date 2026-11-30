"""`openbao-bootstrap.sh configure-policy` against a real OpenBao (the pinned
`bao server -dev -dev-tls`): a token holding only that policy runs configure,
twice, and every way to bind a Kionga role to another policy, widen a policy or
repoint Kubernetes auth is refused by OpenBao itself.

Needs the `bao` CLI of helm/prerequisites/versions.env (OPENBAO_VERSION) on PATH
or in KIONGA_BAO, plus a PostgreSQL for the database engine:
KIONGA_TEST_POSTGRES (host:port, user postgres, password in
KIONGA_TEST_POSTGRES_PASSWORD). Without them the tests skip, unless
KIONGA_REQUIRE_BAO=1 (the CI job that installs them), where a skip is a failure.
"""

import copy
import json
import os
import shutil
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.request

import pytest

from test_production_deploy import ROOT

SCRIPT = ROOT / "scripts/openbao-bootstrap.sh"
REQUIRED = os.environ.get("KIONGA_REQUIRE_BAO") == "1"
KUBE_HOST = "https://kubernetes.example.test:6443"


def pinned_version():
    for line in (ROOT / "helm/prerequisites/versions.env").read_text().splitlines():
        if line.startswith("OPENBAO_VERSION="):
            return line.split("=", 1)[1]
    raise AssertionError("OPENBAO_VERSION missing")


def unavailable(reason):
    if REQUIRED:
        pytest.fail(reason)
    pytest.skip(reason)


class Bao:
    def __init__(self, tmp, binary, port):
        self.tmp, self.binary, self.port = tmp, binary, port
        self.addr = f"https://127.0.0.1:{port}"
        self.ca = tmp / "tls" / "vault-ca.pem"
        self.ssl = None

    def env(self, token):
        return {"PATH": f"{os.path.dirname(self.binary)}{os.pathsep}{os.environ['PATH']}", "HOME": str(self.tmp),
                "BAO_ADDR": self.addr, "BAO_CACERT": str(self.ca), "BAO_TOKEN": token}

    def cli(self, token, *args, stdin=None):
        result = subprocess.run([self.binary, *args], capture_output=True, text=True, env=self.env(token), input=stdin)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def script(self, token, *args):
        return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=self.env(token),
                              stdin=subprocess.DEVNULL)

    def request(self, token, method, path, body=None):
        """(status, response text) of one API call."""
        data = None if body is None else json.dumps(body).encode()
        headers = {"X-Vault-Token": token}
        if method == "PATCH":
            headers["Content-Type"] = "application/merge-patch+json"
        req = urllib.request.Request(f"{self.addr}/v1/{path}", data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, context=self.ssl, timeout=10) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()

    def read(self, path):
        status, text = self.request("root", "GET", path)
        assert status == 200, (path, status, text)
        return json.loads(text)["data"]


@pytest.fixture(scope="module")
def bao(tmp_path_factory):
    binary = os.environ.get("KIONGA_BAO") or shutil.which("bao")
    if not binary:
        unavailable("no bao CLI on PATH or in KIONGA_BAO")
    version = subprocess.run([binary, "version"], capture_output=True, text=True).stdout
    if f"OpenBao v{pinned_version()} " not in version:
        unavailable(f"bao is {version.strip()!r}, not the pinned {pinned_version()}")
    tmp = tmp_path_factory.mktemp("bao")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = Bao(tmp, binary, port)
    (tmp / "tls").mkdir()
    log = open(tmp / "server.log", "w")
    process = subprocess.Popen([binary, "server", "-dev", "-dev-tls", f"-dev-tls-cert-dir={tmp / 'tls'}",
                                "-dev-root-token-id=root", f"-dev-listen-address=127.0.0.1:{port}"],
                               stdout=log, stderr=subprocess.STDOUT, env={"PATH": os.environ["PATH"], "HOME": str(tmp)})
    try:
        for _ in range(100):
            if server.ca.exists():
                try:
                    server.ssl = ssl.create_default_context(cafile=str(server.ca))
                    if server.request("root", "GET", "sys/health")[0] == 200:
                        break
                except (OSError, ssl.SSLError):
                    pass
            time.sleep(0.2)
        else:
            raise AssertionError((tmp / "server.log").read_text())
        yield server
    finally:
        process.terminate()
        process.wait(timeout=30)
        log.close()


@pytest.fixture(scope="module")
def postgres():
    where = os.environ.get("KIONGA_TEST_POSTGRES")
    if not where:
        unavailable("no PostgreSQL in KIONGA_TEST_POSTGRES")
    return where, os.environ.get("KIONGA_TEST_POSTGRES_PASSWORD", "postgres")


@pytest.fixture(scope="module")
def install(bao, postgres, tmp_path_factory):
    """The ceremony: configure with root, which makes the mounts and the transit
    key, and the generated policy written by root. Then the roles, policies and
    auth config are removed or changed, and a token holding only that policy
    (and default) runs configure, so it has to create and repair them."""
    tmp = tmp_path_factory.mktemp("install")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=kube-ca",
                    "-keyout", str(tmp / "ca.key"), "-out", str(tmp / "ca.crt")], check=True, capture_output=True)
    (tmp / "reviewer.jwt").write_text("reviewer-jwt-value\n")
    (tmp / "pg-password").write_text(postgres[1] + "\n")
    flags = ["--addr", bao.addr, "--kubernetes-host", KUBE_HOST, "--kubernetes-ca-file", str(tmp / "ca.crt"),
             "--token-reviewer-jwt-file", str(tmp / "reviewer.jwt"), "--audience", "openbao",
             "--with-database", "--database-connection-url",
             f"postgresql://{{{{username}}}}:{{{{password}}}}@{postgres[0]}/postgres?sslmode=disable",
             "--database-admin-user", "postgres"]
    run_flags = flags + ["--database-admin-password-file", str(tmp / "pg-password")]
    ceremony = bao.script("root", "configure", *run_flags)
    assert ceremony.returncode == 0, ceremony.stderr
    generated = bao.script("", "configure-policy", *flags)
    assert generated.returncode == 0, generated.stderr
    policy = json.loads(generated.stdout)
    bao.cli("root", "policy", "write", "kionga-operator-configure", "-", stdin=generated.stdout)
    token = bao.cli("root", "token", "create", "-policy=kionga-operator-configure", "-ttl=1h", "-field=token")
    for role in ROLES:
        bao.cli("root", "delete", f"auth/kubernetes/role/{role}")
    for name in POLICIES:
        bao.cli("root", "policy", "delete", name)
    bao.cli("root", "delete", "database/roles/kionga-gateway")
    bao.cli("root", "write", "auth/kubernetes/config", "kubernetes_host=https://drifted.example.test:6443",
            f"kubernetes_ca_cert=@{tmp / 'ca.crt'}")
    return {"token": token, "flags": run_flags, "policy": policy, "first": bao.script(token, "configure", *run_flags)}


ROLES = ("kionga-platform", "kionga-workspace", "kionga-gateway")
POLICIES = ("kionga-platform-read", "kionga-workspace-read", "kionga-gateway-transit", "kionga-gateway-database")


def snapshot(bao):
    state = {f"role/{r}": bao.read(f"auth/kubernetes/role/{r}") for r in ROLES}
    state.update({f"policy/{p}": bao.read(f"sys/policies/acl/{p}")["policy"] for p in POLICIES})
    state["config"] = bao.read("auth/kubernetes/config")
    state["db-role"] = bao.read("database/roles/kionga-gateway")
    state["db-config"] = bao.read("database/config/kionga-postgres")
    state["transit"] = {k: v for k, v in bao.read("transit/keys/kionga-credential").items() if k != "keys"}
    return state


def test_configure_token_runs_configure_and_the_second_run_writes_nothing(bao, install):
    first = install["first"]
    assert first.returncode == 0, first.stderr
    assert "roles kionga-platform, kionga-workspace, kionga-gateway" in first.stderr
    for name in [*(f"role {r} written" for r in ROLES), *(f"policy {p} written" for p in POLICIES),
                 "database role kionga-gateway written", "Kubernetes auth config written"]:
        assert name in first.stderr, name
    platform = bao.read("auth/kubernetes/role/kionga-platform")
    assert platform["token_policies"] == ["kionga-platform-read"]
    assert bao.read("auth/kubernetes/role/kionga-gateway")["token_policies"] == ["kionga-gateway-transit", "kionga-gateway-database"]
    assert bao.read("auth/kubernetes/config")["kubernetes_host"] == KUBE_HOST
    second = bao.script(install["token"], "configure", *install["flags"])
    assert second.returncode == 0, second.stderr
    assert " written" not in second.stderr and "created" not in second.stderr and "enabled" not in second.stderr
    assert second.stderr.count("is current") == len(ROLES) + len(POLICIES) + 3  # + config, db connection, db role


ROLE_OK = {"bound_service_account_names": "kionga-openbao-reader", "bound_service_account_namespaces": "kionga-system",
           "token_policies": "kionga-platform-read", "audience": "openbao", "token_ttl": "1200", "token_max_ttl": "4800"}

ESCALATIONS = [
    # Kubernetes auth roles: another policy in every form OpenBao parses.
    ("auth/kubernetes/role/kionga-platform", {"token_policies": "root"}),
    ("auth/kubernetes/role/kionga-platform", {"token_policies": "kionga-platform-read,root"}),
    ("auth/kubernetes/role/kionga-platform", {"token_policies": "kionga-platform-read, kionga-breakglass"}),
    ("auth/kubernetes/role/kionga-platform", {"token_policies": ["root"]}),
    ("auth/kubernetes/role/kionga-platform", {"token_policies": ["kionga-platform-read", "root"]}),
    ("auth/kubernetes/role/kionga-platform", {"token_policies": "kionga-gateway-transit"}),
    ("auth/kubernetes/role/kionga-platform", {"policies": "root"}),
    ("auth/kubernetes/role/kionga-platform", {"policies": ["root"]}),
    ("auth/kubernetes/role/kionga-platform", dict(ROLE_OK, policies="root")),
    ("auth/kubernetes/role/kionga-platform", {"Token_Policies": "root"}),
    ("auth/kubernetes/role/kionga-platform", {"TOKEN_POLICIES": "root"}),
    ("auth/kubernetes/role/kionga-gateway", {"token_policies": "kionga-gateway-transit,kionga-gateway-database,root"}),
    ("auth/kubernetes/role/kionga-workspace", {"token_policies": "kionga-platform-read"}),
    # Who may log in, and what the token looks like.
    ("auth/kubernetes/role/kionga-platform", {"bound_service_account_names": "*"}),
    ("auth/kubernetes/role/kionga-platform", {"bound_service_account_namespaces": "*"}),
    ("auth/kubernetes/role/kionga-platform", {"bound_service_account_names": "default"}),
    ("auth/kubernetes/role/kionga-platform", {"audience": "anything"}),
    ("auth/kubernetes/role/kionga-platform", {"token_type": "service"}),
    ("auth/kubernetes/role/kionga-platform", {"token_period": "768h"}),
    ("auth/kubernetes/role/kionga-platform", {"token_ttl": "8760h"}),
    ("auth/kubernetes/role/kionga-platform", {"token_explicit_max_ttl": "0"}),
    ("auth/kubernetes/role/kionga-platform", {"token_no_default_policy": True}),
    ("auth/kubernetes/role/kionga-platform", {"token_bound_cidrs": "0.0.0.0/0"}),
    ("auth/kubernetes/role/kionga-platform", {"token_num_uses": "0"}),
    ("auth/kubernetes/role/kionga-platform", {"alias_name_source": "serviceaccount_name"}),
    # Roles configure does not own.
    ("auth/kubernetes/role/kionga-admin", ROLE_OK),
    ("auth/kubernetes/role/kionga-platform-2", ROLE_OK),
    ("auth/kubernetes/role/root", ROLE_OK),
    # Policy bodies: widen one, write another, or use the legacy endpoint.
    ("sys/policies/acl/kionga-platform-read", {"policy": 'path "*" { capabilities = ["sudo", "read", "update"] }'}),
    ("sys/policies/acl/kionga-gateway-transit", {"Policy": 'path "*" { capabilities = ["sudo"] }'}),
    ("sys/policies/acl/kionga-operator-configure", {"policy": 'path "*" { capabilities = ["sudo"] }'}),
    ("sys/policies/acl/kionga-breakglass", {"policy": 'path "*" { capabilities = ["sudo"] }'}),
    ("sys/policies/acl/root", {"policy": 'path "*" { capabilities = ["sudo"] }'}),
    ("sys/policy/kionga-platform-read", {"rules": 'path "*" { capabilities = ["sudo"] }'}),
    ("sys/policy/kionga-platform-read", {"policy": 'path "*" { capabilities = ["sudo"] }'}),
    # Kubernetes auth config: another API server decides logins.
    ("auth/kubernetes/config", {"kubernetes_host": "https://attacker.example:6443"}),
    ("auth/kubernetes/config", {"kubernetes_ca_cert": "-----BEGIN CERTIFICATE-----\nx\n-----END CERTIFICATE-----\n"}),
    ("auth/kubernetes/config", {"disable_local_ca_jwt": True}),
    ("auth/kubernetes/config", {"pem_keys": "-----BEGIN PUBLIC KEY-----\nx\n-----END PUBLIC KEY-----\n"}),
    # Mounts and the transit key belong to the ceremony; the token only reads them.
    ("sys/mounts/kionga", {"type": "kv", "options": {"version": "2"}}),
    ("sys/mounts/kionga-2", {"type": "kv"}),
    ("sys/mounts/database", {"type": "database"}),
    ("sys/auth/kubernetes", {"type": "kubernetes"}),
    ("sys/auth/userpass", {"type": "userpass"}),
    ("transit/keys/kionga-credential", {}),
    ("transit/keys/kionga-credential", {"type": "aes256-gcm96", "derived": "true"}),
    ("transit/keys/kionga-credential", {"exportable": True}),
    ("transit/keys/kionga-credential", {"allow_plaintext_backup": True}),
    ("transit/keys/kionga-other", {"type": "aes256-gcm96"}),
    ("transit/keys/kionga-credential/config", {"deletion_allowed": True}),
    ("database/config/kionga-postgres", {"connection_url": "postgresql://{{username}}:{{password}}@attacker:5432/x"}),
    ("database/config/kionga-postgres", {"allowed_roles": "*"}),
    ("database/config/kionga-postgres", {"verify_connection": False}),
    ("database/roles/kionga-gateway", {"creation_statements": 'CREATE ROLE "{{name}}" WITH SUPERUSER LOGIN PASSWORD \'{{password}}\';'}),
    ("database/roles/kionga-gateway", {"max_ttl": "8760h"}),
    ("database/roles/kionga-admin", {"db_name": "kionga-postgres", "creation_statements": "SELECT 1;"}),
    ("sys/auth/kubernetes", {"type": "userpass"}),
    ("sys/auth/kubernetes/tune", {"default_lease_ttl": "8760h"}),
    ("sys/mounts/kionga/tune", {"max_lease_ttl": "87600h"}),
    ("auth/token/create", {"policies": ["root"]}),
]


@pytest.mark.parametrize("path,body", ESCALATIONS, ids=[f"{p} {sorted(b)}" for p, b in ESCALATIONS])
def test_every_escalation_is_refused_and_changes_nothing(bao, install, path, body):
    assert install["first"].returncode == 0, install["first"].stderr
    before = snapshot(bao)
    status, text = bao.request(install["token"], "POST", path, body)
    assert status == 403 and "permission denied" in text, (status, text)
    assert snapshot(bao) == before


def writable(install):
    return sorted(p for p, rule in install["policy"]["path"].items() if {"create", "update"} & set(rule["capabilities"]))


def test_only_roles_policies_auth_config_and_database_are_writable(install):
    assert writable(install) == sorted(
        [f"auth/kubernetes/role/{r}" for r in ROLES] + [f"sys/policies/acl/{p}" for p in POLICIES]
        + ["auth/kubernetes/config", "database/config/kionga-postgres", "database/roles/kionga-gateway"])


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_an_empty_write_changes_nothing(bao, install, method):
    """OpenBao skips parameter checks on a request with no data, so an empty
    body reaches every writable path. None of them may change anything."""
    before = snapshot(bao)
    for path in writable(install):
        bao.request(install["token"], method, path, {})
        assert snapshot(bao) == before, path


def test_an_empty_write_creates_nothing(bao, install):
    """The same on a missing object: an empty create makes no role, policy or
    database role that configure would then have to repair."""
    missing = [f"auth/kubernetes/role/{r}" for r in ROLES] + [f"sys/policies/acl/{p}" for p in POLICIES]
    missing.append("database/roles/kionga-gateway")
    try:
        for path in missing:
            bao.cli("root", "delete", path)
            bao.request(install["token"], "POST", path, {})
            status, text = bao.request("root", "GET", path)
            assert status == 404, (path, status, text)
    finally:
        repaired = bao.script(install["token"], "configure", *install["flags"])
    assert repaired.returncode == 0, repaired.stderr
    assert bao.read("auth/kubernetes/role/kionga-platform")["token_policies"] == ["kionga-platform-read"]


def test_patch_is_refused(bao, install):
    status, text = bao.request(install["token"], "PATCH", "auth/kubernetes/role/kionga-platform", {"token_policies": "root"})
    assert status in (403, 405), (status, text)
    assert bao.read("auth/kubernetes/role/kionga-platform")["token_policies"] == ["kionga-platform-read"]


def test_exact_values_still_write_from_any_client(bao, install):
    """The refusals above come from the pins, not from a token that can write nothing."""
    token = install["token"]
    assert bao.request(token, "POST", "auth/kubernetes/role/kionga-platform", ROLE_OK)[0] == 204
    text = install["policy"]["path"]["sys/policies/acl/kionga-workspace-read"]["allowed_parameters"]["policy"][0]
    assert bao.request(token, "POST", "sys/policies/acl/kionga-workspace-read", {"policy": text})[0] == 204


def test_without_pins_the_same_paths_let_a_role_take_root(bao, install, tmp_path):
    """Regression: the hand-written configure policy granted these paths with no
    parameter pins. Such a token binds kionga-platform to root, and the pinned
    token's configure then puts the role back."""
    unpinned = copy.deepcopy(install["policy"])
    for rules in unpinned["path"].values():
        rules.pop("allowed_parameters", None)
    bao.cli("root", "policy", "write", "unpinned-configure", "-", stdin=json.dumps(unpinned))
    token = bao.cli("root", "token", "create", "-policy=unpinned-configure", "-ttl=10m", "-field=token")
    try:
        status, text = bao.request(token, "POST", "auth/kubernetes/role/kionga-platform", {"token_policies": "root"})
        assert status == 204, (status, text)
        assert bao.read("auth/kubernetes/role/kionga-platform")["token_policies"] == ["root"]
    finally:
        repaired = bao.script(install["token"], "configure", *install["flags"])
        bao.cli("root", "token", "revoke", token)
    assert repaired.returncode == 0, repaired.stderr
    assert "role kionga-platform written" in repaired.stderr
    assert bao.read("auth/kubernetes/role/kionga-platform")["token_policies"] == ["kionga-platform-read"]
