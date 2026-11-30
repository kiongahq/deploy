#!/usr/bin/env python3
"""Stand-in for huggingface.co and api.github.com in the kind e2e lane only.

The gateway checks an account token with the provider before it stores it, and
uses the stored token on later calls. In the lane, CoreDNS sends both names to
this server (scripts/e2e-runtime.py, transit step) and the gateway trusts its
certificate through trustedCA. It answers only the calls the lane makes, and
names the account after the first 16 hex characters of sha256(token), so the
lane can tell from a gateway response that the token it stored came back intact
after the credential key moved to OpenBao transit and after rewrapping. It
never logs, stores or echoes a token.

Usage: fake-hubs.py [--port 8443] [--cert FILE --key FILE]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import ssl
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import urlsplit

HOSTS = ("huggingface.co", "api.github.com")


def identity(token: str) -> str:
    """The account name the fake gives a token: never the token itself."""
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def answer(host: str, path: str, authorization: str) -> tuple[int, Any]:
    """(status, JSON body) for one GET request."""
    if host not in HOSTS:
        return 404, {"error": "unknown host"}
    if not authorization.startswith("Bearer ") or not authorization[len("Bearer "):].strip():
        return 401, {"error": "missing token"}
    who = identity(authorization[len("Bearer "):].strip())
    if host == "huggingface.co":
        if path == "/api/whoami-v2":
            return 200, {"name": f"e2e-{who}", "type": "user"}
        if path == "/api/models":
            return 200, [{"id": f"e2e/{who}", "sha": "0" * 40, "pipeline_tag": "text-classification",
                          "library_name": "transformers", "downloads": 1, "likes": 0, "private": True, "tags": ["e2e"]}]
    if host == "api.github.com":
        if path == "/user":
            return 200, {"login": f"e2e-{who}"}
        if path == "/user/repos":
            return 200, [{"id": 1, "name": who, "full_name": f"e2e/{who}", "html_url": f"https://github.com/e2e/{who}",
                          "default_branch": "main", "private": True, "archived": False}]
    return 404, {"error": "not found"}


class Handler(BaseHTTPRequestHandler):
    server_version = "kionga-e2e-fake-hubs"

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        status, body = answer(host, urlsplit(self.path).path, self.headers.get("Authorization") or "")
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server API
        # Method, host, path and status only: no query, no headers.
        sys.stderr.write(f"{self.command} {(self.headers.get('Host') or '-')}{urlsplit(self.path).path} {args[1] if len(args) > 1 else ''}\n")


def serve(port: int, cert: Optional[str], key: Optional[str]) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("", port), Handler)
    if cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    return server


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--cert")
    parser.add_argument("--key")
    args = parser.parse_args(argv)
    if bool(args.cert) != bool(args.key):
        parser.error("--cert and --key go together")
    server = serve(args.port, args.cert, args.key)
    print(f"fake hubs for {', '.join(HOSTS)} on :{args.port}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
