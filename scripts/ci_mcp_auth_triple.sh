#!/usr/bin/env bash
# Live coach-mcp bearer-auth triple probe for the CI Compose Lane Validation job.
#
# Issue #500 (MADR-0034 F1, AC6 live evidence for #467): prove against a RUNNING
# lane — not a stub — that the internal MCP endpoint enforces the shared bearer
# token: no token -> 401, wrong token -> 401, valid token -> success (200).
#
# Why the qa lane and why exec: the sidecar publishes no host port by design
# (ADR-007 / MADR-0033), so the probe runs INSIDE the pod network namespace via
# `docker exec`. Why CI: the Cloud Run sidecar is instance-local (no exec into a
# managed instance), and the PO workstation is no longer a dependency (PO
# decision 2026-12-13, Option B).
#
# Token handling (AC2/C5): the valid token is generated HERE, at run time
# (`openssl rand -base64 48`), written to a throwaway lane env file at mode 600
# for compose interpolation, and handed to the probe as an exec-scoped
# environment variable. It is never written to the repository, never echoed to
# the log and never part of the step summary — only the three HTTP status codes
# and the pass/fail verdict are printed.
#
# Fail-closed (AC3): any deviation from 401/401/200 — including an unhealthy
# sidecar, a missing container, or a probe that cannot run — exits non-zero.
#
# Evidence (AC4): when GITHUB_STEP_SUMMARY is set, a `coach-mcp bearer-auth live
# triple` table is appended; otherwise the same three codes are logged.
#
# Local use: `bash scripts/ci_mcp_auth_triple.sh` (requires Docker; tears the
# lane project down on exit and removes the generated env file).

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROJECT="coach-web-qa"
LANE_ENV="${PROJECT_DIR}/.env.qa"
WAIT_SECONDS=180
COMPOSE=(
    docker compose
    -p "${PROJECT}"
    -f "${PROJECT_DIR}/compose.yaml"
    -f "${PROJECT_DIR}/compose.qa.yml"
    --env-file "${LANE_ENV}"
)

log() {
    printf '[mcp-auth-triple] %s\n' "$*"
}

fail() {
    printf '[mcp-auth-triple] FAIL: %s\n' "$*" >&2
}

# The generated lane file must never clobber a real operator env file.
if [[ -e "${LANE_ENV}" ]]; then
    fail "${LANE_ENV} already exists — refusing to overwrite a real lane env file."
    fail "This script owns a throwaway lane env file; run it from a clean checkout."
    exit 1
fi

# Ephemeral credential (AC2): fresh per run, never committed, never printed.
TOKEN="$(openssl rand -base64 48 | tr -d '\n')"
case "${TOKEN}" in
    "" | *generate_with_openssl_rand_hex_32* | *your_*)
        fail "generated credential is empty or a known placeholder — aborting."
        exit 1
        ;;
esac
if [[ "${#TOKEN}" -lt 32 ]]; then
    fail "generated credential is shorter than 32 characters — aborting."
    exit 1
fi

umask 077
printf 'COACH_MCP_AUTH_TOKEN=%s\n' "${TOKEN}" > "${LANE_ENV}"

cleanup() {
    "${COMPOSE[@]}" down --remove-orphans >/dev/null 2>&1 || true
    rm -f "${LANE_ENV}"
}
trap cleanup EXIT

log "Starting the qa lane coach-mcp sidecar with an ephemeral bearer token..."
# Only the sidecar is started: coach-web is not needed to prove the endpoint
# enforcement, and skipping it keeps the pull/startup cost minimal.
if ! "${COMPOSE[@]}" up -d coach-mcp; then
    fail "coach-mcp failed to start"
    "${COMPOSE[@]}" ps -a || true
    exit 1
fi

log "Waiting for coach-mcp to report healthy (auth-aware healthcheck, C2)..."
deadline=$((SECONDS + WAIT_SECONDS))
health=""
while :; do
    health="$(
        "${COMPOSE[@]}" ps -a --format json coach-mcp 2>/dev/null \
            | python3 -c '
import json
import sys

raw = sys.stdin.read().strip()
entries = []
if raw:
    try:
        parsed = json.loads(raw)
        entries = parsed if isinstance(parsed, list) else [parsed]
    except json.JSONDecodeError:
        entries = [json.loads(line) for line in raw.splitlines() if line.strip()]
print(entries[0].get("Health", "") if entries else "")
' 2>/dev/null || true
    )"
    if [[ "${health}" == "healthy" ]]; then
        break
    fi
    if [[ "${SECONDS}" -ge "${deadline}" ]]; then
        fail "coach-mcp did not become healthy within ${WAIT_SECONDS}s (health: ${health:-unknown})"
        "${COMPOSE[@]}" ps -a || true
        "${COMPOSE[@]}" logs --tail 30 coach-mcp || true
        exit 1
    fi
    sleep 3
done
log "coach-mcp is healthy (this already proves the authenticated-200 AND the unauthenticated-401 healthcheck paths)."

container_id="$("${COMPOSE[@]}" ps -q coach-mcp)"
if [[ -z "${container_id}" ]]; then
    fail "could not resolve the running coach-mcp container id"
    exit 1
fi

# The probe runs inside the sidecar's network namespace and reads its target
# from the container itself; the VALID credential is the runner-generated value
# handed over as an exec-scoped environment variable, so a 200 proves the lane
# env interpolation really delivered this exact token to the container.
log "Probing the live endpoint: no token / wrong token / valid token..."
set +e
probe_output="$(
    docker exec -i -e COACH_MCP_AUTH_TOKEN="${TOKEN}" "${container_id}" python - <<'PY' 2>&1
import os
import sys
import urllib.error
import urllib.request

URL = "http://localhost:8000/sse"
runner_token = os.environ.get("COACH_MCP_AUTH_TOKEN", "")
if not runner_token:
    print("missing=0 wrong=0 valid=0")
    print("probe configuration error: no runner credential in the exec environment", file=sys.stderr)
    sys.exit(2)


def status(authorization: str) -> int:
    """Return the HTTP status for GET /sse with an optional Authorization header."""
    headers = {"Authorization": authorization} if authorization else {}
    request = urllib.request.Request(URL, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return int(response.status)
    except urllib.error.HTTPError as error:
        return int(error.code)
    except Exception:
        return 0


missing = status("")
wrong = status("Bearer definitely-not-the-lane-token")
valid = status("Bearer " + runner_token)

print("missing={0} wrong={1} valid={2}".format(missing, wrong, valid))
sys.exit(0 if (missing, wrong, valid) == (401, 401, 200) else 1)
PY
)"
probe_status=$?
set -e

# Parse the machine-readable line (defaults to 0/0/0 when the probe died early).
codes="$(
    printf '%s\n' "${probe_output}" \
        | grep -E '^missing=[0-9]+ wrong=[0-9]+ valid=[0-9]+$' \
        | tail -n 1 || true
)"
codes="${codes:-missing=0 wrong=0 valid=0}"
missing="${codes#missing=}"
missing="${missing%% *}"
wrong="${codes#*wrong=}"
wrong="${wrong%% *}"
valid="${codes#*valid=}"
valid="${valid%% *}"

log "Observed status codes: no token=${missing} wrong token=${wrong} valid token=${valid}"

verdict="PASS"
if [[ "${probe_status}" -ne 0 || "${missing}" != "401" || "${wrong}" != "401" || "${valid}" != "200" ]]; then
    verdict="FAIL"
    fail "expected 401/401/200, observed ${missing}/${wrong}/${valid} (probe exit ${probe_status})"
    printf '%s\n' "${probe_output}" | tail -n 20 >&2 || true
fi

mark() {
    if [[ "$1" == "$2" ]]; then printf 'pass'; else printf 'FAIL'; fi
}

summary_block="$(
    printf '### coach-mcp bearer-auth live triple\n\n'
    printf '| Probe | Expected | Observed | Result |\n'
    printf '| :--- | :--- | :--- | :--- |\n'
    printf '| no token | `401` | `%s` | %s |\n' "${missing}" "$(mark "${missing}" 401)"
    printf '| wrong token | `401` | `%s` | %s |\n' "${wrong}" "$(mark "${wrong}" 401)"
    printf '| valid token | `200` | `%s` | %s |\n' "${valid}" "$(mark "${valid}" 200)"
    printf '\n'
    printf 'Overall: **%s** — lane `qa`, ephemeral runner credential, commit `%s` (issue #500, #467 AC6).\n' \
        "${verdict}" "${GITHUB_SHA:-local}"
)"

if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
    printf '%s\n' "${summary_block}" >> "${GITHUB_STEP_SUMMARY}"
else
    printf '%s\n' "${summary_block}"
fi

# Durable, publicly retrievable evidence: a workflow-command annotation lands on
# the job's check run (Checks API), unlike the step summary which is only
# rendered in the UI. Codes + verdict only — never the credential.
printf '::notice title=%s::no token=%s (expected 401), wrong token=%s (expected 401), valid token=%s (expected 200) — %s\n' \
    "coach-mcp bearer-auth live triple" "${missing}" "${wrong}" "${valid}" "${verdict}"

if [[ "${verdict}" != "PASS" ]]; then
    exit 1
fi
log "Triple verified: no token -> 401, wrong token -> 401, valid token -> 200."
