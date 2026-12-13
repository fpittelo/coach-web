"""Contract tests for the live CI bearer-auth triple probe (#500, #467 AC6).

``scripts/ci_mcp_auth_triple.sh`` is the live evidence gate that runs in the
Compose Lane Validation job: it starts the qa-lane ``coach-mcp`` sidecar with an
ephemeral runner credential and probes the RUNNING endpoint three ways. These
tests pin the two properties a reviewer can check without a Docker daemon:

1. the workflow actually invokes the script, and the script keeps the AC2/C5
   hygiene contract (run-time credential, never echoed, codes-only summary);
2. the embedded python probe keeps the fail-closed 401/401/200 semantics —
   extracted verbatim and executed against a stub that enforces the same
   shared-bearer contract as ``fpittelo/coach/src/coach_mcp/auth.py``.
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
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "ci_mcp_auth_triple.sh"
WORKFLOW_PATH = PROJECT_ROOT / ".github" / "workflows" / "ci.yaml"
PROBE_URL = "http://localhost:8000/sse"
SUMMARY_TITLE = "coach-mcp bearer-auth live triple"


@pytest.fixture(scope="module")
def script() -> str:
    """Return the shipped CI probe script."""
    assert SCRIPT_PATH.is_file(), "scripts/ci_mcp_auth_triple.sh must exist"
    return SCRIPT_PATH.read_text(encoding="utf-8")


def probe_source(script_text: str) -> str:
    """Extract the embedded python probe payload from the shell script."""
    marker = "<<'PY'"
    assert marker in script_text, "the probe heredoc marker is missing"
    start = script_text.index(marker) + len(marker)
    body_start = script_text.index("\n", start) + 1
    body_end = script_text.index("\nPY\n", body_start)
    payload = script_text[body_start:body_end]
    assert PROBE_URL in payload, "the probe URL drifted; update this test"
    return payload


class TestScriptContract:
    """AC2/C3/C4: ephemeral credential, no echo, fail-closed, summary."""

    def test_script_is_executable_and_parses(self) -> None:
        """The script is executable and passes a bash syntax check."""
        assert SCRIPT_PATH.stat().st_mode & 0o111, "script must be executable"
        result = subprocess.run(
            ["/bin/bash", "-n", str(SCRIPT_PATH)],
            check=False,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr

    def test_credential_is_generated_at_run_time(self, script: str) -> None:
        """AC2: the valid credential is generated in the runner, never hardcoded."""
        assert "openssl rand -base64 48" in script
        assert 'TOKEN="$(openssl rand -base64 48' in script

    def test_placeholder_and_short_credentials_are_refused(self, script: str) -> None:
        """AC3: a placeholder or short generated value aborts before the lane starts."""
        assert "generate_with_openssl_rand_hex_32" in script
        assert '"${#TOKEN}" -lt 32' in script

    def test_credential_is_never_echoed(self, script: str) -> None:
        """AC2/C5: the only writes of the credential are the lane env and the exec."""
        shell_only = script.replace(probe_source(script), "")
        for line in shell_only.splitlines():
            stripped = line.strip()
            if "TOKEN" not in stripped or stripped.startswith("#"):
                continue
            allowed = (
                stripped.startswith("TOKEN=")
                or stripped.startswith('case "${TOKEN}" in')
                or stripped.startswith('if [[ "${#TOKEN}"')
                or stripped.startswith("printf 'COACH_MCP_AUTH_TOKEN=%s")
                or stripped.startswith("docker exec -i -e COACH_MCP_AUTH_TOKEN=")
                or stripped.startswith('"" | *generate_with_openssl_rand_hex_32*')
            )
            assert allowed, f"unexpected credential reference: {stripped}"
        assert "summary_block" in script
        summary_start = script.index("summary_block=")
        summary_end = script.index('if [[ -n "${GITHUB_STEP_SUMMARY')
        summary = script[summary_start:summary_end]
        assert "TOKEN" not in summary, "the step summary must never reference the credential"

    def test_lane_env_is_throwaway_and_never_clobbered(self, script: str) -> None:
        """A real operator env file is never overwritten; the generated one is removed."""
        assert 'LANE_ENV="${PROJECT_DIR}/.env.qa"' in script
        assert 'if [[ -e "${LANE_ENV}" ]]' in script
        assert 'rm -f "${LANE_ENV}"' in script
        assert "trap cleanup EXIT" in script
        assert "down --remove-orphans" in script

    def test_only_the_sidecar_is_started(self, script: str) -> None:
        """The probe starts coach-mcp alone (coach-web is not needed to prove auth)."""
        assert '"${COMPOSE[@]}" up -d coach-mcp' in script
        assert "up -d coach-web" not in script

    def test_probe_runs_inside_the_sidecar_network_namespace(self, script: str) -> None:
        """The sidecar publishes no host port, so the probe must exec into it."""
        assert "docker exec -i" in script
        assert "ps -q coach-mcp" in script
        assert "publishes no host port" in script.lower() or "no host port" in script.lower()

    def test_summary_is_titled_and_codes_only(self, script: str) -> None:
        """AC4: a step summary titled for the issue carries only the three codes."""
        assert f"### {SUMMARY_TITLE}" in script
        assert "GITHUB_STEP_SUMMARY" in script
        assert "| no token | `401` |" in script
        assert "| wrong token | `401` |" in script
        assert "| valid token | `200` |" in script

    def test_job_fails_closed_on_deviation(self, script: str) -> None:
        """AC3: anything other than 401/401/200 exits non-zero."""
        assert '"${missing}" != "401" || "${wrong}" != "401" || "${valid}" != "200"' in script
        assert 'verdict="FAIL"' in script
        assert 'if [[ "${verdict}" != "PASS" ]]' in script

    def test_evidence_annotation_is_title_coded_and_token_free(self, script: str) -> None:
        """AC4: the annotation carries the title, the three codes and the verdict only."""
        joined = script.replace("\\\n", " ")
        annotation = next((line for line in joined.splitlines() if "::notice title=" in line), None)
        assert annotation is not None, "a notice annotation carries the durable evidence"
        assert SUMMARY_TITLE in annotation
        assert "${missing}" in annotation and "${wrong}" in annotation and "${valid}" in annotation
        assert "${verdict}" in annotation
        assert "TOKEN" not in annotation


class TestWorkflowWiring:
    """AC1: the Compose Lane Validation job runs the live probe."""

    @pytest.fixture(scope="class")
    def job(self) -> dict[str, Any]:
        """Return the compose-validation job mapping."""
        with WORKFLOW_PATH.open(encoding="utf-8") as handle:
            workflow: dict[str, Any] = yaml.safe_load(handle)
        return dict(workflow["jobs"]["compose-validation"])

    def test_job_invokes_the_live_probe(self, job: dict[str, Any]) -> None:
        """The job has a step that runs the helper script."""
        runs = [str(step.get("run", "")) for step in job["steps"]]
        assert any("scripts/ci_mcp_auth_triple.sh" in run for run in runs), runs

    def test_probe_step_runs_after_the_drift_guard(self, job: dict[str, Any]) -> None:
        """Sidecar pin drift is caught before the (slower) live lane start."""
        names = [str(step.get("name", "")) for step in job["steps"]]
        drift = next(index for index, name in enumerate(names) if "sidecar pin drift" in name)
        probe = next(index for index, name in enumerate(names) if "triple probe" in name)
        assert drift < probe

    def test_no_other_job_references_the_probe(self) -> None:
        """The probe yields evidence in exactly one job (no duplicated cost)."""
        with WORKFLOW_PATH.open(encoding="utf-8") as handle:
            workflow: dict[str, Any] = yaml.safe_load(handle)
        owners = [
            name
            for name, job in workflow["jobs"].items()
            if any(
                "scripts/ci_mcp_auth_triple.sh" in str(step.get("run", ""))
                for step in job.get("steps", [])
            )
        ]
        assert owners == ["compose-validation"], owners


class _BearerHandler(BaseHTTPRequestHandler):
    """Stub SSE endpoint: enforces a bearer credential unless mode is open."""

    token = ""
    open_mode = False

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        """Answer 401 without a matching credential, 200 otherwise."""
        authorization = self.headers.get("Authorization", "")
        if self.open_mode or not self.token or authorization == f"Bearer {self.token}":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(401)
        self.send_header("WWW-Authenticate", "Bearer")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        """Silence the stub server."""


@pytest.fixture
def stub_server() -> Iterator[dict[str, Any]]:
    """Serve the stub SSE endpoint on a free loopback port (enforcing mode)."""
    _BearerHandler.token = "unit-test-lane-token"  # noqa: S105 - fixture value, not a secret
    _BearerHandler.open_mode = False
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


def run_probe(
    script_text: str, url: str, credential: str | None
) -> subprocess.CompletedProcess[str]:
    """Execute the extracted probe payload against *url*."""
    env = dict(os.environ)
    if credential is None:
        env.pop("COACH_MCP_AUTH_TOKEN", None)
    else:
        env["COACH_MCP_AUTH_TOKEN"] = credential
    return subprocess.run(
        [sys.executable, "-c", probe_source(script_text).replace(PROBE_URL, url)],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )


class TestProbeSemantics:
    """Fail-closed 401/401/200 semantics, executed against a live-like stub."""

    def test_valid_credential_reports_the_expected_triple(
        self, script: str, stub_server: dict[str, Any]
    ) -> None:
        """Enforcing server + valid credential → 401/401/200 and exit 0."""
        result = run_probe(script, stub_server["url"], str(stub_server["token"]))
        assert result.returncode == 0, result.stderr
        assert "missing=401 wrong=401 valid=200" in result.stdout

    def test_missing_runner_credential_is_a_config_error(
        self, script: str, stub_server: dict[str, Any]
    ) -> None:
        """No runner credential → exit 2, never a false pass."""
        result = run_probe(script, stub_server["url"], None)
        assert result.returncode == 2
        assert "missing=0 wrong=0 valid=0" in result.stdout

    def test_unauthenticated_server_fails_the_probe(
        self, script: str, stub_server: dict[str, Any]
    ) -> None:
        """A server without enforcement reports 200 for the no-token probe → fail."""
        _BearerHandler.open_mode = True
        result = run_probe(script, stub_server["url"], "unit-test-lane-token")
        assert result.returncode == 1
        assert "missing=200" in result.stdout

    def test_wrong_runner_credential_fails_the_probe(
        self, script: str, stub_server: dict[str, Any]
    ) -> None:
        """A credential that does not match the lane value fails (valid → 401)."""
        result = run_probe(script, stub_server["url"], "not-the-lane-token")
        assert result.returncode == 1
        assert "valid=401" in result.stdout

    def test_probe_target_is_the_container_local_sse_endpoint(self, script: str) -> None:
        """The probe targets the sidecar's own listener, as shipped."""
        assert f'URL = "{PROBE_URL}"' in probe_source(script)
