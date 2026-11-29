"""scripts/openbao-bootstrap.sh against a Compose project (--compose): the bundled
OpenBao of the Compose and single-server installs. The stub `docker` runs
`compose exec` locally, so the same stub `bao` answers (tests/openbao_stub.py).

init, unseal and status reach the server through `docker compose exec`, configure
leaves Kubernetes auth out, approle gives the Agent a role that reads only the
paths it renders and writes its two credential files once, tls makes a private CA,
and a second run changes nothing."""

import json
import os
import shutil
import stat
import subprocess
import sys

import pytest

from test_openbao_bootstrap import SCRIPT, STUB, Cluster, assert_no_leak, paths, policy

SERVICE = "openbao"
PATHS = ("gateway", "sandbox", "agent-designer")
# Reads that use the write verb: a status question, not a change.
LOOKUPS = ("secret-id/lookup",)


class Compose(Cluster):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        tool = self.bin / "docker"
        tool.write_text(f"#!{sys.executable}\n" + STUB.read_text())
        tool.chmod(0o755)
        (self.bin / "kubectl").unlink()  # a Compose install has no kubectl
        state = self.state
        state.update(pods=[SERVICE], sealed={SERVICE: True}, compose_project="kionga")
        self.state_file.write_text(json.dumps(state))
        self.approle = tmp_path / "approle"

    def run(self, *args, env=None):
        # KIONGA_ENGINE keeps scripts/container.sh on the stub docker whatever this checkout selected.
        return super().run(*args, env={"KIONGA_ENGINE": "docker", **(env or {})})

    def compose(self, command, *args, env=None):
        return self.run(command, "--compose", "kionga", *args, env=env)

    def changes(self):
        return [words for words in self.mutations() if not any(words[1].endswith(lookup) for lookup in LOOKUPS if len(words) > 1)]

    def secret_values(self):
        values = super().secret_values()
        for ids in self.state.get("secret_ids", {}).values():
            values += list(ids)
        return values


def agent_args(cluster):
    return [arg for path in PATHS for arg in ("--agent-path", path)] + ["--approle-dir", str(cluster.approle)]


def bootstrap(cluster, *extra):
    result = cluster.compose("all", "--key-file", str(cluster.keys), *agent_args(cluster), *extra)
    assert result.returncode == 0, result.stderr
    return result


@pytest.fixture
def cluster(tmp_path):
    return Compose(tmp_path)


@pytest.fixture
def ready(cluster):
    bootstrap(cluster)
    cluster.reset_log()
    return cluster


def test_all_initializes_unseals_and_configures_through_compose_exec(cluster):
    result = bootstrap(cluster)
    state = cluster.state
    assert state["initialized"] and state["sealed"] == {SERVICE: False}
    assert stat.S_IMODE(cluster.keys.stat().st_mode) == 0o600
    assert json.loads(cluster.keys.read_text())["root_token"] == state["root"]
    execs = [c["argv"] for c in cluster.calls() if c["tool"] == "docker" and "exec" in c["argv"]]
    assert execs and all(argv[:6] == ["compose", "-p", "kionga", "exec", "-T", SERVICE] for argv in execs)
    assert not any(c["tool"] == "kubectl" for c in cluster.calls())
    # Every bao call ran in the service's container, and the token arrived on stdin.
    bao = [c for c in cluster.calls() if c["tool"] == "bao"]
    assert bao and all(c["pod"] == SERVICE for c in bao)
    assert state["root"] not in json.dumps([c["argv"] for c in cluster.calls()])
    assert_no_leak(cluster, result)


def test_configure_leaves_kubernetes_auth_out_and_enables_approle(ready):
    state = ready.state
    assert state["mounts"]["kionga/"] == {"type": "kv", "options": {"version": "2"}}
    assert state["objects"]["transit/keys/kionga-credential"] == {"type": "aes256-gcm96", "derived": True}
    assert "kubernetes/" not in state["auths"] and state["auths"]["approle/"]["type"] == "approle"
    assert not [name for name in state["objects"] if name.startswith("auth/kubernetes/")]
    assert [name for name in state["objects"] if name.startswith("sys/policies/acl/")] == ["sys/policies/acl/kionga-agent-read"]


def test_the_agent_policy_reads_only_the_paths_it_renders(ready):
    text = policy(ready, "kionga-agent-read")
    assert paths(text) == {f"kionga/data/{path}" for path in PATHS}
    assert text.count('capabilities = ["read"]') == len(PATHS)
    for word in ("sudo", "delete", "list", "create", "update", "*", "transit", "sys/", "auth/"):
        assert word not in text
    role = ready.state["objects"]["auth/approle/role/kionga-agent"]
    assert role["token_policies"] == ["kionga-agent-read"] and role["bind_secret_id"] is True
    assert (role["token_ttl"], role["token_max_ttl"]) == (3600, 86400)


def test_approle_files_are_private_and_hold_what_openbao_issued(ready):
    files = {path.name: path for path in ready.approle.iterdir()}
    assert set(files) == {"role-id", "secret-id", "secret-id-accessor"}
    assert stat.S_IMODE(ready.approle.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in files.values())
    ids = ready.state["secret_ids"]["kionga-agent"]
    assert files["role-id"].read_text() == "role-id-of-kionga-agent"
    assert ids == {files["secret-id"].read_text(): files["secret-id-accessor"].read_text()}


def test_a_second_run_changes_nothing(ready):
    before, files = ready.state, {path.name: path.read_text() for path in ready.approle.iterdir()}
    result = bootstrap(ready)
    assert ready.changes() == [], ready.changes()
    assert ready.state == before
    assert {path.name: path.read_text() for path in ready.approle.iterdir()} == files
    for line in ("already initialized", "openbao is unsealed", "role kionga-agent is current", "secret-id is current"):
        assert line in result.stderr
    assert_no_leak(ready, result)


def test_a_secret_id_openbao_no_longer_knows_is_replaced(ready):
    # A new OpenBao volume, or a secret-id destroyed by hand: the file is stale.
    state = ready.state
    state["secret_ids"]["kionga-agent"] = {}
    ready.state_file.write_text(json.dumps(state))
    stale = (ready.approle / "secret-id").read_text()
    result = ready.compose("approle", "--key-file", str(ready.keys), *agent_args(ready))
    assert result.returncode == 0, result.stderr
    assert "does not know the secret-id" in result.stderr
    fresh = (ready.approle / "secret-id").read_text()
    assert fresh != stale and list(ready.state["secret_ids"]["kionga-agent"]) == [fresh]
    assert_no_leak(ready, result, extra=[stale])


def test_rotate_secret_id_destroys_the_old_one(ready):
    old = (ready.approle / "secret-id").read_text()
    result = ready.compose("approle", "--key-file", str(ready.keys), *agent_args(ready), "--rotate-secret-id")
    assert result.returncode == 0, result.stderr
    new = (ready.approle / "secret-id").read_text()
    assert new != old and list(ready.state["secret_ids"]["kionga-agent"]) == [new]
    assert "previous secret-id is destroyed" in result.stderr
    assert stat.S_IMODE((ready.approle / "secret-id").stat().st_mode) == 0o600
    assert_no_leak(ready, result, extra=[old])


def test_a_changed_path_list_rewrites_only_the_policy(ready):
    result = ready.compose("approle", "--key-file", str(ready.keys), "--agent-path", "gateway", "--approle-dir", str(ready.approle))
    assert result.returncode == 0, result.stderr
    assert ready.changes() == [["policy", "write", "kionga-agent-read"]]
    assert paths(policy(ready, "kionga-agent-read")) == {"kionga/data/gateway"}


def test_credential_files_others_can_read_are_refused(ready):
    (ready.approle / "secret-id").chmod(0o644)
    result = ready.compose("approle", "--key-file", str(ready.keys), *agent_args(ready))
    assert result.returncode != 0 and "readable by group or others" in result.stderr
    assert ready.changes() == []


@pytest.mark.parametrize("args,message", [
    ([], "needs --agent-path"),
    (["--agent-path", "Gateway"], "invalid KV path"),
    (["--agent-path", "kionga/*"], "invalid KV path"),
    (["--agent-path", "gateway", "--service", "bad name"], "--service takes"),
])
def test_approle_refuses_unsafe_options(ready, args, message):
    result = ready.compose("approle", "--key-file", str(ready.keys), *args)
    assert result.returncode != 0 and message in result.stderr
    assert ready.changes() == []


def test_compose_and_addr_cannot_be_combined(cluster):
    result = cluster.compose("status", "--addr", "https://bao.example.com:8200")
    assert result.returncode != 0 and "two different OpenBao servers" in result.stderr
    assert "Compose project name" in cluster.run("status", "--compose", "Bad Project").stderr


def test_status_and_unseal_after_a_restart(ready):
    assert ready.compose("status").stdout == "openbao initialized=true sealed=false\n"
    state = ready.state
    state["sealed"][SERVICE] = True  # the container restarted
    ready.state_file.write_text(json.dumps(state))
    assert ready.compose("status").stdout == "openbao initialized=true sealed=true\n"
    assert "run init or unseal first" in ready.compose("seed", "--key-file", str(ready.keys), "--generate", "gateway/X=hex:16").stderr
    result = ready.compose("unseal", "--key-file", str(ready.keys))
    assert result.returncode == 0, result.stderr
    assert ready.state["sealed"] == {SERVICE: False}
    assert_no_leak(ready, result)


def test_seed_and_rotate_reach_the_compose_server(ready):
    seed = ["--key-file", str(ready.keys), "--generate", "gateway/KIONGA_LOCAL_PASSWORD=hex:24"]
    assert ready.compose("seed", *seed).returncode == 0
    first = ready.state["kv"]["kionga/gateway"]["KIONGA_LOCAL_PASSWORD"]
    ready.reset_log()
    assert ready.compose("seed", *seed).returncode == 0 and ready.changes() == []
    result = ready.compose("seed", "--key-file", str(ready.keys), "--rotate", "gateway/KIONGA_LOCAL_PASSWORD=hex:24")
    assert result.returncode == 0, result.stderr
    assert ready.state["kv"]["kionga/gateway"]["KIONGA_LOCAL_PASSWORD"] != first
    assert_no_leak(ready, result, extra=[first])


def test_a_service_that_is_not_running_stops_init(cluster):
    state = cluster.state
    state["running"] = []
    cluster.state_file.write_text(json.dumps(state))
    result = cluster.compose("init", "--key-file", str(cluster.keys), env={"OPENBAO_BOOTSTRAP_WAIT_SECONDS": "0"})
    assert result.returncode != 0 and "is not running; start it first" in result.stderr
    assert not cluster.state["initialized"] and not cluster.keys.exists()


def test_the_wrong_project_reaches_nothing(cluster):
    result = cluster.run("init", "--compose", "other", "--key-file", str(cluster.keys), env={"OPENBAO_BOOTSTRAP_WAIT_SECONDS": "0"})
    assert result.returncode != 0 and not cluster.state["initialized"]


def test_kionga_compose_overrides_the_engine_selection(cluster):
    wrapper = cluster.tmp / "engine"
    wrapper.write_text('#!/bin/sh\necho used >>"$0.calls"\nexec docker "$@"\n')
    wrapper.chmod(0o755)
    result = cluster.compose("status", env={"KIONGA_COMPOSE": f"{wrapper} compose"})
    assert result.returncode == 0, result.stderr
    assert (cluster.tmp / "engine.calls").exists()


def test_ca_and_reload_tls_explain_the_compose_way(ready):
    assert "ca.crt in the --tls-dir" in ready.compose("ca", "--ca-out", str(ready.tmp / "ca.crt")).stderr
    assert "ca.crt in the --tls-dir" in ready.compose("all", "--key-file", str(ready.keys), "--ca-out", "x", *agent_args(ready)).stderr
    assert "restart the openbao service, then unseal" in ready.compose("reload-tls").stderr


def test_approle_works_for_an_openbao_you_run_yourself(cluster):
    state = cluster.state
    state.update(initialized=True, root="external-admin-token", sealed={})
    cluster.state_file.write_text(json.dumps(state))
    result = cluster.run("approle", "--addr", "https://bao.example.com:8200", "--agent-path", "gateway",
                         "--approle-dir", str(cluster.approle), env={"BAO_TOKEN": "external-admin-token"})
    assert result.returncode == 0, result.stderr
    assert not any(c["tool"] == "docker" for c in cluster.calls())
    assert (cluster.approle / "secret-id").read_text() in cluster.state["secret_ids"]["kionga-agent"]


# tls ---------------------------------------------------------------------------

needs_openssl = pytest.mark.skipif(not shutil.which("openssl"), reason="openssl is required")


def openssl(*args):
    return subprocess.run(["openssl", *args], capture_output=True, text=True)


@needs_openssl
def test_tls_makes_a_private_ca_and_a_server_certificate(cluster):
    directory = cluster.tmp / "tls"
    result = cluster.run("tls", "--tls-dir", str(directory), "--tls-name", "bao.internal")
    assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in directory.iterdir()) == ["ca.crt", "tls.crt", "tls.key"]  # no CA key is kept
    assert stat.S_IMODE((directory / "tls.key").stat().st_mode) == 0o600
    assert openssl("verify", "-CAfile", str(directory / "ca.crt"), str(directory / "tls.crt")).returncode == 0
    text = openssl("x509", "-in", str(directory / "tls.crt"), "-noout", "-text").stdout
    for name in ("DNS:openbao", "DNS:localhost", "IP Address:127.0.0.1", "DNS:bao.internal", "TLS Web Server Authentication"):
        assert name in text
    assert "CA:FALSE" in text
    assert "CA:TRUE" in openssl("x509", "-in", str(directory / "ca.crt"), "-noout", "-text").stdout
    assert "PRIVATE KEY" not in result.stdout + result.stderr
    assert not any(c["tool"] in ("bao", "docker", "kubectl") for c in cluster.calls())


@needs_openssl
def test_tls_keeps_what_exists_and_renew_replaces_it(cluster):
    directory = cluster.tmp / "tls"
    assert cluster.run("tls", "--tls-dir", str(directory)).returncode == 0
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    result = cluster.run("tls", "--tls-dir", str(directory))
    assert result.returncode == 0 and "kept" in result.stderr
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before
    assert cluster.run("tls", "--tls-dir", str(directory), "--renew").returncode == 0
    after = {path.name: path.read_bytes() for path in directory.iterdir()}
    assert set(after) == set(before) and all(after[name] != before[name] for name in before)


@needs_openssl
def test_tls_warns_before_expiry_and_refuses_a_partial_directory(cluster):
    directory = cluster.tmp / "tls"
    assert cluster.run("tls", "--tls-dir", str(directory), env={"OPENBAO_TLS_DAYS": "7"}).returncode == 0
    result = cluster.run("tls", "--tls-dir", str(directory))
    assert result.returncode == 0 and "expires within 30 days" in result.stderr
    (directory / "tls.key").unlink()
    result = cluster.run("tls", "--tls-dir", str(directory))
    assert result.returncode != 0 and "holds part of a CA" in result.stderr
    assert "needs --tls-dir" in cluster.run("tls").stderr
    assert "takes a DNS name" in cluster.run("tls", "--tls-dir", str(directory), "--renew", "--tls-name", "bad name").stderr


# snapshot and restore ----------------------------------------------------------

def seeded(cluster):
    seed = ("--key-file", str(cluster.keys), "--generate", "gateway/KIONGA_CREDENTIAL_KEY=base64:32",
            "--generate", "shared/KIONGA_INTERNAL_TOKEN=hex:24")
    result = cluster.compose("seed", *seed)
    assert result.returncode == 0, result.stderr
    cluster.reset_log()
    return cluster


def snapshot_calls(cluster):
    return [c for c in cluster.calls() if c["tool"] == "bao" and c["argv"][:3] == ["operator", "raft", "snapshot"]]


def test_snapshot_streams_to_a_private_host_file(ready):
    seeded(ready)
    target = ready.tmp / "backups" / "openbao.snap"
    target.parent.mkdir()
    result = ready.compose("snapshot", "--key-file", str(ready.keys), "--snapshot-file", str(target))
    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    data = target.read_bytes()
    assert data[:2] == b"\x1f\x8b" and json.loads(__import__("gzip").decompress(data))["kv"] == ready.state["kv"]
    # The CLI writes to the exec's stdout: nothing lands in the container's /tmp.
    calls = snapshot_calls(ready)
    assert [c["argv"] for c in calls] == [["operator", "raft", "snapshot", "save", "/dev/stdout"]]
    assert calls[0]["pod"] == SERVICE and calls[0]["token"]
    execs = [c["argv"] for c in ready.calls() if c["tool"] == "docker" and "exec" in c["argv"]]
    assert execs and all(argv[:6] == ["compose", "-p", "kionga", "exec", "-T", SERVICE] for argv in execs)
    assert not any("/tmp" in json.dumps(c["argv"]) for c in ready.calls())
    assert f"written to {target}" in result.stderr and "mode 600" in result.stderr
    assert_no_leak(ready, result)


def test_snapshot_never_overwrites_and_needs_a_directory(ready):
    target = ready.tmp / "openbao.snap"
    target.write_bytes(b"keep me")
    result = ready.compose("snapshot", "--key-file", str(ready.keys), "--snapshot-file", str(target))
    assert result.returncode != 0 and "refusing to overwrite" in result.stderr
    assert target.read_bytes() == b"keep me" and not snapshot_calls(ready)
    link = ready.tmp / "link.snap"
    link.symlink_to(ready.tmp / "nowhere")
    result = ready.compose("snapshot", "--key-file", str(ready.keys), "--snapshot-file", str(link))
    assert result.returncode != 0 and "refusing to overwrite" in result.stderr and not (ready.tmp / "nowhere").exists()
    result = ready.compose("snapshot", "--key-file", str(ready.keys), "--snapshot-file", str(ready.tmp / "missing" / "a.snap"))
    assert result.returncode != 0 and "does not exist" in result.stderr
    assert "needs --snapshot-file" in ready.compose("snapshot", "--key-file", str(ready.keys)).stderr


def test_a_failed_snapshot_leaves_no_partial_file(ready):
    state = ready.state
    state["snapshot_fails"] = True
    ready.state_file.write_text(json.dumps(state))
    target = ready.tmp / "openbao.snap"
    result = ready.compose("snapshot", "--key-file", str(ready.keys), "--snapshot-file", str(target))
    assert result.returncode != 0 and "snapshot failed" in result.stderr and not target.exists()


def test_snapshot_refuses_a_sealed_server(ready):
    state = ready.state
    state["sealed"] = {SERVICE: True}
    ready.state_file.write_text(json.dumps(state))
    target = ready.tmp / "openbao.snap"
    result = ready.compose("snapshot", "--key-file", str(ready.keys), "--snapshot-file", str(target))
    assert result.returncode != 0 and "run init or unseal first" in result.stderr and not target.exists()


def test_restore_needs_explicit_confirmation(ready):
    seeded(ready)
    target = ready.tmp / "openbao.snap"
    assert ready.compose("snapshot", "--key-file", str(ready.keys), "--snapshot-file", str(target)).returncode == 0
    ready.reset_log()
    result = ready.compose("restore", "--key-file", str(ready.keys), "--snapshot-file", str(target))
    assert result.returncode != 0 and "--confirm-restore" in result.stderr
    assert not any(c["tool"] in ("bao", "docker") for c in ready.calls()), "nothing reached OpenBao"


def test_restore_puts_the_snapshot_back(ready):
    seeded(ready)
    target = ready.tmp / "openbao.snap"
    assert ready.compose("snapshot", "--key-file", str(ready.keys), "--snapshot-file", str(target)).returncode == 0
    before = ready.state["kv"]
    rotated = ready.compose("seed", "--key-file", str(ready.keys), "--rotate", "gateway/KIONGA_CREDENTIAL_KEY=base64:32")
    assert rotated.returncode == 0 and ready.state["kv"] != before
    ready.reset_log()
    result = ready.compose("restore", "--key-file", str(ready.keys), "--snapshot-file", str(target), "--confirm-restore")
    assert result.returncode == 0, result.stderr
    assert ready.state["kv"] == before
    calls = snapshot_calls(ready)
    assert [c["argv"] for c in calls] == [["operator", "raft", "snapshot", "restore", "/dev/stdin"]]
    assert calls[0]["token"] and calls[0]["pod"] == SERVICE
    assert_no_leak(ready, result)


def test_restore_refuses_a_shared_or_foreign_file(ready):
    target = ready.tmp / "openbao.snap"
    assert ready.compose("snapshot", "--key-file", str(ready.keys), "--snapshot-file", str(target)).returncode == 0
    target.chmod(0o644)
    result = ready.compose("restore", "--key-file", str(ready.keys), "--snapshot-file", str(target), "--confirm-restore")
    assert result.returncode != 0 and "chmod 600" in result.stderr
    other = ready.tmp / "notes.txt"
    other.write_text("not a snapshot")
    other.chmod(0o600)
    result = ready.compose("restore", "--key-file", str(ready.keys), "--snapshot-file", str(other), "--confirm-restore")
    assert result.returncode != 0 and "not an OpenBao snapshot" in result.stderr
    result = ready.compose("restore", "--key-file", str(ready.keys), "--snapshot-file", str(ready.tmp / "none"), "--confirm-restore")
    assert result.returncode != 0 and "no snapshot at" in result.stderr


def test_restore_from_another_cluster_needs_its_own_flag(ready):
    seeded(ready)
    target = ready.tmp / "openbao.snap"
    assert ready.compose("snapshot", "--key-file", str(ready.keys), "--snapshot-file", str(target)).returncode == 0
    state = ready.state
    state["cluster"] = "rebuilt"
    ready.state_file.write_text(json.dumps(state))
    args = ("restore", "--key-file", str(ready.keys), "--snapshot-file", str(target), "--confirm-restore")
    result = ready.compose(*args)
    assert result.returncode != 0 and "restore failed" in result.stderr
    result = ready.compose(*args, "--from-other-cluster")
    assert result.returncode == 0, result.stderr
    assert snapshot_calls(ready)[-1]["argv"] == ["operator", "raft", "snapshot", "restore", "-force", "/dev/stdin"]
    assert "key shares of the cluster the snapshot came from" in result.stderr
