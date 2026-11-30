"""scripts/e2e-runtime.py: the parsing, polling and load accounting the live
Kubernetes lane depends on, without a cluster."""

import importlib.util
import json
import sys

import pytest
import yaml

from test_production_deploy import ROOT

spec = importlib.util.spec_from_file_location("e2e_runtime", ROOT / "scripts/e2e-runtime.py")
e2e = importlib.util.module_from_spec(spec)
sys.modules["e2e_runtime"] = e2e
spec.loader.exec_module(e2e)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def ready(status="True", **extra):
    return {"status": dict({"phase": "Ready", "conditions": [{"type": "Ready", "status": status, "reason": "R", "message": "m"}]}, **extra)}


def test_conditions_and_descriptions():
    assert e2e.is_ready(ready()) and not e2e.is_ready(ready("False")) and not e2e.is_ready(None)
    assert e2e.condition({"status": {}}) is None
    assert e2e.describe(None) == "not found"
    assert e2e.describe(ready("False")) == "phase=Ready Ready=False(R: m)"


def test_replicas_treats_missing_fields_as_zero():
    assert e2e.replicas(None) == (0, 0)
    assert e2e.replicas({"spec": {"replicas": 0}, "status": {}}) == (0, 0)
    assert e2e.replicas({"spec": {"replicas": 3}, "status": {"readyReplicas": 2}}) == (3, 2)


def test_owned_by_prefers_owner_references_then_name():
    items = [{"metadata": {"name": "e2e-web"}},
             {"metadata": {"name": "e2e-web-abc", "ownerReferences": [{"kind": "KiongaApplication", "name": "e2e-web"}]}}]
    assert e2e.owned_by(items, "KiongaApplication", "e2e-web")["metadata"]["name"] == "e2e-web-abc"
    assert e2e.owned_by(items[:1], "KiongaApplication", "e2e-web")["metadata"]["name"] == "e2e-web"
    assert e2e.owned_by(items, "KiongaFunction", "other") is None


def test_http_hosts_reads_both_keda_http_shapes():
    owner = {"ownerReferences": [{"kind": "KiongaFunction", "name": "fn"}]}
    scaled = [{"metadata": dict(owner, name="x"), "spec": {"hosts": ["fn.kionga-workloads"]}}]
    route = [{"metadata": dict(owner, name="y"), "spec": {"rules": [{"hosts": ["a"]}, {"host": "b"}]}}]
    assert e2e.http_hosts(scaled, "KiongaFunction", "fn") == ["fn.kionga-workloads"]
    assert e2e.http_hosts(route, "KiongaFunction", "fn") == ["a", "b"]
    assert e2e.http_hosts([], "KiongaFunction", "fn") == []


@pytest.mark.parametrize("url,expected", [
    ("http://iris-predictor.kionga-workloads.svc.cluster.local", ("iris-predictor", "kionga-workloads", 80)),
    ("https://iris-predictor.ns.svc:8443/v1/models/iris", ("iris-predictor", "ns", 8443)),
])
def test_service_from_url(url, expected):
    assert e2e.service_from_url(url) == expected


def test_service_from_url_rejects_external_hosts():
    with pytest.raises(ValueError):
        e2e.service_from_url("https://iris.apps.example.com")


@pytest.mark.parametrize("url,expected", [
    ("http://iris-predictor.ns.svc.cluster.local", "/v1/models/e2e-iris:predict"),
    ("http://iris-predictor.ns.svc.cluster.local/", "/v1/models/e2e-iris:predict"),
    ("http://x.ns.svc/v1/models/custom", "/v1/models/custom:predict"),
    ("http://x.ns.svc/v1/models/custom:predict", "/v1/models/custom:predict"),
])
def test_predict_path(url, expected):
    assert e2e.predict_path(url, "e2e-iris") == expected


@pytest.mark.parametrize("status,state", [("succeeded", "success"), ("Completed", "success"), ("failed", "failure"),
                                          ("cancelled", "failure"), ("running", "running"), ("queued", "running"), (None, "running")])
def test_pipeline_state(status, state):
    assert e2e.pipeline_state({"status": status}) == state


def test_poll_returns_the_first_truthy_value_and_treats_errors_as_not_yet():
    clock, values = FakeClock(), [None, RuntimeError("api down"), 0, {"ok": 1}]

    def check():
        value = values.pop(0)
        if isinstance(value, Exception):
            raise value
        return value
    assert e2e.poll(check, 60, 2, clock=clock, sleep=clock.sleep) == {"ok": 1}
    assert clock.now == 6


def test_poll_times_out_with_the_last_observation():
    clock = FakeClock()
    with pytest.raises(e2e.StepFailed, match=r"timed out after 10s waiting for scale to zero; last: \(1, 1\)"):
        e2e.poll(lambda: None, 10, 3, what="scale to zero", clock=clock, sleep=clock.sleep,
                 describe_last=lambda _: "(1, 1)")
    assert 10 <= clock.now <= 12


def test_load_counts_successes_and_groups_errors():
    result = e2e.LoadResult()
    for outcome in ["200", "200", "503", "TimeoutError", "503"]:
        result.record(outcome)
    assert (result.sent, result.ok, result.errors) == (5, 2, {"503": 2, "TimeoutError": 1})
    assert result.success_rate == 0.4
    assert e2e.LoadResult().success_rate == 0.0


def test_drive_load_stops_at_the_deadline():
    ticks = {"n": 0}

    def clock():
        ticks["n"] += 1
        return ticks["n"] / 1000

    def request():
        if ticks["n"] % 7 == 0:
            raise TimeoutError()
        return "200"
    result = e2e.drive_load(request, 2, 0.05, clock=clock)
    assert result.sent > 0 and result.sent == result.ok + sum(result.errors.values())


def test_manifests_are_valid_against_the_crd_schemas():
    settings = e2e.Settings(context="c", namespace="kionga-workloads", base_domain="apps.127.0.0.1.sslip.io", gateway_url="https://g",
                            ca_file=None, agent_image="a@sha256:" + "a" * 64, local_user="admin", local_password="p",
                            model_name="e2e-iris", model_version="1")
    crds = {}
    for path in (ROOT / "config/crd").glob("*.yaml"):
        for doc in yaml.safe_load_all(path.read_text()):
            if doc:
                crds[doc["spec"]["names"]["kind"]] = doc["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]
    for manifest in (e2e.application_manifest(settings), e2e.function_manifest(settings)):
        schema = crds[manifest["kind"]]
        assert set(manifest["spec"]) <= set(schema["properties"]), manifest["kind"]
        assert manifest["spec"]["scaling"]["metric"] in schema["properties"]["scaling"]["properties"]["metric"]["enum"]
    assert e2e.function_manifest(settings)["spec"]["replicas"]["min"] == 0
    assert "@sha256:" in e2e.WEB_IMAGE and "@sha256:" in e2e.BUSYBOX


class FakeRunner:
    def __init__(self, fail=()):
        self.fail, self.ran = fail, []

    def __getattr__(self, name):
        step = name.removeprefix("step_").replace("_", "-")

        def run():
            self.ran.append(step)
            if step in self.fail:
                raise e2e.StepFailed(f"{step} broke")
            return f"{step} ok"
        return run


def test_run_steps_continues_after_a_failure_and_skips_dependents():
    runner = FakeRunner(fail={"application", "model"})
    results = e2e.run_steps(runner, e2e.STEPS)
    status = {r["step"]: r["status"] for r in results}
    assert status == {"application": "failed", "recovery": "skipped", "scale-up": "skipped", "function": "passed",
                      "agent": "passed", "model": "failed", "pipeline": "passed"}
    assert "recovery" not in runner.ran
    assert json.dumps(results)


def test_cli_rejects_unknown_steps(tmp_path):
    password = tmp_path / "pw"
    password.write_text("x")
    with pytest.raises(SystemExit):
        e2e.main(["--context", "c", "--base-domain", "d", "--gateway-url", "g", "--agent-image", "a", "--local-password-file", str(password),
                  "--steps", "application,teleport"])


def test_workflow_builds_from_source_and_never_pushes_to_a_public_registry():
    workflow = (ROOT / ".github/workflows/kubernetes-e2e.yml").read_text()
    setup = (ROOT / "scripts/kind-ci-up.sh").read_text()
    assert "docker login" not in workflow + setup and "ghcr.io" not in workflow
    assert "REGISTRY=localhost:5001" in setup
    pushes = [line for line in setup.splitlines() if line.strip().startswith("docker push")]
    assert pushes and all("\"$REGISTRY/" in line for line in pushes)
    refs = dict(line.split("=", 1) for line in (ROOT / "kind/ci/refs.env").read_text().splitlines() if line and not line.startswith("#"))
    assert set(refs) == {"PLATFORM_REF", "GATEWAY_REF", "AGENT_RUNTIME_REF", "SDK_PYTHON_REF", "TRACE_PROXY_REF"}
    assert all(" " not in value for value in refs.values()) and refs["PLATFORM_REF"]
    parsed = yaml.safe_load(workflow)
    inputs = parsed[True]["workflow_dispatch"]["inputs"]
    assert {"platform_ref", "gateway_ref", "agent_runtime_ref", "sdk_python_ref", "trace_proxy_ref", "steps"} <= set(inputs)
    assert parsed["permissions"] == {"contents": "read"}
    assert set(e2e.STEPS) == set(inputs["steps"]["default"].split(","))


def test_summary_table_escapes_pipes_and_newlines(tmp_path, capsys):
    results = [{"step": "model", "status": "failed", "seconds": 1.5, "detail": "a|b\nc"}]
    table = e2e.summary_table(results)
    assert table.splitlines()[2] == "| model | failed | 1.5 | a/b c |"
    report = tmp_path / "r.json"
    report.write_text(json.dumps(results))
    assert e2e.main(["--summarize", str(report)]) == 0
    assert "| model | failed |" in capsys.readouterr().out


SAVED = {"model_id": "m-1", "name": "e2e-iris", "version": "1", "source": "input_example",
         "payload": {"inputs": e2e.IRIS_INPUT_EXAMPLE}}


@pytest.mark.parametrize("code,body,reason", [
    (200, dict(SAVED, source="signature", payload={"inputs": [[0.0, 0.0, 0.0, 0.0]]}), "source is 'signature'"),
    (200, dict(SAVED, payload={"inputs": [[1.0, 2.0, 3.0, 4.0]]}), "is not the logged input example"),
    (200, dict(SAVED, payload={"dataframe_split": {"columns": ["a"], "data": [[1]]}}), "is not the logged input example"),
    (404, {"error": "input_example_unavailable"}, "returned 404"),
    (409, {"error": "not_configured"}, "returned 409"),
    (200, ["not", "an", "object"], "returned 200"),
])
def test_input_example_problem_names_why_the_sample_is_not_the_model_s_own(code, body, reason):
    assert reason in e2e.input_example_problem(code, body, e2e.IRIS_INPUT_EXAMPLE)


def test_input_example_problem_accepts_the_saved_example():
    assert e2e.input_example_problem(200, SAVED, e2e.IRIS_INPUT_EXAMPLE) == ""
    # One sample row per class, in the order the e2e model predicts them.
    assert len(e2e.IRIS_INPUT_EXAMPLE) == len(e2e.IRIS_INPUT_EXAMPLE_CLASSES) == 3


def model_runner():
    settings = e2e.Settings(context="c", namespace="kionga-workloads", base_domain="d", gateway_url="https://g", ca_file=None,
                            agent_image="a", local_user="admin", local_password="p", model_name="e2e-iris", model_version="1")
    return e2e.Runner(settings, kube=None, http_client=None)


def test_model_input_example_registers_the_version_and_reads_its_sample():
    calls = []

    def call(method, path, payload=None):
        calls.append((method, path, payload))
        if path == "/api/v1/projects":
            return 201, {"id": "prj-1"}
        if path == "/api/v1/models":
            return 201, {"id": "mdl-1"}
        return 200, SAVED
    assert model_runner().model_input_example(call) == e2e.IRIS_INPUT_EXAMPLE
    assert [c[:2] for c in calls] == [("POST", "/api/v1/projects"), ("POST", "/api/v1/models"),
                                     ("GET", "/api/v1/models/mdl-1/input-example")]
    assert calls[1][2] == {"project_id": "prj-1", "name": "e2e-iris", "version": "1", "artifact_uri": "models:/e2e-iris/1"}


def test_model_input_example_fails_on_a_signature_skeleton():
    def call(method, path, payload=None):
        if path == "/api/v1/projects":
            return 201, {"id": "prj-1"}
        if path == "/api/v1/models":
            return 201, {"id": "mdl-1"}
        return 200, dict(SAVED, source="signature")
    with pytest.raises(e2e.StepFailed, match="not the saved input example"):
        model_runner().model_input_example(call)


def test_model_input_example_fails_when_registration_is_refused():
    def call(method, path, payload=None):
        return (201, {"id": "prj-1"}) if path == "/api/v1/projects" else (403, {"error": "access_denied"})
    with pytest.raises(e2e.StepFailed, match="POST /api/v1/models returned 403"):
        model_runner().model_input_example(call)


class ModelKube:
    def __init__(self):
        self.applied = []

    def apply(self, manifest):
        self.applied.append(manifest)

    def get(self, kind, name, namespace=None):
        return dict(ready(), status=dict(ready()["status"], storageURI="s3://kionga-models/m",
                                         url="http://e2e-iris-predictor.kionga-workloads.svc.cluster.local"))

    def port_forward(self, target, port, namespace=None):
        from contextlib import nullcontext
        return nullcontext(18080)


def model_step(monkeypatch, sample_answer):
    """step_model with a fake cluster, gateway and predictor; sample_answer is
    the predictor's (status, body) for the input example rows."""
    runner = model_runner()
    runner.kube = ModelKube()
    posted = []

    class FakeHttp:
        def __init__(self, ca_file):
            pass

        def request(self, method, url, body=None, timeout=30):
            posted.append(body)
            if body == {"instances": e2e.IRIS_SAMPLE}:
                return 200, json.dumps({"predictions": [0, 2]})
            return sample_answer

    monkeypatch.setattr(e2e, "Http", FakeHttp)
    from contextlib import contextmanager

    @contextmanager
    def gateway_api():
        yield lambda method, path, payload=None: {"/api/v1/projects": (201, {"id": "prj-1"}),
                                                  "/api/v1/models": (201, {"id": "mdl-1"})}.get(path, (200, SAVED))
    runner.gateway_api = gateway_api
    return runner, posted


def test_model_step_scores_the_gateway_sample_on_the_deployment(monkeypatch):
    runner, posted = model_step(monkeypatch, (200, json.dumps({"predictions": e2e.IRIS_INPUT_EXAMPLE_CLASSES})))
    assert "scored [0, 1, 2]" in runner.step_model()
    assert posted == [{"instances": e2e.IRIS_SAMPLE}, {"instances": e2e.IRIS_INPUT_EXAMPLE}]


@pytest.mark.parametrize("answer", [(200, "<html>not json</html>"), (200, json.dumps({"predictions": [0, 0, 0]})),
                                    (500, json.dumps({"error": "boom"})), (200, json.dumps(["no", "object"]))])
def test_model_step_fails_when_the_sample_does_not_score(monkeypatch, answer):
    runner, _ = model_step(monkeypatch, answer)
    with pytest.raises(e2e.StepFailed, match="did not score"):
        runner.step_model()
