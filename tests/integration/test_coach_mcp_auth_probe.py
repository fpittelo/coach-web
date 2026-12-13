"""Executable evidence for the auth-aware ``coach-mcp`` health probe (#467 C2/C5).

AC6 asks for qa-lane triple evidence — missing token → ``401``, wrong token →
``401``, valid token → authenticated success — without printing the token. The
live lane-level run now happens in CI (Compose Lane Validation,
``scripts/ci_mcp_auth_triple.sh``, issue #500); this test stays the fast
stub-level pin of the shipped healthcheck command: it runs the EXACT
healthcheck command shipped in ``compose.yaml``
against a stub HTTP server that enforces the same shared-bearer contract as
``fpittelo/coach/src/coach_mcp/auth.py`` (constant-time compare, ``401`` +
``WWW-Authenticate: Bearer`` otherwise).

The probe must therefore:
  * exit 0 when the token matches AND the unauthenticated probe is refused,
  * exit non-zero when the token is wrong (the authenticated leg answers 401),
  * exit non-zero when the token is missing while the server enforces one,
  * exit 0 on the dev lane (no token configured, server unauthenticated).
"""

import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BASE_COMPOSE = PROJECT_ROOT / "compose.yaml"
HEALTHCHECK_URL = "http://localhost:8000/sse"


def healthcheck_script() -> str:
    """Return the ``coach-mcp`` healthcheck python payload from compose.yaml."""
    with BASE_COMPOSE.open(encoding="utf-8") as handle:
        compose: dict[str, Any] = yaml.safe_load(handle)
    test = compose["services"]["coach-mcp"]["healthcheck"]["test"]
    assert test[:2] == ["CMD", "python"], test
    return str(test[-1])


class _BearerHandler(BaseHTTPRequestHandler):
    """Minimal SSE endpoint enforcing the shared bearer token (401 otherwise)."""

    token = ""
    unauthorized_hits = 0

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        """Answer 200 for a matching Bearer credential, 401 otherwise."""
        authorization = self.headers.get("Authorization", "")
        if self.token and authorization != f"Bearer {self.token}":
            type(self).unauthorized_hits += 1
            self.send_response(401)
            self.send_header("WWW-Authenticate", "Bearer")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        """Silence the stub server (never log request headers)."""


@pytest.fixture
def stub_server() -> Iterator[dict[str, Any]]:
    """Serve the stub SSE endpoint on a free loopback port."""
    _BearerHandler.token = "unit-test-probe-token"  # noqa: S105 - fixture value, not a secret
    _BearerHandler.unauthorized_hits = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _BearerHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = int(server.server_address[1])
        yield {"url": f"http://127.0.0.1:{port}/sse", "token": _BearerHandler.token}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def run_probe(url: str, token: str) -> subprocess.CompletedProcess[str]:
    """Run the shipped healthcheck payload against the stub server."""
    script = healthcheck_script()
    assert HEALTHCHECK_URL in script, "the healthcheck URL drifted; update this test"
    env = dict(os.environ)
    env["COACH_MCP_AUTH_TOKEN"] = token
    return subprocess.run(
        [sys.executable, "-c", script.replace(HEALTHCHECK_URL, url)],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )


class TestAuthAwareProbe:
    """The probe pins both the authenticated-success and the 401 paths (C2)."""

    def test_valid_token_is_healthy(self, stub_server: dict[str, Any]) -> None:
        """Valid token → authenticated 200 AND the unauthenticated probe is 401."""
        result = run_probe(stub_server["url"], str(stub_server["token"]))
        assert result.returncode == 0, result.stderr
        assert _BearerHandler.unauthorized_hits >= 1

    def test_wrong_token_is_unhealthy(self, stub_server: dict[str, Any]) -> None:
        """Wrong token → the authenticated leg answers 401 → probe exits non-zero."""
        result = run_probe(stub_server["url"], "wrong-token")
        assert result.returncode == 1

    def test_missing_token_is_unhealthy_on_an_enforcing_server(
        self, stub_server: dict[str, Any]
    ) -> None:
        """Missing token → unauthenticated 401 → probe exits non-zero (fail closed)."""
        result = run_probe(stub_server["url"], "")
        assert result.returncode == 1

    def test_empty_token_passes_on_a_dev_mode_server(self) -> None:
        """Dev mode (server has no token) → the unauthenticated probe answers 200."""
        _BearerHandler.token = ""
        server = ThreadingHTTPServer(("127.0.0.1", 0), _BearerHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = int(server.server_address[1])
            result = run_probe(f"http://127.0.0.1:{port}/sse", "")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        assert result.returncode == 0, result.stderr
