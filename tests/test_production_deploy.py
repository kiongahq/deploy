import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("vm_deploy", ROOT / "vm/up.py")
vm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vm)
cloud_spec = importlib.util.spec_from_file_location("cloud_preflight", ROOT / "scripts/cloud-preflight.py")
cloud = importlib.util.module_from_spec(cloud_spec)
cloud_spec.loader.exec_module(cloud)


def vm_inputs(tmp_path):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"KIONGA_ALLOWED_ORIGIN": "https://app.company.test"}))
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    for name in vm.REQUIRED_SECRETS:
        path = secrets / name
        path.write_text("test-value")
        path.chmod(0o640)
    deployment = dict(domain="app.company.test", acme_email="ops@company.test",
                      gateway_image="registry/gateway@sha256:" + "a" * 64,
                      caddy_image="caddy@sha256:" + "b" * 64,
                      config_file=str(config), secrets_directory=str(secrets))
    path = tmp_path / "deployment.json"
    path.write_text(json.dumps(deployment))
    return path, deployment


def test_vm_uses_paths_not_secret_environment(tmp_path, monkeypatch):
    path, data = vm_inputs(tmp_path)
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "must-not-inherit")
    env = vm.deployment_environment(path)
    assert "OIDC_CLIENT_SECRET" not in env
    assert "test-value" not in str(env)
    assert env["KIONGA_SECRETS_DIR"] == data["secrets_directory"]


def test_vm_compose_resolves_without_repository_dotenv(tmp_path):
    if not shutil.which("docker"):
        pytest.skip("Docker Compose is required for VM configuration validation")
    path, _ = vm_inputs(tmp_path)
    result = subprocess.run(
        ["docker", "compose", "--env-file", "/dev/null", "-f", str(ROOT / "vm/compose.yaml"), "config", "--quiet"],
        env=vm.deployment_environment(path), capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr


def test_vm_pull_failure_explains_private_registry_login(monkeypatch):
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 1)
    monkeypatch.setattr(vm.subprocess, "run", fake_run)
    with pytest.raises(SystemExit) as failure:
        vm.pull_images(["docker", "compose"], {})
    assert calls == [["docker", "compose", "pull"]]
    assert "docker login ghcr.io" in str(failure.value) and "read:packages" in str(failure.value)


@pytest.mark.parametrize("problem", ["tag", "origin", "missing", "world-readable"])
def test_vm_rejects_unsafe_inputs(tmp_path, problem):
    path, data = vm_inputs(tmp_path)
    if problem == "tag":
        data["gateway_image"] = "gateway:latest"
    elif problem == "origin":
        data["domain"] = "other.company.test"
    elif problem == "missing":
        (Path(data["secrets_directory"]) / "DATABASE_URL").unlink()
    else:
        (Path(data["secrets_directory"]) / "DATABASE_URL").chmod(0o644)
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        vm.deployment_environment(path)


def helm_binary():
    helm = os.getenv("HELM") or shutil.which("helm")
    # Where scripts/bootstrap-k8s-tools.sh installs it.
    local = Path(os.getenv("MLOPS_TOOLS_BIN") or ROOT / ".tools.nosync/bin") / "helm"
    if not helm and local.exists():
        helm = str(local)
    if not helm:
        pytest.skip("Helm required for chart validation; deployment CI installs it")
    return helm


def render_chart(tmp_path, **overrides):
    values = yaml.safe_load((ROOT / "helm/production.example.yaml").read_text())
    values["images"] = {name: f"registry/{name}@sha256:" + "a" * 64 for name in values["images"]}
    values.update(overrides)
    file = tmp_path / "values.yaml"
    file.write_text(yaml.safe_dump(values))
    result = subprocess.run([helm_binary(), "template", "kionga", str(ROOT / "helm/kionga"),
                             "--namespace", "kionga-system", "-f", str(file)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def test_managed_chart_security_and_availability(tmp_path):
    docs = render_chart(tmp_path)
    workloads = [d for d in docs if d["kind"] == "Deployment"]
    assert len(workloads) == 6
    assert len([d for d in docs if d["kind"] == "PodDisruptionBudget"]) == 6
    for deployment in workloads:
        pod = deployment["spec"]["template"]["spec"]
        container = pod["containers"][0]
        assert "@sha256:" in container["image"]
        assert container["securityContext"]["readOnlyRootFilesystem"]
        assert container["securityContext"]["capabilities"]["drop"] == ["ALL"]
        assert pod["securityContext"]["runAsNonRoot"]
        assert pod["topologySpreadConstraints"]
    assert not any(d["kind"] in ("ClusterRole", "ClusterRoleBinding", "Secret") for d in docs)
    assert all(d["spec"]["type"] == "ClusterIP" for d in docs if d["kind"] == "Service")
    ingress = next(d for d in docs if d["kind"] == "Ingress")
    assert ingress["spec"]["tls"]
    workspace_ingress = next(d for d in docs if d["kind"] == "Ingress" and d["metadata"]["name"] == "kionga-workspaces")
    assert workspace_ingress["spec"]["rules"][0]["host"] == "*.workspaces.example.com"
    assert workspace_ingress["spec"]["tls"][0]["hosts"] == ["*.workspaces.example.com"]
    assert any(d["kind"] == "ExternalSecret" for d in docs)
    assert len([d for d in docs if d["kind"] == "ServiceMonitor"]) == 3
    assert any(d["kind"] == "PrometheusRule" for d in docs)


def test_private_registry_pull_secrets_reach_every_pod(tmp_path):
    docs = render_chart(tmp_path, imagePullSecrets=[{"name": "ghcr-pull"}, {"name": "mirror"}])
    for deployment in (d for d in docs if d["kind"] == "Deployment"):
        assert deployment["spec"]["template"]["spec"]["imagePullSecrets"] == [{"name": "ghcr-pull"}, {"name": "mirror"}]
    operator = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-operator"))
    env = {e["name"]: e.get("value") for e in operator["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["KIONGA_IMAGE_PULL_SECRETS"] == "ghcr-pull,mirror"


def test_component_extra_env_supports_secret_references(tmp_path):
    components = yaml.safe_load((ROOT / "helm/kionga/values.yaml").read_text())["components"]
    gateway = dict(components["gateway"], extraEnv=[
        {"name": "TENANT_A_STORAGE", "valueFrom": {"secretKeyRef": {"name": "tenant-a-storage", "key": "credentials"}}}])
    docs = render_chart(tmp_path, components={**components, "gateway": gateway})
    deployment = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "kionga-gateway")
    env = {e["name"]: e for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["TENANT_A_STORAGE"]["valueFrom"]["secretKeyRef"] == {"name": "tenant-a-storage", "key": "credentials"}
    others = [d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] != "kionga-gateway"]
    assert all("TENANT_A_STORAGE" not in str(d) for d in others)


def test_no_pull_secrets_by_default(tmp_path):
    for deployment in (d for d in render_chart(tmp_path) if d["kind"] == "Deployment"):
        pod = deployment["spec"]["template"]["spec"]
        assert "imagePullSecrets" not in pod
        assert all(e["name"] != "KIONGA_IMAGE_PULL_SECRETS" for e in pod["containers"][0]["env"])


def test_chart_refuses_unpinned_default_images():
    result = subprocess.run([helm_binary(), "template", "kionga", str(ROOT / "helm/kionga"), "--set", "ingress.enabled=false"],
                            capture_output=True, text=True)
    assert result.returncode != 0
    assert "immutable" in result.stderr


@pytest.mark.parametrize("provider,provisioner", [
    ("eks", "ebs.csi.aws.com"), ("gke", "pd.csi.storage.gke.io"),
    ("aks", "disk.csi.azure.com"),
])
def test_provider_overlay_and_storage_class(provider, provisioner, tmp_path):
    overlay = yaml.safe_load((ROOT / f"helm/providers/{provider}.example.yaml").read_text())
    storage = yaml.safe_load((ROOT / f"helm/providers/{provider}-storageclass.example.yaml").read_text())
    assert overlay["storageClass"] == storage["metadata"]["name"]
    assert storage["provisioner"] == provisioner
    assert storage["allowVolumeExpansion"] is True
    assert storage["volumeBindingMode"] == "WaitForFirstConsumer"
    assert storage["reclaimPolicy"] == "Retain"


def test_eks_preflight_fails_without_network_policy(monkeypatch):
    class Args:
        cluster = "staging"
        region = "us-east-1"
        context = "staging"

    def fake_command(*argv):
        if "describe-cluster" in argv:
            return {"cluster": {"status": "ACTIVE", "arn": "arn:aws:eks:us-east-1:123:cluster/staging", "endpoint": "https://eks.example", "identity": {"oidc": {"issuer": "https://oidc.example"}}}}
        if "list-open-id-connect-providers" in argv:
            return {"OpenIDConnectProviderList": [{"Arn": "arn:aws:iam::123:oidc-provider/oidc.example"}]}
        return {"addon": {"status": "ACTIVE", "configurationValues": "{}"}}

    monkeypatch.setattr(cloud, "command", fake_command)
    monkeypatch.setattr(cloud, "check_context_endpoint", lambda *_: None)
    with pytest.raises(ValueError, match="NetworkPolicy is disabled"):
        cloud.check_eks(Args())


def test_cloud_common_rejects_single_zone(monkeypatch):
    def fake_command(*argv):
        if "nodes" in argv:
            return {"items": [{"metadata": {"labels": {"topology.kubernetes.io/zone": "a"}},
                               "status": {"conditions": [{"type": "Ready", "status": "True"}]}}] * 3}
        raise AssertionError("StorageClass must not be reached")

    monkeypatch.setattr(cloud, "command", fake_command)
    with pytest.raises(ValueError, match="two zones"):
        cloud.check_common("staging", "storage", "csi.example")


@pytest.mark.parametrize("provider,payload", [
    ("gke", {"status": "RUNNING", "endpoint": "10.0.0.1",
             "workloadIdentityConfig": {"workloadPool": "project.svc.id.goog"},
             "networkConfig": {"datapathProvider": "ADVANCED_DATAPATH"},
             "addonsConfig": {"gcePersistentDiskCsiDriverConfig": {"enabled": True}}}),
    ("aks", {"provisioningState": "Succeeded", "fqdn": "aks.example",
             "oidcIssuerProfile": {"enabled": True},
             "securityProfile": {"workloadIdentity": {"enabled": True}},
             "networkProfile": {"networkPolicy": "cilium"}}),
])
def test_other_provider_preflights(provider, payload, monkeypatch):
    class Args:
        cluster = "staging"
        project = "project"
        location = "region"
        resource_group = "group"
        context = "staging"

    monkeypatch.setattr(cloud, "command", lambda *_: payload)
    monkeypatch.setattr(cloud, "check_context_endpoint", lambda *_: None)
    getattr(cloud, f"check_{provider}")(Args())


def test_cloud_context_rejects_different_cluster(monkeypatch):
    class Result:
        stdout = "https://unexpected.example"

    monkeypatch.setattr(cloud.subprocess, "run", lambda *_, **__: Result())
    with pytest.raises(ValueError, match="different cluster"):
        cloud.check_context_endpoint("staging", "https://expected.example")


def test_kubernetes_pipeline_executor_is_opt_in_and_namespaced(tmp_path):
    """The gateway may create and delete Jobs and read Pods/Events in one
    dedicated namespace, nothing cluster-wide, and only when enabled."""
    def executor_parts(docs):
        roles = [d for d in docs if d["kind"] in {"Role", "ClusterRole"}
                 and d["metadata"]["name"].endswith("pipeline-executor")]
        gateway = next(d for d in docs if d["kind"] == "Deployment"
                       and d["metadata"]["name"] == "kionga-gateway")
        env = {e["name"]: e.get("value") for c in gateway["spec"]["template"]["spec"]["containers"]
               for e in c.get("env", [])}
        return roles, env

    roles, env = executor_parts(render_chart(tmp_path))
    assert roles == [] and "KIONGA_EXECUTOR" not in env

    docs = render_chart(tmp_path, pipelineExecutor={"kubernetes": True, "namespace": "kionga-runs"})
    roles, env = executor_parts(docs)
    assert env["KIONGA_EXECUTOR"] == "kubernetes"
    assert env["KIONGA_K8S_NAMESPACE"] == "kionga-runs"
    assert [r["kind"] for r in roles] == ["Role"]
    assert roles[0]["metadata"]["namespace"] == "kionga-runs"
    granted = {(res, verb) for rule in roles[0]["rules"] for res in rule["resources"]
               for verb in rule["verbs"]}
    assert ("jobs", "create") in granted and ("jobs", "delete") in granted
    assert {verb for res, verb in granted if res in {"pods", "events"}} == {"get", "list", "watch"}
    assert not any(res in {"secrets", "pods/exec"} for res, _ in granted)
    binding = next(d for d in docs if d["kind"] == "RoleBinding"
                   and d["metadata"]["name"].endswith("pipeline-executor"))
    assert binding["subjects"][0]["name"] == "kionga-gateway"

verify_spec = importlib.util.spec_from_file_location("verify_production", ROOT / "scripts/verify-production.py")
assert verify_spec and verify_spec.loader
verify = importlib.util.module_from_spec(verify_spec)
verify_spec.loader.exec_module(verify)


@pytest.fixture
def staged_cluster(tmp_path, monkeypatch):
    # Use the chart's actual names, namespaces, probes and policies. Supply only
    # the cluster state that Helm cannot render.
    docs = render_chart(tmp_path)
    ready = {"type": "Ready", "status": "True"}
    for doc in docs:
        kind = doc["kind"]
        if kind == "Deployment":
            if "replicas" not in doc["spec"]:
                hpa = next(d for d in docs if d["kind"] == "HorizontalPodAutoscaler" and
                           d["spec"]["scaleTargetRef"]["name"] == doc["metadata"]["name"])
                doc["spec"]["replicas"] = hpa["spec"]["minReplicas"]
            count = doc["spec"]["replicas"]
            doc["metadata"]["generation"] = 2
            doc["status"] = dict(observedGeneration=2, replicas=count, readyReplicas=count,
                                 availableReplicas=count, updatedReplicas=count)
        elif kind == "HorizontalPodAutoscaler":
            doc["status"] = {"conditions": [{"type": "AbleToScale", "status": "True"}]}
        elif kind == "ExternalSecret":
            doc["status"] = {"conditions": [ready]}
    for zone in ("one", "two", "two"):
        docs.append({"kind": "Node", "metadata": {"labels": {"topology.kubernetes.io/zone": zone}},
                     "status": {"conditions": [ready]}})
    kinds = {"deployments": "Deployment", "pdb": "PodDisruptionBudget", "networkpolicy": "NetworkPolicy",
             "ingress": "Ingress", "hpa": "HorizontalPodAutoscaler", "namespace": "Namespace",
             "externalsecrets": "ExternalSecret", "servicemonitors": "ServiceMonitor",
             "prometheusrules": "PrometheusRule", "nodes": "Node"}

    def get(context, namespace, verb, resource, *args):
        assert context == "stage" and verb == "get"
        assert resource in kinds, f"unexpected read: {resource}"
        items = [d for d in docs if d["kind"] == kinds[resource] and
                 d["metadata"].get("namespace", "kionga-system") == namespace]
        if args and args[0] != "-l":
            match = next((d for d in items if d["metadata"]["name"] == args[0]), None)
            assert match or "--ignore-not-found" in args
            return match or {}
        return {"items": items}

    monkeypatch.setattr(verify, "kubectl", get)
    return docs


CLUSTER = ("stage", "kionga-system", "kionga", "kionga-workloads", True)
ORIGINS = ("https://kionga.example.com", "https://user.workspaces.example.com")


def test_acceptance_never_reads_secrets(staged_cluster):
    verify.check_cluster(*CLUSTER, *ORIGINS)


@pytest.mark.parametrize("mode", ["default", "disabled"])
def test_acceptance_cli(staged_cluster, tmp_path, monkeypatch, mode):
    args = ["verify-production.py", "--context", "stage", "--origin", "https://kionga.example.com",
            "--forbidden-project", "other", "--expect-monitoring"]
    for role in ("user", "admin"):
        path = tmp_path / role
        path.write_text(role)
        args.extend([f"--{role}-token-file", str(path)])
    hosts = ["https://kionga.example.com"]
    statuses = [200, 401, 200, 200, 200, 403, 200, 404, 404]
    if mode == "disabled":
        staged_cluster[:] = [d for d in staged_cluster if not (d["kind"] == "Ingress" and
                             d["metadata"]["name"] == "kionga-workspaces")]
        args.append("--no-workspace-ingress")
    else:
        hosts.append("https://user.workspaces.example.com")
        args.extend(["--workspace-host", hosts[-1]])
        statuses.append(401)
    checked = []
    monkeypatch.setattr("sys.argv", args)
    monkeypatch.setattr(verify, "check_certificate", lambda host, days: checked.append(host))
    monkeypatch.setattr(verify, "exchange", lambda url, **kw: (statuses.pop(0), b"", {}))
    verify.main()
    assert checked == hosts and not statuses


@pytest.mark.parametrize("flag", ["--test-workspace-handoff", "--workspace-host=https://workspace.example.com"])
def test_acceptance_rejects_conflicting_flags(monkeypatch, flag, capsys):
    monkeypatch.setattr("sys.argv", ["verify", "--context", "stage", "--origin", "https://kionga.example.com",
                        "--admin-token-file", "missing", "--user-token-file", "missing", "--forbidden-project", "other",
                        "--no-workspace-ingress", flag])
    with pytest.raises(SystemExit):
        verify.main()
    assert "--no-workspace-ingress" in capsys.readouterr().err


@pytest.mark.parametrize("problem, message", [
    ("budget", "disruption budget"), ("tag", "not pinned"), ("bad-digest", "not pinned"),
    ("observedGeneration", "rollout"), ("updatedReplicas", "rollout"), ("availableReplicas", "rollout"),
    ("replicas", "rollout"), ("binding", "TLS binding"),
])
def test_acceptance_incomplete_rollout(staged_cluster, problem, message):
    deployment = next(d for d in staged_cluster if d["kind"] == "Deployment")
    if problem == "budget":
        staged_cluster.remove(next(d for d in staged_cluster if d["kind"] == "PodDisruptionBudget"))
    elif problem in {"tag", "bad-digest"}:
        image = "registry/example" + (":latest" if problem == "tag" else "@sha256:short")
        deployment["spec"]["template"]["spec"]["containers"][0]["image"] = image
    elif problem == "binding":
        next(d for d in staged_cluster if d["kind"] == "Ingress")["spec"]["tls"][0]["hosts"] = []
    else:
        deployment["status"][problem] += 1 if problem == "replicas" else -1
    with pytest.raises(AssertionError, match=message):
        verify.check_cluster(*CLUSTER, *ORIGINS)


@pytest.mark.parametrize("replay", [401, 303])
def test_acceptance_workspace_handoff(monkeypatch, replay):
    host = "https://user.workspaces.example.com"
    handoff = {"url": host + "/_kionga/redeem", "ticket": "once", "next": "/workspaces/workbench/lab"}
    responses = iter([(200, json.dumps(handoff).encode(), {}),
                      (303, b"", {"Location": handoff["next"],
                                  "Set-Cookie": "kionga_workspace_session=example; Secure; HttpOnly"}),
                      (replay, b"", {}), (200, b"", {}), (204, b"", {}), (401, b"", {})])
    monkeypatch.setattr(verify, "exchange", lambda url, **kw: next(responses))
    if replay == 303:
        with pytest.raises(AssertionError, match="replayed"):
            verify.check_workspace_handoff("https://kionga.example.com", host, "user")
    else:
        verify.check_workspace_handoff("https://kionga.example.com", host, "user")
        assert next(responses, None) is None


def test_acceptance_refuses_optimized_mode():
    result = subprocess.run([sys.executable, "-O", str(ROOT / "scripts/verify-production.py"), "--help"],
                            text=True, capture_output=True)
    assert result.returncode != 0 and "assertions" in result.stderr


@pytest.mark.parametrize("origin, workspace", [
    ("https://other.example.com", "https://user.workspaces.example.com"),
    ("https://kionga.example.com", "https://foreign.example.com"),
    ("https://kionga.example.com", "https://nested.user.workspaces.example.com"),
    ("https://kionga.example.com/path", "https://user.workspaces.example.com"),
])
def test_acceptance_rejects_unrelated_origins(staged_cluster, origin, workspace):
    with pytest.raises(AssertionError, match="origin"):
        verify.check_cluster(*CLUSTER, origin=origin, workspace_host=workspace)


def test_acceptance_cannot_skip_existing_workspace_ingress(staged_cluster):
    with pytest.raises(AssertionError, match="workspace ingress exists"):
        verify.check_cluster(*CLUSTER, ORIGINS[0], None)


def test_acceptance_control_outside_workspace_wildcard(staged_cluster):
    control = next(d for d in staged_cluster if d["kind"] == "Ingress" and d["metadata"]["name"] == "kionga")
    host = "gateway.workspaces.example.com"
    control["spec"]["rules"][0]["host"] = host
    control["spec"]["tls"][0]["hosts"] = [host]
    with pytest.raises(AssertionError, match="wildcard"):
        verify.check_cluster(*CLUSTER, "https://" + host, ORIGINS[1])


def test_acceptance_absent_ingress_requires_successful_lookup(monkeypatch):
    def absent(args, **kwargs):
        assert kwargs["check"] and "--ignore-not-found" in args
        return subprocess.CompletedProcess(args, 0, stdout="")

    monkeypatch.setattr(subprocess, "run", absent)
    assert verify.kubectl("stage", "control", "get", "ingress", "example", "--ignore-not-found") == {}
