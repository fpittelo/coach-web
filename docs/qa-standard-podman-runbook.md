# Standard rootless Podman manual QA runbook — manual use gated

**MADR-0046 and the narrow CRUD fix are accepted/merged through PR #544 at `9d5e849acd9d896fa098df1c5fae0e8c95dacb64`. @fpittelo approved the scoped reset amendment on 2026-12-25 (#541 comment 8070657741). Manual use requires final @cyber-security approval of this exact amended runbook/helper, merge of the amendment PR, and every other PO pre-use gate. Runtime evidence remains mandatory before tagging.** This is a PO-attested exception to the agent-probe default, not a replacement for normal release approval. The narrow existing-script fix in commit `137df03472675de3dec623777ea01cc17c597e35` forwards `COACH_MCP_AUTH_TOKEN` into `MCPClient`’s existing `auth_token` parameter, with dummy set/unset/empty and token-nonlogging tests. No custom adapter is included.

## Scoped reset-run amendment — PO approved 2026-12-25

For this reset run only, `coach-web-qa_coach-data` is disposable; @fpittelo explicitly approves deleting that exact volume and no dev/prod volume is affected (#541 comment 8070657741). Before generating or replacing `DATA_ENCRYPTION_KEY` and before any startup, stop the QA project, delete that exact volume if present, and prove `/usr/bin/podman volume exists coach-web-qa_coach-data` exits `1`; exit `0` or any inconclusive/error result blocks the run. Install exact-volume deletion after `down --remove-orphans` in the EXIT cleanup and, after every pass, failure, or interruption—including manual cleanup after SIGKILL—remove that exact volume if present and require the same exit-`1` absence proof. Any failure fails the gate, voids the exception, and bars retaining or restarting the volume until standard MADR-0008 escrow is in place.

The escrow waiver applies only when pre-start absence is proven, no application C2 data is written, no database backup, snapshot, export, or other copy is created or retained, and final absence is proven. `AUTH_SESSION_SECRET` is required only for `AUTH_ENABLED=true` and is omitted only for this compose-pinned QA `AUTH_ENABLED=false` run. `COACH_MCP_AUTH_TOKEN` and `DATA_ENCRYPTION_KEY` are generated locally by the reviewed non-echoing helper into the verified regular, non-symlink, mode-0600 `.env.qa`; values never enter argv, logs, evidence, or sharing. Internal MCP authentication and every non-amended preflight/equivalence check remain mandatory.

Immutable images, CRUD, independent event absence, all non-volume exact resource checks, and redaction remain unchanged. The volume checks and evidence template record pre-start and final `coach-web-qa_coach-data` absence with exit `1`, not retention with exit `0`. Execution requires final @cyber-security approval of the exact amendment/helper, merge of the amendment PR, and every other PO pre-use gate; no tag, GitHub Release, or production deployment is authorized by this amendment.

## Responsibilities and evidence boundary

- **@fpittelo (PO):** executes every command touching `.env.qa`, credentials, containers, or Intervals.icu locally with `set +x` (never xtrace). Owns redaction, cleanup, and any manual orphan deletion.
- **Agents:** review only fixed pass/fail attestations, file metadata, provider/package versions, approved image IDs/digests, exit codes, and non-sensitive health/listener states. Agents do not execute sensitive commands.
- **Never share:** raw env/config/inspect output, container logs, tokens, event payloads, listener/process dumps, personal data, or secret values. Missing or ambiguous evidence fails the gate.

## 1. Immutable inputs and provider trust

1. On #541, record the QA workflow run URL and the PO-approved immutable digest for each service **before** starting the lane. The sidecar digest must equal the compose pin `sha256:49579bfcfb705bba916e80bf99b9142ebe3e2b2bdb3b636751d9401e20404e0a`.
2. PO assigns each digest once and validates `^sha256:[0-9a-f]{64}$`. Create `/tmp/opencode/coach-web-qa-digest.yaml` mode `0600` with exactly:
   ```yaml
   services:
     coach-web:
       image: ghcr.io/fpittelo/coach-web@<PO-APPROVED-WEB-DIGEST>
     coach-mcp:
       image: ghcr.io/fpittelo/coach@<PO-APPROVED-MCP-DIGEST>
   ```
   Replace the two marked values once with the approved `sha256:…` values. This local override contains no secrets and is used for **every** compose operation, eliminating mutable-tag and empty-override ambiguity.
3. From the PO-approved clean release-candidate worktree at the exact SHA recorded on #541 (never a stale checkout), with `set +x` and `umask 077`:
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

### Disposable volume reset before key generation or startup

After final amendment/helper approval and merge, the PO runs the reviewed transient helper `/tmp/opencode/coach-web-qa-reset-prepare.sh` exactly once from the approved worktree. The helper uses only standard rootless Podman, verifies provider/env/digest trust, stops only `coach-web-qa`, deletes only `coach-web-qa_coach-data` if present, proves pre-start absence with exit `1`, and only then fills missing/placeholder `COACH_MCP_AUTH_TOKEN` and `DATA_ENCRYPTION_KEY` without printing them. It does not start the lane or perform final cleanup. The PO independently confirms:

```bash
set +e
/usr/bin/podman volume exists coach-web-qa_coach-data >/dev/null 2>&1
reset_volume_status=$?
set -e
[[ "$reset_volume_status" -eq 1 ]]
```

Exit `0` or any result other than `1` stops the run. Do not create a database backup, snapshot, export, or other copy and do not write application C2 data. If any of those is needed, stop and apply standard MADR-0008 escrow instead of this waiver.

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

  /usr/bin/podman volume exists coach-web-qa_coach-data >/dev/null 2>&1
  volume_status=$?
  if [[ "$volume_status" -eq 0 ]]; then
    /usr/bin/podman volume rm coach-web-qa_coach-data >/dev/null || cleanup_status=1
  elif [[ "$volume_status" -ne 1 ]]; then
    cleanup_status=1
  fi
  /usr/bin/podman volume exists coach-web-qa_coach-data >/dev/null 2>&1
  volume_status=$?
  [[ "$volume_status" -eq 1 ]] || cleanup_status=1

  if [[ "$cleanup_status" -ne 0 ]]; then
    printf 'QA cleanup failed\n' >&2
    [[ "$original_status" -ne 0 ]] || original_status="$cleanup_status"
  fi
  exit "$original_status"
}
trap cleanup EXIT
```

The trap preserves the original failure, fails the gate on runner/Compose/volume cleanup errors, tolerates only an already-absent runner/volume, and never adds `--volumes`. For this reset run it deletes only the exact QA volume after Compose teardown and requires final absence with exit `1`. It does **not** replace the independent event-absence and resource checks below. After every exit, the PO must perform those checks and attest that no backup, snapshot, export, other copy, or application C2 data write occurred. After SIGKILL or another interruption that prevents the trap from running, the PO must manually invoke `cleanup` with the same `QA_COMPOSE` array and then perform the independent absence and resource checks; no cleanup claim is accepted without that evidence.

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
| Other required secrets, placeholders, strength, lane-distinctness, Fernet validity | First prove `/usr/bin/python3 -c 'from cryptography.fernet import Fernet; from dotenv import dotenv_values; print("secret checker dependencies OK")'` prints exactly `secret checker dependencies OK`; otherwise stop without installing anything. PO then runs the transient standard-`python-dotenv` checker in Appendix A and deletes it afterward. OpenRouter and Intervals.icu keys, the generated MCP token, and the Fernet key must all meet the 32-character/8-distinct-character floor; peer files actually present are recorded by filename only. `AUTH_SESSION_SECRET` is checked only when `AUTH_ENABLED=true`; it is omitted for this compose-pinned `AUTH_ENABLED=false` reset run. | Dependency line and `required secret checks OK`; errors name variables only. PO attests non-echoing generation. Fernet escrow is required except for the verified disposable reset conditions in the amendment (pre-start/final absence, no C2 data, no copies). |
| Auth-mode boundary | Confirm `compose.qa.yml` still pins `AUTH_ENABLED: "false"`. If auth is enabled, stop for separate review and apply `validate_auth_config` requirements. | Fixed `AUTH_ENABLED=false` attestation; no OIDC secrets required in this mode. |
| Compose validation | `"${QA_COMPOSE[@]}" config --quiet` | Exit 0 with no output. The signed 1.5.0-2 flag was already probe-verified; never emit expanded config. |
| Approved image identity before startup | `"${QA_COMPOSE[@]}" pull`, then `/usr/bin/podman image inspect --format '{{.Id}} {{json .RepoDigests}}' <each-approved-digest-reference>` | Exit 0. Record image IDs/RepoDigests and prove they equal the PO-approved immutable digests recorded on #541. |
| Complete project enumeration | `/usr/bin/podman ps -a --filter label=com.docker.compose.project=coach-web-qa --format '{{.Names}}|{{.Labels}}'` | Exactly two containers, mapped by `com.docker.compose.service` to `coach-web` and `coach-mcp`; no stopped, duplicate, foreign, or unexpected project container. Validate resolved names against `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$` before using them as inspect targets. Provider `podman compose ps` is supporting evidence only. |
| Approved running-image identity after `up` | Only after the preceding enumeration/name validation, run `/usr/bin/podman inspect --format '{{.Image}}' <validated-web-name> <validated-mcp-name>`, then repeat `/usr/bin/podman image inspect --format '{{.Id}} {{json .RepoDigests}}' <each-approved-digest-reference>` | Each container `.Image` equals its approved pulled image ID, and current image IDs/RepoDigests still equal the PO-approved digests. Any re-pull or mismatch fails; pulled-equals-running alone is insufficient. Repeat enumeration/name validation and this identity check after any container recreation during the health wait. |
| Authoritative health and exit state | `/usr/bin/podman inspect --format '{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{.State.ExitCode}}' <validated-web-name> <validated-mcp-name>` | Each container returns exactly `running|healthy|0`. Missing health maps to `none` and fails; inspect error, created/stopped/exited state, or nonzero exit fails. |
| Desired and effective port maps | `/usr/bin/podman inspect --format '{{json .HostConfig.PortBindings}}|{{json .NetworkSettings.Ports}}' <validated-web-name> <validated-mcp-name>`, then separately `/usr/bin/podman port <validated-web-name>` and `/usr/bin/podman port <validated-mcp-name>` | Web has exactly `8000/tcp -> 127.0.0.1:8200` in both maps and its separate `podman port` result. Sidecar `HostConfig.PortBindings` must be exactly `{}`; `NetworkSettings.Ports` may be `{}` or contain exposed-only entries whose values are null (for example `{"8000/tcp":null}`). Any non-null sidecar mapping, HostIp, or HostPort fails, and separate sidecar `podman port` must print nothing. Any wildcard, `0.0.0.0`, IPv6, extra web binding, or sidecar publication fails. |
| Effective host listener | PO verifies the absolute executable `/usr/bin/ss` (present and working during grooming), then captures `/usr/bin/ss -ltn` immediately before and after `up -d` and compares local endpoints; raw snapshots stay PO-local. If that absolute binary is unavailable, stop rather than falling back to PATH. | The only new listener is `127.0.0.1:8200`; no wildcard/IPv6/additional web listener and no sidecar listener. Share only PASS/FAIL, never the raw listener dump. |
| HTTP health payload | `curl -fsS http://127.0.0.1:8200/health | /usr/bin/python3 -c 'import json,sys; d=json.load(sys.stdin); ok=d.get("status")=="healthy" and d.get("service")=="coach-web"; print("HTTP health fields OK" if ok else "HTTP health fields FAIL"); sys.exit(0 if ok else 1)'` | Exit 0 and only `HTTP health fields OK`; raw payload is neither printed nor persisted. |
| SPA root | `curl -fsS http://127.0.0.1:8200/ >/dev/null` | Exit 0. |
| CRUD authentication | The narrow fix and dummy set/unset/empty/token-nonlogging tests are **implemented in commit `137df03472675de3dec623777ea01cc17c597e35`**. PO MADR acceptance/indexing and the narrow fix merge are complete through PR #544. Manual CRUD requires final @cyber-security approval of the exact amendment/helper, merge of the amendment PR, and every other pre-use gate; tagging requires complete runtime evidence. With `set +x`, PO loads only the token without echo using `COACH_MCP_AUTH_TOKEN="$(/usr/bin/python3 -c 'from dotenv import dotenv_values; print(dotenv_values(".env.qa")["COACH_MCP_AUTH_TOKEN"])')"; export COACH_MCP_AUTH_TOKEN`; command substitution captures the value without printing it. Standard `podman run --env COACH_MCP_AUTH_TOKEN` then injects only the named variable. | Local set/unset/empty/token-nonlogging tests are present; independent amendment/helper review is required before use. No token value appears in argv, logs, or evidence. Unset remains supported only for the documented unauthenticated dev mode, not QA. |
| CRUD runner dependency and network | `/usr/bin/podman run --rm --entrypoint python <approved-web-image-ID> -c 'from coach_web.mcp_client import MCPClient; print("runner dependencies OK")'`. Resolve the network with `/usr/bin/podman inspect --format '{{range $name, $_ := .NetworkSettings.Networks}}{{$name}}{{"\n"}}{{end}}' <validated-web-name>` and cross-check `/usr/bin/podman network ls --filter label=com.docker.compose.project=coach-web-qa --format '{{.Name}}'` before assigning `QA_NETWORK`. | Import prints `runner dependencies OK`; exactly one safe network name is returned by both queries and matches after validation against `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`. No env file or inline secret is supplied. |
| Real Intervals.icu lifecycle | `/usr/bin/podman run --rm --name coach-web-qa-crud-runner --label com.docker.compose.project=coach-web-qa --env COACH_MCP_AUTH_TOKEN --network "$QA_NETWORK" -v "$PWD/scripts:/workspace/scripts:ro" --entrypoint python <approved-web-image-ID> /workspace/scripts/verify_icu_crud.py --mcp-url http://coach-mcp:8000/sse` | CREATE, READ, UPDATE, READ-after-update, DELETE, ABSENT, and `GATE PASS`, exit 0. Only `scripts/` is mounted—never repository root or `.env.qa`. The fixed name/project label makes interruption cleanup visible; only the named token variable is injected. Share pass/fail only, not event payloads. |
| Independent orphan check | After every pass, failure, or interruption, PO independently lists the marked event’s date window in Intervals.icu and confirms the `COACH-WEB RELEASE GATE — ` test event is absent; delete any orphan manually before rerunning. | Independent absence attestation. The script’s `finally` alone is insufficient after SIGKILL or interruption. |
| Final teardown and resources | The actual `cleanup` function and `trap cleanup EXIT` installed above remove the named runner only when present, run `"${QA_COMPOSE[@]}" down --remove-orphans`, then delete only `coach-web-qa_coach-data` if present on pass, failure, or interruption. After every exit—and manually after SIGKILL—PO checks project-filtered `podman ps -a` and `podman network ls`, then runs `set +e; /usr/bin/podman pod exists pod_coach-web-qa >/dev/null 2>&1; pod_status=$?; /usr/bin/podman volume exists coach-web-qa_coach-data >/dev/null 2>&1; volume_status=$?; set -e; [[ "$pod_status" -eq 1 && "$volume_status" -eq 1 ]]`; any cleanup error or unexpected status fails the gate. | No QA container (including `coach-web-qa-crud-runner`), network, pod, or volume remains. Exact `pod_coach-web-qa` and `coach-web-qa_coach-data` absence are proven by `pod_status=1` and `volume_status=1` (0 means present; any other status is inconclusive/fail). Evidence records pre-start and final volume absence, no `--volumes`, and no backup, snapshot, export, other copy, or application C2 data write. Any failure voids the reset exception and bars retaining/restarting the volume until standard MADR-0008 escrow is in place. |
| Prod-only lock/auth checks | Not applicable to the QA lane; dev/prod behavior is outside this runbook. | Explicit N/A record; no QA gate is removed or weakened. |

### Bounded health wait — 180 seconds maximum

`up -d` can return while containers are still `starting`. Immediately after startup, complete project enumeration and validate the exact two service names before any container inspect. The PO then records the start time and repeats **both** the complete-enumeration command and the authoritative health inspect every **2 seconds**, for **at most 180 seconds**, matching the existing preflight bound. Every enumeration revalidates the exact service set and names before health inspection; any container recreation also repeats the running-image identity check. Both services must eventually return exactly `running|healthy|0` with no unexpected project container. Unexpected containers or inspect errors fail immediately; if both are not healthy within 180 seconds, exit nonzero and invoke the cleanup trap. Record only elapsed wait time and the final fixed health result—never a one-time immediate check treated as proof.

## 3. Startup, CRUD, and cleanup sequence

1. Complete every precondition and matrix row through image identity before startup.
2. Capture the PO-local `/usr/bin/ss -ltn` baseline, then run `"${QA_COMPOSE[@]}" up -d`.
3. Immediately after `up -d`, complete project enumeration and validate exactly the two service names. Only then complete the after-`up` running-image identity check. Perform the bounded 180-second enumeration/health wait, revalidating names before every inspect and repeating running-image identity after any container recreation. Once both services are healthy, complete both port maps, separate `podman port` checks, effective listener, redacted HTTP health, and SPA checks. Unexpected containers, inspect errors, or timeout stop the sequence and invoke the EXIT trap.
4. The token-forwarding fix and its set/unset/empty/token-nonlogging tests are **implemented in commit `137df03472675de3dec623777ea01cc17c597e35` and merged through PR #544**. **Do not run CRUD until final @cyber-security approval of the exact amendment/helper, merge of the amendment PR, and every other pre-use gate complete.** Then resolve and validate `QA_NETWORK`, run the dependency probe, silently export only `COACH_MCP_AUTH_TOKEN` from `.env.qa` with the non-printing `python-dotenv` command above, and run the exact named/labeled CRUD command. The runner receives no `.env.qa`, no inline secret values, and only the read-only `scripts/` mount plus the single named token variable.
5. Independently prove marked-event absence, then allow the installed EXIT trap to remove the named runner, perform Compose teardown, and delete only the exact QA volume. After every exit, verify container/network removal and exact `pod_coach-web-qa`/`coach-web-qa_coach-data` absence (`pod_status=1` and `volume_status=1`); never add `--volumes`. Attest that no backup, snapshot, export, other copy, or application C2 data write occurred. After SIGKILL or another trap-preventing interruption, manually invoke `cleanup` and repeat all independent absence/resource checks before claiming cleanup.
6. Post only the fixed redacted attestation on #541. Missing, ambiguous, or failed evidence blocks tagging.

## Appendix A — transient PO-local secret checker

The PO first proves `/usr/bin/python3 -c 'from cryptography.fernet import Fernet; from dotenv import dotenv_values; print("secret checker dependencies OK")'` prints exactly `secret checker dependencies OK` (both imports were verified during grooming); otherwise stop without installing anything. The PO then creates `/tmp/opencode/qa_secret_check.py` with exactly this reviewed source, runs it from the repository root after the existing-file permission checks, records only PASS/FAIL and variable-name errors, and deletes it. OpenRouter and Intervals.icu keys, the generated MCP token, and the Fernet key must meet the 32-character/8-distinct-character floor. `AUTH_SESSION_SECRET` is required only when `AUTH_ENABLED=true`; it is intentionally not checked for this compose-pinned `AUTH_ENABLED=false` reset run, and enabling auth stops for separate review. This transient helper uses the standard `python-dotenv` parser and `cryptography.fernet.Fernet`; it is not installed, committed, or used as a runtime compatibility layer.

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
# AUTH_SESSION_SECRET is required only for AUTH_ENABLED=true. This reset run
# pins AUTH_ENABLED=false in compose.qa.yml; enabling auth stops for review.
# check("AUTH_SESSION_SECRET", minimum=32, distinct=8)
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
Pre-start reset: PASS (coach-web-qa_coach-data absent with exit 1 before key generation/startup; no backup/snapshot/export/other copy or application C2 data write)
Env permissions and required secret checks: PASS (no values shared; AUTH_SESSION_SECRET omitted only for pinned AUTH_ENABLED=false)
Complete enumeration before inspect: PASS (exactly coach-web and coach-mcp; names validated; no unexpected containers; recreation identity rechecks passed)
Approved image identity before and after startup: PASS (web digest …; sidecar digest …; no re-pull/mismatch)
Health/exit state: PASS (both running|healthy|0)
Desired/effective ports, separate podman port, and host listener: PASS (only 127.0.0.1:8200)
HTTP health fields and SPA: PASS (no raw payload shared)
CRUD authentication, lifecycle, named-runner cleanup, and independent absence: PASS
Final teardown/resources: PASS (pod_coach-web-qa absent with pod_status=1; coach-web-qa_coach-data absent with volume_status=1; no unexpected resources; no --volumes, backups, snapshots, exports, other copies, or application C2 data writes)
PO attestation: all commands ran locally without xtrace; no secrets or raw sensitive output shared.
```
