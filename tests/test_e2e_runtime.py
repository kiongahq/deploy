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
    for manifest in (e2e.application_manifest(settings), e2e.load_app_manifest(settings), e2e.function_manifest(settings),
                     e2e.scheduled_function_manifest(settings)):
        schema = crds[manifest["kind"]]
        assert set(manifest["spec"]) <= set(schema["properties"]), manifest["kind"]
        assert manifest["spec"]["scaling"]["metric"] in schema["properties"]["scaling"]["properties"]["metric"]["enum"]
    assert e2e.function_manifest(settings)["spec"]["replicas"]["min"] == 0
    assert "@sha256:" in e2e.WEB_IMAGE and "@sha256:" in e2e.BUSYBOX and "@sha256:" in e2e.LOAD_IMAGE and "@sha256:" in e2e.HTTP_ECHO
    scheduled = e2e.scheduled_function_manifest(settings)["spec"]
    assert scheduled["schedules"] == [{"cron": "* * * * *"}] and scheduled["replicas"]["min"] == 0
    assert len(e2e.schedule_cronjob_name(settings.scheduled_function)) <= 52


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
    assert status == {"application": "failed", "recovery": "skipped", "scale-up": "passed", "function": "passed",
                      "function-schedule": "passed", "agent": "passed", "model": "failed", "pipeline": "passed", "images": "passed"}
    assert "recovery" not in runner.ran
    assert json.dumps(results)


def lane_settings():
    return e2e.Settings(context="c", namespace="kionga-workloads", base_domain="apps.127.0.0.1.sslip.io", gateway_url="https://g",
                        ca_file=None, agent_image="a", local_user="admin", local_password="p", model_name="m", model_version="1", timeout=1)


@pytest.mark.parametrize("build,result", [
    ({"status": "pending"}, None),
    ({"status": "running"}, None),
    ({"status": "succeeded", "image": "r:5000/e2e/x@sha256:" + "a" * 64}, "r:5000/e2e/x@sha256:" + "a" * 64),
])
def test_built_image_waits_for_a_digest(build, result):
    assert e2e.built_image(build) == result


@pytest.mark.parametrize("build,words", [
    ({"status": "failed", "message": "the build failed; its log shows the step that failed"}, "its log shows"),
    ({"status": "cancelled", "message": "the build was cancelled"}, "cancelled"),
    ({"status": "succeeded", "image": "r:5000/e2e/x:latest"}, "x:latest"),
])
def test_built_image_never_accepts_a_build_without_a_digest(build, words):
    with pytest.raises(e2e.StepFailed, match=words):
        e2e.built_image(build)


class BuildPods:
    """kubectl for the images step: what the container of the slow build does."""
    context = "c"

    def __init__(self, gateway, before=("waiting", "running"), after=("running", None), refusal="source.git must not have a query (?)", refuses="?"):
        self.gateway, self.before, self.after = gateway, list(before), list(after)
        self.refusal, self.refuses, self.addresses = refusal, refuses, []

    def get(self, kind, name, namespace=None):
        assert (kind, name) == ("kiongaimagebuild", "b2")
        return {"status": {"jobName": "b2-job"}}

    def run(self, *args, input_text=None, **_):
        if args == ("create", "--dry-run=server", "-f", "-"):
            manifest = json.loads(input_text)
            assert manifest["kind"] == "KiongaImageBuild"
            self.addresses.append(manifest["spec"]["source"]["git"])
            if self.refusal and self.refuses in self.addresses[-1]:
                raise RuntimeError(f"create: {self.refusal}")
            return ""
        assert args == ("get", "pods", "-l", "job-name=b2-job", "-o", "json")
        states = self.after if any(path.endswith("/cancel") for _, path, _ in self.gateway.calls) else self.before
        state = states.pop(0) if len(states) > 1 else states[0]
        return json.dumps({"items": [{"metadata": {"name": "b2-pod"}, "status": {"containerStatuses": [{"state": {state: {}}}]}}] if state else []})


def run_images_step(gateway, **pods):
    kube = BuildPods(gateway, **pods)
    detail = e2e.Runner(lane_settings(), kube, BuiltPage())._images(gateway)
    assert ["?" in address for address in kube.addresses] == [False, True]
    return detail


@pytest.mark.parametrize("cluster, error, words", [
    ({"refusal": ""}, e2e.StepFailed, "accepts a KiongaImageBuild with a query"),
    ({"refusal": "the server is down"}, RuntimeError, "the server is down"),
    ({"refuses": "https"}, RuntimeError, "must not have a query"),
])
def test_images_step_needs_a_cluster_that_refuses_only_git_queries(cluster, error, words):
    gateway = ImagesGateway()
    with pytest.raises(error, match=words):
        run_images_step(gateway, **cluster)
    assert not gateway.calls, "nothing is built before the check"


class ImagesGateway:
    """The gateway routes the images step uses."""

    def __init__(self, build_status="succeeded", delete=(409, {"error": "image_in_use"}), slow=("pending", "running"), after_cancel="cancelled"):
        self.build_status, self.delete, self.calls = build_status, delete, []
        self.slow, self.after_cancel = list(slow), after_cancel
        self.image = "kind-registry:5000/e2e/kionga-workloads.images.p.e2e-built@sha256:" + "c" * 64

    def __call__(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if (method, path) == ("DELETE", "/api/v1/images/i1"):
            return self.delete
        if path == "/api/v1/images" and payload["name"].endswith("-slow"):
            return 201, {"id": "i2"}
        if path == "/api/v1/images/i2/builds/b2":
            return 200, {"id": "b2", "status": self.slow.pop(0) if len(self.slow) > 1 else self.slow[0], "message": "why it ended"}
        if path == "/api/v1/images/i2/builds/b2/cancel":
            assert self.slow == ["running"], "cancelled before it ran"
            self.slow = [self.after_cancel]
            return 202, {"id": "b2", "status": "running"}
        return {
            "/api/v1/images/i2": (204, {}),
            "/api/v1/images/i2/builds": (202, {"id": "b2", "status": "pending"}),
            "/api/v1/projects": (201, {"id": "prj-1"}),
            "/api/v1/images": (201, {"id": "i1"}),
            "/api/v1/images/i1/builds": (202, {"id": "b1", "status": "pending"}),
            "/api/v1/images/i1/builds/b1": (200, {"id": "b1", "status": self.build_status, "image": self.image, "message": "why it ended"}),
            "/api/v1/images/i1/builds/b1/logs?tail=40": (200, {"lines": "step 3 broke"}),
            "/api/v1/applications": (201, {}),
            "/api/v1/pipelines/definitions": (201, {"id": "d1"}),
            "/api/v1/pipelines/submit": (202, {"id": "r1"}),
            "/api/v1/pipelines/runs/r1": (200, {"status": "succeeded"}),
        }[path]


class BuiltPage:
    def request(self, method, url, **_):
        assert url == "https://e2e-built-web.apps.127.0.0.1.sslip.io/"
        return 200, e2e.IMAGE_GREETING


def test_images_step_runs_the_built_digest_as_application_and_pipeline_step():
    gateway = ImagesGateway()
    detail = run_images_step(gateway)
    assert gateway.image in detail
    assert [path for method, path, _ in gateway.calls if method == "DELETE"] == ["/api/v1/images/i1", "/api/v1/images/i2"]
    assert gateway.slow == ["cancelled"]
    sent = {path: payload for method, path, payload in reversed(gateway.calls) if method == "POST"}
    assert sent["/api/v1/images"]["inline_dockerfile"].startswith(f"FROM {e2e.BUSYBOX}\n") and "source" not in sent["/api/v1/images"]
    assert "\nUSER 65534\n" in sent["/api/v1/images"]["inline_dockerfile"], "restricted pods need a numeric user"
    assert sent["/api/v1/images"]["build_args"] == [{"name": "GREETING", "value": e2e.IMAGE_GREETING}]
    assert sent["/api/v1/applications"]["image"] == gateway.image
    assert [job["image"] for job in sent["/api/v1/pipelines/definitions"]["jobs"]] == [gateway.image]


def test_images_step_reports_a_failed_build_with_its_log():
    with pytest.raises(e2e.StepFailed, match="why it ended[\\s\\S]*step 3 broke"):
        run_images_step(ImagesGateway(build_status="failed"))


def test_images_step_fails_when_an_image_in_use_can_be_deleted():
    with pytest.raises(e2e.StepFailed, match="returned 204"):
        run_images_step(ImagesGateway(delete=(204, {})))


@pytest.mark.parametrize("change,words", [
    ({"after_cancel": "succeeded"}, "is succeeded, not cancelled: why it ended"),
    ({"slow": ("failed",)}, "is failed, not running: why it ended"),
])
def test_images_step_fails_when_a_running_build_is_not_cancelled(change, words):
    with pytest.raises(e2e.StepFailed, match=words):
        run_images_step(ImagesGateway(**change))


@pytest.mark.parametrize("pods,words", [
    ({"before": ("waiting",)}, "waiting for the container of .*/b2 to run"),
    ({"after": ("running",)}, "waiting for the container of .*/b2 to stop"),
])
def test_images_step_fails_when_the_cancelled_build_never_ran_or_goes_on(pods, words):
    gateway = ImagesGateway()
    with pytest.raises(e2e.StepFailed, match=words):
        run_images_step(gateway, **pods)
    assert ("DELETE", "/api/v1/images/i2", None) not in gateway.calls
    assert any(path.endswith("/cancel") for _, path, _ in gateway.calls) == ("after" in pods)


def test_lane_registry_is_reachable_by_builds_and_nodes_and_holds_no_real_credential():
    values = yaml.safe_load((ROOT / "kind/ci/values.yaml").read_text())["applications"]
    setup = (ROOT / "scripts/kind-ci-up.sh").read_text()
    host = values["registry"]["url"].split("/")[0]
    assert host == "kind-registry:5000" and values["registry"]["insecure"] is True
    assert values["build"]["extraEgress"] == [{"to": [{"ipBlock": {"cidr": "172.16.0.0/12"}}], "ports": [{"port": 5000}]}]
    assert 'for name in "$REGISTRY" "$REGISTRY_NAME:5000"; do' in setup, "nodes pull built images by the name builds push to"
    assert f"create secret docker-registry {values['registry']['pushSecretName']}" in setup


def test_workflow_lets_rootless_builds_create_user_namespaces():
    steps = yaml.safe_load((ROOT / ".github/workflows/kubernetes-e2e.yml").read_text())["jobs"]["e2e"]["steps"]
    names = [step.get("name") for step in steps]
    index = next(i for i, step in enumerate(steps) if "apparmor_restrict_unprivileged_userns=0" in step.get("run", ""))
    assert index < names.index("Build, install prerequisites and the chart")
    run = next(step for step in steps if step.get("name") == "Run the e2e steps")
    assert set(run["env"]["STEPS"].split("'")[1].split(",")) == set(e2e.STEPS)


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


def test_drive_load_stops_when_told_and_reports_its_rate():
    stop = e2e.threading.Event()
    calls = {"n": 0}

    def request():
        calls["n"] += 1
        if calls["n"] >= 20:
            stop.set()
        return "200"
    result = e2e.drive_load(request, 3, 3600, stop=stop)
    assert stop.is_set() and 20 <= result.sent <= 22 and result.seconds < 60
    assert result.summary().startswith(f"{result.sent}/{result.sent} requests OK in ")


KEDA_HPA = {"metadata": {"name": "keda-hpa-e2e-load-so", "ownerReferences": [{"kind": "ScaledObject", "name": "e2e-load-so"}]},
            "spec": {"metrics": [{"type": "External", "external": {"target": {"type": "AverageValue", "averageValue": "1"}}}]},
            "status": {"currentReplicas": 1, "desiredReplicas": 4,
                       "currentMetrics": [{"type": "External", "external": {"current": {"averageValue": "52"}}}],
                       "conditions": [{"type": "ScalingLimited", "status": "True", "reason": "TooManyReplicas", "message": "capped"}]}}


def test_hpa_metric_and_summary_read_the_keda_external_metric():
    assert e2e.hpa_metric(KEDA_HPA) == "52/1"
    assert e2e.hpa_metric({"metadata": {"name": "h"}, "status": {}}) == "?"
    assert e2e.hpa_metric(None) == "no HPA"
    line = e2e.hpa_summary(KEDA_HPA)
    assert "current=1 desired=4" in line and "metric=52/1" in line and "ScalingLimited=True(TooManyReplicas: capped)" in line


def test_events_for_keeps_the_newest_about_the_named_objects():
    items = [{"involvedObject": {"kind": "Pod", "name": "a"}, "lastTimestamp": "2026-01-01T00:00:0%dZ" % i, "type": "Normal",
              "reason": f"R{i}", "message": "m"} for i in (3, 1, 2)]
    items.append({"involvedObject": {"kind": "Pod", "name": "other"}, "lastTimestamp": "2026-01-01T00:00:09Z", "reason": "X"})
    lines = e2e.events_for(items, {"a"}, limit=2)
    assert [line.split()[3] for line in lines] == ["R2:", "R3:"]


def test_load_app_holds_each_request_on_a_non_root_port_matching_the_spec():
    settings = e2e.Settings(context="c", namespace="ns", base_domain="d", gateway_url="g", ca_file=None, agent_image="a",
                            local_user="u", local_password="p", model_name="m", model_version="1")
    spec = e2e.load_app_manifest(settings)["spec"]
    assert spec["image"] == e2e.LOAD_IMAGE and spec["runAsUser"] > 0
    assert {"name": "WHOAMI_PORT_NUMBER", "value": str(spec["port"])} in spec["env"]
    assert spec["scaling"] == e2e.application_manifest(settings)["spec"]["scaling"]
    assert spec["replicas"]["max"] > spec["replicas"]["min"] == 1


def event(kind, name, reason):
    return {"involvedObject": {"kind": kind, "name": name}, "type": "Warning", "reason": reason, "message": "m"}


class ScaleKube:
    """The objects step_scale_up reads, with generated names that differ from
    the application's, and the Deployment's desired replicas rising to
    `scale_to` on the `scale_after`th read (never when 0)."""

    def __init__(self, scale_after=0, scale_to=4):
        self.reads, self.scale_after, self.scale_to, self.applied = 0, scale_after, scale_to, []

    def apply(self, manifest):
        self.applied.append(manifest)

    def get(self, kind, name, namespace=None):
        return ready()

    def items(self, kind, namespace=None):
        if kind == "deployments":
            self.reads += 1
            desired = self.scale_to if self.scale_after and self.reads >= self.scale_after else 1
            return [{"metadata": {"name": "e2e-load", "ownerReferences": [{"kind": "KiongaApplication", "name": "e2e-load"}]},
                     "spec": {"replicas": desired, "selector": {"matchLabels": {"app": "e2e-load"}}}, "status": {"readyReplicas": 1}}]
        return {
            "httpscaledobjects.http.keda.sh": [{"metadata": {"name": "e2e-load-httpso", "ownerReferences": [{"kind": "KiongaApplication", "name": "e2e-load"}]},
                                                "status": {"conditions": [{"type": "Ready", "status": "True", "reason": "Reconciled"}]}}],
            "scaledobjects.keda.sh": [{"metadata": {"name": "e2e-load-so", "ownerReferences": [{"kind": "HTTPScaledObject", "name": "e2e-load-httpso"}]},
                                       "status": {"conditions": [{"type": "Active", "status": "False", "reason": "ScalerNotActive"}]}}],
            "horizontalpodautoscalers": [KEDA_HPA],
            "replicasets": [{"metadata": {"name": "e2e-load-7d9", "ownerReferences": [{"kind": "Deployment", "name": "e2e-load"}]}},
                            {"metadata": {"name": "e2e-load-other-1", "ownerReferences": [{"kind": "Deployment", "name": "e2e-load-other"}]}}],
            "events": [event("HorizontalPodAutoscaler", "keda-hpa-e2e-load-so", "FailedGetExternalMetric"),
                       event("ScaledObject", "e2e-load-so", "KEDAScalerFailed"), event("ReplicaSet", "e2e-load-7d9", "SuccessfulCreate"),
                       event("Pod", "e2e-load-7d9-x", "Pulled"), event("Pod", "e2e-load-other-1-y", "Unrelated")],
        }[kind]

    def run(self, *args, namespace=None):
        if args[:2] == ("get", "pods") and "json" in args:
            return json.dumps({"items": [{"metadata": {"name": "e2e-load-7d9-x"}, "status": {"phase": "Running"}, "spec": {"nodeName": "w1"}}]})
        return "keda-add-ons-http-interceptor-1   1/1   Running"


class RecordingHttp:
    """Answers 200, holding a request for its ?wait= duration unless `ignore_wait`."""

    def __init__(self, ignore_wait=False):
        self.urls, self.ignore_wait = [], ignore_wait

    def request(self, method, url, timeout=30, **_):
        self.urls.append(url)
        wait = e2e.urllib.parse.parse_qs(e2e.urllib.parse.urlsplit(url).query).get("wait")
        e2e.time.sleep(int(wait[0].removesuffix("ms")) / 1000 if wait and not self.ignore_wait else 0.001)
        return 200, "Hostname: e2e-load"


def scale_runner(kube, monkeypatch, http=None):
    settings = e2e.Settings(context="c", namespace="kionga-workloads", base_domain="apps.example", gateway_url="g", ca_file=None,
                            agent_image="a", local_user="u", local_password="p", model_name="m", model_version="1")
    real_poll = e2e.poll

    def fast_poll(check, timeout, interval=3.0, **kwargs):
        clock = FakeClock()
        return real_poll(check, timeout, interval, clock=clock, sleep=lambda s: (clock.sleep(s), e2e.time.sleep(0.01)), **kwargs)
    monkeypatch.setattr(e2e, "poll", fast_poll)
    monkeypatch.setattr(e2e, "LOAD_HOLD_SECONDS", 0.02)
    return e2e.Runner(settings, kube, http or RecordingHttp())


def test_scale_up_loads_its_own_slow_application_and_stops_once_scaled(monkeypatch):
    kube = ScaleKube(scale_after=3)
    runner = scale_runner(kube, monkeypatch)
    started = e2e.time.monotonic()
    detail = runner.step_scale_up()
    assert e2e.time.monotonic() - started < 30, "the load stops once the replica count rises"
    assert kube.applied == [e2e.load_app_manifest(runner.s)]
    assert detail.startswith("replicas 1 -> 4 after ") and "requests OK" in detail
    load = [url for url in runner.http.urls if "?" in url]
    assert len(load) > 1 and set(load) == {"https://e2e-load.apps.example/?wait=20ms"}


def test_scale_up_refuses_an_upstream_that_does_not_hold_requests(monkeypatch):
    runner = scale_runner(ScaleKube(scale_after=1), monkeypatch, RecordingHttp(ignore_wait=True))
    with pytest.raises(e2e.StepFailed, match=r"answered in 0\.\d+s, sooner than the 0\.02s hold"):
        runner.step_scale_up()
    assert sum("?" in url for url in runner.http.urls) == 1, "no load is sent"


def test_scale_up_failure_reports_load_timeline_and_scaler_state(monkeypatch):
    runner = scale_runner(ScaleKube(scale_after=0), monkeypatch)
    monkeypatch.setattr(e2e, "LOAD_SECONDS", 1)
    with pytest.raises(e2e.StepFailed) as failed:
        runner.step_scale_up()
    message = str(failed.value)
    assert "waiting for more than 1 replicas under load" in message
    assert "\nload: " in message and "requests OK in" in message
    assert "timeline: 0s desired=1 ready=1 metric=52/1" in message
    assert "ScaledObject: phase=? Active=False(ScalerNotActive: )" in message
    assert "HPA: keda-hpa-e2e-load-so: current=1 desired=4" in message
    assert "Pods: e2e-load-7d9-x Running on w1" in message
    for reason in ("FailedGetExternalMetric", "KEDAScalerFailed", "SuccessfulCreate", "Pulled"):
        assert reason in message
    assert "Unrelated" not in message


def test_little_law_keeps_the_in_flight_count_far_above_the_scaling_threshold():
    """The numbers the scale-up step depends on: LOAD_CLIENTS clients each
    holding a request for LOAD_HOLD_SECONDS, against up to 0.5 s of client
    overhead per request, keep at least LOAD_CLIENTS x hold / (hold + 0.5) in
    flight. The HPA adds a replica only above target x 1.1 per replica; require
    5x that at the maximum replica count so any single scaler read scales."""
    hold = e2e.LOAD_HOLD_SECONDS
    in_flight = e2e.LOAD_CLIENTS * hold / (hold + 0.5)
    spec = e2e.load_app_manifest(e2e.Settings(context="c", namespace="n", base_domain="d", gateway_url="g", ca_file=None, agent_image="a",
                                              local_user="u", local_password="p", model_name="m", model_version="1"))["spec"]
    assert in_flight >= 5 * spec["scaling"]["target"] * 1.1 * spec["replicas"]["max"]


def test_finished_jobs_reads_only_the_cronjobs_own_jobs():
    def job(name, owner, created, **status):
        return {"metadata": {"name": name, "creationTimestamp": created,
                             "ownerReferences": [{"kind": "CronJob", "name": owner}]}, "status": status}
    jobs = [job("fn-cron-0-2", "fn-cron-0", "2026-11-30T10:02:00Z", succeeded=1),
            job("fn-cron-0-1", "fn-cron-0", "2026-11-30T10:01:00Z", failed=1),
            job("fn-cron-0-3", "fn-cron-0", "2026-11-30T10:03:00Z", active=1),
            job("fn-cron-0-4", "fn-cron-0", "2026-11-30T10:04:00Z", conditions=[{"type": "Failed", "status": "True"}]),
            job("other-1", "other-cron-0", "2026-11-30T10:00:00Z", succeeded=1)]
    assert e2e.finished_jobs(jobs, "fn-cron-0") == (["fn-cron-0-2"], ["fn-cron-0-1", "fn-cron-0-4"])
    assert e2e.finished_jobs([], "fn-cron-0") == ([], [])
