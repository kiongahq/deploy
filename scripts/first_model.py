"""Verify a fresh Compose training run. stdout is the project ID for demo-smoke.sh."""

import http.client
import json
import os
import re
import sys
import time
import uuid
from urllib.parse import urlsplit

MODEL = "churn-classifier"
STEPS = ("validate-data", "train-model", "evaluate", "register-model")
SAMPLE = {"inputs": [[0.1, -1.2, 0.5, 2.0, 0.3, -0.7, 1.1, 0.0, -0.4, 0.9, -1.5, 0.2]]}


class Failure(Exception):
    pass


def report(message):
    print(f"  ✓ {message}", file=sys.stderr, flush=True)


def require(condition, hint):
    if not condition:
        raise Failure(hint)


def request(base, path, data=None, *, auth=False, timeout=10):
    # Never follow a redirect or send the gateway credential to a service.
    url = urlsplit(base)
    connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    require(url.scheme in ("http", "https") and url.hostname and not url.username, "Invalid service URL")
    headers = {"Content-Type": "application/json"}
    if auth:
        key, value = os.environ["GATEWAY_AUTH"].split(": ", 1)
        headers[key] = value
    client = connection(url.hostname, url.port, timeout=timeout)
    try:
        client.request("POST" if data is not None else "GET", url.path.rstrip("/") + path,
                       json.dumps(data) if data is not None else None, headers)
        response = client.getresponse()
        require(200 <= response.status < 300, f"{path} returned HTTP {response.status}")
        return response.read()
    except (OSError, http.client.HTTPException) as exc:
        raise Failure(f"{path} failed ({type(exc).__name__})") from exc
    finally:
        client.close()


def api(path, hint, data=None, timeout=10):
    try:
        result = json.loads(request(os.environ["GATEWAY"], "/api/v1/" + path, data, auth=True, timeout=timeout))
        require(isinstance(result, dict), f"expected a JSON object from {path}")
        return result
    except (ValueError, Failure) as exc:
        raise Failure(f"{exc}. {hint}") from exc


def preflight():
    require(api("health", "Check the Compose gateway port.").get("status") == "ok", "Gateway unhealthy")
    storage = api("storage/buckets", "Check storage access, STORAGE_PROXY_URL, storage-proxy, objectstore and objectstore-init.")
    require(any(item.get("name") == "kionga-models" for item in storage.get("buckets") or []),
            "Cannot see kionga-models. Check storage access and objectstore-init.")
    report("gateway healthy, kionga-models visible through storage-proxy")
    for name, port, path in (("Prefect", "PREFECT_PORT", "/api/health"),
                             ("MLflow", "MLFLOW_PORT", "/health"),
                             ("serving-manager", "SERVING_MANAGER_PORT", "/healthz")):
        base = "http://127.0.0.1:" + os.environ[port]
        try:
            request(base, path)
        except (ValueError, Failure) as exc:
            raise Failure(f"{name} at {base}: {exc}. Check make local-status and {port}.") from exc
        report(f"{name} reachable at {base}")


def models():
    items = api("models", "Check registry permissions.")["items"]
    require(items is None or isinstance(items, list), "Invalid model registry response")
    candidates = [m for m in items or [] if m["name"] == MODEL]
    # The Compose manager keys deployments by model name, across projects.
    require(not any(m.get("endpoint_url") or m.get("deployment_status") in ("serving", "pending", "deploying")
                    for m in candidates), f"A {MODEL} endpoint already exists. Use a fresh isolated Compose stack.")
    return candidates


def identifier(item):
    value = item["id"]
    require(re.fullmatch(r"[A-Za-z0-9_-]+", value), "Invalid gateway resource ID")
    return value


def train(project):
    run = identifier(api("pipelines/submit", "Check pipeline access, Prefect and pipeline-runner.",
                         {"project_id": project, "name": "training-pipeline"}))
    report(f"run submitted ({run})")
    deadline = time.monotonic() + 180
    while True:
        result = api(f"pipelines/runs/{run}", f"Inspect run {run} in Pipelines.")
        require(result["project_id"] == project and result["id"] == run and result["name"] == "training-pipeline",
                "Run does not match this project's submission")
        status = result["status"]
        if status == "succeeded":
            break
        failed = [s["name"] for s in result.get("steps") or [] if s["status"] == "failed"]
        require(status not in ("failed", "cancelled") and time.monotonic() < deadline,
                f"Run {run} {status}, failed steps {failed}. Inspect pipeline-runner, Prefect and MLflow logs.")
        time.sleep(3)
    require(result.get("engine_run_id"), "Missing Prefect engine run ID. Check PREFECT_API_URL.")
    require({s["name"]: s["status"] for s in result["steps"]} == dict.fromkeys(STEPS, "succeeded"),
            "Expected successful validation, training, evaluation and registration steps.")
    report(f"Prefect {result['engine_run_id']} completed {', '.join(STEPS)}")
    return run


def verify_logs(run, project, model_id, strict):
    logs = api(f"logs?run_id={run}", "Check logs:Read access.").get("items") or []
    scoped = [e for e in logs if e.get("run_id") == run and e.get("project_id") == project and e.get("message", "").strip()]
    runner = [e for e in scoped if e["source"] == "runner"]
    if not runner and not strict:
        require(any(e["source"] == "platform" and e["node"] == "train-model"
                    and e.get("context", {}).get("status") == "succeeded" for e in scoped),
                "No train-model success log for this run. Check logs:Read access and the gateway log store.")
        print("  ! Legacy runner: only train-model transition verified. Rebuild pipeline-runner for training output.",
              file=sys.stderr)
        return
    require(any(e["node"] == "train-model" for e in runner),
            "No train-model runner output for this run. Check logs:Read access and rebuild pipeline-runner.")
    require(any(e["node"] == "register-model" and f"model_id={model_id}" in e["message"].split() for e in runner),
            "No register-model runner log linking this run to the model ID.")
    report(f"runner training output and registration for {run} match {model_id}")


def serve(project, run, strict):
    registered = [m for m in models() if m["project_id"] == project]
    require(len(registered) == 1, f"Expected one new {MODEL} in project {project}. Check pipeline-runner registration.")
    model = registered[0]
    model_id = identifier(model)
    require(model.get("artifact_uri") and model["artifact_uri"] != f"models:/{MODEL}/latest" and model.get("version"),
            "Missing versioned MLflow artifact. Check MLFLOW_TRACKING_URI.")
    accuracy = model.get("metrics", {}).get("accuracy")
    require(model.get("gate_status") == "passed" and type(accuracy) in (int, float) and 0.8 <= accuracy <= 1,
            "Model missing a passing accuracy metric or quality gate.")
    report(f"model registered ({model_id}) version={model['version']} accuracy={accuracy}")
    verify_logs(run, project, model_id, strict)
    path = f"models/{model_id}"
    deployed = api(path + "/deploy", "Inspect serving-manager logs, model reader credentials and the engine socket.",
                   {"canary_weight": 0}, timeout=110)
    endpoint = urlsplit(deployed.get("endpoint_url", ""))
    require(deployed["id"] == model_id and deployed["deployment_status"] == "serving"
            and endpoint.scheme in ("http", "https") and endpoint.hostname, "Expected a live serving endpoint.")
    report(f"live endpoint ({endpoint.hostname})")
    prediction = api(path + "/predict", "Check the MLflow scoring server and input signature.", SAMPLE)
    values = prediction.get("predictions")
    require(isinstance(values, list) and len(values) == 1 and type(values[0]) is int and values[0] in (0, 1),
            "Expected exactly one binary classification in predictions.")
    report(f"live prediction for {model_id}: {values[0]}")


def main(mode):
    preflight()
    models()
    if mode == "--preflight":
        return
    project = identifier(api("projects", "Check project creation access.",
                             {"name": f"smoke-{uuid.uuid4().hex[:12]}", "template": "tabular-classification"}))
    report(f"project created ({project})")
    run = train(project)
    serve(project, run, mode == "--first-model" or os.getenv("REQUIRE_RUNNER_LOGS") == "1")
    print(project)


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Failure as exc:
        sys.exit(f"First model check failed: {exc}")
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        sys.exit(f"First model check failed: unexpected API response or configuration ({type(exc).__name__}).")
