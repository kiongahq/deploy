"""scripts/demo-smoke.sh against a stub gateway that enforces the gateway's body rule.

The gateway answers 415 to an /api/ request body that is not declared as
application/json (platform go/internal/httpapi/csrf.go requireJSON). curl -d
sends application/x-www-form-urlencoded, so a smoke that omits the header fails
every write while its reads still pass. That is how the Pressure lane went red."""

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

GET_ROUTES = {
    "/api/v1/health": {"status": "ok"},
    "/api/v1/pipelines/runs/run-1": {"status": "succeeded", "engine_run_id": "engine-1"},
    "/api/v1/models": {"items": [{"id": "model-1", "name": "churn-classifier"}]},
    "/api/v1/tools": {"items": []},
    "/api/v1/agents/agent-1/sessions": {"items": []},
    "/api/v1/features": {"total": 2},
    "/api/v1/storage/buckets": {"buckets": ["a", "b", "c", "d"]},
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
    # No endpoint_url: the smoke then skips the 20 second serving cold start.
    "/api/v1/models/model-1/deploy": {},
    "/get-online-features": {"results": [{"values": {"plan": "pro"}}]},
}


class Gateway(BaseHTTPRequestHandler):
    seen = []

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
        body = GET_ROUTES.get(self.path.split("?")[0])
        self.reply(200, body) if body is not None else self.reply(404, {"error": "not_found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        path = self.path.split("?")[0]
        if path == "/auth/local/login":
            return self.reply(303, {}, [("Set-Cookie", "kionga_local_session=stub; Path=/; HttpOnly")])
        media = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if path.startswith("/api/") and length and media != "application/json":
            return self.reply(415, {"error": "unsupported_media_type"})
        body = POST_ROUTES.get(path)
        self.reply(201, body) if body is not None else self.reply(404, {"error": "not_found"})


def run_smoke(tmp_path):
    Gateway.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    # A docker that reports nothing running, so the realtime step skips instead
    # of touching a real engine.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text("#!/bin/sh\nexit 1\n")
    (bin_dir / "docker").chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in {"KIONGA_TOKEN", "KIONGA_SECRETS"}}
    env.update(GATEWAY=url, FEATURES=url, KIONGA_ENGINE="docker", PATH=f"{bin_dir}:{env['PATH']}")
    try:
        result = subprocess.run(["bash", str(ROOT / "scripts/demo-smoke.sh")], env=env,
                                capture_output=True, text=True, timeout=60)
    finally:
        server.shutdown()
        server.server_close()
    return result.stdout + result.stderr


def test_smoke_writes_are_sent_as_json(tmp_path):
    output = run_smoke(tmp_path)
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
