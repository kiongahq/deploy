"""The transit, rewrap and openbao-snapshot steps of scripts/e2e-runtime.py:
their pure helpers, the fake providers in kind/ci/fake-hubs.py, the kind
values they upgrade the release with, and their wiring in the lane."""

import csv
import datetime
import gzip
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import threading
import urllib.error
import urllib.request

import pytest
import yaml

from test_kubernetes_runtime_chart import find
from test_production_deploy import ROOT, helm_binary


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module
    spec.loader.exec_module(module)
    return module


e2e = load("e2e_runtime_credentials", "scripts/e2e-runtime.py")
hubs = load("fake_hubs", "kind/ci/fake-hubs.py")

SETTINGS = e2e.Settings(context="kind-x", namespace="kionga-workloads", base_domain="apps.example", gateway_url="https://g", ca_file=None,
                        agent_image="a@sha256:" + "a" * 64, local_user="admin", local_password="p", model_name="m", model_version="1",
                        helm_chart="helm/kionga", helm_values=["kind/ci/values.yaml", "/out/images.yaml"],
                        helm_set_files=["secretStore.openbao.caBundle=/out/openbao-ca.crt"])
PEM = "-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----\n"


# Fake providers ---------------------------------------------------------------

def test_fake_hubs_name_accounts_after_the_token_hash_the_lane_computes():
    token = "hf_e2e" + "0" * 32
    assert hubs.identity(token) == e2e.hub_identity(token) and len(e2e.hub_identity(token)) == 16
    assert token not in e2e.hub_identity(token)
    status, body = hubs.answer("huggingface.co", "/api/whoami-v2", f"Bearer {token}")
    assert status == 200 and body["name"] == f"e2e-{e2e.hub_identity(token)}"
    status, body = hubs.answer("huggingface.co", "/api/models", f"Bearer {token}")
    assert status == 200 and [m["id"] for m in body] == [f"e2e/{e2e.hub_identity(token)}"]
    status, body = hubs.answer("api.github.com", "/user", f"Bearer {token}")
    assert status == 200 and body == {"login": f"e2e-{e2e.hub_identity(token)}"}
    status, body = hubs.answer("api.github.com", "/user/repos", f"Bearer {token}")
    assert status == 200 and [r["full_name"] for r in body] == [f"e2e/{e2e.hub_identity(token)}"] and not body[0]["archived"]


@pytest.mark.parametrize("host,path,authorization,status", [
    ("huggingface.co", "/api/whoami-v2", "", 401),
    ("huggingface.co", "/api/whoami-v2", "Bearer ", 401),
    ("huggingface.co", "/api/whoami-v2", "Basic abc", 401),
    ("evil.example", "/api/whoami-v2", "Bearer t", 404),
    ("api.github.com", "/user/installations", "Bearer t", 404),
])
def test_fake_hubs_refuse_what_the_lane_never_sends(host, path, authorization, status):
    assert hubs.answer(host, path, authorization)[0] == status


def test_fake_hubs_serve_http_and_never_log_the_token(capfd):
    server = hubs.serve(0, None, None)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port, token = server.server_address[1], "ghp_e2esecretvalue"
        request = urllib.request.Request(f"http://127.0.0.1:{port}/user?x=1", headers={"Host": "api.github.com", "Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(request, timeout=5) as response:
            assert json.load(response) == {"login": f"e2e-{e2e.hub_identity(token)}"}
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/user", headers={"Host": "api.github.com"}), timeout=5)
        assert error.value.code == 401
    finally:
        server.shutdown()
        server.server_close()
    logged = capfd.readouterr()
    assert "GET api.github.com/user 200" in logged.err and token not in logged.err + logged.out and "x=1" not in logged.err


def test_fake_hub_manifests():
    docs = e2e.fake_hub_manifests("kionga-data", "img@sha256:" + "c" * 64, "print('hi')\n")
    kinds = {d["kind"]: d for d in docs}
    assert set(kinds) == {"Certificate", "ConfigMap", "Deployment", "Service"}
    assert all(d["metadata"]["namespace"] == "kionga-data" for d in docs)
    assert kinds["Certificate"]["spec"]["dnsNames"] == ["huggingface.co", "api.github.com"]
    assert kinds["Certificate"]["spec"]["issuerRef"]["name"] == "kionga-e2e-ca"
    assert kinds["ConfigMap"]["data"] == {"fake-hubs.py": "print('hi')\n"}
    assert kinds["Service"]["spec"]["ports"] == [{"name": "https", "port": 443, "targetPort": 8443}]
    pod = kinds["Deployment"]["spec"]["template"]["spec"]
    container = pod["containers"][0]
    assert pod["securityContext"]["runAsNonRoot"] and not pod["automountServiceAccountToken"]
    assert container["securityContext"]["readOnlyRootFilesystem"] and container["securityContext"]["capabilities"]["drop"] == ["ALL"]
    assert container["command"][:2] == ["python3", "/app/fake-hubs.py"] and "--cert" in container["command"]
    assert kinds["Deployment"]["spec"]["selector"]["matchLabels"] == kinds["Service"]["spec"]["selector"]
    # A changed program rolls the pod.
    other = e2e.fake_hub_manifests("kionga-data", "img", "print('bye')\n")[2]["spec"]["template"]["metadata"]["annotations"]
    assert other != kinds["Deployment"]["spec"]["template"]["metadata"]["annotations"]


KIND_COREFILE = """.:53 {
    errors
    health {
       lameduck 5s
    }
    kubernetes cluster.local in-addr.arpa ip6.arpa {
       pods insecure
       fallthrough in-addr.arpa ip6.arpa
    }
    forward . /etc/resolv.conf
    cache 30
    reload
}
"""


def test_corefile_rewrites_each_host_to_the_fake_and_back():
    target = "kionga-fake-hubs.kionga-data.svc.cluster.local."
    patched = e2e.corefile_with_rewrites(KIND_COREFILE, e2e.FAKE_HUB_HOSTS, target)
    lines = patched.splitlines()
    assert lines[0] == ".:53 {" and lines[1].strip() == "# kionga-e2e fake hubs"
    assert patched.endswith("}\n") and KIND_COREFILE.replace(".:53 {\n", "") in patched
    assert patched.count("rewrite stop {") == 2 and patched.count("{") == patched.count("}")
    rules = re.findall(r"name regex (\S+) (\S+)\n\s+answer name (\S+) (\S+)", patched)
    assert [(r[1], r[3]) for r in rules] == [(target, "huggingface.co."), (target, "api.github.com.")]
    for name_regex, _, answer_regex, _ in rules:
        assert re.fullmatch(answer_regex, target)
    assert re.fullmatch(rules[0][0], "huggingface.co.") and not re.fullmatch(rules[0][0], "huggingfaceXco.")
    assert not re.fullmatch(rules[0][0], "huggingface.co.kionga-system.svc.cluster.local.")
    assert re.fullmatch(rules[1][0], "api.github.com.") and not re.fullmatch(rules[1][0], "evil-api.github.com.")
    assert e2e.corefile_with_rewrites(patched, e2e.FAKE_HUB_HOSTS, target) == patched  # idempotent
    with pytest.raises(ValueError):
        e2e.corefile_with_rewrites("example.org:53 {\n}\n", e2e.FAKE_HUB_HOSTS, target)


# Rewrap -------------------------------------------------------------------------

@pytest.mark.parametrize("log,expected", [
    ("credential rewrap (dry run): follow progress with: tail -f /x/progress.log\n"
     "2026-11-30T12:00:00Z credential rewrap (dry run): 100.0% done, ETA 0s | 2/2 rows, 9.1 rows/s, converted 2, errors 0\n"
     "credential rewrap: 2 records, 2 to convert, counts map[would-convert:2]\n",
     {"total": 2, "targets": 2, "counts": {"would-convert": 2}}),
    ("credential rewrap: 2 records, 0 to convert, counts map[current:2]\n", {"total": 2, "targets": 0, "counts": {"current": 2}}),
    ("credential rewrap: 0 records, 0 to convert, counts map[]\n", {"total": 0, "targets": 0, "counts": {}}),
    ("credential rewrap: 3 records, 2 to convert, counts map[converted:1 current:1 unresolved-subject:1]\n",
     {"total": 3, "targets": 2, "counts": {"converted": 1, "current": 1, "unresolved-subject": 1}}),
])
def test_parse_rewrap_summary(log, expected):
    assert e2e.parse_rewrap_summary(log) == expected


def test_parse_rewrap_logs_without_a_summary_fail():
    with pytest.raises(e2e.StepFailed, match="no rewrap summary"):
        e2e.parse_rewrap_summary("rewrap: open PostgreSQL repository: refused\n")
    assert e2e.parse_rewrap_restore("credential rewrap restore: 2 rows restored, 0 skipped because they changed since\n") == (2, 0)
    with pytest.raises(e2e.StepFailed, match="no restore summary"):
        e2e.parse_rewrap_restore("rewrap restore: applied log: no such file\n")


def test_rewrap_mismatch_is_exact():
    summary = {"total": 2, "targets": 2, "counts": {"converted": 2}}
    assert e2e.rewrap_mismatch(summary, 2, 2, {"converted": 2}) == ""
    assert e2e.rewrap_mismatch(summary, 2, 2, {"converted": 1}) != ""
    assert e2e.rewrap_mismatch({**summary, "counts": {"converted": 2, "failed": 1}}, 2, 2, {"converted": 2}) != ""


class RewrapRunner(e2e.Runner):
    def __init__(self, log):
        super().__init__(SETTINGS, kube=None, http_client=None)
        self.credentials, self.log = {"huggingface": "a", "github": "b"}, log

    def rewrap_job(self, mode, job_dir, reader=None):
        return "job", self.log


def test_expect_rewrap_counts_current_records_too():
    runner = RewrapRunner("credential rewrap: 2 records, 0 to convert, counts map[current:2]\n")
    assert runner.expect_rewrap("dry-run", "e2e-verify", 0, "would-convert")["counts"] == {"current": 2}
    with pytest.raises(e2e.StepFailed, match="expected"):
        runner.expect_rewrap("dry-run", "e2e-plan", 2, "would-convert")


REPORT_LOG = """== /var/lib/kionga/credential-rewrap/e2e-apply
total 20
-rw-------    1 65532    65532          310 Nov 30 12:00 applied.jsonl
-rw-------    1 65532    65532          140 Nov 30 12:00 before_after.csv
-rw-------    1 65532    65532          330 Nov 30 12:00 progress.log
-rw-------    1 65532    65532          900 Nov 30 12:00 report.md
-rw-r--r--    1 65532    65532          300 Nov 30 12:00 snapshot.jsonl
== report.md
# Credential rewrap report

- Mode: apply
-rw-r--r--    1 0 0 1 Nov 30 12:00 not-a-file
== holding for 300 s: kubectl cp kionga-system/pod:/var/lib/kionga/credential-rewrap/e2e-apply ./e2e-apply
"""


def test_ls_modes_reads_only_the_listing():
    modes = e2e.ls_modes(REPORT_LOG)
    assert set(modes) == set(e2e.REWRAP_FILES)
    assert modes["applied.jsonl"] == "-rw-------" and modes["snapshot.jsonl"] == "-rw-r--r--"


def write_folder(path, records=2, after="openbao:v1", status="converted", report=None, extra=""):
    path.mkdir()
    (path / "report.md").write_text(report or f"# Credential rewrap report\n\n- Mode: apply\n\nWorked: all {records} records outside the target format\n")
    rows = io.StringIO()
    writer = csv.writer(rows)
    writer.writerow(["kind", "record_id", "before_format", "after_format", "status"])
    for index in range(records):
        writer.writerow(["hub_account", f"id{index}", "static", after, status])
    (path / "before_after.csv").write_text(rows.getvalue())
    (path / "progress.log").write_text("100.0% done\n" + extra)
    for name in e2e.REWRAP_PRIVATE:
        (path / name).write_text("".join(json.dumps({"kind": "hub_account", "id": f"id{i}", "before": "c"}) + "\n" for i in range(records)))
    return str(path)


def test_check_rewrap_folder(tmp_path):
    assert "2 rows static -> ['openbao:v1']" in e2e.check_rewrap_folder(write_folder(tmp_path / "ok"), 2, ["hf_e2etoken"])
    with pytest.raises(e2e.StepFailed, match="plaintext token"):
        e2e.check_rewrap_folder(write_folder(tmp_path / "leak", extra="hf_e2etoken\n"), 2, ["hf_e2etoken"])
    with pytest.raises(e2e.StepFailed, match="before_after.csv"):
        e2e.check_rewrap_folder(write_folder(tmp_path / "static", after="static"), 2, ["x"])
    with pytest.raises(e2e.StepFailed, match="before_after.csv"):
        e2e.check_rewrap_folder(write_folder(tmp_path / "failed", status="failed"), 2, ["x"])
    with pytest.raises(e2e.StepFailed, match="report.md"):
        e2e.check_rewrap_folder(write_folder(tmp_path / "dry", report="- Mode: dry run (nothing written)\n"), 2, ["x"])
    with pytest.raises(e2e.StepFailed, match="report.md"):
        e2e.check_rewrap_folder(write_folder(tmp_path / "count"), 3, ["x"])
    short = write_folder(tmp_path / "short")
    with open(os.path.join(short, "snapshot.jsonl"), "w") as handle:
        handle.write("{}\n")
    with pytest.raises(e2e.StepFailed, match="snapshot.jsonl has 1 lines"):
        e2e.check_rewrap_folder(short, 2, ["x"])
    missing = write_folder(tmp_path / "missing")
    os.remove(os.path.join(missing, "applied.jsonl"))
    with pytest.raises(e2e.StepFailed, match="lacks applied.jsonl"):
        e2e.check_rewrap_folder(missing, 2, ["x"])


# OpenBao snapshot ---------------------------------------------------------------

def snapshot(path, names=("meta.json", "state.bin", "SHA256SUMS"), mode=0o600):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name in names:
            data = b"{}" if name.endswith(".json") else b"\0" * 64
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    path.write_bytes(buffer.getvalue())
    path.chmod(mode)
    return str(path)


def test_check_snapshot_file(tmp_path):
    assert "mode 600" in e2e.check_snapshot_file(snapshot(tmp_path / "ok.snap"))
    with pytest.raises(e2e.StepFailed, match="mode"):
        e2e.check_snapshot_file(snapshot(tmp_path / "open.snap", mode=0o644))
    empty = tmp_path / "empty.snap"
    empty.write_bytes(b"")
    empty.chmod(0o600)
    with pytest.raises(e2e.StepFailed, match="empty"):
        e2e.check_snapshot_file(str(empty))
    good = (tmp_path / "ok.snap").read_bytes()
    truncated = tmp_path / "cut.snap"
    truncated.write_bytes(good[: len(good) // 2])
    truncated.chmod(0o600)
    with pytest.raises(e2e.StepFailed, match="complete gzip"):
        e2e.check_snapshot_file(str(truncated))
    plain = tmp_path / "plain.snap"
    plain.write_bytes(b"not gzip")
    plain.chmod(0o600)
    with pytest.raises(e2e.StepFailed, match="not gzip"):
        e2e.check_snapshot_file(str(plain))
    foreign = tmp_path / "foreign.snap"
    foreign.write_bytes(gzip.compress(b"x" * 600))
    foreign.chmod(0o600)
    with pytest.raises(e2e.StepFailed):
        e2e.check_snapshot_file(str(foreign))
    with pytest.raises(e2e.StepFailed, match="not a Raft snapshot"):
        e2e.check_snapshot_file(snapshot(tmp_path / "other.snap", names=("data.txt",)))


def external(ready="True", stamp="2026-11-30T12:00:10Z"):
    status = {"conditions": [{"type": "Ready", "status": ready}]}
    if stamp:
        status["refreshTime"] = stamp
    return {"status": status}


@pytest.mark.parametrize("item,expected", [
    (external(), True),
    (external(stamp="2026-11-30T12:00:05Z"), True),
    (external(stamp="2026-11-30T12:00:04Z"), False),
    (external(ready="False"), False),
    (external(stamp=None), False),
    ({}, False),
])
def test_refreshed_since(item, expected):
    since = datetime.datetime(2026, 11, 30, 12, 0, 5, tzinfo=datetime.timezone.utc)
    assert e2e.refreshed_since(item, since) is expected


# Cluster helpers ----------------------------------------------------------------

def test_helm_upgrade_argv_keeps_the_install_values_in_order():
    argv = e2e.helm_upgrade_argv(SETTINGS, ["kind/ci/transit-values.yaml"], "/tmp/override.yaml")
    assert argv[:8] == ["helm", "upgrade", "kionga", "helm/kionga", "--kube-context", "kind-x", "--namespace", "kionga-system"]
    files = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-f"]
    assert files == ["kind/ci/values.yaml", "/out/images.yaml", "kind/ci/transit-values.yaml", "/tmp/override.yaml"]
    assert argv[argv.index("--set-file") + 1] == "secretStore.openbao.caBundle=/out/openbao-ca.crt"
    assert "--reuse-values" not in argv and "--install" not in argv
    assert e2e.helm_upgrade_argv(SETTINGS, []).count("-f") == 2


def test_helm_upgrade_needs_the_install_values():
    runner = e2e.Runner(e2e.Settings(**{**SETTINGS.__dict__, "helm_chart": ""}), kube=None, http_client=None)
    with pytest.raises(e2e.StepFailed, match="--helm-chart"):
        runner.helm_upgrade()


@pytest.mark.parametrize("conditions,expected", [
    ([{"type": "Complete", "status": "True"}], "Complete"),
    ([{"type": "SuccessCriteriaMet", "status": "True"}], None),
    ([{"type": "Failed", "status": "True"}], "Failed"),
    ([], None),
])
def test_job_outcome(conditions, expected):
    assert e2e.job_outcome({"status": {"conditions": conditions}}) == expected
    assert e2e.job_outcome(None) is None


def pod(name, phase="Running", ready="True", deleting=False):
    metadata = {"name": name, **({"deletionTimestamp": "2026-11-30T12:00:00Z"} if deleting else {})}
    return {"metadata": metadata, "status": {"phase": phase, "conditions": [{"type": "Ready", "status": ready}]}}


def test_ready_pods_and_container_env():
    items = [pod("a"), pod("b", ready="False"), pod("c", phase="Pending"), pod("d", deleting=True)]
    assert e2e.ready_pods(items) == ["a"]
    deployment = {"spec": {"template": {"spec": {"containers": [
        {"name": "gateway", "env": [{"name": "KIONGA_KEY_PROVIDER", "value": "openbao"}, {"name": "X", "valueFrom": {}}]}]}}}}
    assert e2e.container_env(deployment) == {"KIONGA_KEY_PROVIDER": "openbao"}
    assert e2e.container_env(None) == {} and e2e.all_ready({"spec": {"replicas": 1}, "status": {"readyReplicas": 1}})
    assert not e2e.all_ready({"spec": {"replicas": 0}, "status": {}})


def test_steps_and_order():
    assert e2e.SECRET_STEPS[-3:] == ["transit", "rewrap", "openbao-snapshot"]
    assert e2e.DEPENDS["rewrap"] == "transit"
    for step in ("transit", "rewrap", "openbao-snapshot"):
        assert callable(getattr(e2e.Runner, "step_" + step.replace("-", "_")))


def test_rewrap_is_skipped_when_transit_fails():
    class Fake:
        def __getattr__(self, name):
            def run():
                if name == "step_transit":
                    raise e2e.StepFailed("no")
                return "ok"
            return run
    status = {r["step"]: r["status"] for r in e2e.run_steps(Fake(), e2e.SECRET_STEPS)}
    assert status["transit"] == "failed" and status["rewrap"] == "skipped" and status["openbao-snapshot"] == "passed"


def test_rewrap_without_transit_fails_clearly():
    with pytest.raises(e2e.StepFailed, match="needs the transit step"):
        e2e.Runner(SETTINGS, kube=None, http_client=None).step_rewrap()


def test_cli_passes_the_install_values(tmp_path, monkeypatch):
    password = tmp_path / "pw"
    password.write_text("x")
    seen = {}
    monkeypatch.setattr(e2e, "run_steps", lambda runner, selected: seen.update(settings=runner.s, selected=selected) or [])
    assert e2e.main(["--context", "c", "--base-domain", "d", "--gateway-url", "g", "--agent-image", "a", "--local-password-file", str(password),
                     "--helm-chart", "helm/kionga", "--helm-values", "v1.yaml", "--helm-values", "v2.yaml", "--helm-set-file", "a=b",
                     "--fake-hub-image", "img", "--work-dir", str(tmp_path), "--steps", "transit,rewrap,openbao-snapshot"]) == 0
    s = seen["settings"]
    assert (s.helm_chart, s.helm_values, s.helm_set_files, s.fake_hub_image, s.work_dir) == ("helm/kionga", ["v1.yaml", "v2.yaml"], ["a=b"], "img", str(tmp_path))
    assert s.transit_values == str(ROOT / "kind/ci/transit-values.yaml") and os.path.isfile(s.transit_values)
    assert seen["selected"] == ["transit", "rewrap", "openbao-snapshot"]


# Values and workflow ------------------------------------------------------------

def render_kind(tmp_path, *layers):
    images = {name: f"localhost:5001/kionga/{name}@sha256:" + "b" * 64 for name in
              yaml.safe_load((ROOT / "helm/kionga/values.yaml").read_text())["images"]}
    extra = tmp_path / "images.yaml"
    extra.write_text(yaml.safe_dump({"images": images}))
    ca = tmp_path / "ca.crt"
    ca.write_text(PEM)
    argv = [helm_binary(), "template", "kionga", str(ROOT / "helm/kionga"), "--namespace", "kionga-system",
            "-f", str(ROOT / "kind/ci/values.yaml"), "-f", str(extra)]
    for index, layer in enumerate(layers):
        if isinstance(layer, dict):
            path = tmp_path / f"layer{index}.yaml"
            path.write_text(yaml.safe_dump(layer))
            layer = path
        argv += ["-f", str(layer)]
    result = subprocess.run(argv + ["--set-file", f"secretStore.openbao.caBundle={ca}"], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def gateway_env(docs):
    container = find(docs, "Deployment", "kionga-gateway")["spec"]["template"]["spec"]["containers"][0]
    return {e["name"]: e.get("value") for e in container["env"]}


def test_kind_values_start_static_and_transit_values_turn_it_on(tmp_path):
    before = gateway_env(render_kind(tmp_path))
    assert "KIONGA_KEY_PROVIDER" not in before and before["KIONGA_CREDENTIAL_KEY_FILE"] and before["KIONGA_SIGNING_KEY_FILE"]
    docs = render_kind(tmp_path, ROOT / "kind/ci/transit-values.yaml")
    after = gateway_env(docs)
    assert after["KIONGA_KEY_PROVIDER"] == "openbao" and after["OPENBAO_ADDR"].startswith("https://")
    assert after["OPENBAO_CACERT_FILE"] == "/etc/kionga/openbao/ca.crt"
    assert after["KIONGA_CREDENTIAL_KEY_FILE"], "the static key stays a read key until rewrapped"
    find(docs, "NetworkPolicy", "kionga-gateway-openbao")


def test_kind_rewrap_job_renders_on_top_of_transit(tmp_path):
    docs = render_kind(tmp_path, ROOT / "kind/ci/transit-values.yaml",
                       {"credentialRewrap": {"enabled": True, "mode": "apply", "jobDir": "e2e-apply"}})
    job = find(docs, "Job", "kionga-rewrap-apply-e2e-apply")
    assert job["metadata"]["labels"]["kionga.dev/rewrap-mode"] == "apply"
    assert job["metadata"]["labels"]["kionga.dev/rewrap-job-dir"] == "e2e-apply"
    container = job["spec"]["template"]["spec"]["containers"][0]
    assert container["args"] == ["rewrap", "--apply", "--job-dir", f"{e2e.REWRAP_MOUNT}/e2e-apply"]
    assert {e["name"]: e.get("value") for e in container["env"]}["KIONGA_KEY_PROVIDER"] == "openbao"
    find(docs, "NetworkPolicy", "kionga-rewrap-openbao")
    claim = find(docs, "PersistentVolumeClaim", "kionga-credential-rewrap")
    assert claim["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    report = render_kind(tmp_path, ROOT / "kind/ci/transit-values.yaml",
                         {"credentialRewrap": {"enabled": True, "mode": "report", "jobDir": "e2e-apply", "reader": {"holdSeconds": 300}}})
    reader = find(report, "Job", "kionga-rewrap-report-e2e-apply")["spec"]["template"]["spec"]["containers"][0]
    assert {e["name"]: e.get("value") for e in reader["env"]}["HOLD_SECONDS"] == "300"


def test_kind_gateway_may_reach_the_fake_hubs():
    values = yaml.safe_load((ROOT / "kind/ci/values.yaml").read_text())
    data = [rule for rule in values["networkPolicy"]["externalEgress"]
            if rule["to"] == [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kionga-data"}}}]]
    assert {"port": e2e.FAKE_HUB_PORT} in data[0]["ports"]
    assert "KIONGA_SIGNING_KEY" in values["components"]["gateway"]["secrets"]
    assert "KIONGA_SIGNING_KEY" in (ROOT / "scripts/kind-ci-up.sh").read_text(), "kind-ci-up.sh seeds it"


def test_workflow_runs_the_credential_steps_with_the_install_values():
    workflow = yaml.safe_load((ROOT / ".github/workflows/kubernetes-e2e.yml").read_text())
    steps = workflow["jobs"]["e2e"]["steps"]
    secret_step = next(s for s in steps if s.get("name") == "Run the OpenBao secret steps")
    run = secret_step["run"]
    assert "--helm-chart helm/kionga --helm-values kind/ci/values.yaml --helm-values \"$OUT/images.yaml\"" in run
    assert '--helm-set-file "secretStore.openbao.caBundle=$OUT/openbao-ca.crt"' in run
    assert '--fake-hub-image "$mlflow"' in run and '--work-dir "$OUT"' in run
    default = secret_step["env"]["SECRET_STEPS"].split("'")[1].split(",")
    assert default == e2e.SECRET_STEPS
    assert workflow[True]["workflow_dispatch"]["inputs"]["secret_steps"]["default"].split(",") == e2e.SECRET_STEPS
    setup = (ROOT / "scripts/kind-ci-up.sh").read_text()
    helm_install = setup[setup.index("helm upgrade --install kionga"):].split("\n")[:2]
    assert '-f "$ROOT/kind/ci/values.yaml" -f "$OUT/images.yaml" --set-file "secretStore.openbao.caBundle=$OUT/openbao-ca.crt"' in "\n".join(helm_install)
    upload = next(s for s in steps if s.get("uses", "").startswith("actions/upload-artifact"))
    assert ".snap" not in upload["with"]["path"] and "openbao-init.json" not in upload["with"]["path"]


def test_apply_uses_the_manifest_namespace(monkeypatch):
    seen = []
    kube = e2e.Kube("c", "kionga-workloads")
    monkeypatch.setattr(kube, "run", lambda *args, input_text=None, namespace=None: seen.append(namespace))
    for manifest in e2e.fake_hub_manifests("kionga-data", "img", "x"):
        kube.apply(manifest)
    kube.apply({"metadata": {"name": "x"}})
    assert seen == ["kionga-data"] * 4 + [None]
