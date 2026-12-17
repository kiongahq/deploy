"""scripts/demo-smoke.sh against a stub gateway that enforces the gateway's body rule.

The gateway answers 415 to an /api/ request body that is not declared as
application/json (platform go/internal/httpapi/csrf.go requireJSON). curl -d
sends application/x-www-form-urlencoded, so a smoke that omits the header fails
every write while its reads still pass. That is how the Pressure lane went red."""

import json
import os
import re
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

GET_ROUTES = {
    "/api/v1/health": {"status": "ok"},
    "/api/health": True,
    "/health": "OK",
    "/healthz": {"status": "ok"},
    "/api/v1/pipelines/runs/run-1": {
        "status": "succeeded", "engine_run_id": "engine-1", "project_id": "project-1", "id": "run-1",
        "name": "training-pipeline", "steps": [{"name": name, "status": "succeeded"}
                                             for name in ["validate-data", "train-model", "evaluate", "register-model"]]},
    "/api/v1/logs": {"items": [
        {"run_id": "run-1", "project_id": "project-1", "node": "train-model", "source": "runner",
         "message": "Fitted LogisticRegression"},
        {"run_id": "run-1", "project_id": "project-1", "node": "register-model", "source": "runner",
         "message": "Registered churn-classifier version=2 model_id=model-1"}]},
    "/api/v1/models": {"items": [{"id": "old", "name": "churn-classifier", "project_id": "other"}]},
    "/api/v1/tools": {"items": []},
    "/api/v1/features": {"total": 2},
    "/api/v1/storage/buckets": {"buckets": [{"name": name} for name in ("kionga-models", "b", "c", "d")]},
    "/api/v1/storage/objects": {"objects": ["customer_profile/part-0"]},
    "/api/v1/prompts": {"configured": True},
    "/api/v1/functions": {"configured": True},
}
POST_ROUTES = {
    "/api/v1/projects": {"id": "project-1"},
    "/api/v1/pipelines/submit": {"id": "run-1"},
    "/api/v1/tools": {"id": "tool-1"},
    "/api/v1/agents": {"id": "agent-1"},
    "/api/v1/agents/agent-1/invoke": {"reply": "Invoices are issued monthly."},
    "/api/v1/models/model-1/deploy": {"endpoint_url": "http://serving.invalid/churn",
                                         "deployment_status": "serving", "id": "model-1"},
    "/api/v1/models/model-1/predict": {"predictions": [0]},
    "/get-online-features": {"results": [{"values": {"plan": "pro"}}]},
}


REGISTERED = {"id": "model-1", "name": "churn-classifier", "project_id": "project-1", "version": "2",
              "gate_status": "passed", "metrics": {"accuracy": 0.98}, "artifact_uri": "models:/m-1"}


class Gateway(BaseHTTPRequestHandler):
    seen = []
    sessions = []
    bodies = []

    def log_message(self, *args):
        pass

    def reply(self, status, body, headers=()):
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)
        Gateway.seen.append((self.command, self.path.split("?")[0], status, self.headers.get("Content-Type")))

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/v1/agents/agent-1/sessions":
            return self.reply(200, {"items": [{"id": sid, "turns": 1} for sid in Gateway.sessions]})
        if path in ("/api/health", "/health", "/healthz") and ("Authorization" in self.headers or "Cookie" in self.headers):
            return self.reply(403, {})
        body = GET_ROUTES.get(path)
        if path == "/api/v1/models" and any(p == "/api/v1/pipelines/submit" for p, _ in Gateway.bodies):
            body = {"items": body["items"] + [REGISTERED]}
        self.reply(200, body) if body is not None else self.reply(404, {"error": "not_found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        path = self.path.split("?")[0]
        if path == "/auth/local/login":
            return self.reply(303, {}, [("Set-Cookie", "kionga_local_session=stub; Path=/; HttpOnly")])
        if path.startswith("/api/") and not json_declared(self.headers.get("Content-Type"), length):
            return self.reply(415, {"error": "unsupported_media_type"})
        if path.startswith("/api/") and raw:
            try:
                Gateway.bodies.append((path, json.loads(raw)))
            except ValueError:
                return self.reply(400, {"error": "invalid_request"})
        if path == "/api/v1/agents/agent-1/invoke":
            Gateway.sessions.append(json.loads(raw)["session_id"])
        body = POST_ROUTES.get(path)
        self.reply(201, body) if body is not None else self.reply(404, {"error": "not_found"})


# Go unicode.IsSpace: Latin-1 spaces plus the Unicode White_Space characters.
GO_SPACE = set("\t\n\v\f\r \x85\xa0\u1680\u2028\u2029\u202f\u205f\u3000") | {chr(c) for c in range(0x2000, 0x200B)}


def lstrip_go(v):
    i = 0
    while i < len(v) and v[i] in GO_SPACE:
        i += 1
    return v[i:]


def strip_go(v):
    v = lstrip_go(v)
    j = len(v)
    while j and v[j - 1] in GO_SPACE:
        j -= 1
    return v[:j]


TSPECIALS = set('()<>@,;:\\"/[]?=')


def token_end(v):
    """Length of the RFC 1521 token at the start of v (Go mime.consumeToken)."""
    for i, ch in enumerate(v):
        if not (0x20 < ord(ch) < 0x7F) or ch in TSPECIALS:
            return i
    return len(v)


def consume_value(v):
    """Go mime.consumeValue: a token, or a quoted string with backslash escapes
    of tspecials. Returns (value, rest); ("", v) when nothing was consumed."""
    if not v or v[0] != '"':
        n = token_end(v)
        return v[:n], v[n:]
    out, i = [], 1
    while i < len(v):
        ch = v[i]
        if ch == '"':
            return "".join(out), v[i + 1:]
        if ch == "\\" and i + 1 < len(v) and v[i + 1] in TSPECIALS:
            out.append(v[i + 1])
            i += 2
            continue
        if ch in "\r\n":
            return "", v
        out.append(ch)
        i += 1
    return "", v


def consume_param(v):
    """Go mime.consumeMediaParam: returns (key, value, rest), key "" on no parameter."""
    rest = lstrip_go(v)
    if not rest.startswith(";"):
        return "", "", v
    rest = lstrip_go(rest[1:])
    n = token_end(rest)
    key, rest = rest[:n].lower(), rest[n:]
    if not key:
        return "", "", v
    rest = lstrip_go(rest)
    if not rest.startswith("="):
        return "", "", v
    rest = lstrip_go(rest[1:])
    value, after = consume_value(rest)
    if value == "" and after == rest:
        return "", "", v
    return key, value, after


def json_declared(value, length):
    """The gateway's requireJSON (platform go/internal/httpapi/csrf.go): no
    Content-Type and no body passes; otherwise the header must parse with Go's
    mime.ParseMediaType rules (ported above, without RFC 2231 continuations,
    which the smoke never sends) to the type application/json. A non-JSON type
    is refused even when the body is empty."""
    if not value and length == 0:
        return True
    value = value or ""
    base, _, _ = value.partition(";")
    media = strip_go(base).lower()
    n = token_end(media)
    if n == 0 or (media[n:] and not (media[n:].startswith("/") and token_end(media[n + 1:]) == len(media[n + 1:]) > 0)):
        return False
    v, seen = value[value.index(";"):] if ";" in value else "", {}
    while True:
        v = lstrip_go(v)
        if not v:
            break
        key, val, rest = consume_param(v)
        if not key:
            if strip_go(rest) == ";":  # Go ignores one trailing semicolon
                break
            return False
        if seen.setdefault(key, val) != val:  # Go allows a repeat only with the same value
            return False
        v = rest
    return media == "application/json"


def run_smoke(tmp_path, *args, **extra_env):
    Gateway.seen = []
    Gateway.bodies = []
    Gateway.sessions = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    # A docker that reports nothing running, so the realtime step skips instead
    # of touching a real engine, and a sleep that returns at once, so the serving
    # cold-start and session waits cost nothing.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    for name in ("docker", "sleep"):
        (bin_dir / name).write_text("#!/bin/sh\nexit %d\n" % (1 if name == "docker" else 0))
        (bin_dir / name).chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in {"KIONGA_TOKEN", "KIONGA_SECRETS"}}
    env.update(GATEWAY=url, FEATURES=url, KIONGA_ENGINE="docker", PATH=f"{bin_dir}:{env['PATH']}")
    port = str(server.server_address[1])
    env.update(PREFECT_PORT=port, MLFLOW_PORT=port, SERVING_MANAGER_PORT=port)
    env.update(extra_env)
    try:
        result = subprocess.run(["bash", str(ROOT / "scripts/demo-smoke.sh"), *args], env=env,
                                capture_output=True, text=True, timeout=60)
    finally:
        server.shutdown()
        server.server_close()
    return result.returncode, result.stdout + result.stderr


def test_smoke_writes_are_sent_as_json(tmp_path):
    code, output = run_smoke(tmp_path)
    rejected = [entry for entry in Gateway.seen if entry[2] == 415]
    assert rejected == [], f"gateway refused non-JSON bodies: {rejected}\n{output}"
    for line in ("project created (project-1)", "run submitted (run-1)", "tool registered (feature_store_lookup)",
                 "tool registered (kb_search)", "agent deployed (agent-1)"):
        assert line in output, output
    writes = [entry for entry in Gateway.seen if entry[0] == "POST" and entry[1].startswith("/api/")]
    assert {entry[1] for entry in writes} >= {"/api/v1/projects", "/api/v1/pipelines/submit", "/api/v1/tools",
                                             "/api/v1/agents", "/api/v1/agents/agent-1/invoke",
                                             "/api/v1/models/model-1/deploy"}
    assert all(entry[3] == "application/json" for entry in writes), writes
    assert "0 failed" in output and code == 0, output


def test_an_llm_backend_with_json_characters_still_sends_valid_json(tmp_path):
    backend = 'mock"\\x'
    code, output = run_smoke(tmp_path, KIONGA_LLM_BACKEND=backend)
    assert [entry for entry in Gateway.seen if entry[2] == 400] == [], output
    agents = [body for path, body in Gateway.bodies if path == "/api/v1/agents"]
    assert agents and agents[0]["llm_backend"] == backend, output
    assert code == 0, output


@pytest.mark.parametrize(("value", "length", "accepted"), [
    (None, 0, True),
    ("application/json", 2, True),
    ("Application/JSON; charset=utf-8", 2, True),
    ('application/json; charset="utf-8"', 2, True),
    ("application/x-www-form-urlencoded", 2, False),
    ("application/x-www-form-urlencoded", 0, False),
    (None, 2, False),
    ("application/json; charset", 2, False),
    ("application/json;;=x", 2, False),
    ("application", 2, False),
    ("application/json;", 2, True),
    ("application/json;;", 2, False),
    ('application/json; charset="ut\\"f-8"', 2, True),
    ('application/json; charset="utf-8', 2, False),
    ("application/json; charset=utf-8; charset=ascii", 2, False),
    ("application/json/x", 2, False),
    ("application/json; charset=utf-8; charset=utf-8", 2, True),
    ("application/json;\x1ccharset=utf-8", 2, False),
    ("application/json;\u3000charset=utf-8", 2, True),
])
def test_the_stub_applies_the_gateways_json_rule(value, length, accepted):
    assert json_declared(value, length) is accepted

def test_preflight_never_submits_or_deploys(tmp_path):
    code, output = run_smoke(tmp_path, "--preflight", KIONGA_TOKEN="stub")
    assert code == 0 and "storage-proxy" in output, output
    assert all(entry[0] == "GET" for entry in Gateway.seen)


def test_first_model_requires_this_runs_evidence_and_prediction(tmp_path):
    code, output = run_smoke(tmp_path, "--first-model")
    assert code == 0 and "live prediction for model-1: 0" in output, output
    assert "accuracy=0.98" in output and "engine-1" in output
    assert not any(path.startswith("/api/v1/agents") for path, _ in Gateway.bodies)


@pytest.mark.parametrize(("path", "body", "hint"), [
    ("storage/buckets", None, "STORAGE_PROXY_URL"),
    ("storage/buckets", {"buckets": []}, "objectstore-init"),
    ("models", {"items": [{"name": "churn-classifier", "endpoint_url": "http://existing"}]}, "isolated"),
    ("pipelines/runs/run-1", {"engine_run_id": ""}, "Missing Prefect"),
    ("pipelines/runs/run-1", {"status": "failed"}, "failed steps"),
    ("pipelines/runs/run-1", {"project_id": "unrelated"}, "submission"),
    ("pipelines/runs/run-1", {"steps": []}, "validation"),
    ("logs", {"items": []}, "train-model"),
    ("logs", {"items": [GET_ROUTES["/api/v1/logs"]["items"][0]]}, "register-model"),
    ("logs", {"items": [dict(entry, run_id="old") for entry in GET_ROUTES["/api/v1/logs"]["items"]]}, "train-model"),
])
def test_preconditions_block_deployment(tmp_path, monkeypatch, path, body, hint):
    key = "/api/v1/" + path
    if body is not None:
        body = {**GET_ROUTES[key], **body}
    monkeypatch.setitem(GET_ROUTES, key, body)
    code, output = run_smoke(tmp_path, "--first-model")
    assert code and hint in output, output
    assert not any(p.endswith("/deploy") for p, _ in Gateway.bodies)
    if path in ("storage/buckets", "models"):
        assert not Gateway.bodies


@pytest.mark.parametrize("property,value", [("project_id", "other"), ("gate_status", "failed"),
                                             ("artifact_uri", "models:/churn-classifier/latest"), ("metrics", {})])
def test_stale_or_unusable_registry_entries_fail_before_deploy(tmp_path, monkeypatch, property, value):
    monkeypatch.setitem(REGISTERED, property, value)
    code, output = run_smoke(tmp_path, "--first-model")
    assert code and not any(p.endswith("/deploy") for p, _ in Gateway.bodies), output


@pytest.mark.parametrize("value", [[], [True], [1, 0], "predictions", [2]])
def test_prediction_requires_one_real_binary_result(tmp_path, monkeypatch, value):
    monkeypatch.setitem(POST_ROUTES["/api/v1/models/model-1/predict"], "predictions", value)
    code, output = run_smoke(tmp_path, "--first-model")
    assert code and "binary classification" in output, output


def test_legacy_smoke_explicitly_distinguishes_step_events(tmp_path, monkeypatch):
    monkeypatch.setitem(GET_ROUTES, "/api/v1/logs", {"items": [
        {"run_id": "run-1", "project_id": "project-1", "node": "train-model", "source": "platform",
         "message": "train-model → succeeded", "context": {"status": "succeeded"}}]})
    code, output = run_smoke(tmp_path, REQUIRE_RUNNER_LOGS="0")
    assert code == 0 and "Legacy runner" in output, output
    code, output = run_smoke(tmp_path / "strict", REQUIRE_RUNNER_LOGS="1")
    assert code and "No train-model runner output" in output, output


def test_failed_deployment_never_predicts(tmp_path, monkeypatch):
    monkeypatch.setitem(POST_ROUTES["/api/v1/models/model-1/deploy"], "deployment_status", "failed")
    code, output = run_smoke(tmp_path, "--first-model")
    assert code and "live serving endpoint" in output, output
    assert not any(p.endswith("/predict") for p, _ in Gateway.bodies)
