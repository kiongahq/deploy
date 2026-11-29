"""Helm: credentialRewrap renders `gateway rewrap` as a one-off Job with the
gateway's exact environment, Secret mounts, ServiceAccount and network access,
and its job directory on a PersistentVolumeClaim. Renders with `helm template`
and asserts on the objects."""

import pytest
import yaml

from test_kubernetes_runtime_chart import find, render_raw
from test_production_deploy import ROOT, render_chart

PEM = "-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----\n"
MOUNT = "/var/lib/kionga/credential-rewrap"
GATEWAY_SECRETS = ["DATABASE_URL", "OIDC_CLIENT_SECRET", "KIONGA_INTERNAL_TOKEN", "KIONGA_CREDENTIAL_KEY", "KIONGA_SIGNING_KEY"]


def example():
    return yaml.safe_load((ROOT / "helm/production.example.yaml").read_text())


def transit_overrides(**openbao):
    store = example()["secretStore"]
    store["openbao"].update(caBundle=PEM, transit={"enabled": True}, **openbao)
    gateway = yaml.safe_load((ROOT / "helm/kionga/values.yaml").read_text())["components"]["gateway"]
    gateway["secrets"] = GATEWAY_SECRETS
    gateway["extraEnv"] = [{"name": "TENANT_A_STORAGE", "valueFrom": {"secretKeyRef": {"name": "tenant-a", "key": "credentials"}}}]
    return {"secretStore": store, "components": {"gateway": gateway},
            "trustedCA": {"configMapName": "corp-ca", "key": "ca.crt"}, "agentDesigner": {"enabled": True},
            "imagePullSecrets": [{"name": "ghcr-pull"}]}


def rewrap(tmp_path, mode, job_dir="2026-11-29-apply", extra=None, **overrides):
    values = {"enabled": True, "mode": mode, "jobDir": job_dir, **(extra or {})}
    return render_chart(tmp_path, credentialRewrap=values, **overrides)


def of_kind(docs, kind):
    return [d for d in docs if d["kind"] == kind]


def job(docs):
    jobs = of_kind(docs, "Job")
    assert len(jobs) == 1, [j["metadata"]["name"] for j in jobs]
    return jobs[0]


def gateway_pod(docs):
    return find(docs, "Deployment", "kionga-gateway")["spec"]["template"]["spec"]


def matches(selector, labels):
    return all(labels.get(k) == v for k, v in selector.items())


def test_off_by_default(tmp_path):
    docs = render_chart(tmp_path)
    assert not of_kind(docs, "Job")
    assert not any(d["kind"] == "PersistentVolumeClaim" for d in docs)
    assert not any("rewrap" in d["metadata"]["name"] for d in docs)
    assert yaml.safe_load((ROOT / "helm/kionga/values.yaml").read_text())["credentialRewrap"]["enabled"] is False


@pytest.mark.parametrize("mode", ["dry-run", "apply", "restore"])
def test_job_runs_the_gateway_image_with_the_gateway_configuration(tmp_path, mode):
    docs = rewrap(tmp_path, mode, **transit_overrides())
    gateway = gateway_pod(docs)
    pod = job(docs)["spec"]["template"]["spec"]
    container, deployed = pod["containers"][0], gateway["containers"][0]
    assert container["image"] == deployed["image"] == "registry/gateway@sha256:" + "a" * 64
    assert container["env"] == deployed["env"], "the Job must see exactly what the gateway sees"
    assert {"KIONGA_KEY_PROVIDER", "OPENBAO_ADDR", "OPENBAO_CACERT_FILE", "DATABASE_URL_FILE", "KIONGA_CREDENTIAL_KEY_FILE",
            "TENANT_A_STORAGE"} <= {e["name"] for e in container["env"]}
    assert container["volumeMounts"][:-1] == deployed["volumeMounts"]
    assert container["volumeMounts"][-1] == {"name": "rewrap", "mountPath": MOUNT, "readOnly": mode == "restore"}
    assert pod["volumes"][:-1] == gateway["volumes"]
    assert pod["volumes"][-1] == {"name": "rewrap", "persistentVolumeClaim": {"claimName": "kionga-credential-rewrap"}}
    assert pod["serviceAccountName"] == gateway["serviceAccountName"] == "kionga-gateway"
    assert pod["securityContext"] == gateway["securityContext"]
    assert container["securityContext"] == deployed["securityContext"]
    assert container["resources"] == deployed["resources"]
    assert pod["imagePullSecrets"] == gateway["imagePullSecrets"]
    assert pod["restartPolicy"] == "Never" and job(docs)["spec"]["backoffLimit"] == 0


def test_job_carries_the_plain_example_configuration_too(tmp_path):
    docs = rewrap(tmp_path, "dry-run")
    container = job(docs)["spec"]["template"]["spec"]["containers"][0]
    assert container["env"] == gateway_pod(docs)["containers"][0]["env"]
    assert not any(e["name"] == "KIONGA_KEY_PROVIDER" for e in container["env"])


@pytest.mark.parametrize("mode, args", [
    ("dry-run", ["rewrap", "--job-dir", f"{MOUNT}/2026-11-29-apply"]),
    ("apply", ["rewrap", "--apply", "--job-dir", f"{MOUNT}/2026-11-29-apply"]),
    ("restore", ["rewrap", "--restore", f"{MOUNT}/2026-11-29-apply/applied.jsonl"]),
])
def test_each_mode_passes_its_flags(tmp_path, mode, args):
    docs = rewrap(tmp_path, mode)
    assert job(docs)["spec"]["template"]["spec"]["containers"][0]["args"] == args
    assert job(docs)["metadata"]["name"] == f"kionga-rewrap-{mode}-2026-11-29-apply"


def test_apply_limits_only_when_set(tmp_path):
    docs = rewrap(tmp_path, "apply", extra={"maxRows": 250000, "maxBytes": 209715200})
    args = job(docs)["spec"]["template"]["spec"]["containers"][0]["args"]
    assert args == ["rewrap", "--apply", "--max-rows=250000", "--max-bytes=209715200", "--job-dir", f"{MOUNT}/2026-11-29-apply"]
    dry = rewrap(tmp_path, "dry-run", extra={"maxRows": 250000})
    assert not any(a.startswith("--max") for a in job(dry)["spec"]["template"]["spec"]["containers"][0]["args"])


def test_deadline_is_optional(tmp_path):
    assert "activeDeadlineSeconds" not in job(rewrap(tmp_path, "apply"))["spec"]
    assert job(rewrap(tmp_path, "apply", extra={"activeDeadlineSeconds": 1800}))["spec"]["activeDeadlineSeconds"] == 1800


def test_report_prints_the_report_without_credentials_or_network(tmp_path):
    docs = rewrap(tmp_path, "report", extra={"reader": {"holdSeconds": 600}}, **transit_overrides())
    built = job(docs)
    pod = built["spec"]["template"]["spec"]
    container = pod["containers"][0]
    assert container["image"] == yaml.safe_load((ROOT / "helm/kionga/values.yaml").read_text())["applications"]["build"]["image"]
    assert "@sha256:" in container["image"]
    assert container["command"] == ["/bin/sh", "-c"] and "cat report.md" in container["args"][0]
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert env["JOB_DIR"] == f"{MOUNT}/2026-11-29-apply" and env["HOLD_SECONDS"] == "600"
    assert not any(e["name"].endswith("_FILE") or e["name"].startswith(("OPENBAO", "KIONGA_KEY")) for e in container["env"])
    assert container["volumeMounts"] == [{"name": "rewrap", "mountPath": MOUNT, "readOnly": True}]
    assert pod["volumes"] == [{"name": "rewrap", "persistentVolumeClaim": {"claimName": "kionga-credential-rewrap"}}]
    assert pod["automountServiceAccountToken"] is False and "serviceAccountName" not in pod
    assert pod["securityContext"]["runAsUser"] == 65532, "reads the 0600 files the gateway user wrote"
    labels = built["spec"]["template"]["metadata"]["labels"]
    control = find(docs, "NetworkPolicy", "kionga-control")["spec"]["podSelector"]["matchLabels"]
    assert not matches(control, labels), "the report pod must not get the platform egress"
    deny = find(docs, "NetworkPolicy", "kionga-rewrap-report")["spec"]
    assert matches(deny["podSelector"]["matchLabels"], labels)
    assert deny["policyTypes"] == ["Ingress", "Egress"] and "egress" not in deny and "ingress" not in deny
    assert not any(d["metadata"]["name"] == "kionga-rewrap-openbao" for d in docs)


def test_reader_image_can_be_overridden(tmp_path):
    image = "registry/tools@sha256:" + "d" * 64
    docs = rewrap(tmp_path, "report", extra={"reader": {"image": image}})
    assert job(docs)["spec"]["template"]["spec"]["containers"][0]["image"] == image


@pytest.mark.parametrize("mode", ["dry-run", "apply", "restore"])
def test_job_reaches_the_database_and_openbao_but_is_not_the_gateway(tmp_path, mode):
    docs = rewrap(tmp_path, mode, **transit_overrides())
    labels = job(docs)["spec"]["template"]["metadata"]["labels"]
    # The release policy carries networkPolicy.externalEgress (PostgreSQL).
    control = find(docs, "NetworkPolicy", "kionga-control")["spec"]
    assert matches(control["podSelector"]["matchLabels"], labels)
    assert {"port": 5432} in control["egress"][-1]["ports"]
    openbao = find(docs, "NetworkPolicy", "kionga-rewrap-openbao")["spec"]
    assert matches(openbao["podSelector"]["matchLabels"], labels)
    assert openbao["egress"] == find(docs, "NetworkPolicy", "kionga-gateway-openbao")["spec"]["egress"]
    for kind in ("Service", "PodDisruptionBudget"):
        doc = find(docs, kind, "kionga-gateway")
        selector = doc["spec"]["selector"]
        assert not matches(selector.get("matchLabels", selector), labels), f"the gateway {kind} must not select the Job pod"
    edge = find(docs, "NetworkPolicy", "kionga-edge")["spec"]["podSelector"]["matchLabels"]
    assert not matches(edge, labels)


def test_openbao_egress_follows_an_explicit_destination(tmp_path):
    to = [{"ipBlock": {"cidr": "198.51.100.10/32"}}]
    overrides = transit_overrides(gatewayEgress={"enabled": False, "namespace": "openbao", "podLabels": {"a": "b"}, "port": 8443, "to": to})
    docs = rewrap(tmp_path, "apply", **overrides)
    egress = find(docs, "NetworkPolicy", "kionga-rewrap-openbao")["spec"]["egress"]
    assert egress == [{"to": to, "ports": [{"port": 8443, "protocol": "TCP"}]}]
    assert egress == find(docs, "NetworkPolicy", "kionga-gateway-openbao")["spec"]["egress"]


def test_no_openbao_egress_without_transit(tmp_path):
    docs = rewrap(tmp_path, "apply")
    assert not any(d["metadata"]["name"] == "kionga-rewrap-openbao" for d in docs)


def test_no_policies_when_network_policy_is_off(tmp_path):
    for mode in ("apply", "report"):
        docs = rewrap(tmp_path, mode, networkPolicy={"enabled": False}, **transit_overrides())
        assert not any("rewrap" in d["metadata"]["name"] for d in of_kind(docs, "NetworkPolicy"))


def test_created_claim_is_kept_and_uses_the_storage_class(tmp_path):
    claim = find(rewrap(tmp_path, "apply"), "PersistentVolumeClaim", "kionga-credential-rewrap")
    assert claim["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    assert claim["spec"]["storageClassName"] == example()["storageClass"]
    assert claim["spec"]["resources"]["requests"]["storage"] == "1Gi"
    assert claim["spec"]["accessModes"] == ["ReadWriteOnce"]
    claim = find(rewrap(tmp_path, "apply", extra={"storage": {"storageClass": "fast", "size": "5Gi"}}),
                 "PersistentVolumeClaim", "kionga-credential-rewrap")
    assert claim["spec"]["storageClassName"] == "fast" and claim["spec"]["resources"]["requests"]["storage"] == "5Gi"


def test_existing_claim_is_used_and_not_created(tmp_path):
    docs = rewrap(tmp_path, "restore", extra={"storage": {"existingClaim": "rewrap-evidence"}})
    assert not of_kind(docs, "PersistentVolumeClaim")
    volume = job(docs)["spec"]["template"]["spec"]["volumes"][-1]
    assert volume == {"name": "rewrap", "persistentVolumeClaim": {"claimName": "rewrap-evidence"}}


def render_release(tmp_path, release, credential_rewrap):
    import subprocess
    from test_production_deploy import helm_binary
    values = example()
    values["images"] = {name: f"registry/{name}@sha256:" + "a" * 64 for name in values["images"]}
    values["credentialRewrap"] = credential_rewrap
    file = tmp_path / "values.yaml"
    file.write_text(yaml.safe_dump(values))
    result = subprocess.run([helm_binary(), "template", release, str(ROOT / "helm/kionga"), "--namespace", "kionga-system",
                             "-f", str(file)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def test_job_names_stay_valid_and_unique_per_mode_and_directory(tmp_path):
    import re
    release = "r" * 53  # Helm's longest release name
    names = {}
    for mode in ("dry-run", "apply", "restore", "report"):
        for job_dir in ("a" * 32, "a" * 31 + "b", "run-1"):
            docs = render_release(tmp_path, release, {"enabled": True, "mode": mode, "jobDir": job_dir})
            built = job(docs)
            name = built["metadata"]["name"]
            assert len(name) <= 63 and re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", name), name
            assert built["metadata"]["labels"]["kionga.dev/rewrap-mode"] == mode
            assert built["metadata"]["labels"]["kionga.dev/rewrap-job-dir"] == job_dir
            names[(mode, job_dir)] = name
    assert len(set(names.values())) == len(names), "two runs share a Job name"
    # Two long releases in one namespace that share the kept prefix.
    other = job(render_release(tmp_path, "r" * 52 + "x", {"enabled": True, "mode": "apply", "jobDir": "run-1"}))
    assert other["metadata"]["name"] != names[("apply", "run-1")]
    # Short names stay readable.
    assert job(rewrap(tmp_path, "apply", "run-1"))["metadata"]["name"] == "kionga-rewrap-apply-run-1"


@pytest.mark.parametrize("values, message", [
    ({"mode": "delete"}, "credentialRewrap.mode must be one of"),
    ({"jobDir": ""}, "credentialRewrap.jobDir must name"),
    ({"jobDir": "../etc"}, "credentialRewrap.jobDir must name"),
    ({"jobDir": "Upper"}, "credentialRewrap.jobDir must name"),
    ({"jobDir": "a" * 33}, "credentialRewrap.jobDir must name"),
    ({"jobDir": "trailing-"}, "credentialRewrap.jobDir must name"),
])
def test_bad_settings_are_refused(tmp_path, values, message):
    result = render_raw(tmp_path, credentialRewrap={"enabled": True, "mode": "apply", "jobDir": "run-1", **values})
    assert result.returncode != 0 and message in result.stderr, result.stderr


def render_live(tmp_path, credential_rewrap):
    """Render as a live install would: a copy of the chart whose kube-system
    lookup is non-empty, so the preflight runs; other lookups stay empty, as
    for objects that do not exist."""
    import shutil
    import subprocess
    from test_production_deploy import helm_binary
    chart = tmp_path / "chart"
    shutil.copytree(ROOT / "helm/kionga", chart, symlinks=False)
    preflight = chart / "templates/preflight.yaml"
    source = preflight.read_text()
    probe = '(lookup "v1" "Namespace" "" "kube-system")'
    assert probe in source
    preflight.write_text(source.replace(probe, '(dict "metadata" (dict "name" "kube-system"))'))
    values = example()
    values["images"] = {name: f"registry/{name}@sha256:" + "a" * 64 for name in values["images"]}
    values["credentialRewrap"] = credential_rewrap
    file = tmp_path / "values.yaml"
    file.write_text(yaml.safe_dump(values))
    apis = ["external-secrets.io/v1/ExternalSecret", "external-secrets.io/v1/SecretStore", "monitoring.coreos.com/v1/ServiceMonitor"]
    args = [a for api in apis for a in ("--api-versions", api)]
    return subprocess.run([helm_binary(), "template", "kionga", str(chart), "--namespace", "kionga-system", "-f", str(file), *args],
                          capture_output=True, text=True)


def test_live_preflight_needs_the_claim_a_restore_or_report_reads(tmp_path):
    assert render_live(tmp_path / "apply", {"enabled": True, "mode": "apply", "jobDir": "run-1"}).returncode == 0
    for mode in ("restore", "report"):
        result = render_live(tmp_path / mode, {"enabled": True, "mode": mode, "jobDir": "run-1"})
        assert result.returncode != 0
        assert f"credentialRewrap.mode={mode} reads PersistentVolumeClaim kionga-credential-rewrap" in result.stderr
        assert "Run dry-run or apply first" in result.stderr
    result = render_live(tmp_path / "existing", {"enabled": True, "mode": "dry-run", "jobDir": "run-1",
                                                 "storage": {"existingClaim": "evidence"}})
    assert result.returncode != 0 and "PersistentVolumeClaim evidence, which does not exist" in result.stderr
