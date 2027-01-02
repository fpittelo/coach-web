# 2. Runtime & Delivery — Coach Web

**Status:** active (consolidated #369)

---

## 1. Runtime View

### 1.1 Scenario: Agent Chat Turn & 8-Block Prompt Assembly Seam

- **Trigger:** Authenticated athlete submits a chat message (`POST /api/agent/stream` with `{message, thread_id?}`).
- **Preconditions:** Request passed Cloud Run IAP + in-app `AuthMiddleware` (`AUTH_WHITELIST_EMAILS`); `/data/coach.db` is migrated to `head`.

```mermaid
sequenceDiagram
    actor Athlete as @fpittelo (Browser)
    participant App as FastAPI (app.py / auth)
    participant Store as SQLite + Fernet Store
    participant Ledger as SessionMetricsLedger (in-process RAM)
    participant Seam as assemble_system_prompt (agent.py)
    participant Hub as MCPClientHub (coach-mcp)
    participant LLM as OpenRouter API
    participant Snap as SnapshotCoordinator

    Athlete->>App: POST /api/agent/stream {message, thread_id}
    App->>App: Verify OIDC session & athlete_id
    App->>Store: Load agent_settings + divergence/briefing digests
    App->>Store: Decrypt active thread window + rolling summary
    App->>Store: build_cross_thread_brief (prior summaries + 90d debriefs + open actions)
    alt Athlete reports newly synced/recorded data
        App->>Ledger: Evict (athlete_id, thread_id) before assembly
    else Ordinary follow-up
        App->>Ledger: Snapshot baseline domains for (athlete_id, thread_id)
        Ledger-->>App: Sanitized, bounded session metrics
    end
    App->>Seam: Assemble 8-block system prompt (slot 5 = session_metrics_block, REASSERT_CLAUSE LAST)
    Seam-->>App: Deterministic system prompt
    App->>LLM: Stream chat completion + COACH_MCP_ALLOWED_TOOLS + proposal schemas
    opt Model invokes read-only Intervals.icu tool
        LLM-->>App: tool_call (e.g. intervals_get_readiness_dashboard)
        App->>Ledger: classify_session_domain + active entry for today?
        alt Baseline hit and no sync cue (Turn 2+)
            Ledger-->>App: Cached payload (reused_session_context = true)
        else Cache miss or drill-down or post-eviction
            App->>Hub: Dispatch allowlisted read tool
            Hub-->>App: Intervals.icu JSON telemetry
            App->>Ledger: Record baseline domain (RAM only, TTL/LRU bounded)
        end
        App->>LLM: Append tool result & continue stream
    end
    opt Model invokes an allowed single-event calendar write (MADR-0034)
        LLM-->>App: tool_call (intervals_create/update/delete_event)
        App->>App: C1 budget → C2 verified event_id → C4 preservation → C3 athlete_id="0"
        App->>Hub: Dispatch guarded event write (metadata-only coach-web log)
        Hub-->>App: Intervals.icu JSON outcome
        App->>LLM: Append tool result & continue stream
    end
    LLM-->>Athlete: SSE frames (status / token / proposal / done + suggestions)
    App->>Store: Persist Fernet-encrypted user & assistant turns + update rolling summary
    App->>Snap: notify_dirty() (schedules 60s debounced GCS checkpoint)
```

- **Postconditions & Failure Modes:**
  - Every untrusted block (`orientation`, `standing_preferences`, `session_metrics_block`, `memory_block`, `cross_thread_brief`) is sanitized on read and enclosed in `| `-prefixed data fences; `REASSERT_CLAUSE` is structurally **LAST** and names every such block ([MADR-0026](../../adr/0026-admin-orientation-and-agent-settings-prompt-precedence-and-sanitizer-contract.md), [MADR-0032](../../adr/0032-durable-longitudinal-memory-snapshot-store.md) C7/C8, [MADR-0025](../../adr/0025-conversation-memory-model-retention-and-injection-contract.md) Amendment 0002 §1).
  - The intra-session `session_metrics_block` (slot 5) carries only baseline telemetry already fetched in the active `(athlete_id, thread_id)` conversation; a Turn 2+ duplicate baseline read is short-circuited **before** `hub.execute_tool` (zero MCP calls, zero `IcuReadBudget` burn) and returns the cached payload stamped `reused_session_context: true`. The ledger is strictly in-process RAM (MADR-0008 C5), evicted on reset, purge and athlete-reported sync cues.
  - Context/brief store failures degrade **fail-open** (returning core prompt without user data and logging the exception class name only — zero content leakage). With no conversation thread (C7 persistence degrade) the ledger is bypassed entirely and the turn runs statelessly.
  - The model toolset is the default-deny `COACH_MCP_ALLOWED_TOOLS` (19 reads + the 3 #466 event writes). The 7 other `coach-mcp` writes are absent from the model schemas and refused fail-closed at dispatch; every non-event calendar write still occurs exclusively through `POST /api/week/approve` (weekly batch upsert). The 3 direct writes are bounded pre-hub by the C1 mutation budget (7/run), the C2 same-run verified `event_id` gate, the C3 self `athlete_id` pin and the C4 `description`/`workout_doc` preservation guard, and their `coach-web` logs are metadata-only ([MADR-0034](../../adr/0034-direct-conversational-calendar-writes.md)).
  - The immutable core prompt (`DEFAULT_SYSTEM_PROMPT`) states that athlete-data tools are served by the Intervals.icu MCP server, that tool names are namespaced, and that only advertised allow-listed tools may be called. It mandates a grounding-before-answer protocol (verify via a live tool call or the established session metrics block, separate verified data from general advice, state retrieval failures honestly, read-before-propose) and efficient tool usage (baseline domains at most once per session, parallel independent reads, four-GET read budget, 20-iteration cap, stop when enough data, no tool calls for pure methodology questions). Prompt-facing tool names are centralized in `PROMPT_TOOL_NAMES` so a future MADR-0044 connector cutover updates one place; prompt block order, tool permissions, read budget and iteration cap are unchanged (#551).
  - The tool loop is capped at `AGENT_MAX_TOOL_ITERATIONS = 20` tool-enabled rounds per user message (#472): cold grounding reads (3–4 rounds) plus a full seven-workout week of sequential `intervals_get_event` → `intervals_update_event` pairs, with room for self-correction. Ordinary 1–3-round turns still stop immediately on the first non-tool reply, so the headroom costs no extra tokens or latency.
  - On cap exhaustion — all 20 rounds requested tools — the loop spends **at most one** additional completion with `tools=None` and an ephemeral `role="system"` wrap-up directive appended to a shallow copy of the turn messages (never part of the caller's history, never persisted as a user row). Non-empty synthesis text streams as `token` chunks and is emitted as `done` without an `error`, so the assistant summary is persisted. Broken or runaway synthesis fails closed: an `OpenRouterError`, any streamed `tool_calls` despite `tools=None` (never executed), or empty/whitespace-only text emits `Exceeded maximum of 20 tool iterations` + an empty `done` — no `suggestions` (MADR-0011) and no assistant row (MADR-0025 #349). Total OpenRouter calls per user message are bounded to `max_tool_iterations + 1` (21 by default).

---

### 1.2 Scenario: Cloud Run Cold-Start Snapshot Rehydration, Checkpoint & Purge ([MADR-0032](../../adr/0032-durable-longitudinal-memory-snapshot-store.md))

- **Trigger:** Cloud Run spins up a new instance from `minScale=0` (`Dockerfile` entrypoint `python -m coach_web.snapshot boot-restore && alembic upgrade head && uvicorn ...`), commits SQLite mutations during traffic, or executes `POST /api/conversation/purge`.
- **Preconditions:** `COACH_SNAPSHOT_BUCKET=coach-web-509209-snapshots` is configured (when empty in local Compose lanes, `boot-restore` and `SnapshotCoordinator` are pure no-ops).

```mermaid
sequenceDiagram
    participant Entry as Container Entrypoint (snapshot.py)
    participant GCS as GCS EUROPE-WEST6 (coach.db.fernet)
    participant Tmp as /data tmpfs (SQLite WAL)
    participant App as FastAPI + SnapshotCoordinator

    Entry->>GCS: Metadata GET object generation (HTTPS JSON API v1)
    alt Object exists (200 OK, generation G)
        Entry->>GCS: Download generation=G ciphertext
        Entry->>Tmp: Fernet.decrypt -> 0600 staged file -> PRAGMA integrity_check
        Entry->>Tmp: Staged alembic upgrade head -> os.replace(/data/coach.db) LAST
        Entry->>Tmp: Write boot state {generation: G, publish_enabled: true}
    else Confirmed first boot (404 Not Found)
        Entry->>Tmp: Migrate empty /data/coach.db to head
        Entry->>Tmp: Write boot state {generation: 0, publish_enabled: true}
    else Any auth/network/decrypt/integrity/migration error
        Entry->>Tmp: Write {publish_enabled: false} & exit 1 (fail-closed anti-clobber)
    end
    Entry->>App: alembic upgrade head (idempotent) -> start uvicorn
    loop Debounced write (60s) or SIGTERM shutdown
        App->>Tmp: VACUUM INTO 0700 dir / 0600 scratch -> Fernet.encrypt -> rmtree scratch
        App->>GCS: Upload ciphertext with ifGenerationMatch=G
        alt 200 OK (new generation G+1)
            GCS-->>App: Update tracked generation = G+1
        else 412 Precondition Failed (split-brain conflict)
            GCS-->>App: Hard-disable publish_enabled=false (never overwrite newer snapshot)
        end
    end
```

- **Synchronous Purge Guarantee (`C5`):** `POST /api/conversation/purge` commits the scoped SQLite deletion and awaits an immediate `publish_now()` overwrite before returning `200`; if snapshot publication fails or is disabled, the endpoint returns a static redacted `503` so erase confirmation is never reported ahead of durable cloud overwrite.
- **Fail-Closed Startup Ordering (#568, #571, [MADR-0032](../../adr/0032-durable-longitudinal-memory-snapshot-store.md) Amendment 0002):** app lifespan startup awaits snapshot-coordinator startup, one initial retention sweep, and every publication that attempt requires (bucket configured **and** committed deletions `> 0`) before the first lifespan yield / `/health` readiness. Zero deletions means no upload (clean-start invariant); bucket-disabled local lanes stay a no-op. Any initial startup/sweep/republish failure aborts readiness with the fixed sanitized `StartupDurabilityError` (pinned static message, no raw error/SQL/path/user/key/ciphertext and no `__cause__`/`__context__`); logs carry only the original exception class name and fixed non-sensitive event metadata. The cleanup boundary begins before snapshot coordinator startup and independently attempts retention stop, snapshot stop, and engine dispose — class-only cleanup logs, and cleanup failures never replace the primary startup/body error (with no primary error, all steps run before the first cleanup error surfaces). An initial failure creates no periodic retention task, registers no dirty state, and performs no same-process debounce/cleanup upload; recovery is a fresh entrypoint/revision boot followed by the strict initial attempt. After a successful start, periodic sweep failures remain class-name-only/nonfatal and the next interval runs.
- **Periodic retention republish (#572, [MADR-0032](../../adr/0032-durable-longitudinal-memory-snapshot-store.md) Amendment 0003):** only a post-startup retention attempt that committed deletions `> 0` and requires publication calls the existing `SnapshotCoordinator.mark_dirty()` immediately before its immediate `publish_now()` attempt; the strict initial path never registers dirty state or background retry. Success advances generation through the captured target and writes boot state while newer concurrent writes stay dirty; a clean coordinator performs no redundant debounce or shutdown upload. Transient or repeated failure leaves generation/flushed unchanged, dirty set and publication enabled; the existing debounce loop repeats at its configured interval (not a new retry loop) and shutdown makes one best-effort flush attempt. `412` hard-disables and clears pending state via `flushed_seq = dirty_seq` with no further upload, clobber, or noncurrent fallback. Zero-deletion sweeps never clear pending state and are not the recovery driver; explicit user-purge `publish_now`-when-clean behavior is unchanged.
- **Exposure & erasure boundaries (`C5`/`C6`):** local SQLite deletion commits before durable generation advancement; a successful `ifGenerationMatch` upload advances the canonical live object's generation, and only then is the sweep durable. A failed initial or periodic republication leaves the canonical live object at its previous generation — stale-live ciphertext of the purged rows — until a later successful publication or fresh-boot republish. Dirty state and timers are memory-only and do not survive restart; the deletion-commit→dirty-registration crash window, `SIGKILL` loss of memory-only pending state and best-effort shutdown limits are explicit residuals. A sustained publication outage can leave stale ciphertext in the live object indefinitely; historical noncurrent/soft-deleted generations retain purged ciphertext only within the bounded ≤14-day-plus-propagation lifecycle, which does not cap that live exposure. Never claim instant erasure. Fresh-boot recovery is `boot-restore` followed by the strict initial sweep/republish before readiness (failure aborts startup). Explicit purge `200`-only-after-durable-overwrite / static `503`, `412` hard-disable and no-noncurrent-fallback (C6 anti-clobber) are unchanged.

---

### 1.3 Scenario: Local Prod Release-Verified Auto-Update Tick & Rollback ([MADR-0024](../../adr/0024-always-on-prod-lane-release-verified-auto-update.md))

- **Trigger:** Workstation `systemd` user timer `coach-web-update.timer` fires every 5 minutes, invoking oneshot `coach-web-update.service` (`scripts/prod_update.py`).
- **Preconditions:** Local `prod` stack (`compose.yaml` + `compose.prod.yml`, `127.0.0.1:8000`) is managed by `coach-web.service` with a digest-pinned `COACH_WEB_IMAGE` in `.env.prod`.

```mermaid
sequenceDiagram
    participant Timer as systemd coach-web-update.timer
    participant Updater as scripts/prod_update.py
    participant GH as GitHub API & GHCR
    participant Compose as Docker Compose (coach-web-prod)

    Timer->>Updater: Trigger 5-min poll tick (flock single-instance lock)
    Updater->>GH: Fetch latest published GitHub Release (vX.Y.Z)
    alt Already on target digest or no new release
        Updater-->>Timer: Exit 0 (no-op)
    else New semantic release detected
        Updater->>GH: Verify tag commit on main + durable deep-validation: success
        Updater->>GH: Resolve ghcr.io/fpittelo/coach-web:vX.Y.Z -> exact @sha256 digest
        Updater->>Compose: Backup .env.prod -> write new COACH_WEB_IMAGE digest -> compose up -d
        Updater->>Compose: Poll http://127.0.0.1:8000/health until 200 OK
        alt Health probe green
            Compose-->>Updater: Record updated release state
        else Pull / startup / health failure
            Updater->>Compose: Restore previous .env.prod digest & compose up -d (auto-rollback)
            Updater-->>Timer: Exit non-zero (logged to journald)
        end
    end
```

- **Cloud Run Rollback Path:** Every `cloud-run-deploy.yaml` run records the pre-deploy `latestReadyRevisionName` (`coach-web-NNNNN-xxx`); rollback is a single traffic shift (`gcloud run services update-traffic coach-web --to-revisions=<prev>=100`) or `git revert` on `main`.

---

### 1.4 Scenario: Accepted Browser Dictation & Review-Before-Send ([MADR-0047](../../adr/0047-browser-voice-dictation.md))

- **Status:** implemented in #563 (PR #574); AC9 merge/closeout residuals are recorded on #563. Production-release residual acceptance is a separate gate, not an implementation-status marker.
- **Trigger / preconditions:** secure context and an available browser `SpeechRecognition` implementation; fresh explicit opt-in for every session; acknowledged inline notice before the first capture after each page load.

```mermaid
sequenceDiagram
    actor Athlete as @fpittelo
    participant Composer as Browser Composer
    participant Speech as Browser/OS Recognition
    participant App as FastAPI
    participant LLM as OpenRouter / routed LLM
    participant Store as Encrypted Transcript

    Athlete->>Composer: Microphone click (first after page load)
    Composer-->>Athlete: Inline privacy notice — no audio capture
    Athlete->>Composer: Explicit Start dictation
    Composer->>Speech: Start fresh recognition session
    Speech->>Speech: Audio processed on-device or by vendor (not determined)
    Speech-->>Composer: Interim/final recognition text only
    Athlete->>Composer: Review and edit text
    alt Cancel, reset, pagehide, stream or helper cancellation
        Composer->>Speech: Invalidate generation before abort()
        Speech-->>Composer: Late callbacks ignored
    else Interim-only Submit
        Composer->>Speech: Invalidate and discard interim text
        Composer->>Composer: Re-check input.trim() = empty — zero POST
    else Explicit Send/Enter with reviewed non-empty text
        Composer->>App: Existing POST /api/agent/stream exactly once
        App->>LLM: Existing sanitized chat flow
        App->>Store: Existing Fernet-encrypted transcript flow
    end
```

- **Postconditions / failure modes:** no Coach Web request occurs during recognition and no raw audio is received, uploaded, stored, or logged by Coach Web. There is no auto-send, background listening, or automatic restart. Static errors preserve typed fallback; submit/reset/stream/pagehide/helper cancellation invalidates before `abort()` and ignores late callbacks. Vendor copies are outside Clear memory/purge, and the stored turn is reviewed text rather than original audio (repudiation/audit limitation). If vendor routing is unobservable, evidence records **not determined**; no locality, retention, region, or support claim is inferred from feature detection, DevTools, or CSP.

---

## 2. Deployment View

### 2.1 Production Topology — GCP Cloud Run (`coach-web-509209`, `europe-west6`)

Governed by [MADR-0027](../../adr/0027-cloud-run-production-operating-model.md) (Amendments 0001–0006), [MADR-0031](../../adr/0031-public-landing-surface-with-iap-unchanged.md), [MADR-0032](../../adr/0032-durable-longitudinal-memory-snapshot-store.md), and [MADR-0033](../../adr/0033-retire-github-mcp-sidecar-two-container-pod.md), deployed exclusively via the approval-gated keyless WIF workflow `.github/workflows/cloud-run-deploy.yaml` (`gcp-cloud-run` GitHub Environment):

| Node / Resource | Hosted Artifacts & Scaling | Identity & Access Posture |
| :--- | :--- | :--- |
| **Cloud Run Service: `coach-web`** (`europe-west6`) | 2-container pod (`coach-web` `:8080`, `coach-mcp` `:8000`; MADR-0033/#443) + 256 MiB in-memory `/data` `emptyDir`; `minScale=0`, `maxScale=1`, `timeoutSeconds=3600`, `@sha256` digest-pinned GHCR images. | Runtime SA `coach-web-runtime@` holds **zero** project roles, 5 per-secret `secretmanager.secretAccessor` bindings (count amended 6 → 5 by Am. 0006 / MADR-0033 C5), and bucket-scoped `coachWebSnapshotObjectActor`. Direct-on-service IAP enabled; `roles/run.invoker` == `{IAP service agent}` only. |
| **Cloud Run Service: `coach-web-landing`** (`europe-west6`) | Single shell-free distroless container (`gcr.io/distroless/static-debian12:nonroot`, UID `65532`, `landing/server.go`); `minScale=0`, `maxScale=2`, `timeoutSeconds=10`, `128Mi`, zero env vars, `@sha256` digest-pinned. | Dedicated zero-role SA `coach-web-landing@` (zero project roles, zero SA keys). Public static entry: `roles/run.invoker` == `{allUsers}` only, `iap-enabled` absent, constant CTA to canonical console origin. |
| **GCS Bucket: `gs://coach-web-509209-snapshots`** (`EUROPE-WEST6` regional) | Single canonical object `snapshots/coach.db.fernet` (whole-file Fernet ciphertext). | `UBLA=true`, `PAP=enforced`, Versioning (`numNewerVersions=2`, `daysSinceNoncurrentTime=7` Delete rules), 7d Soft Delete (`604800s`); all `legacyBucket*` bindings scrubbed; exact 2 custom-role bindings (`coachWebSnapshotObjectActor`, `coachWebSnapshotBucketReader`). |
| **Deploy Identity: `coach-web-deployer@`** (Keyless GitHub OIDC WIF) | Executes `.github/workflows/cloud-run-deploy.yaml` pre/post-deploy fail-closed gates and `gcloud run services replace`. | Zero project-level `run.admin` or `iap.admin` (both resource-scoped to individual services per Am. 0002 & Am. 0005); project-level read-only `resourcemanager.viewer` + 1-permission custom `coachWebProjectIamViewer`; per-secret metadata-only `secretmanager.viewer`. |

### 2.2 Local Workstation Topology — VIDAR Docker Compose Lanes

Governed by pre-MADR ADR-007 (`03` §5) and [MADR-0024](../../adr/0024-always-on-prod-lane-release-verified-auto-update.md); all host bindings are strictly loopback (`127.0.0.1`), sidecars publish zero host ports, and `COACH_SNAPSHOT_BUCKET` is unset so SQLite persists directly on per-lane named Docker volumes:

| Lane | Compose Files | Host Binding | Image Source | Auth Mode | Purpose |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`dev`** | `compose.yaml` + `compose.dev.yml` | `127.0.0.1:8100` | Local source build (`target: runtime`) | `AUTH_ENABLED=false` | Local feature development & smoke testing |
| **`qa`** | `compose.yaml` + `compose.qa.yml` | `127.0.0.1:8200` | `ghcr.io/fpittelo/coach-web:qa` | `AUTH_ENABLED=false` | Pre-tag release-candidate validation on `main` |
| **`prod`** | `compose.yaml` + `compose.prod.yml` | `127.0.0.1:8000` | Digest-pinned `vX.Y.Z` (`systemd` auto-updated) | `AUTH_ENABLED=true` (OIDC) | Always-on local workstation cockpit |
