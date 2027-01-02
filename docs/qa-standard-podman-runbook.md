# Standard rootless Podman manual QA runbook — manual use gated

**@fpittelo approved the re-scope/#541 AC2 amendment and accepted MADR-0046 on 2026-12-25. PR #544 completed MADR indexing, final review/merge, and final @cyber-security approval of this exact runbook and AC2 exception.** This is a PO-attested exception to the agent-probe default, not a replacement for normal release approval. The narrow existing-script fix is **implemented in commit `137df03472675de3dec623777ea01cc17c597e35`**: `verify_icu_crud.py` now forwards `COACH_MCP_AUTH_TOKEN` into `MCPClient`’s existing `auth_token` parameter, with dummy set/unset/empty and token-nonlogging tests. Runtime QA remains **pending**; manual CRUD stays blocked until every pre-use gate completes and the PO approves immutable digests on #579, and tagging stays blocked until runtime evidence is complete. No custom adapter is included.

## Responsibilities and evidence boundary

- **@fpittelo (PO):** executes every command touching `.env.qa`, credentials, containers, or Intervals.icu locally with `set +x` (never xtrace). Owns redaction, cleanup, and any manual orphan deletion.
- **Agents:** review only fixed pass/fail attestations, file metadata, provider/package versions, approved image IDs/digests, exit codes, and non-sensitive health/listener states. Agents do not execute sensitive commands.
- **Never share:** raw env/config/inspect output, container logs, tokens, event payloads, listener/process dumps, personal data, or secret values. Missing or ambiguous evidence fails the gate.

## 1. Immutable inputs and provider trust

1. On #579, record the QA workflow run URL and the PO-approved immutable digest for each service **before** starting the lane. The sidecar digest must equal the compose pin `sha256:49579bfcfb705bba916e80bf99b9142ebe3e2b2bdb3b636751d9401e20404e0a`.
2. PO assigns each digest once and validates `^sha256:[0-9a-f]{64}$`. Create `/tmp/opencode/coach-web-qa-digest.yaml` mode `0600` with exactly:
   ```yaml
   services:
     coach-web:
       image: ghcr.io/fpittelo/coach-web@<PO-APPROVED-WEB-DIGEST>
     coach-mcp:
       image: ghcr.io/fpittelo/coach@<PO-APPROVED-MCP-DIGEST>
   ```
   Replace the two marked values once with the approved `sha256:…` values. This local override contains no secrets and is used for **every** compose operation, eliminating mutable-tag and empty-override ambiguity.
3. From `/home/frede/projects/HOME/coach-web`, with `set +x` and `umask 077`:
   ```bash
   export PODMAN_COMPOSE_PROVIDER=/usr/bin/podman-compose
   export PATH=/usr/bin:/bin
   command -v podman                 # must print /usr/bin/podman
   command -v podman-compose         # must print /usr/bin/podman-compose
   QA_OVERRIDE=/tmp/opencode/coach-web-qa-digest.yaml
   QA_COMPOSE=(/usr/bin/podman compose -p coach-web-qa
     -f compose.yaml -f compose.qa.yml -f "$QA_OVERRIDE" --env-file .env.qa)
   ```
   `PODMAN_COMPOSE_PROVIDER` and the fixed `PATH=/usr/bin:/bin` are shell-level only; never put them in `.env.qa`. The fixed PATH also constrains the provider’s internal `podman` resolution so no wrapper/shim can be selected.
4. Verify provider trust before workload:
   ```bash
   dpkg -S /usr/bin/podman /usr/bin/podman-compose
   dpkg -V podman podman-compose
   dpkg-query -W -f='${Package} ${Version} ${Status}\n' podman podman-compose
   stat -c '%F %U %G %a %N' /usr/bin/podman /usr/bin/podman-compose
   sha256sum /usr/bin/podman /usr/bin/podman-compose
   /usr/bin/podman info --format '{{.Host.Security.Rootless}}'
   ```
   Required: `podman 5.7.0+ds2-3build1 install ok installed`, `podman-compose 1.5.0-2 install ok installed`, clean `dpkg -V`, root-owned regular mode-755 non-symlink files, hashes `6627da0abfd3b0189498089319f5759c7b132bb6a51130bf8ff43d7f102d9673` and `81fa63129f31dced32393ba20bd943b9953d8acc9ac474c5ed5c57ef476c0a23`, and rootless output exactly `true`. Any mismatch stops before compose/inspect work.

### Cleanup installed before any workload

Execute the entire sequence as **one non-interactive Bash block**, not as unrelated interactive commands. Install fail-fast behavior and this reviewed cleanup function **before the first `pull`, `up`, or CRUD `run`**:

```bash
set -Eeuo pipefail
set +x
cleanup() {
  original_status=$?
  trap - EXIT
  set +e
  cleanup_status=0

  if /usr/bin/podman container exists coach-web-qa-crud-runner 2>/dev/null; then
    /usr/bin/podman rm -f coach-web-qa-crud-runner || cleanup_status=1
  else
    exists_status=$?
    [[ "$exists_status" -eq 1 ]] || cleanup_status=1  # only “already absent” is tolerated
  fi

  "${QA_COMPOSE[@]}" down --remove-orphans || cleanup_status=1

  if [[ "$cleanup_status" -ne 0 ]]; then
    printf 'QA cleanup failed\n' >&2
    [[ "$original_status" -ne 0 ]] || original_status="$cleanup_status"
  fi
  exit "$original_status"
}
trap cleanup EXIT
```

The trap preserves the original failure, fails the gate on runner/Compose cleanup errors, tolerates only an already-absent runner, and never adds `--volumes`. It does **not** replace the independent event-absence and resource checks below. After every exit, the PO must perform those checks. After SIGKILL or another interruption that prevents the trap from running, the PO must manually invoke `cleanup` with the same `QA_COMPOSE` array and then perform the independent absence and resource checks; no cleanup claim is accepted without that evidence.

## 2. Complete equivalence matrix

Build the peer list exactly as the current preflight does; do not pass nonexistent files unconditionally:
```bash
LANE_ENV_FILES=()
for candidate in .env.dev .env.qa .env.prod; do
  [[ -f "$candidate" ]] && LANE_ENV_FILES+=("$candidate")
done
```

| Current QA gate | Standard manual command/check | Required pass evidence |
|---|---|---|
| Compose files and env file exist | Verify `compose.yaml`, `compose.qa.yml`, override, and `.env.qa` are present; `.env.qa` is PO-owned regular non-symlink mode `0600`; `git check-ignore -q .env.qa` exits 0 and `git ls-files .env.qa` is empty. | Metadata only: file type/mode/owner and ignore/untracked PASS. |
| Every existing lane env file mode `0600` | `python3 scripts/preflight_env_permissions_check.py "${LANE_ENV_FILES[@]}"` using the existing-file list above. | Exit 0; no contents. |
| MCP token presence/placeholder/entropy/lane-distinctness | `python3 scripts/preflight_auth_token_check.py qa .env.qa "${LANE_ENV_FILES[@]}"` using `.env.qa` as target and the existing-file list as peers. | Exit 0; no token material. |
| Other required secrets, placeholders, strength, lane-distinctness, Fernet validity | First prove `/usr/bin/python3 -c 'from cryptography.fernet import Fernet; from dotenv import dotenv_values; print("secret checker dependencies OK")'` prints exactly `secret checker dependencies OK`; otherwise stop without installing anything. PO then runs the transient standard-`python-dotenv` checker in Appendix A and deletes it afterward. OpenRouter and Intervals.icu keys, generated secrets, and the Fernet key must all meet the 32-character/8-distinct-character floor; peer files actually present are recorded by filename only. | Dependency line and `required secret checks OK`; errors name variables only. PO separately attests fresh lane-specific generation and Fernet escrow. |
| Auth-mode boundary | Confirm `compose.qa.yml` still pins `AUTH_ENABLED: "false"`. If auth is enabled, stop for separate review and apply `validate_auth_config` requirements. | Fixed `AUTH_ENABLED=false` attestation; no OIDC secrets required in this mode. |
| Compose validation | `"${QA_COMPOSE[@]}" config --quiet` | Exit 0 with no output. The signed 1.5.0-2 flag was already probe-verified; never emit expanded config. |
| Approved image identity before startup | `"${QA_COMPOSE[@]}" pull`, then `/usr/bin/podman image inspect --format '{{.Id}} {{json .RepoDigests}}' <each-approved-digest-reference>` | Exit 0. Record image IDs/RepoDigests and prove they equal the PO-approved immutable digests recorded on #579. |
| Complete project enumeration | `/usr/bin/podman ps -a --filter label=com.docker.compose.project=coach-web-qa --format '{{.Names}}|{{.Labels}}'` | Exactly two containers, mapped by `com.docker.compose.service` to `coach-web` and `coach-mcp`; no stopped, duplicate, foreign, or unexpected project container. Validate resolved names against `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$` before using them as inspect targets. Provider `podman compose ps` is supporting evidence only. |
| Approved running-image identity after `up` | Only after the preceding enumeration/name validation, run `/usr/bin/podman inspect --format '{{.Image}}' <validated-web-name> <validated-mcp-name>`, then repeat `/usr/bin/podman image inspect --format '{{.Id}} {{json .RepoDigests}}' <each-approved-digest-reference>` | Each container `.Image` equals its approved pulled image ID, and current image IDs/RepoDigests still equal the PO-approved digests. Any re-pull or mismatch fails; pulled-equals-running alone is insufficient. Repeat enumeration/name validation and this identity check after any container recreation during the health wait. |
| Authoritative health and exit state | `/usr/bin/podman inspect --format '{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{.State.ExitCode}}' <validated-web-name> <validated-mcp-name>` | Each container returns exactly `running|healthy|0`. Missing health maps to `none` and fails; inspect error, created/stopped/exited state, or nonzero exit fails. |
| Desired and effective port maps | `/usr/bin/podman inspect --format '{{json .HostConfig.PortBindings}}|{{json .NetworkSettings.Ports}}' <validated-web-name> <validated-mcp-name>`, then separately `/usr/bin/podman port <validated-web-name>` and `/usr/bin/podman port <validated-mcp-name>` | Web has exactly `8000/tcp -> 127.0.0.1:8200` in both maps and its separate `podman port` result. Sidecar `HostConfig.PortBindings` must be exactly `{}`; `NetworkSettings.Ports` may be `{}` or contain exposed-only entries whose values are null (for example `{"8000/tcp":null}`). Any non-null sidecar mapping, HostIp, or HostPort fails, and separate sidecar `podman port` must print nothing. Any wildcard, `0.0.0.0`, IPv6, extra web binding, or sidecar publication fails. |
| Effective host listener | PO verifies the absolute executable `/usr/bin/ss` (present and working during grooming), then captures `/usr/bin/ss -ltn` immediately before and after `up -d` and compares local endpoints; raw snapshots stay PO-local. If that absolute binary is unavailable, stop rather than falling back to PATH. | The only new listener is `127.0.0.1:8200`; no wildcard/IPv6/additional web listener and no sidecar listener. Share only PASS/FAIL, never the raw listener dump. |
| HTTP health payload | `curl -fsS http://127.0.0.1:8200/health | /usr/bin/python3 -c 'import json,sys; d=json.load(sys.stdin); ok=d.get("status")=="healthy" and d.get("service")=="coach-web"; print("HTTP health fields OK" if ok else "HTTP health fields FAIL"); sys.exit(0 if ok else 1)'` | Exit 0 and only `HTTP health fields OK`; raw payload is neither printed nor persisted. |
| SPA root | `curl -fsS http://127.0.0.1:8200/ >/dev/null` | Exit 0. |
| CRUD authentication | The narrow fix and dummy set/unset/empty/token-nonlogging tests are **implemented in commit `137df03472675de3dec623777ea01cc17c597e35`**. PO MADR acceptance, indexing, final review/merge, and final cyber approval are complete (PR #544); runtime QA remains **pending**. Manual CRUD stays blocked until every pre-use gate completes and the PO approves immutable digests on #579, and tagging stays blocked until runtime evidence is complete. After every pre-use gate completes, PO enters the token silently with `read -rsp 'QA MCP token: ' COACH_MCP_AUTH_TOKEN; export COACH_MCP_AUTH_TOKEN; echo`, and standard `podman run --env COACH_MCP_AUTH_TOKEN` injects only the named variable. | Local set/unset/empty/token-nonlogging tests are present; final independent review is complete (PR #544), and runtime QA evidence remains pending. No token value appears in argv, logs, or evidence. Unset remains supported only for the documented unauthenticated dev mode, not QA. |
| CRUD runner dependency and network | `/usr/bin/podman run --rm --entrypoint python <approved-web-image-ID> -c 'from coach_web.mcp_client import MCPClient; print("runner dependencies OK")'`. Resolve the network with `/usr/bin/podman inspect --format '{{range $name, $_ := .NetworkSettings.Networks}}{{$name}}{{"\n"}}{{end}}' <validated-web-name>` and cross-check `/usr/bin/podman network ls --filter label=com.docker.compose.project=coach-web-qa --format '{{.Name}}'` before assigning `QA_NETWORK`. | Import prints `runner dependencies OK`; exactly one safe network name is returned by both queries and matches after validation against `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`. No env file or inline secret is supplied. |
| Real Intervals.icu lifecycle | `/usr/bin/podman run --rm --name coach-web-qa-crud-runner --label com.docker.compose.project=coach-web-qa --env COACH_MCP_AUTH_TOKEN --network "$QA_NETWORK" -v "$PWD/scripts:/workspace/scripts:ro" --entrypoint python <approved-web-image-ID> /workspace/scripts/verify_icu_crud.py --mcp-url http://coach-mcp:8000/sse` | CREATE, READ, UPDATE, READ-after-update, DELETE, ABSENT, and `GATE PASS`, exit 0. Only `scripts/` is mounted—never repository root or `.env.qa`. The fixed name/project label makes interruption cleanup visible; only the named token variable is injected. Share pass/fail only, not event payloads. |
| Independent orphan check | After every pass, failure, or interruption, PO independently lists the marked event’s date window in Intervals.icu and confirms the `COACH-WEB RELEASE GATE — ` test event is absent; delete any orphan manually before rerunning. | Independent absence attestation. The script’s `finally` alone is insufficient after SIGKILL or interruption. |
| Final teardown and resources | The actual `cleanup` function and `trap cleanup EXIT` installed above remove the named runner only when present and run `"${QA_COMPOSE[@]}" down --remove-orphans` on pass, failure, or interruption. After every exit—and manually after SIGKILL—PO checks project-filtered `podman ps -a`, `podman network ls`, and `podman volume ls`, then runs `set +e; /usr/bin/podman pod exists pod_coach-web-qa >/dev/null 2>&1; pod_status=$?; set -e; [[ "$pod_status" -eq 1 ]]` and `/usr/bin/podman volume exists coach-web-qa_coach-data`; any cleanup error or unexpected status fails the gate. | No QA container (including `coach-web-qa-crud-runner`) or network remains, and exact `pod_coach-web-qa` absence is proven by `pod_status=1` (0 means present; any other status is inconclusive/fail). Current `down --remove-orphans` semantics **retain** the named `coach-web-qa_coach-data` volume: do not add `--volumes`. The exact volume-exists check must exit 0, project-filtered volume evidence must show no unexpected volume, and evidence records `retained coach-web-qa_coach-data`. Removal requires separate explicit PO approval. |
| Prod-only lock/auth checks | Not applicable to the QA lane; dev/prod behavior is outside this runbook. | Explicit N/A record; no QA gate is removed or weakened. |

### Bounded health wait — 180 seconds maximum

`up -d` can return while containers are still `starting`. Immediately after startup, complete project enumeration and validate the exact two service names before any container inspect. The PO then records the start time and repeats **both** the complete-enumeration command and the authoritative health inspect every **2 seconds**, for **at most 180 seconds**, matching the existing preflight bound. Every enumeration revalidates the exact service set and names before health inspection; any container recreation also repeats the running-image identity check. Both services must eventually return exactly `running|healthy|0` with no unexpected project container. Unexpected containers or inspect errors fail immediately; if both are not healthy within 180 seconds, exit nonzero and invoke the cleanup trap. Record only elapsed wait time and the final fixed health result—never a one-time immediate check treated as proof.

## 3. Startup, CRUD, and cleanup sequence

1. Complete every precondition and matrix row through image identity before startup.
2. Capture the PO-local `/usr/bin/ss -ltn` baseline, then run `"${QA_COMPOSE[@]}" up -d`.
3. Immediately after `up -d`, complete project enumeration and validate exactly the two service names. Only then complete the after-`up` running-image identity check. Perform the bounded 180-second enumeration/health wait, revalidating names before every inspect and repeating running-image identity after any container recreation. Once both services are healthy, complete both port maps, separate `podman port` checks, effective listener, redacted HTTP health, and SPA checks. Unexpected containers, inspect errors, or timeout stop the sequence and invoke the EXIT trap.
4. The token-forwarding fix and its set/unset/empty/token-nonlogging tests are **implemented in commit `137df03472675de3dec623777ea01cc17c597e35`**; final review and merge are complete (PR #544). **Do not run CRUD until every other pre-use gate completes and the PO approves immutable digests on #579.** Then resolve and validate `QA_NETWORK`, run the dependency probe, silently export only `COACH_MCP_AUTH_TOKEN` as shown above, and run the exact named/labeled CRUD command. The runner receives no `.env.qa`, no inline secret values, and only the read-only `scripts/` mount plus the single named token variable.
5. Independently prove marked-event absence, then allow the installed EXIT trap to remove the named runner and perform final teardown. After every exit, verify container/network removal, exact `pod_coach-web-qa` absence (`pod_status=1`), and exact retained `coach-web-qa_coach-data` volume existence; never add `--volumes` without separate PO approval. After SIGKILL or another trap-preventing interruption, manually invoke `cleanup` and repeat all independent absence/resource checks before claiming cleanup.
6. Post only the fixed redacted attestation on #579. Missing, ambiguous, or failed evidence blocks tagging.

## Appendix A — transient PO-local secret checker

The PO first proves `/usr/bin/python3 -c 'from cryptography.fernet import Fernet; from dotenv import dotenv_values; print("secret checker dependencies OK")'` prints exactly `secret checker dependencies OK` (both imports were verified during grooming); otherwise stop without installing anything. The PO then creates `/tmp/opencode/qa_secret_check.py` with exactly this reviewed source, runs it from the repository root after the existing-file permission checks, records only PASS/FAIL and variable-name errors, and deletes it. OpenRouter and Intervals.icu keys and all generated secrets must meet the 32-character/8-distinct-character floor. This transient helper uses the standard `python-dotenv` parser and `cryptography.fernet.Fernet`; it is not installed, committed, or used as a runtime compatibility layer.

````python
#!/usr/bin/env python3
"""PO-local, non-printing QA secret assertions using standard python-dotenv.

Run only by @fpittelo in the repository root after verifying .env.qa is a
PO-owned regular mode-0600 file. Prints variable names and PASS/FAIL only.
"""

from pathlib import Path
import sys

from cryptography.fernet import Fernet
from dotenv import dotenv_values

MARKERS = ("generate_with_", "your_", "paste_", "replace_", "changeme", "change_me", "placeholder")
qa = dotenv_values(".env.qa")
peers = [dotenv_values(path) for path in (".env.dev", ".env.prod") if Path(path).is_file()]
errors: list[str] = []


def check(name: str, *, minimum: int = 0, distinct: int = 0, fernet: bool = False) -> None:
    value = qa.get(name) or ""
    if not value:
        errors.append(f"{name}: missing")
        return
    if any(marker in value.lower() for marker in MARKERS):
        errors.append(f"{name}: placeholder")
        return
    if len(value) < minimum:
        errors.append(f"{name}: below length floor")
    if distinct and len(set(value)) < distinct:
        errors.append(f"{name}: below distinct-character floor")
    if fernet:
        try:
            Fernet(value.encode("ascii"))
        except Exception:
            errors.append(f"{name}: invalid Fernet key")
    if any(value == (peer.get(name) or "") for peer in peers):
        errors.append(f"{name}: reused in a peer lane")


check("OPENROUTER_API_KEY", minimum=32, distinct=8)
check("INTERVALS_API_KEY", minimum=32, distinct=8)
check("COACH_MCP_AUTH_TOKEN", minimum=32, distinct=8)
check("AUTH_SESSION_SECRET", minimum=32, distinct=8)
check("DATA_ENCRYPTION_KEY", minimum=32, distinct=8, fernet=True)

if errors:
    for error in errors:
        print(error, file=sys.stderr)
    sys.exit(1)
print("required secret checks OK")
````

## Appendix B — evidence attestation template

```text
QA workflow run: <URL>
Provider trust: PASS (versions and approved hashes matched)
Env permissions and required secret checks: PASS (no values shared)
Complete enumeration before inspect: PASS (exactly coach-web and coach-mcp; names validated; no unexpected containers; recreation identity rechecks passed)
Approved image identity before and after startup: PASS (web digest …; sidecar digest …; no re-pull/mismatch)
Health/exit state: PASS (both running|healthy|0)
Desired/effective ports, separate podman port, and host listener: PASS (only 127.0.0.1:8200)
HTTP health fields and SPA: PASS (no raw payload shared)
CRUD authentication, lifecycle, named-runner cleanup, and independent absence: PASS
Final teardown/resources: PASS (pod_coach-web-qa absent with pod_status=1; retained coach-web-qa_coach-data confirmed by exact volume-exists; no unexpected resources; no --volumes used)
PO attestation: all commands ran locally without xtrace; no secrets or raw sensitive output shared.
```
