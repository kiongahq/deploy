#!/usr/bin/env python3
"""End-to-end checks for Kionga workloads on a live Kubernetes cluster.

Runs against an install made by scripts/kind-ci-up.sh (or any install with the
same features on). Each step is independent and reports pass or fail with its
duration; the run fails if any step failed. Steps:

  application   a KiongaApplication from a public image answers HTTP 200 at
                https://<name>.<baseDomain>
  recovery      a deleted application pod is replaced and the host answers again
  scale-up      load through the ingress raises an application's replica count
                (its own application, whose upstream holds each request, so the
                in-flight count the KEDA HTTP add-on scales on is well above target)
  function      a KiongaFunction scales to zero when idle and wakes on a request
  function-schedule
                a KiongaFunction with spec.schedules gets its CronJob, a
                scheduled call reaches the function at zero replicas and the
                Job succeeds; removing the schedule removes the CronJob
  agent         a KiongaAgent becomes Ready with ready endpoints
  model         a KiongaModelDeployment of a registered MLflow model becomes
                Ready and returns a prediction; registered with the gateway,
                the model's input example route answers with the input example
                logged with it, and that sample scores on the deployment
  pipeline      a container pipeline runs through the gateway's Kubernetes Jobs
                executor to success
  images        an image written as a Dockerfile is built through the gateway
                and pushed to the lane's registry; an application serves from
                its digest, a pipeline step runs it, and the gateway refuses to
                delete it while the application uses it

OpenBao secret steps (SECRET_STEPS, run with --steps and --openbao-key-file):

  secrets          every ExternalSecret is Ready and every platform Secret is
                   owned by one, so none was created with kubectl
  secret-rotation  a new OIDC_CLIENT_SECRET written to OpenBao reaches the
                   gateway's Secret within the refresh interval and rolls the
                   gateway pods
  workload-secret  an application loads a workload Secret that External Secrets
                   created from OpenBao (labelled kionga.dev/workload-secret)
  transit          stores a Hugging Face and a GitHub token through the gateway
                   API with the static key (kind/ci/fake-hubs.py stands in for
                   both providers), turns on secretStore.openbao.transit with
                   helm upgrade, then checks the gateway's keyring log line and
                   that both tokens still open (the static key stays a read key)
  rewrap           the chart's credentialRewrap Job: dry run, apply, report
                   (job folder copied out with kubectl cp), a dry run with
                   nothing left to convert, restore, and apply again; the
                   tokens open through the API after each change. Then off
  openbao-snapshot openbao-bootstrap.sh snapshot, a KV marker written after it,
                   restore --confirm-restore: the marker is gone, every
                   ExternalSecret syncs again and the tokens still open

The objects are created through the Kubernetes API (the operator contract),
except the pipeline and the images, which go through the gateway API. Pure helpers (status
parsing, polling, load accounting) are unit tested in tests/test_e2e_runtime.py.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import csv
import datetime
import gzip
import hashlib
import io
import os
import re
import secrets
import shutil
import tarfile
import tempfile
import threading
import http.cookiejar
import json
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional

# Runs as a numeric non-root user (101) and serves HTTP on 8080: the operator
# runs workloads with runAsNonRoot, which refuses images whose user is root.
WEB_IMAGE = "nginxinc/nginx-unprivileged:1.28.0-alpine@sha256:c97ff0bf7cbae369953c6da1232ec14ad9f971d66360c5698db0856a4cd657a0"
# Answers 200 to any method and path on 5678, as user 65532: a schedule's call
# is a POST, which nginx refuses for a static file.
HTTP_ECHO = "hashicorp/http-echo:1.0@sha256:fcb75f691c8b0414d670ae570240cbf95502cc18a9ba57e982ecac589760a186"
BUSYBOX = "busybox:1.37.0@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec"
# The scale-up step's upstream: GET /?wait=<duration> answers after that long,
# and WHOAMI_PORT_NUMBER sets the port. The image has no user (root), so the
# application sets runAsUser. The KEDA HTTP add-on scales on the in-flight
# request count each interceptor holds at the moment the scaler reads it; a
# slow answer keeps the load's clients in flight there (Little's law: in-flight
# = request rate x time held), where nginx's sub-millisecond answer left the
# count near 1 and the HPA saw nothing to do in some runs.
LOAD_IMAGE = "traefik/whoami:v1.12.0@sha256:c4717a8d1f0134a7444e24f881160e033991f23027c6c5a9a3f8fd22e70d1d44"
LOAD_HOLD_SECONDS = 0.5
# The images step's build argument. A shell, a comma-splitting option parser or
# the kubelet's $(NAME) expansion would each change it.
IMAGE_GREETING = "built by kionga, $(id) $(DOCKER_CONFIG) --opt x=y; 'ok'"
LOAD_CLIENTS = 60
LOAD_SECONDS = 150
IRIS_SAMPLE = [[5.1, 3.5, 1.4, 0.2], [6.7, 3.0, 5.2, 2.3]]
# The input example kind/ci/register-model.yaml logs with e2e-iris (iris rows 0,
# 50 and 100, one per class) and the classes the model predicts for them.
IRIS_INPUT_EXAMPLE = [[5.1, 3.5, 1.4, 0.2], [7.0, 3.2, 4.7, 1.4], [6.3, 3.3, 6.0, 2.5]]
IRIS_INPUT_EXAMPLE_CLASSES = [0, 1, 2]
PIPELINE_SUCCESS = {"succeeded", "success", "completed"}
PIPELINE_FAILURE = {"failed", "error", "cancelled", "canceled"}
PLATFORM_SECRETS = {"kionga-system": ["kionga-gateway", "kionga-features", "kionga-storage", "kionga-tracing"],
                    "kionga-workloads": ["kionga-model-storage"]}
WORKLOAD_SECRET_LABEL = "kionga.dev/workload-secret"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOOTSTRAP = os.path.join(ROOT, "scripts", "openbao-bootstrap.sh")
TRANSIT_VALUES = os.path.join(ROOT, "kind", "ci", "transit-values.yaml")
FAKE_HUBS_SOURCE = os.path.join(ROOT, "kind", "ci", "fake-hubs.py")
# The stand-in for huggingface.co and api.github.com (kind/ci/fake-hubs.py).
FAKE_HUBS = "kionga-fake-hubs"
FAKE_HUB_HOSTS = ("huggingface.co", "api.github.com")
FAKE_HUB_PORT = 8443
# Startup lines of the gateway's keyring (kiongahq/platform go/cmd/gateway logKeyring).
KEYRING_STATIC_LOG = "credential keyring: static KIONGA_CREDENTIAL_KEY"
KEYRING_TRANSIT_LOG = ("credential keyring: OpenBao transit seals new credentials; KIONGA_CREDENTIAL_KEY is present "
                       "for records not yet rewrapped")
REWRAP_MOUNT = "/var/lib/kionga/credential-rewrap"
REWRAP_FILES = ("progress.log", "report.md", "before_after.csv", "snapshot.jsonl", "applied.jsonl")
# Files that hold ciphertext: the gateway writes them mode 0600.
REWRAP_PRIVATE = ("snapshot.jsonl", "applied.jsonl")
SNAPSHOT_MARKER = "workloads/e2e-snapshot-marker"


# Pure helpers -------------------------------------------------------------------

class StepFailed(AssertionError):
    pass


def condition(obj: Optional[dict], kind: str = "Ready") -> Optional[str]:
    """The status ("True", "False", "Unknown") of a condition, or None."""
    for item in ((obj or {}).get("status") or {}).get("conditions") or []:
        if item.get("type") == kind:
            return item.get("status")
    return None


def is_ready(obj: Optional[dict]) -> bool:
    return condition(obj, "Ready") == "True"


def describe(obj: Optional[dict]) -> str:
    """One line for a failure message: phase and every condition's reason."""
    if not obj:
        return "not found"
    status = obj.get("status") or {}
    parts = [f"phase={status.get('phase', '?')}"]
    for item in status.get("conditions") or []:
        parts.append(f"{item.get('type')}={item.get('status')}({item.get('reason', '')}: {item.get('message', '')[:160]})")
    return " ".join(parts)


def replicas(deployment: Optional[dict]) -> tuple[int, int]:
    """(desired, ready) for a Deployment; a missing field counts as 0."""
    if not deployment:
        return 0, 0
    return int((deployment.get("spec") or {}).get("replicas") or 0), int((deployment.get("status") or {}).get("readyReplicas") or 0)


def owned_by(items: list[dict], kind: str, name: str) -> Optional[dict]:
    """The first object the named custom resource owns, or one with its name."""
    for item in items:
        for ref in item.get("metadata", {}).get("ownerReferences") or []:
            if ref.get("kind") == kind and ref.get("name") == name:
                return item
    return next((item for item in items if item.get("metadata", {}).get("name") == name), None)


def http_hosts(items: list[dict], kind: str, name: str) -> list[str]:
    """Hosts the KEDA HTTP add-on routes for a workload (HTTPScaledObject.spec.hosts
    or InterceptorRoute rules)."""
    scaled = owned_by(items, kind, name)
    if not scaled:
        return []
    spec = scaled.get("spec") or {}
    hosts = list(spec.get("hosts") or [])
    for rule in spec.get("rules") or []:
        hosts += rule.get("hosts") or ([rule["host"]] if rule.get("host") else [])
    return hosts


def url_host(url: str) -> str:
    return urllib.parse.urlsplit(url).hostname or ""


def service_from_url(url: str) -> tuple[str, str, int]:
    """(service, namespace, port) from an in-cluster URL such as
    http://iris-predictor.kionga-workloads.svc.cluster.local/v1/models/iris."""
    parts = urllib.parse.urlsplit(url)
    labels = (parts.hostname or "").split(".")
    if len(labels) < 3 or labels[2] != "svc":
        raise ValueError(f"not an in-cluster service URL: {url}")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return labels[0], labels[1], port


def predict_path(url: str, inference_service: str) -> str:
    """The KServe v1 predict path for a model endpoint URL. KServe names the
    model after its InferenceService unless the URL already carries a model path."""
    path = urllib.parse.urlsplit(url).path.rstrip("/")
    if path.endswith(":predict"):
        return path
    if "/v1/models/" in path:
        return path + ":predict"
    return f"{path}/v1/models/{inference_service}:predict"


def input_example_problem(code: int, body: Any, expected_inputs: list) -> str:
    """Why a GET /api/v1/models/{id}/input-example answer is not the model's own
    saved input example, or "" when it is. A signature skeleton (source
    "signature") or the generic sample means the model was logged without its
    input example."""
    if code != 200 or not isinstance(body, dict):
        return f"input example route returned {code}: {json.dumps(body)[:300]}"
    if body.get("source") != "input_example":
        return f"source is {body.get('source')!r}, not the saved input example: {json.dumps(body)[:300]}"
    if body.get("payload") != {"inputs": expected_inputs}:
        return f"payload {json.dumps(body.get('payload'))[:300]} is not the logged input example {json.dumps(expected_inputs)}"
    return ""


def owner_kinds(obj: Optional[dict]) -> set[str]:
    return {ref.get("kind", "") for ref in ((obj or {}).get("metadata") or {}).get("ownerReferences") or []}


def secret_digest(secret: Optional[dict], key: str) -> str:
    """SHA-256 of one Secret value, so steps compare values without holding or
    printing them. Empty when the key is missing."""
    data = ((secret or {}).get("data") or {}).get(key)
    return hashlib.sha256(base64.b64decode(data)).hexdigest() if data else ""


def rolled_out(deployment: Optional[dict], before_template: dict) -> bool:
    """True once the pod template changed (an annotation or an environment
    variable, whichever way the reloader marks it) and every replica runs it."""
    if not deployment:
        return False
    spec, status = deployment.get("spec") or {}, deployment.get("status") or {}
    template = spec.get("template") or {}
    want = int(spec.get("replicas") or 0)
    return (template != before_template and status.get("observedGeneration", 0) >= deployment["metadata"].get("generation", 0)
            and int(status.get("updatedReplicas") or 0) == want and int(status.get("readyReplicas") or 0) == want
            and int(status.get("replicas") or 0) == want)


def pipeline_state(run: dict) -> str:
    """success, failure or running for a gateway pipeline run."""
    status = str(run.get("status") or run.get("state") or "").lower()
    if status in PIPELINE_SUCCESS:
        return "success"
    if status in PIPELINE_FAILURE:
        return "failure"
    return "running"


def poll(check: Callable[[], Any], timeout: float, interval: float = 3.0, what: str = "condition",
         clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
         describe_last: Callable[[Any], str] = repr) -> Any:
    """Call check until it returns a truthy value; return it. Exceptions count as
    "not yet". On timeout, raise StepFailed with the last observation."""
    deadline = clock() + timeout
    last: Any = None
    while True:
        try:
            last = check()
            if last:
                return last
        except Exception as error:  # noqa: BLE001 - a probe error is an observation
            last = error
        if clock() >= deadline:
            raise StepFailed(f"timed out after {timeout:.0f}s waiting for {what}; last: {describe_last(last)}")
        sleep(interval)


@dataclass
class LoadResult:
    sent: int = 0
    ok: int = 0
    errors: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0

    def record(self, outcome: str) -> None:
        self.sent += 1
        if outcome == "200":
            self.ok += 1
        else:
            self.errors[outcome] = self.errors.get(outcome, 0) + 1

    @property
    def success_rate(self) -> float:
        return self.ok / self.sent if self.sent else 0.0

    def summary(self) -> str:
        rate = self.sent / self.seconds if self.seconds else 0.0
        return f"{self.ok}/{self.sent} requests OK in {self.seconds:.0f}s ({rate:.0f}/s); errors {self.errors or 'none'}"


def drive_load(request: Callable[[], str], concurrency: int, duration: float,
               clock: Callable[[], float] = time.monotonic, stop: Optional[threading.Event] = None) -> LoadResult:
    """Send requests from `concurrency` workers until `duration` passes or
    `stop` is set; each worker finishes the request it has in flight."""
    result = LoadResult()
    started = clock()
    deadline = started + duration

    def worker() -> list[str]:
        outcomes = []
        while clock() < deadline and not (stop and stop.is_set()):
            try:
                outcomes.append(request())
            except Exception as error:  # noqa: BLE001
                outcomes.append(type(error).__name__)
        return outcomes

    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        for outcomes in pool.map(lambda _: worker(), range(concurrency)):
            for outcome in outcomes:
                result.record(outcome)
    result.seconds = clock() - started
    return result


def hpa_metric(hpa: Optional[dict]) -> str:
    """The metric value the HPA last read, as "current/target" per metric
    (external metrics, which is what KEDA gives it), or "?" before its first read."""
    if not hpa:
        return "no HPA"
    targets = [((m.get("external") or {}).get("target") or {}) for m in (hpa.get("spec") or {}).get("metrics") or []]
    values = []
    for index, metric in enumerate((hpa.get("status") or {}).get("currentMetrics") or []):
        current = (metric.get("external") or {}).get("current") or {}
        target = targets[index] if index < len(targets) else {}
        values.append(f"{current.get('averageValue', current.get('value', '?'))}/"
                      f"{target.get('averageValue', target.get('value', '?'))}")
    return ",".join(values) or "?"


def hpa_summary(hpa: Optional[dict]) -> str:
    """One line for a failure message: replicas, metric and every condition's reason."""
    if not hpa:
        return "no HPA"
    status = hpa.get("status") or {}
    parts = [f"{hpa['metadata']['name']}: current={status.get('currentReplicas', '?')} desired={status.get('desiredReplicas', '?')}",
             f"metric={hpa_metric(hpa)}", f"lastScaleTime={status.get('lastScaleTime', 'never')}"]
    for item in status.get("conditions") or []:
        parts.append(f"{item.get('type')}={item.get('status')}({item.get('reason', '')}: {item.get('message', '')[:160]})")
    return " ".join(parts)


def events_for(items: list[dict], names: set[str], limit: int = 20) -> list[str]:
    """The newest `limit` events about the named objects, oldest first."""
    picked = [e for e in items if (e.get("involvedObject") or {}).get("name") in names]
    picked.sort(key=lambda e: e.get("lastTimestamp") or e.get("eventTime") or (e.get("metadata") or {}).get("creationTimestamp") or "")
    return [f"{e.get('lastTimestamp') or e.get('eventTime') or '?'} {(e.get('involvedObject') or {}).get('kind')}/"
            f"{(e.get('involvedObject') or {}).get('name')} {e.get('type')} {e.get('reason')}: {(e.get('message') or '')[:200]}"
            f" (x{e.get('count') or 1})" for e in picked[-limit:]]


def hub_identity(token: str) -> str:
    """The account name kind/ci/fake-hubs.py gives a token (sha256 prefix)."""
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def corefile_with_rewrites(corefile: str, hosts: tuple[str, ...], target: str) -> str:
    """The CoreDNS Corefile with each host answered by target (a Service FQDN
    ending in a dot). The answer name is rewritten back, so resolvers that
    compare it with the question accept it. Unchanged when already present."""
    marker = "# kionga-e2e fake hubs"
    if marker in corefile:
        return corefile
    lines = corefile.splitlines()
    start = next((i for i, line in enumerate(lines) if re.match(r"^\.:53\s*\{\s*$", line.strip())), None)
    if start is None:
        raise ValueError("the Corefile has no .:53 server block")
    def quote(name: str) -> str:
        return name.replace(".", "\\.")
    block = [f"    {marker}"]
    for host in hosts:
        block += ["    rewrite stop {",
                  f"        name regex ^{quote(host)}\\.$ {target}",
                  f"        answer name ^{quote(target)}$ {host}.",
                  "    }"]
    return "\n".join(lines[:start + 1] + block + lines[start + 1:]) + ("\n" if corefile.endswith("\n") else "")


def fake_hub_manifests(namespace: str, image: str, source: str) -> list[dict]:
    """Certificate, ConfigMap, Deployment and Service of the fake providers."""
    labels = {"app.kubernetes.io/name": FAKE_HUBS}
    digest = hashlib.sha256(source.encode()).hexdigest()
    return [
        {"apiVersion": "cert-manager.io/v1", "kind": "Certificate", "metadata": {"name": FAKE_HUBS, "namespace": namespace},
         "spec": {"secretName": f"{FAKE_HUBS}-tls", "dnsNames": list(FAKE_HUB_HOSTS),
                  "issuerRef": {"kind": "ClusterIssuer", "name": "kionga-e2e-ca", "group": "cert-manager.io"}}},
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": FAKE_HUBS, "namespace": namespace},
         "data": {"fake-hubs.py": source}},
        {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": FAKE_HUBS, "namespace": namespace, "labels": labels},
         "spec": {"replicas": 1, "selector": {"matchLabels": labels},
                  "template": {"metadata": {"labels": labels, "annotations": {"kionga.dev/source-sha256": digest}},
                               "spec": {"automountServiceAccountToken": False,
                                        "securityContext": {"runAsNonRoot": True, "runAsUser": 65532, "runAsGroup": 65532,
                                                            "seccompProfile": {"type": "RuntimeDefault"}},
                                        "containers": [{
                                            "name": "fake-hubs", "image": image, "imagePullPolicy": "IfNotPresent",
                                            "command": ["python3", "/app/fake-hubs.py", "--port", str(FAKE_HUB_PORT),
                                                        "--cert", "/tls/tls.crt", "--key", "/tls/tls.key"],
                                            "env": [{"name": "PYTHONDONTWRITEBYTECODE", "value": "1"}],
                                            "ports": [{"containerPort": FAKE_HUB_PORT}],
                                            "readinessProbe": {"tcpSocket": {"port": FAKE_HUB_PORT}, "periodSeconds": 2},
                                            "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                                                "capabilities": {"drop": ["ALL"]}},
                                            "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"memory": "128Mi"}},
                                            "volumeMounts": [{"name": "app", "mountPath": "/app", "readOnly": True},
                                                             {"name": "tls", "mountPath": "/tls", "readOnly": True}]}],
                                        "volumes": [{"name": "app", "configMap": {"name": FAKE_HUBS}},
                                                    {"name": "tls", "secret": {"secretName": f"{FAKE_HUBS}-tls"}}]}}}},
        {"apiVersion": "v1", "kind": "Service", "metadata": {"name": FAKE_HUBS, "namespace": namespace, "labels": labels},
         "spec": {"selector": labels, "ports": [{"name": "https", "port": 443, "targetPort": FAKE_HUB_PORT}]}},
    ]


def ready_pods(items: list[dict]) -> list[str]:
    """Names of Running, Ready pods that are not being deleted."""
    return [p["metadata"]["name"] for p in items
            if (p.get("status") or {}).get("phase") == "Running" and not p["metadata"].get("deletionTimestamp")
            and condition(p, "Ready") == "True"]


def container_env(deployment: Optional[dict], container: str = "gateway") -> dict[str, str]:
    """Literal environment values of one container (valueFrom entries left out)."""
    for item in (((deployment or {}).get("spec") or {}).get("template") or {}).get("spec", {}).get("containers") or []:
        if item.get("name") == container:
            return {e["name"]: e["value"] for e in item.get("env") or [] if "value" in e}
    return {}


def helm_upgrade_argv(s: "Settings", layers: list[str], override_file: Optional[str] = None) -> list[str]:
    """helm upgrade with the install's values, then each layer, then one override."""
    argv = ["helm", "upgrade", s.release, s.helm_chart, "--kube-context", s.context, "--namespace", s.control_namespace]
    for values in [*s.helm_values, *layers, *([override_file] if override_file else [])]:
        argv += ["-f", values]
    for item in s.helm_set_files:
        argv += ["--set-file", item]
    return argv + ["--timeout", "10m"]


def all_ready(deployment: Optional[dict]) -> bool:
    """Every wanted replica (at least one) is Ready."""
    desired, ready = replicas(deployment)
    return desired >= 1 and ready >= desired


def job_outcome(job: Optional[dict]) -> Optional[str]:
    """Complete or Failed once a Job has finished, else None."""
    for kind in ("Failed", "Complete"):
        if condition(job, kind) == "True":
            return kind
    return None


REWRAP_SUMMARY = re.compile(r"credential rewrap: (\d+) records, (\d+) to convert, counts map\[([^\]]*)\]")
REWRAP_RESTORE = re.compile(r"credential rewrap restore: (\d+) rows restored, (\d+) skipped")


def parse_rewrap_summary(log: str) -> dict:
    """The last summary line of `gateway rewrap`: records, targets and the
    per-status counts (a Go map printed with %v)."""
    found = REWRAP_SUMMARY.findall(log)
    if not found:
        raise StepFailed(f"no rewrap summary line in the log: {log[-600:]}")
    total, targets, counts = found[-1]
    parsed = {}
    for item in counts.split():
        name, _, number = item.rpartition(":")
        parsed[name] = int(number)
    return {"total": int(total), "targets": int(targets), "counts": parsed}


def parse_rewrap_restore(log: str) -> tuple[int, int]:
    found = REWRAP_RESTORE.findall(log)
    if not found:
        raise StepFailed(f"no restore summary line in the log: {log[-600:]}")
    return int(found[-1][0]), int(found[-1][1])


def rewrap_mismatch(summary: dict, total: int, targets: int, counts: dict) -> str:
    """Empty when the summary is exactly what was expected, else why not."""
    want = {"total": total, "targets": targets, "counts": counts}
    return "" if summary == want else f"expected {want}, got {summary}"


def ls_modes(log: str) -> dict[str, str]:
    """{file: mode} from the `ls -ln` the report Job prints between its
    "== <job dir>" and "== report.md" lines."""
    modes: dict[str, str] = {}
    inside = False
    for line in log.splitlines():
        if line.startswith("== /"):
            inside = True
            continue
        if line.startswith("== "):
            inside = False
            continue
        parts = line.split()
        if inside and len(parts) >= 9 and re.match(r"^[-dl][rwxsStT-]{9}$", parts[0]):
            modes[parts[-1]] = parts[0]
    return modes


def check_rewrap_folder(folder: str, records: int, plaintexts: list[str]) -> str:
    """The copied job folder of an applied run: every file, the report verdict,
    one CSV row per record from static to OpenBao transit, the snapshot and the
    applied log with one line per record, and no plaintext token anywhere."""
    missing = [name for name in REWRAP_FILES if not os.path.isfile(os.path.join(folder, name))]
    if missing:
        raise StepFailed(f"the job folder lacks {', '.join(missing)}")
    contents = {}
    for name in os.listdir(folder):
        with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as handle:
            contents[name] = handle.read()
    leaked = [name for name, text in contents.items() if any(token in text for token in plaintexts)]
    if leaked:
        raise StepFailed(f"a plaintext token is in {', '.join(sorted(leaked))}")
    report = contents["report.md"]
    if "- Mode: apply" not in report or f"Worked: all {records} records" not in report:
        raise StepFailed(f"report.md does not say the apply worked for {records} records: {report[:400]}")
    rows = list(csv.DictReader(io.StringIO(contents["before_after.csv"])))
    bad = [r for r in rows if r.get("status") != "converted" or r.get("before_format") != "static"
           or not str(r.get("after_format", "")).startswith("openbao:v")]
    if len(rows) != records or bad:
        raise StepFailed(f"before_after.csv has {len(rows)} rows, {len(bad)} not static -> openbao:vN converted: {bad[:3]}")
    for name in REWRAP_PRIVATE:
        lines = [line for line in contents[name].splitlines() if line.strip()]
        if len(lines) != records:
            raise StepFailed(f"{name} has {len(lines)} lines, expected {records}")
    return f"{len(contents)} files, {len(rows)} rows static -> {sorted({r['after_format'] for r in rows})}"


def check_snapshot_file(path: str) -> str:
    """A snapshot openbao-bootstrap.sh wrote: mode 600, non-empty, a complete
    gzip archive holding OpenBao's Raft snapshot files."""
    info = os.stat(path)
    if info.st_mode & 0o777 != 0o600:
        raise StepFailed(f"{path} has mode {oct(info.st_mode & 0o777)}, expected 0o600")
    if info.st_size == 0:
        raise StepFailed(f"{path} is empty")
    with open(path, "rb") as handle:
        if handle.read(2) != b"\x1f\x8b":
            raise StepFailed(f"{path} is not gzip")
    try:
        with tarfile.open(path, "r:gz") as archive:
            names = set(archive.getnames())
    except (tarfile.TarError, OSError, EOFError, gzip.BadGzipFile) as error:
        raise StepFailed(f"{path} is not a complete gzip archive: {error}") from error
    if not {"meta.json", "state.bin"} <= names:
        raise StepFailed(f"{path} holds {sorted(names)}, not a Raft snapshot (meta.json, state.bin)")
    return f"{info.st_size} bytes, mode 600, {sorted(names)}"


def refreshed_since(external: dict, since: datetime.datetime) -> bool:
    """True when an ExternalSecret is Ready and last synced at or after since."""
    stamp = (external.get("status") or {}).get("refreshTime")
    if not stamp or not is_ready(external):
        return False
    return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")) >= since


# Cluster and HTTP access ---------------------------------------------------------

class Kube:
    def __init__(self, context: str, namespace: str):
        self.context, self.namespace = context, namespace

    def run(self, *args: str, input_text: Optional[str] = None, namespace: Optional[str] = None) -> str:
        argv = ["kubectl", "--context", self.context, "-n", namespace or self.namespace, *args]
        result = subprocess.run(argv, input=input_text, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            raise RuntimeError(f"{' '.join(argv[3:])}: {result.stderr.strip()[:500]}")
        return result.stdout

    def get(self, kind: str, name: str, namespace: Optional[str] = None) -> Optional[dict]:
        try:
            return json.loads(self.run("get", kind, name, "-o", "json", namespace=namespace))
        except RuntimeError as error:
            if "NotFound" in str(error) or "not found" in str(error):
                return None
            raise

    def items(self, kind: str, namespace: Optional[str] = None) -> list[dict]:
        return json.loads(self.run("get", kind, "-o", "json", namespace=namespace)).get("items", [])

    def apply(self, manifest: dict) -> None:
        namespace = (manifest.get("metadata") or {}).get("namespace")
        self.run("apply", "-f", "-", input_text=json.dumps(manifest), namespace=namespace)

    @contextmanager
    def port_forward(self, target: str, port: int, namespace: Optional[str] = None) -> Iterator[int]:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            local = probe.getsockname()[1]
        process = subprocess.Popen(["kubectl", "--context", self.context, "-n", namespace or self.namespace, "port-forward",
                                    target, f"{local}:{port}"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            poll(lambda: socket.create_connection(("127.0.0.1", local), timeout=1).close() or True, 30, 0.5,
                 what=f"port-forward to {target}")
            yield local
        finally:
            process.terminate()
            process.wait(timeout=10)


class Http:
    def __init__(self, ca_file: Optional[str]):
        self.context = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=self.context),
                                                  urllib.request.HTTPCookieProcessor(self.jar))

    def request(self, method: str, url: str, body: Any = None, headers: Optional[dict] = None, form: Optional[dict] = None,
                timeout: float = 30) -> tuple[int, str]:
        data, all_headers = None, dict(headers or {})
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            all_headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif body is not None:
            data = json.dumps(body).encode()
            all_headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=all_headers, method=method)
        try:
            with self.opener.open(req, timeout=timeout) as response:
                return response.status, response.read().decode(errors="replace")
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode(errors="replace")


# Steps ----------------------------------------------------------------------------

@dataclass
class Settings:
    context: str
    namespace: str
    base_domain: str
    gateway_url: str
    ca_file: Optional[str]
    agent_image: str
    local_user: str
    local_password: str
    model_name: str
    model_version: str
    keda_namespace: str = "keda"
    control_namespace: str = "kionga-system"
    interceptor_service: str = "keda-add-ons-http-interceptor-proxy"
    interceptor_port: int = 8080
    app: str = "e2e-web"
    load_app: str = "e2e-load"
    function: str = "e2e-fn"
    scheduled_function: str = "e2e-cron"
    image: str = "e2e-built"
    image_app: str = "e2e-built-web"
    timeout: float = 300
    scale_down_seconds: float = 30
    openbao_key_file: str = ""
    refresh_seconds: float = 10
    reloader_namespace: str = "reloader"
    # The install's helm upgrade, for the transit and rewrap steps.
    release: str = "kionga"
    helm_chart: str = ""
    helm_values: list[str] = field(default_factory=list)
    helm_set_files: list[str] = field(default_factory=list)
    transit_values: str = TRANSIT_VALUES
    fake_hub_image: str = ""
    fake_hub_namespace: str = "kionga-data"
    openbao_namespace: str = "openbao"
    work_dir: str = ""


def application_manifest(s: Settings) -> dict:
    return {"apiVersion": "kionga.dev/v1alpha1", "kind": "KiongaApplication", "metadata": {"name": s.app, "namespace": s.namespace},
            "spec": {"image": WEB_IMAGE, "port": 8080,
                     "replicas": {"min": 1, "max": 4}, "scaling": {"metric": "requests", "target": 1}, "healthPath": "/",
                     "visibility": "public", "resources": {"requests": {"cpu": "20m", "memory": "16Mi"}, "limits": {"cpu": "200m", "memory": "64Mi"}}}}


def load_app_manifest(s: Settings) -> dict:
    """The scale-up step's application: the same requests scaling as
    application_manifest (target 1, 1 to 4 replicas) on an upstream that holds
    each request for LOAD_HOLD_SECONDS."""
    return {"apiVersion": "kionga.dev/v1alpha1", "kind": "KiongaApplication", "metadata": {"name": s.load_app, "namespace": s.namespace},
            "spec": {"image": LOAD_IMAGE, "port": 8080, "env": [{"name": "WHOAMI_PORT_NUMBER", "value": "8080"}], "runAsUser": 65532,
                     "replicas": {"min": 1, "max": 4}, "scaling": {"metric": "requests", "target": 1}, "healthPath": "/",
                     "visibility": "public", "resources": {"requests": {"cpu": "20m", "memory": "16Mi"}, "limits": {"cpu": "200m", "memory": "64Mi"}}}}


def workload_external_secret(s: Settings, name: str, path: str) -> dict:
    return {"apiVersion": "external-secrets.io/v1", "kind": "ExternalSecret", "metadata": {"name": name, "namespace": s.namespace},
            "spec": {"refreshInterval": f"{int(s.refresh_seconds)}s", "secretStoreRef": {"name": "kionga-store", "kind": "SecretStore"},
                     "target": {"name": name, "creationPolicy": "Owner", "deletionPolicy": "Retain",
                                "template": {"metadata": {"labels": {WORKLOAD_SECRET_LABEL: "true"}}}},
                     "data": [{"secretKey": "E2E_TOKEN", "remoteRef": {"key": path, "property": "E2E_TOKEN"}}]}}


def secret_app_manifest(s: Settings, name: str, secret: str) -> dict:
    return {"apiVersion": "kionga.dev/v1alpha1", "kind": "KiongaApplication", "metadata": {"name": name, "namespace": s.namespace},
            "spec": {"image": WEB_IMAGE, "port": 8080, "replicas": {"min": 1, "max": 1}, "healthPath": "/", "visibility": "public",
                     "secretRefs": [{"name": secret}],
                     "resources": {"requests": {"cpu": "20m", "memory": "16Mi"}, "limits": {"cpu": "200m", "memory": "64Mi"}}}}


def function_manifest(s: Settings) -> dict:
    return {"apiVersion": "kionga.dev/v1alpha1", "kind": "KiongaFunction", "metadata": {"name": s.function, "namespace": s.namespace},
            "spec": {"image": WEB_IMAGE, "port": 8080,
                     "replicas": {"min": 0, "max": 2}, "scaling": {"metric": "requests", "target": 10}, "healthPath": "/"}}


def scheduled_function_manifest(s: Settings) -> dict:
    """A function at zero replicas that its schedule calls every minute."""
    return {"apiVersion": "kionga.dev/v1alpha1", "kind": "KiongaFunction", "metadata": {"name": s.scheduled_function, "namespace": s.namespace},
            "spec": {"image": HTTP_ECHO, "port": 5678, "env": [{"name": "ECHO_TEXT", "value": "scheduled"}],
                     "replicas": {"min": 0, "max": 1}, "scaling": {"metric": "requests", "target": 10},
                     "schedules": [{"cron": "* * * * *"}]}}


def image_payload(s: Settings, project_id: str) -> dict:
    """An image with no repository: a RUN step, a build argument with
    characters a shell would act on, and a numeric user, which restricted
    namespaces need. It serves its page on 8080."""
    dockerfile = "\n".join([f"FROM {BUSYBOX}", "ARG GREETING", 'RUN mkdir /www && printf %s "$GREETING" > /www/index.html',
                            "USER 65534", 'CMD ["httpd", "-f", "-p", "8080", "-h", "/www"]', ""])
    return {"project_id": project_id, "name": s.image, "description": "kind e2e", "inline_dockerfile": dockerfile,
            "build_args": [{"name": "GREETING", "value": IMAGE_GREETING}]}


def slow_image_payload(s: Settings, project_id: str) -> dict:
    """An image that is still building when the step cancels it."""
    return {"project_id": project_id, "name": f"{s.image}-slow", "inline_dockerfile": f"FROM {BUSYBOX}\nRUN sleep 1800\n"}


def image_app_payload(s: Settings, project_id: str, image: str) -> dict:
    return {"project_id": project_id, "name": s.image_app, "image": image, "port": 8080, "health_path": "/", "visibility": "public",
            "replicas": {"min": 1, "max": 1}, "resources": {"cpu": "20m", "memory": "32Mi"}}


def built_image(build: dict) -> Optional[str]:
    """The digest address of a finished build, None while it is under way; a
    build that ended any other way raises with its own message."""
    status = build.get("status")
    if status in ("pending", "running"):
        return None
    image = str(build.get("image") or "")
    if status != "succeeded" or not re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", image):
        raise StepFailed(f"image build ended {status}: {build.get('message') or image or 'no message'}")
    return image


def schedule_cronjob_name(function: str, index: int = 0) -> str:
    """The operator names the CronJob for spec.schedules[index] so."""
    return f"{function}-cron-{index}"


def finished_jobs(jobs: list[dict], cronjob: str) -> tuple[list[str], list[str]]:
    """(succeeded, failed) names of the Jobs a CronJob owns, oldest first."""
    owned = [job for job in jobs if any(ref.get("kind") == "CronJob" and ref.get("name") == cronjob
                                        for ref in (job.get("metadata") or {}).get("ownerReferences") or [])]
    owned.sort(key=lambda job: (job.get("metadata") or {}).get("creationTimestamp") or "")
    succeeded, failed = [], []
    for job in owned:
        status = job.get("status") or {}
        name = job["metadata"]["name"]
        if int(status.get("succeeded") or 0) > 0:
            succeeded.append(name)
        elif int(status.get("failed") or 0) > 0 or any(c.get("type") == "Failed" and c.get("status") == "True"
                                                        for c in status.get("conditions") or []):
            failed.append(name)
    return succeeded, failed


class Runner:
    def __init__(self, s: Settings, kube: Kube, http_client: Http):
        self.s, self.kube, self.http = s, kube, http_client
        # Tokens the transit step stored through the gateway, by provider.
        self.credentials: dict[str, str] = {}
        # Values files every later helm upgrade keeps (transit once it is on).
        self.helm_layers: list[str] = []

    def app_url(self) -> str:
        return f"https://{self.s.app}.{self.s.base_domain}/"

    def app_deployment(self) -> Optional[dict]:
        return owned_by(self.kube.items("deployments"), "KiongaApplication", self.s.app)

    def step_application(self) -> str:
        self.kube.apply(application_manifest(self.s))
        app = poll(lambda: (lambda o: o if is_ready(o) else None)(self.kube.get("kiongaapplication", self.s.app)),
                   self.s.timeout, what="KiongaApplication Ready", describe_last=lambda _: describe(self.kube.get("kiongaapplication", self.s.app)))
        status_url = (app.get("status") or {}).get("url", "")
        if url_host(status_url) != f"{self.s.app}.{self.s.base_domain}":
            raise StepFailed(f"status.url {status_url!r} is not https://{self.s.app}.{self.s.base_domain}")
        code, body = poll(lambda: (lambda r: r if r[0] == 200 else None)(self.http.request("GET", self.app_url())), 180,
                          what=f"HTTP 200 from {self.app_url()}")
        if "nginx" not in body:
            raise StepFailed("the host answered 200 but not from the application")
        return f"{self.app_url()} answered {code}"

    def step_recovery(self) -> str:
        deployment = self.app_deployment()
        desired, _ = replicas(deployment)
        selector = ",".join(f"{k}={v}" for k, v in deployment["spec"]["selector"]["matchLabels"].items())
        pods = json.loads(self.kube.run("get", "pods", "-l", selector, "-o", "json"))["items"]
        if not pods:
            raise StepFailed("the application has no pods to delete")
        victim = pods[0]["metadata"]["name"]
        started = time.monotonic()
        self.kube.run("delete", "pod", victim, "--wait=false")

        def recovered() -> bool:
            names = {p["metadata"]["name"] for p in json.loads(self.kube.run("get", "pods", "-l", selector, "-o", "json"))["items"]}
            return victim not in names and replicas(self.app_deployment())[1] >= max(desired, 1)
        poll(recovered, 120, what="a replacement pod Ready")
        poll(lambda: self.http.request("GET", self.app_url())[0] == 200, 60, what="HTTP 200 after recovery")
        return f"pod {victim} replaced and serving in {time.monotonic() - started:.0f}s"

    def load_url(self) -> str:
        return f"https://{self.s.load_app}.{self.s.base_domain}/"

    def load_deployment(self) -> Optional[dict]:
        return owned_by(self.kube.items("deployments"), "KiongaApplication", self.s.load_app)

    def load_chain(self) -> dict[str, Optional[dict]]:
        """The objects behind the load application, followed by owner: the
        KiongaApplication owns the HTTPScaledObject and the Deployment, the
        HTTPScaledObject owns the ScaledObject, which owns the HPA."""
        def name(obj: Optional[dict], fallback: str) -> str:
            return ((obj or {}).get("metadata") or {}).get("name") or fallback
        chain: dict[str, Optional[dict]] = {"KiongaApplication": self.kube.get("kiongaapplication", self.s.load_app)}
        chain["HTTPScaledObject"] = owned_by(self.kube.items("httpscaledobjects.http.keda.sh"), "KiongaApplication", self.s.load_app)
        chain["ScaledObject"] = owned_by(self.kube.items("scaledobjects.keda.sh"), "HTTPScaledObject",
                                         name(chain["HTTPScaledObject"], self.s.load_app))
        chain["HPA"] = owned_by(self.kube.items("horizontalpodautoscalers"), "ScaledObject", name(chain["ScaledObject"], self.s.load_app))
        chain["Deployment"] = self.load_deployment()
        return chain

    def load_hpa(self) -> Optional[dict]:
        return self.load_chain()["HPA"]

    def scale_diagnostics(self) -> str:
        """What the scaler, the HPA and the pods said, for a failed scale-up."""
        try:
            chain = self.load_chain()
        except Exception as error:  # noqa: BLE001 - diagnostics never hide the failure
            return f"diagnostics unavailable ({type(error).__name__}: {str(error)[:200]})"
        lines = [f"{kind}: {describe(chain[kind])}" for kind in ("KiongaApplication", "HTTPScaledObject", "ScaledObject")]
        lines.append(f"HPA: {hpa_summary(chain['HPA'])}")
        lines.append("Deployment: desired=%d ready=%d" % replicas(chain["Deployment"]))
        names = {((obj or {}).get("metadata") or {}).get("name") for obj in chain.values()} - {None}
        pods: list[dict] = []
        try:
            if chain["Deployment"]:
                selector = ",".join(f"{k}={v}" for k, v in chain["Deployment"]["spec"]["selector"]["matchLabels"].items())
                pods = json.loads(self.kube.run("get", "pods", "-l", selector, "-o", "json")).get("items", [])
                names |= {rs["metadata"]["name"] for rs in self.kube.items("replicasets")
                          if chain["Deployment"]["metadata"]["name"] in {r.get("name") for r in rs["metadata"].get("ownerReferences") or []}}
        except Exception as error:  # noqa: BLE001
            lines.append(f"Pods: unavailable ({type(error).__name__}: {str(error)[:200]})")
        names |= {pod["metadata"]["name"] for pod in pods}
        lines.append("Pods: " + ("; ".join(f"{p['metadata']['name']} {(p.get('status') or {}).get('phase', '?')} on "
                                           f"{(p.get('spec') or {}).get('nodeName', '?')}" for p in pods) or "none"))
        for title, probe in (("Interceptors", lambda: self.kube.run("get", "pods", "-o", "wide", namespace=self.s.keda_namespace).strip()),
                             ("Events", lambda: "\n  " + "\n  ".join(events_for(self.kube.items("events"), names)))):
            try:
                lines.append(f"{title}: {probe()}")
            except Exception as error:  # noqa: BLE001
                lines.append(f"{title}: unavailable ({type(error).__name__}: {str(error)[:200]})")
        return "\n".join(lines)

    def held_request(self, url: str) -> float:
        """Seconds one request to url took, when it answered 200."""
        started = time.monotonic()
        code = self.http.request("GET", url, timeout=30)[0]
        took = time.monotonic() - started
        if code != 200:
            raise StepFailed(f"{url} answered {code}")
        return took

    def step_scale_up(self) -> str:
        """Load through the ingress raises the replica count. The application
        holds each request for LOAD_HOLD_SECONDS, so LOAD_CLIENTS clients keep about
        LOAD_CLIENTS x hold / (hold + client overhead) requests in flight at the
        interceptors (tens, against a target of 1 per replica): every scaler read
        is far above the HPA's threshold of 2, and the HPA (15 s sync, no
        scale-up stabilization) acts on its first read after load starts."""
        self.kube.apply(load_app_manifest(self.s))
        poll(lambda: is_ready(self.kube.get("kiongaapplication", self.s.load_app)), self.s.timeout, what="the load KiongaApplication Ready",
             describe_last=lambda _: describe(self.kube.get("kiongaapplication", self.s.load_app)))
        poll(lambda: self.http.request("GET", self.load_url())[0] == 200, 180, what=f"HTTP 200 from {self.load_url()}")
        url = f"{self.load_url()}?wait={int(LOAD_HOLD_SECONDS * 1000)}ms"
        # The whole fix rests on the upstream holding each request; a request
        # that came back sooner would bring back the near-zero in-flight count.
        took = self.held_request(url)
        if took < LOAD_HOLD_SECONDS:
            raise StepFailed(f"{url} answered in {took:.3f}s, sooner than the {LOAD_HOLD_SECONDS}s hold the scale-up load depends on")
        before, _ = replicas(self.load_deployment())
        peak = {"replicas": before}
        timeline: list[str] = []
        started = time.monotonic()
        stop = threading.Event()

        def request() -> str:
            return str(self.http.request("GET", url, timeout=30)[0])

        def scaled() -> bool:
            desired, ready = replicas(self.load_deployment())
            peak["replicas"] = max(peak["replicas"], desired)
            try:
                metric = hpa_metric(self.load_hpa())
            except Exception as error:  # noqa: BLE001 - an observation, not a failure
                metric = type(error).__name__
            elapsed = time.monotonic() - started
            timeline.append(f"{elapsed:.0f}s desired={desired} ready={ready} metric={metric}")
            if peak["replicas"] > before and "at" not in peak:
                peak["at"] = elapsed
            return peak["replicas"] > before

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            load = pool.submit(drive_load, request, LOAD_CLIENTS, LOAD_SECONDS, stop=stop)
            failure: Optional[StepFailed] = None
            try:
                poll(scaled, LOAD_SECONDS + 10, 5, what=f"more than {before} replicas under load")
            except StepFailed as error:
                failure = error
            finally:
                stop.set()
                result = load.result()
        if failure:
            raise StepFailed(f"{failure}\nload: {result.summary()}\ntimeline: {'; '.join(timeline)}\n{self.scale_diagnostics()}")
        if result.success_rate < 0.95:
            raise StepFailed(f"only {result.summary()}\n{self.scale_diagnostics()}")
        return f"replicas {before} -> {peak['replicas']} after {peak['at']:.0f}s of load; {result.summary()}"

    def function_deployment(self) -> Optional[dict]:
        return owned_by(self.kube.items("deployments"), "KiongaFunction", self.s.function)

    def step_function(self) -> str:
        self.kube.apply(function_manifest(self.s))
        poll(lambda: self.kube.get("kiongafunction", self.s.function), 60, what="KiongaFunction")
        poll(self.function_deployment, self.s.timeout, what="the function's Deployment",
             describe_last=lambda _: describe(self.kube.get("kiongafunction", self.s.function)))
        idle = self.s.scale_down_seconds + 240
        poll(lambda: replicas(self.function_deployment()) == (0, 0), idle, 5, what="scale to zero",
             describe_last=lambda _: str(replicas(self.function_deployment())))
        hosts = poll(lambda: http_hosts(self.kube.items("httpscaledobjects.http.keda.sh"), "KiongaFunction", self.s.function)
                     or http_hosts(self.kube.items("interceptorroutes.http.keda.sh"), "KiongaFunction", self.s.function),
                     60, what="the function's HTTP scaling object")
        started = time.monotonic()
        with self.kube.port_forward(f"svc/{self.s.interceptor_service}", self.s.interceptor_port, self.s.keda_namespace) as port:
            plain = Http(None)
            code, body = poll(lambda: (lambda r: r if r[0] == 200 else None)(
                plain.request("GET", f"http://127.0.0.1:{port}/", headers={"Host": hosts[0]}, timeout=120)), 180,
                what="the function to answer after waking")
        if replicas(self.function_deployment())[0] < 1:
            raise StepFailed("the function answered but its Deployment still has 0 replicas")
        return f"scaled to zero, woke on a request to {hosts[0]} in {time.monotonic() - started:.0f}s"

    def step_function_schedule(self) -> str:
        name = self.s.scheduled_function
        cronjob = schedule_cronjob_name(name)
        self.kube.apply(scheduled_function_manifest(self.s))
        poll(lambda: self.kube.get("cronjob", cronjob), 120, what=f"CronJob {cronjob}",
             describe_last=lambda _: describe(self.kube.get("kiongafunction", name)))
        started = time.monotonic()
        # The first slot is at most a minute away; the call then wakes the
        # function from zero through the interceptor.
        succeeded, failed = poll(lambda: (lambda done: done if done[0] or done[1] else None)(
            finished_jobs(self.kube.items("jobs"), cronjob)), 300, 5, what=f"a finished Job of {cronjob}",
            describe_last=lambda _: describe(self.kube.get("kiongafunction", name)))
        if failed and not succeeded:
            log = self.kube.run("logs", f"job/{failed[0]}", "--tail", "20")
            raise StepFailed(f"the scheduled call failed (Job {failed[0]}): {log.strip()[:400]}")
        log = self.kube.run("logs", f"job/{succeeded[0]}", "--tail", "5").strip()
        if "answered 200" not in log:
            raise StepFailed(f"Job {succeeded[0]} succeeded without logging the function's answer: {log[:300]}")
        fired = time.monotonic() - started
        # Removing the schedule removes its CronJob.
        self.kube.run("patch", "kiongafunction", name, "--type=json", "-p", json.dumps([{"op": "remove", "path": "/spec/schedules"}]))
        poll(lambda: self.kube.get("cronjob", cronjob) is None, 120, what=f"CronJob {cronjob} removed")
        return f"{cronjob} fired in {fired:.0f}s ({log.splitlines()[-1][:160]}); removed with the schedule"

    def step_agent(self) -> str:
        name = "e2e-agent"
        self.kube.apply({"apiVersion": "kionga.dev/v1alpha1", "kind": "KiongaAgent", "metadata": {"name": name, "namespace": self.s.namespace},
                         "spec": {"version": "1", "image": self.s.agent_image, "graphModule": "agents.customer_support.graph:build",
                                  "replicas": {"min": 1, "max": 2}, "scaling": {"metric": "requests", "target": 10}, "llm": {"backend": "mock"}}})
        agent = poll(lambda: (lambda o: o if is_ready(o) else None)(self.kube.get("kiongaagent", name)), self.s.timeout,
                     what="KiongaAgent Ready", describe_last=lambda _: describe(self.kube.get("kiongaagent", name)))
        workload = (agent.get("status") or {}).get("workloadRef") or name
        endpoints = poll(lambda: self._ready_addresses(workload), 120, what=f"ready endpoints for service {workload}")
        return f"agent Ready with {endpoints} ready endpoint(s)"

    def _ready_addresses(self, service: str, namespace: Optional[str] = None) -> int:
        slices = json.loads(self.kube.run("get", "endpointslices", "-l", f"kubernetes.io/service-name={service}", "-o", "json",
                                          namespace=namespace))["items"]
        return sum(1 for s in slices for e in s.get("endpoints") or [] if (e.get("conditions") or {}).get("ready"))

    def step_model(self) -> str:
        name = "e2e-iris"
        self.kube.apply({"apiVersion": "kionga.dev/v1alpha1", "kind": "KiongaModelDeployment", "metadata": {"name": name, "namespace": self.s.namespace},
                         "spec": {"modelName": self.s.model_name, "version": self.s.model_version, "modelFormat": "sklearn",
                                  "replicas": {"min": 1, "max": 1}}})
        deployment = poll(lambda: (lambda o: o if is_ready(o) else None)(self.kube.get("kiongamodeldeployment", name)), self.s.timeout * 2, 5,
                          what="KiongaModelDeployment Ready", describe_last=lambda _: describe(self.kube.get("kiongamodeldeployment", name)))
        status = deployment.get("status") or {}
        if not str(status.get("storageURI", "")).startswith("s3://"):
            raise StepFailed(f"storageURI {status.get('storageURI')!r} was not resolved to the object store")
        service, namespace, port = service_from_url(status["url"])
        predict = predict_path(status["url"], status.get("inferenceServiceRef") or name)
        with self.kube.port_forward(f"svc/{service}", port, namespace) as local:
            code, body = Http(None).request("POST", f"http://127.0.0.1:{local}{predict}", body={"instances": IRIS_SAMPLE}, timeout=60)
        if code != 200:
            raise StepFailed(f"prediction returned {code}: {body[:300]}")
        predictions = json.loads(body).get("predictions")
        if not isinstance(predictions, list) or len(predictions) != len(IRIS_SAMPLE):
            raise StepFailed(f"unexpected prediction body: {body[:300]}")
        with self.gateway_api() as call:
            inputs = self.model_input_example(call)
        with self.kube.port_forward(f"svc/{service}", port, namespace) as local:
            code, body = Http(None).request("POST", f"http://127.0.0.1:{local}{predict}", body={"instances": inputs}, timeout=60)
        try:
            scored = json.loads(body).get("predictions") if code == 200 else None
        except (ValueError, AttributeError):
            scored = None
        if scored != IRIS_INPUT_EXAMPLE_CLASSES:
            raise StepFailed(f"the input example did not score as {IRIS_INPUT_EXAMPLE_CLASSES}: {code} {body[:300]}")
        return f"{status['url']} predicted {predictions}; the gateway served its input example, which scored {IRIS_INPUT_EXAMPLE_CLASSES}"

    def model_input_example(self, call: Callable[..., tuple[int, Any]]) -> list:
        """Registers the MLflow model version with the gateway in a new project
        and returns the rows of the input example the gateway serves for it
        (what the console's Test dialog offers)."""
        code, project = call("POST", "/api/v1/projects", {"name": f"e2e-model-{int(time.time())}", "description": "kind e2e",
                                                          "template": "blank"})
        project_id = project.get("id") or (project.get("project") or {}).get("id")
        if code >= 300 or not project_id:
            raise StepFailed(f"POST /api/v1/projects returned {code}: {json.dumps(project)[:300]}")
        code, model = call("POST", "/api/v1/models", {"project_id": project_id, "name": self.s.model_name, "version": self.s.model_version,
                                                      "artifact_uri": f"models:/{self.s.model_name}/{self.s.model_version}"})
        if code >= 300 or not model.get("id"):
            raise StepFailed(f"POST /api/v1/models returned {code}: {json.dumps(model)[:300]}")
        code, body = call("GET", f"/api/v1/models/{model['id']}/input-example")
        problem = input_example_problem(code, body, IRIS_INPUT_EXAMPLE)
        if problem:
            raise StepFailed(problem)
        return body["payload"]["inputs"]

    def step_pipeline(self) -> str:
        # Local sign-in sessions live in one gateway replica's memory, so every
        # call goes to the same pod through a port-forward.
        pods = json.loads(self.kube.run("get", "pods", "-l", "app.kubernetes.io/component=gateway", "--field-selector=status.phase=Running",
                                        "-o", "json", namespace=self.s.control_namespace))["items"]
        if not pods:
            raise StepFailed("no running gateway pod")
        with self.kube.port_forward(f"pod/{pods[0]['metadata']['name']}", 8080, self.s.control_namespace) as port:
            return self._pipeline(f"http://127.0.0.1:{port}", Http(None))

    def _login(self, base: str, client: "Http") -> dict:
        """Sign in with the local account; returns the Origin header every call needs."""
        origin = {"Origin": self.s.gateway_url.rstrip("/")}
        code, body = client.request("POST", f"{base}/auth/local/login", form={"username": self.s.local_user, "password": self.s.local_password},
                                    headers=origin)
        if code >= 400 or not any(c for c in client.jar):
            raise StepFailed(f"local sign-in failed ({code}): {body[:200]}")
        return origin

    def _pipeline(self, base: str, client: "Http") -> str:
        origin = self._login(base, client)

        def api(method: str, path: str, payload: Any = None) -> dict:
            code, text = client.request(method, f"{base}{path}", body=payload, headers=origin)
            if code >= 300:
                raise StepFailed(f"{method} {path} returned {code}: {text[:300]}")
            return json.loads(text) if text else {}

        return self._run_pipeline(api, self._project(api), "e2e-jobs", BUSYBOX, "echo kionga-e2e-ok")

    @staticmethod
    def _project(api: Callable[..., dict]) -> str:
        project = api("POST", "/api/v1/projects", {"name": f"e2e-{int(time.time())}", "description": "kind e2e", "template": "blank"})
        return project.get("id") or project.get("project", {}).get("id")

    def _run_pipeline(self, api: Callable[..., dict], project_id: str, name: str, image: str, script: str) -> str:
        definition = api("POST", "/api/v1/pipelines/definitions", {
            "project_id": project_id, "name": name, "version": "1", "execution_mode": "prefect",
            "jobs": [{"name": "hello", "kind": "container", "image": image, "command": ["sh", "-c", script],
                      "resources": {"cpu": "100m", "memory": "64Mi"}, "retries": 0, "timeout_seconds": 300}]})
        run = api("POST", "/api/v1/pipelines/submit", {"project_id": project_id, "name": name, "definition_id": definition.get("id")})
        run_id = run.get("id") or run.get("run", {}).get("id")
        final = poll(lambda: (lambda r: r if pipeline_state(r) != "running" else None)(api("GET", f"/api/v1/pipelines/runs/{run_id}")),
                     self.s.timeout, 5, what=f"pipeline run {run_id} to finish")
        if pipeline_state(final) != "success":
            raise StepFailed(f"pipeline run {run_id} ended {final.get('status')}: {json.dumps(final)[:400]}")
        return f"run {run_id} {final.get('status')} through the Jobs executor"

    def step_images(self) -> str:
        with self.gateway_api() as call:
            return self._images(call)

    def _images(self, call: Callable[..., tuple[int, Any]]) -> str:
        def api(method: str, path: str, payload: Any = None) -> dict:
            code, body = call(method, path, payload)
            if code >= 300:
                raise StepFailed(f"{method} {path} returned {code}: {json.dumps(body)[:300]}")
            return body

        self._git_queries_are_refused()
        project_id = self._project(api)
        path = f"/api/v1/images/{api('POST', '/api/v1/images', image_payload(self.s, project_id))['id']}"
        build = api("POST", f"{path}/builds")
        started = time.monotonic()
        # poll treats an exception as "not yet", so a failed build is judged
        # after it, not inside.
        final = poll(lambda: (lambda b: b if b.get("status") not in ("pending", "running") else None)(api("GET", f"{path}/builds/{build['id']}")),
                     self.s.timeout * 2, 5, what=f"image build {build['id']} to finish",
                     describe_last=lambda _: describe(self.kube.get("kiongaimagebuild", build["id"])))
        try:
            image = built_image(final)
        except StepFailed as error:
            log = api("GET", f"{path}/builds/{build['id']}/logs?tail=40").get("lines", "")
            raise StepFailed(f"{error}\n{log[-1500:]}") from None
        seconds = time.monotonic() - started
        api("POST", "/api/v1/applications", image_app_payload(self.s, project_id, image))
        url = f"https://{self.s.image_app}.{self.s.base_domain}/"
        poll(lambda: self.http.request("GET", url) == (200, IMAGE_GREETING), self.s.timeout, 3, what=f"{url} to answer with the built page",
             describe_last=lambda _: describe(self.kube.get("kiongaapplication", self.s.image_app)))
        ran = self._run_pipeline(api, project_id, "e2e-built-step", image, "test -s /www/index.html")
        code, body = call("DELETE", path)
        if code != 409 or body.get("error") != "image_in_use":
            raise StepFailed(f"deleting an image an application runs returned {code}: {json.dumps(body)[:200]}")
        self._cancel_image_build(api, project_id)
        return f"built {image} in {seconds:.0f}s; {url} serves it; {ran}; a running build was cancelled and its image deleted"

    def _git_queries_are_refused(self) -> None:
        """A build stores its Git address, so the cluster must not take one
        with a query, which can hold a token. Nothing is created here."""
        def create(git: str) -> None:
            manifest = {"apiVersion": "kionga.dev/v1alpha1", "kind": "KiongaImageBuild", "metadata": {"name": "e2e-git-address"},
                        "spec": {"repository": "e2e.git-address", "source": {"git": git}}}
            self.kube.run("create", "--dry-run=server", "-f", "-", input_text=json.dumps(manifest))

        address = "https://git.example.com/acme/app.git"
        create(address)
        try:
            create(f"{address}?private_token=e2e")
        except RuntimeError as error:
            if "source.git must not have a query" not in str(error):
                raise
        else:
            raise StepFailed("the cluster accepts a KiongaImageBuild with a query in source.git")

    def _cancel_image_build(self, api: Callable[..., dict], project_id: str) -> None:
        path = f"/api/v1/images/{api('POST', '/api/v1/images', slow_image_payload(self.s, project_id))['id']}"
        build = f"{path}/builds/{api('POST', f'{path}/builds')['id']}"

        def reached(want: str) -> dict:
            def check() -> Optional[dict]:
                item = api("GET", build)
                return item if item.get("status") not in ("pending", "running") or item["status"] == want else None
            item = poll(check, self.s.timeout, 1, what=f"{build} to be {want}")
            if item["status"] != want:
                raise StepFailed(f"image build is {item['status']}, not {want}: {item.get('message') or 'no message'}")
            return item

        def building() -> list[str]:
            """The build's pods in which a container runs."""
            pods = json.loads(self.kube.run("get", "pods", "-l", f"job-name={job}", "-o", "json"))["items"]
            return [pod["metadata"]["name"] for pod in pods
                    if any("running" in (c.get("state") or {}) for c in (pod.get("status") or {}).get("containerStatuses") or [])]

        # "running" only says that the Job exists. The build must do work before
        # the cancel, and nothing may do any after it.
        job = self.kube.get("kiongaimagebuild", reached("running")["id"])["status"]["jobName"]
        poll(building, self.s.timeout, 2, what=f"the container of {build} to run")
        api("POST", f"{build}/cancel")
        reached("cancelled")
        poll(lambda: not building(), self.s.timeout, 2, what=f"the container of {build} to stop")
        api("DELETE", path)

    # OpenBao secret steps -----------------------------------------------------

    def bootstrap(self, *args: str) -> None:
        if not self.s.openbao_key_file:
            raise StepFailed("needs --openbao-key-file")
        result = subprocess.run(["bash", BOOTSTRAP, *args, "--kube-context", self.s.context, "--key-file", self.s.openbao_key_file],
                                capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            raise StepFailed(f"openbao-bootstrap.sh {args[0]} failed: {result.stderr.strip()[-400:]}")

    def step_secrets(self) -> str:
        checked = 0
        for namespace in (self.s.control_namespace, self.s.namespace):
            externals = self.kube.items("externalsecrets.external-secrets.io", namespace=namespace)
            not_ready = [f"{namespace}/{e['metadata']['name']}: {describe(e)}" for e in externals if not is_ready(e)]
            if not_ready:
                raise StepFailed("ExternalSecrets not Ready: " + "; ".join(not_ready))
            checked += len(externals)
        for namespace, names in PLATFORM_SECRETS.items():
            namespace = self.s.control_namespace if namespace == "kionga-system" else self.s.namespace
            for name in names:
                secret = self.kube.get("secret", name, namespace=namespace)
                if "ExternalSecret" not in owner_kinds(secret):
                    raise StepFailed(f"Secret {namespace}/{name} is not owned by an ExternalSecret")
        return f"{checked} ExternalSecrets Ready; {sum(len(n) for n in PLATFORM_SECRETS.values())} platform Secrets come from OpenBao"

    def step_secret_rotation(self) -> str:
        ns = self.s.control_namespace
        before_secret = secret_digest(self.kube.get("secret", "kionga-gateway", namespace=ns), "OIDC_CLIENT_SECRET")
        if not before_secret:
            raise StepFailed("kionga-gateway has no OIDC_CLIENT_SECRET")
        deployment = self.kube.get("deployment", "kionga-gateway", namespace=ns)
        before_template = deployment["spec"]["template"]
        started = time.monotonic()
        self.bootstrap("seed", "--rotate", "gateway/OIDC_CLIENT_SECRET=hex:24")
        # ESO rereads OpenBao every refresh interval; allow two plus scheduling slack.
        poll(lambda: secret_digest(self.kube.get("secret", "kionga-gateway", namespace=ns), "OIDC_CLIENT_SECRET") != before_secret,
             self.s.refresh_seconds * 2 + 30, 2, what="the rotated value in Secret kionga-gateway")
        synced = time.monotonic() - started
        try:
            poll(lambda: rolled_out(self.kube.get("deployment", "kionga-gateway", namespace=ns), before_template), self.s.timeout, 5,
                 what="the gateway to roll onto the rotated Secret",
                 describe_last=lambda _: str(replicas(self.kube.get("deployment", "kionga-gateway", namespace=ns))))
        except StepFailed as error:
            try:
                logs = self.kube.run("logs", "deployment/reloader-reloader", "--tail=15", namespace=self.s.reloader_namespace)
            except RuntimeError as log_error:
                logs = str(log_error)
            raise StepFailed(f"{error}; reloader log: {logs[-1500:]}") from error
        return f"Secret updated {synced:.0f}s after the write to OpenBao; gateway rolled in {time.monotonic() - started:.0f}s"

    def step_workload_secret(self) -> str:
        name, path = "e2e-openbao", "workloads/e2e-openbao"
        self.bootstrap("seed", "--rotate", f"{path}/E2E_TOKEN=hex:16")
        self.kube.apply(workload_external_secret(self.s, name, path))
        poll(lambda: is_ready(self.kube.get("externalsecret", name)), 120, 3, what=f"ExternalSecret {name} Ready",
             describe_last=lambda _: describe(self.kube.get("externalsecret", name)))
        secret = self.kube.get("secret", name)
        if ((secret.get("metadata") or {}).get("labels") or {}).get(WORKLOAD_SECRET_LABEL) != "true":
            raise StepFailed(f"Secret {name} lacks {WORKLOAD_SECRET_LABEL}=true")
        want = secret_digest(secret, "E2E_TOKEN")
        app = "e2e-secret-app"
        self.kube.apply(secret_app_manifest(self.s, app, name))
        poll(lambda: is_ready(self.kube.get("kiongaapplication", app)), self.s.timeout, what="KiongaApplication with a workload secret Ready",
             describe_last=lambda _: describe(self.kube.get("kiongaapplication", app)))
        deployment = owned_by(self.kube.items("deployments"), "KiongaApplication", app)
        selector = ",".join(f"{k}={v}" for k, v in deployment["spec"]["selector"]["matchLabels"].items())
        pod = json.loads(self.kube.run("get", "pods", "-l", selector, "--field-selector=status.phase=Running", "-o", "json"))["items"][0]
        have = self.kube.run("exec", pod["metadata"]["name"], "--", "sh", "-c", 'printf %s "$E2E_TOKEN" | sha256sum').split()[0]
        if have != want:
            raise StepFailed("the application's E2E_TOKEN does not match the Secret from OpenBao")
        return f"application {app} loaded E2E_TOKEN from Secret {name} (OpenBao {path})"

    # Credential key in OpenBao transit, rewrap, snapshot ----------------------

    def work_dir(self) -> str:
        return self.s.work_dir or tempfile.gettempdir()

    def helm_upgrade(self, overrides: Optional[dict] = None, layers: Optional[list[str]] = None) -> None:
        """helm upgrade of the install with the kept layers (or `layers`) and
        optional override values. Without overrides, credentialRewrap is off."""
        if not self.s.helm_chart or not self.s.helm_values:
            raise StepFailed("needs --helm-chart and --helm-values (the install's values)")
        override_file = None
        try:
            if overrides:
                handle, override_file = tempfile.mkstemp(prefix="e2e-values-", suffix=".yaml", dir=self.work_dir())
                with os.fdopen(handle, "w") as out:
                    json.dump(overrides, out)  # JSON is YAML
            argv = helm_upgrade_argv(self.s, self.helm_layers if layers is None else layers, override_file)
            result = subprocess.run(argv, capture_output=True, text=True, timeout=900)
            if result.returncode != 0:
                raise StepFailed(f"helm upgrade failed: {result.stderr.strip()[-800:]}")
        finally:
            if override_file:
                os.remove(override_file)

    def gateway_pods(self) -> list[str]:
        return ready_pods(json.loads(self.kube.run("get", "pods", "-l", "app.kubernetes.io/component=gateway", "-o", "json",
                                                   namespace=self.s.control_namespace))["items"])

    @contextmanager
    def gateway_api(self) -> Iterator[Callable[..., tuple[int, Any]]]:
        """A signed-in session on one Ready gateway pod (local sessions live in
        one replica's memory). Yields call(method, path, payload) -> (status, JSON)."""
        pods = self.gateway_pods()
        if not pods:
            raise StepFailed("no Ready gateway pod")
        with self.kube.port_forward(f"pod/{pods[0]}", 8080, self.s.control_namespace) as port:
            base, client = f"http://127.0.0.1:{port}", Http(None)
            origin = self._login(base, client)

            def call(method: str, path: str, payload: Any = None) -> tuple[int, Any]:
                code, text = client.request(method, f"{base}{path}", body=payload, headers=origin, timeout=60)
                try:
                    return code, json.loads(text) if text else {}
                except ValueError:
                    return code, {"body": text[:300]}
            yield call

    def ensure_fake_hubs(self) -> None:
        """The fake providers in kionga-data, their certificate from the lane's
        CA (which the gateway trusts through trustedCA) and CoreDNS answering
        huggingface.co and api.github.com with their Service."""
        if not self.s.fake_hub_image:
            raise StepFailed("needs --fake-hub-image (an image with python3)")
        ns = self.s.fake_hub_namespace
        with open(FAKE_HUBS_SOURCE) as handle:
            source = handle.read()
        for manifest in fake_hub_manifests(ns, self.s.fake_hub_image, source):
            self.kube.apply(manifest)
        poll(lambda: is_ready(self.kube.get("certificate", FAKE_HUBS, namespace=ns)), 120, 3, what="the fake hubs certificate",
             describe_last=lambda _: describe(self.kube.get("certificate", FAKE_HUBS, namespace=ns)))
        poll(lambda: all_ready(self.kube.get("deployment", FAKE_HUBS, namespace=ns)), 180, 3, what="the fake hubs Deployment",
             describe_last=lambda _: str(replicas(self.kube.get("deployment", FAKE_HUBS, namespace=ns))))
        coredns = self.kube.get("configmap", "coredns", namespace="kube-system")
        corefile = coredns["data"]["Corefile"]
        patched = corefile_with_rewrites(corefile, FAKE_HUB_HOSTS, f"{FAKE_HUBS}.{ns}.svc.cluster.local.")
        if patched != corefile:
            self.kube.run("patch", "configmap", "coredns", "--type=merge", "-p", json.dumps({"data": {"Corefile": patched}}),
                          namespace="kube-system")
            self.kube.run("rollout", "restart", "deployment/coredns", namespace="kube-system")
            self.kube.run("rollout", "status", "deployment/coredns", "--timeout=110s", namespace="kube-system")

    def gateway_logs_contain(self, text: str) -> int:
        """Every Ready gateway pod logged text; returns how many pods."""
        pods = self.gateway_pods()
        if not pods:
            raise StepFailed("no Ready gateway pod")
        missing = [pod for pod in pods if text not in self.kube.run("logs", pod, "--all-containers=true", namespace=self.s.control_namespace)]
        if missing:
            raise StepFailed(f"gateway pods {', '.join(missing)} did not log {text!r}")
        return len(pods)

    def store_credentials(self, call: Callable[..., tuple[int, Any]]) -> None:
        """A fake Hugging Face and GitHub token stored through the gateway API;
        the gateway checks each with the (fake) provider before sealing it."""
        tokens = {"huggingface": "hf_e2e" + secrets.token_hex(16), "github": "ghp_e2e" + secrets.token_hex(16)}
        for provider, token in tokens.items():
            path = f"/api/v1/settings/{provider}"
            # CoreDNS may take a moment to serve the rewrite after its restart.
            code, body = poll(lambda: (lambda r: r if r[0] == 200 else None)(call("PUT", path, {"token": token})), 90, 5,
                              what=f"PUT {path} to store a token")
            if not body.get("connected") or body.get("username") != f"e2e-{hub_identity(token)}":
                raise StepFailed(f"PUT {path} answered {json.dumps(body)[:300]}")
        self.credentials = tokens

    def credentials_open(self, call: Callable[..., tuple[int, Any]]) -> str:
        """Both stored tokens open: each list call reaches the fake provider
        with the very token stored (the fake names results after its hash)."""
        hf, gh = hub_identity(self.credentials["huggingface"]), hub_identity(self.credentials["github"])
        code, body = call("GET", "/api/v1/models/huggingface?search=e2e")
        if code != 200 or [m.get("id") for m in body.get("items") or []] != [f"e2e/{hf}"]:
            raise StepFailed(f"the Hugging Face token did not open: {code} {json.dumps(body)[:300]}")
        code, body = call("GET", "/api/v1/settings/github/repositories")
        if code != 200 or [r.get("full_name") for r in body.get("items") or []] != [f"e2e/{gh}"]:
            raise StepFailed(f"the GitHub token did not open: {code} {json.dumps(body)[:300]}")
        return "Hugging Face and GitHub tokens open"

    def step_transit(self) -> str:
        ns = self.s.control_namespace
        deployment = self.kube.get("deployment", "kionga-gateway", namespace=ns)
        if container_env(deployment).get("KIONGA_KEY_PROVIDER"):
            raise StepFailed("transit is already on: the credentials must be stored with the static key first")
        self.ensure_fake_hubs()
        static_pods = self.gateway_logs_contain(KEYRING_STATIC_LOG)
        with self.gateway_api() as call:
            self.store_credentials(call)
            self.credentials_open(call)
        before = deployment["spec"]["template"]
        started = time.monotonic()
        self.helm_upgrade(layers=[self.s.transit_values])
        self.helm_layers = [self.s.transit_values]
        poll(lambda: rolled_out(self.kube.get("deployment", "kionga-gateway", namespace=ns), before), self.s.timeout, 5,
             what="the gateway to roll onto transit",
             describe_last=lambda _: str(replicas(self.kube.get("deployment", "kionga-gateway", namespace=ns))))
        env = container_env(self.kube.get("deployment", "kionga-gateway", namespace=ns))
        if env.get("KIONGA_KEY_PROVIDER") != "openbao" or not env.get("OPENBAO_ADDR", "").startswith("https://"):
            raise StepFailed(f"the gateway does not use OpenBao transit: {sorted(k for k in env if 'OPENBAO' in k or 'KEY' in k)}")
        transit_pods = self.gateway_logs_contain(KEYRING_TRANSIT_LOG)
        with self.gateway_api() as call:
            opened = poll(lambda: self.credentials_open(call), 60, 5, what="the stored tokens to open after the switch")
        return (f"2 tokens stored with the static key ({static_pods} pods logged it); transit on in {time.monotonic() - started:.0f}s, "
                f"{transit_pods} pods logged {KEYRING_TRANSIT_LOG[:52]!r}; {opened}")

    def rewrap_job(self, mode: str, job_dir: str, reader: Optional[dict] = None) -> tuple[str, str]:
        """helm upgrade with credentialRewrap in mode for job_dir; waits for the
        Job to finish and returns (Job name, log). The report mode returns once
        the pod holds (reader.holdSeconds) instead."""
        values: dict = {"enabled": True, "mode": mode, "jobDir": job_dir}
        if reader:
            values["reader"] = reader
        self.helm_upgrade({"credentialRewrap": values})
        ns = self.s.control_namespace
        selector = f"kionga.dev/rewrap-mode={mode},kionga.dev/rewrap-job-dir={job_dir}"
        name = poll(lambda: [j["metadata"]["name"] for j in json.loads(self.kube.run("get", "jobs", "-l", selector, "-o", "json",
                                                                                     namespace=ns))["items"]], 60, 2,
                    what=f"the {mode} Job for {job_dir}")[0]

        def log() -> str:
            return self.kube.run("logs", f"job/{name}", "--all-containers=true", namespace=ns)

        def finished() -> Optional[str]:
            outcome = job_outcome(self.kube.get("job", name, namespace=ns))
            if outcome or mode != "report":
                return outcome
            try:
                return "Holding" if "== holding for" in log() else None
            except RuntimeError:
                return None  # the container has not started yet
        outcome = poll(finished, self.s.timeout, 3, what=f"Job {name}", describe_last=lambda _: describe(self.kube.get("job", name, namespace=ns)))
        text = log()
        if outcome == "Failed":
            raise StepFailed(f"Job {name} failed: {text[-1200:]}")
        return name, text

    def expect_rewrap(self, mode: str, job_dir: str, targets: int, status: str) -> dict:
        records = len(self.credentials)
        _, text = self.rewrap_job(mode, job_dir)
        summary = parse_rewrap_summary(text)
        counts = {status: targets} if targets else {}
        if records - targets:
            counts["current"] = records - targets
        problem = rewrap_mismatch(summary, records, targets, counts)
        if problem:
            raise StepFailed(f"{mode} {job_dir}: {problem}")
        return summary

    def step_rewrap(self) -> str:
        if not self.credentials or self.s.transit_values not in self.helm_layers:
            raise StepFailed("needs the transit step: stored credentials and transit on")
        n, ns, lines = len(self.credentials), self.s.control_namespace, []
        self.expect_rewrap("dry-run", "e2e-plan", n, "would-convert")
        lines.append(f"dry run: {n} to convert")
        self.expect_rewrap("apply", "e2e-apply", n, "converted")
        lines.append(f"apply: {n} converted")
        pod_name, text = self.rewrap_job("report", "e2e-apply", reader={"holdSeconds": 300})
        modes = ls_modes(text)
        wrong = {f: modes.get(f) for f in REWRAP_PRIVATE if modes.get(f) != "-rw-------"}
        if set(REWRAP_FILES) - set(modes) or wrong:
            raise StepFailed(f"the job folder listing is {modes}; files with ciphertext must be -rw-------: {wrong}")
        pod = poll(lambda: ready_pods(json.loads(self.kube.run("get", "pods", "-l", f"job-name={pod_name}", "-o", "json", namespace=ns))["items"]),
                   60, 2, what=f"the {pod_name} pod")[0]
        copy_root = tempfile.mkdtemp(prefix="rewrap-", dir=self.work_dir())
        try:
            folder = os.path.join(copy_root, "e2e-apply")
            self.kube.run("cp", f"{pod}:{REWRAP_MOUNT}/e2e-apply", folder, namespace=ns)
            lines.append("report: " + check_rewrap_folder(folder, n, list(self.credentials.values())))
        finally:
            shutil.rmtree(copy_root, ignore_errors=True)
        with self.gateway_api() as call:
            self.credentials_open(call)
        self.expect_rewrap("dry-run", "e2e-verify", 0, "would-convert")
        lines.append(f"second dry run: 0 to convert, {n} current")
        _, text = self.rewrap_job("restore", "e2e-apply")
        restored = parse_rewrap_restore(text)
        if restored != (n, 0):
            raise StepFailed(f"restore put back {restored[0]} rows and skipped {restored[1]}, expected {n} and 0")
        self.expect_rewrap("dry-run", "e2e-restored", n, "would-convert")
        with self.gateway_api() as call:
            self.credentials_open(call)
        lines.append(f"restore: {n} rows back to static, still open")
        self.expect_rewrap("apply", "e2e-reapply", n, "converted")
        with self.gateway_api() as call:
            self.credentials_open(call)
        self.helm_upgrade()
        poll(lambda: not json.loads(self.kube.run("get", "jobs", "-l", "kionga.dev/rewrap-mode", "-o", "json", namespace=ns))["items"], 120, 3,
             what="the rewrap Jobs to go when credentialRewrap is off")
        if not self.kube.get("persistentvolumeclaim", f"{self.s.release}-credential-rewrap", namespace=ns):
            raise StepFailed("the rewrap claim was deleted with the Jobs; it must be kept")
        lines.append("reapplied; credentialRewrap off, claim kept")
        return "; ".join(lines)

    def kv_has(self, path: str, key: str) -> bool:
        """Whether kionga/<path> holds key, read in the active OpenBao server
        with the root token on stdin (never printed)."""
        if not self.s.openbao_key_file:
            raise StepFailed("needs --openbao-key-file")
        with open(self.s.openbao_key_file) as handle:
            token = json.load(handle)["root_token"]
        pod = self.openbao_active()
        try:
            out = self.kube.run("exec", "-i", pod, "-c", "openbao", "--", "sh", "-c",
                                'IFS= read -r t; BAO_TOKEN="$t"; export BAO_TOKEN; exec bao kv get -format=json -mount=kionga "$1"', "sh", path,
                                input_text=token + "\n", namespace=self.s.openbao_namespace)
        except RuntimeError as error:
            if "No value found" in str(error):
                return False
            raise
        return key in ((json.loads(out).get("data") or {}).get("data") or {})

    def openbao_active(self) -> str:
        pods = json.loads(self.kube.run("get", "pods", "-l", "app.kubernetes.io/name=openbao,component=server,openbao-active=true", "-o", "json",
                                        namespace=self.s.openbao_namespace))["items"]
        if not pods:
            raise StepFailed("no active OpenBao server (label openbao-active=true)")
        return pods[0]["metadata"]["name"]

    def step_openbao_snapshot(self) -> str:
        path = os.path.join(self.work_dir(), f"openbao-e2e-{int(time.time())}.snap")
        try:
            started = time.monotonic()
            self.bootstrap("snapshot", "--snapshot-file", path)
            archive = check_snapshot_file(path)
            self.bootstrap("seed", "--rotate", f"{SNAPSHOT_MARKER}/MARKER=hex:16")
            if not self.kv_has(SNAPSHOT_MARKER, "MARKER"):
                raise StepFailed("the marker written after the snapshot cannot be read")
            active = self.openbao_active()
            spool = self.kube.run("exec", active, "-c", "openbao", "--", "df", "-k", "/tmp", namespace=self.s.openbao_namespace).splitlines()[-1]
            self.bootstrap("restore", "--snapshot-file", path, "--confirm-restore")
            restored_at = datetime.datetime.fromtimestamp(int(time.time()) + 1, datetime.timezone.utc)
            restored = time.monotonic() - started
            if self.kv_has(SNAPSHOT_MARKER, "MARKER"):
                raise StepFailed("the marker written after the snapshot survived the restore")
            externals: list[str] = []

            def all_synced() -> bool:
                externals.clear()
                for namespace in (self.s.control_namespace, self.s.namespace):
                    for item in self.kube.items("externalsecrets.external-secrets.io", namespace=namespace):
                        if not refreshed_since(item, restored_at):
                            externals.append(f"{namespace}/{item['metadata']['name']}: {describe(item)}")
                return not externals
            poll(all_synced, self.s.refresh_seconds * 3 + 60, 3, what="every ExternalSecret to sync after the restore",
                 describe_last=lambda _: "; ".join(externals)[:800])
            detail = f"snapshot {archive}; marker gone after restore ({restored:.0f}s); every ExternalSecret synced again"
            if self.credentials:
                # Tokens issued after the snapshot are gone: the gateway logs in again.
                with self.gateway_api() as call:
                    poll(lambda: self.credentials_open(call), 60, 5, what="the stored tokens to open after the restore")
                detail += "; tokens still open"
            return f"{detail}; server /tmp: {' '.join(spool.split()[1:4])} (1K-blocks used available)"
        finally:
            if os.path.exists(path):
                os.remove(path)


STEPS = ["application", "recovery", "scale-up", "function", "function-schedule", "agent", "model", "pipeline", "images"]
SECRET_STEPS = ["secrets", "secret-rotation", "workload-secret", "transit", "rewrap", "openbao-snapshot"]
DEPENDS = {"recovery": "application", "rewrap": "transit"}


def run_steps(runner: Runner, selected: list[str]) -> list[dict]:
    results: list[dict] = []
    passed: set[str] = set()
    for name in selected:
        started = time.monotonic()
        needs = DEPENDS.get(name)
        if needs and needs in selected and needs not in passed:
            results.append({"step": name, "status": "skipped", "seconds": 0, "detail": f"needs {needs}"})
            print(f"SKIP {name}: needs {needs}", flush=True)
            continue
        try:
            detail = getattr(runner, "step_" + name.replace("-", "_"))()
            status = "passed"
            passed.add(name)
        except Exception as error:  # noqa: BLE001 - every step reports, the run continues
            detail, status = f"{type(error).__name__}: {error}", "failed"
        seconds = round(time.monotonic() - started, 1)
        results.append({"step": name, "status": status, "seconds": seconds, "detail": detail})
        print(f"{status.upper():6} {name} ({seconds}s): {detail}", flush=True)
    return results


def summary_table(results: list[dict]) -> str:
    """A Markdown table of step results for the workflow summary."""
    lines = ["| Step | Result | Seconds | Detail |", "|---|---|---|---|"]
    for item in results:
        detail = str(item.get("detail", ""))[:200].replace("|", "/").replace("\n", " ")
        lines.append(f"| {item['step']} | {item['status']} | {item['seconds']} | {detail} |")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--summarize"]:
        with open(argv[1]) as handle:
            print(summary_table(json.load(handle)))
        return 0
    parser = argparse.ArgumentParser(description="Kionga Kubernetes e2e checks")
    parser.add_argument("--context", required=True)
    parser.add_argument("--namespace", default="kionga-workloads")
    parser.add_argument("--base-domain", required=True)
    parser.add_argument("--gateway-url", required=True)
    parser.add_argument("--ca-file")
    parser.add_argument("--agent-image", required=True)
    parser.add_argument("--local-user", default="admin")
    parser.add_argument("--local-password-file", required=True)
    parser.add_argument("--model-name", default="e2e-iris")
    parser.add_argument("--model-version", default="1")
    parser.add_argument("--scale-down-seconds", type=float, default=30)
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--steps", default=",".join(STEPS))
    parser.add_argument("--openbao-key-file", default="", help="OpenBao key file, for the secret steps")
    parser.add_argument("--refresh-seconds", type=float, default=10, help="externalSecrets.refreshInterval of the install")
    parser.add_argument("--helm-chart", default="", help="the chart the install used, for the transit and rewrap steps")
    parser.add_argument("--helm-values", action="append", default=[], help="a values file of the install (repeat, in order)")
    parser.add_argument("--helm-set-file", action="append", default=[], help="a --set-file of the install (repeat)")
    parser.add_argument("--fake-hub-image", default="", help="an image with python3 for kind/ci/fake-hubs.py (transit step)")
    parser.add_argument("--work-dir", default="", help="where the snapshot and copied job folders go (default: the temp folder)")
    parser.add_argument("--report", help="write results as JSON here")
    args = parser.parse_args(argv)
    selected = [step.strip() for step in args.steps.split(",") if step.strip()]
    unknown = set(selected) - set(STEPS) - set(SECRET_STEPS)
    if unknown:
        parser.error(f"unknown steps: {', '.join(sorted(unknown))}")
    with open(args.local_password_file) as handle:
        password = handle.read().strip()
    settings = Settings(context=args.context, namespace=args.namespace, base_domain=args.base_domain, gateway_url=args.gateway_url,
                        ca_file=args.ca_file, agent_image=args.agent_image, local_user=args.local_user, local_password=password,
                        model_name=args.model_name, model_version=args.model_version, timeout=args.timeout,
                        scale_down_seconds=args.scale_down_seconds, openbao_key_file=args.openbao_key_file,
                        refresh_seconds=args.refresh_seconds, helm_chart=args.helm_chart, helm_values=args.helm_values,
                        helm_set_files=args.helm_set_file, fake_hub_image=args.fake_hub_image, work_dir=args.work_dir)
    results = run_steps(Runner(settings, Kube(args.context, args.namespace), Http(args.ca_file)), selected)
    if args.report:
        with open(args.report, "w") as handle:
            json.dump(results, handle, indent=2)
    failed = [r["step"] for r in results if r["status"] != "passed"]
    print(f"\n{len(results) - len(failed)}/{len(results)} steps passed" + (f"; not passed: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
