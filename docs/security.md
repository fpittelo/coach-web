# 🔒 Security & Privacy Policy

## Swiss nLPD (FADP) Compliance

Coach Web processes **biometric and health-related personal data** (resting heart rate, HRV, sleep duration, training load metrics) originating from the Intervals.icu API.

This data is subject to the **Swiss Federal Act on Data Protection (nLPD / FADP)** and the **Cantonal (CH-VD)** data protection regulations.

**Local-first posture (ADR-007, 2026-10-03):** dev, qa, and prod run on the local workstation in loopback-only Docker lanes — biometric data storage and processing never leave the host. The former `europe-west6` cloud residency argument is retired with the GCP topology; the residual cross-border consideration is the OpenRouter LLM call (assessed in #112). The authoritative threat model for this topology is the **Local STRIDE model** below; the retired v0.6.0 cloud model is retained as a clearly-delimited historical appendix.

---

## Access-Control Boundary (ADR-007; OIDC implementation from #65)

**Loopback binding is the primary access control; the Google OIDC email whitelist is defense-in-depth.** All lanes bind `127.0.0.1` only — the application is unreachable from the network by construction. On the prod lane, OIDC adds an authentication layer on top (the lane that can mutate real data via direct single-event CRUD and the weekly `POST /api/week/approve` batch); dev/qa run `AUTH_ENABLED=false`:

- **Google OIDC authorization-code flow** (`/auth/login` → `/auth/callback`): ID tokens are verified as RS256 against the Google JWKS with pinned issuer (both documented Google `iss` forms accepted), pinned audience, single-use nonce binding and a mandatory `email_verified` claim.
- **Whitelist enforcement**: only emails in `AUTH_WHITELIST_EMAILS` (default: `frederic.pitteloud@gmail.com`) may obtain a session — checked at login **and** re-checked on every authenticated request (403 otherwise). An empty whitelist rejects everyone (fail closed).
- **Stateless sessions**: short-lived HS256 JWTs (`iss=coach-web`, `aud=coach-web`, ≥32-byte key) carried in an `HttpOnly; Secure; SameSite=Lax` cookie. No server-side session store — nLPD ephemeral posture.
- **Fail-closed configuration**: `AUTH_ENABLED=true` without client credentials or with a short session secret refuses to boot. Auth is opt-in (`AUTH_ENABLED=false` locally, default).
- **Logout CSRF safety**: `/auth/logout` is POST-only (GET returns 405).
- **Host allowlist (DNS rebinding, #112)**: `TrustedHostMiddleware` rejects any request whose `Host` header is not in `TRUSTED_HOSTS` (default `localhost`, `127.0.0.1`) with **400**. This is critical while dev/qa run `AUTH_ENABLED=false`: without it, a malicious website could resolve a hostname to `127.0.0.1` and reach the loopback service same-origin.

### Cookie `Secure` flag over loopback

Session (`cw_session`) and OIDC-state (`cw_oidc_state`) cookies are set with
`HttpOnly; Secure; SameSite=Lax`. Over the local plain-HTTP topology this is
safe because modern browsers treat loopback as a **trustworthy origin**:

| Browser | Loopback `Secure` cookie over `http://localhost` | Notes |
|:---|:---|:---|
| Chromium ≥ 89 | ✅ sent | `http://localhost` / `http://127.0.0.1` are potentially-trustworthy origins |
| Firefox ≥ 75 | ✅ sent | same loopback exception |
| Safari | ❌ dropped | no localhost exception — session/OIDC-state cookies are not stored over plain HTTP |

`AUTH_COOKIE_SECURE` (default `true`) controls the flag. It exists so a future
plain-HTTP **non-loopback** deployment can be configured; it must never be set
`false` in the loopback topology. Safari users must use a TLS-terminating
front-end (or a browser with the loopback exception) for OIDC login.

### Data Flow & Minimization

```mermaid
graph LR
    subgraph "Data Sources"
        INTERVALS["Intervals.icu API<br/>🫀 biometric data"]
        GOOGLE["Google OIDC<br/>identity only (email claim)"]
    end

    subgraph "coach-web Container (local Docker lane)"
        APP["FastAPI App<br/>whitelist middleware (defense-in-depth)"]
    end

    subgraph "MCP Sidecar (coach-net)"
        MCP["coach-mcp<br/>holds Intervals.icu API key"]
    end

    subgraph "Browser (whitelisted owner only)"
        BROWSER["Alpine.js SPA<br/>stateless session cookie<br/>no localStorage / IndexedDB"]
    end

    GOOGLE -->|"verified ID token"| APP
    BROWSER -->|"HTTP loopback + session cookie"| APP
    APP -->|"SSE"| MCP
    MCP -->|"biometric metrics"| APP
    APP -->|"rendered HTML"| BROWSER
```

### Key Principles

| Principle | Implementation |
|:---|:---|
| **Data minimization** | Only pertinent metrics are fetched (FTP, HR, HRV, CTL/ATL/TSB, sleep) |
| **Purpose limitation** | Data is used solely for athletic coaching and training visualization |
| **Ephemeral storage** | No persistent client-side storage. No `localStorage`, no `IndexedDB`; the only cookies are the short-lived session and OIDC-state cookies (identity binding, never biometric data) |
| **Single-tenant** | The whitelist admits exactly one Google account; no roles, no multi-user model |

### Accepted Browser Dictation Boundary ([MADR-0047](adr/0047-browser-voice-dictation.md))

**Status:** implemented in #563 (PR #574); AC9 merge/closeout residuals are recorded on #563. Production-release residual acceptance is a separate gate, not an implementation-status marker.

- **Data flow:** browser microphone → browser/OS recognition (on-device or vendor-hosted; locality **not determined**) → recognition text only in the composer → user review/edit → explicit Send/Enter → existing single dispatch to `POST /api/agent/stream` → existing OpenRouter/routed-LLM processing → existing encrypted transcript and retention flow. Recognition callbacks never send.
- **Consent:** fresh explicit opt-in for every recognition session; the first microphone click after each page load opens an acknowledged inline notice and starts no capture. No background listening, wake word, automatic restart, or auto-send.
- **Coach Web boundary:** Coach Web adds no raw-audio receipt, upload, storage, or dictation-specific audio/transcript logging. The browser/OS vendor may be an additional processor/subprocessor; its locality, retention, logging, training, subprocessors, and region vary by browser/OS/version/language/settings and are not verified by Coach Web.
- **Residual limitations:** vendor-side copies are outside Clear memory/purge and deletion is governed by vendor terms. Speech-to-text mistakes create a repudiation/audit limitation because the stored turn is the reviewed text, not the original audio.
- **Claim and evidence discipline:** no claim of local-only/on-device processing, zero vendor retention/logging/training, Swiss-only processing, CSP as a recognition-privacy control, or Clear memory deleting vendor copies. No browser support matrix is claimed until the #563 manual matrix and applicable vendor terms are complete. Unobservable vendor routing is recorded **not determined**, never inferred from feature detection, DevTools, or CSP.

---

## Cloud Run Zero-Trust Access & Edge Posture (MADR-0027; verified #317)

The production deployment on Cloud Run (project `coach-web-509209`, `europe-west6`, always-on scale-to-zero — MADR-0021 hybrid model + MADR-0027) enforces access through **two independent, fail-closed layers**; the app-level gate is never the sole control:

- **Layer 1 — IAP platform edge (MADR-0027 D2):** `roles/iap.httpsResourceAccessor` is bound to `frederic.pitteloud@gmail.com` and the WIF deploy SA (smoke identity) **only**; Cloud Run invoker is granted to the IAP service agent alone, so the app cannot be reached by bypassing IAP. Unauthenticated requests are redirected to Google sign-in (302) or rejected (403) before the application; any identity outside the binding is rejected at the edge. **Machine-identity note (#317 AC3 C5, accepted):** the deploy SA is an **IAP-passing machine identity** — the edge does not admit human identities only (an accepted property of MADR-0027 D2, not a defect). It is compensated at the application boundary: with an IAP-passing token but **no app session**, every `/api/*` request is rejected with **401** (verified in the matrix below), so the machine identity reaches only the value-free public surface, never data.
- **Layer 2 — in-app OIDC whitelist (defense-in-depth):** `AUTH_ENABLED=true`, `AUTH_WHITELIST_EMAILS='["frederic.pitteloud@gmail.com"]'`; enforced at login and re-checked on every authenticated request; an empty/none whitelist rejects everyone (fail closed).

### Verified access matrix (live, 2026-11-21 — full transcript on issue #317)

| Probe | Expected | Observed |
|:---|:---|:---|
| Unauthenticated `GET /`, `/api/*`, `/health` | 302 → Google sign-in (IAP edge; app never reached) | 302 + `x-goog-iap-generated-response: true` |
| Unauthenticated spoofed `Host` (`evil.example.com`, `localhost`) | never routed to the service | GFE edge 404 |
| Authorized `GET /health` (deploy-SA ID token, no app session) | 200 | 200 (#316 deploy smoke) |
| Authorized `GET /api/*` (IAP pass, no app session) | 401 (app boundary) | 401 (#316 smoke + request logs) |
| PO browser OIDC login → session | session issued, API 200s | `/auth/login` 302 → `/auth/callback` 302 → 200s on `/`, `/api/*` (request logs) |
| Any other Google identity | 403 at IAP edge | policy audit: 2 bound principals; app whitelist fail-closed proven by unit tests + live config audit |

### Edge posture (MADR-0027 D4)

- **`FORWARDED_ALLOW_IPS=*`:** safe under Cloud Run because, per Google's IAP-for-Cloud-Run documentation, once IAP is enabled direct-on-service **IAP routes all traffic bound for the service** (https://docs.cloud.google.com/run/docs/securing/identity-aware-proxy-cloud-run) — the Google Frontend/IAP is the ingress for every request, and the app is not reachable by bypassing it. uvicorn therefore trusts the platform proxy's `X-Forwarded-Proto: https` for correct redirect URIs. The Dockerfile default stays `127.0.0.1,::1` — local lanes unchanged (#112).
- **`TRUSTED_HOSTS` (deployed):** the app-level host allowlist (DNS-rebinding mitigation, #112) is retained behind IAP as defense-in-depth — a spoofed Host reaching the app is rejected with 400. The deployed value is the **explicit two-host enumeration** `["coach-web-afff35tqxq-oa.a.run.app", "coach-web-853194930683.europe-west6.run.app"]` (both Cloud Run URL forms, rendered by the deploy lane per #407/#409 — superseding the wildcard `["*.run.app"]` observed at the #317 audit; the explicit list additionally denies the multi-form-host confusion class fixed by the #406/#410 canonical-host middleware). Exact paths `/health`, `/healthz` are probe-only exemptions (exact-match, no traversal bypass, #316).
- **Persistence posture (D3, amended by MADR-0027 Amendment 0004 / MADR-0032 — implemented in #417; strict initial startup #571 / MADR-0032 Amendment 0002; periodic retention republish #572 / Amendment 0003):** `/data` is a local tmpfs mount (`emptyDir: medium: Memory`) so SQLite WAL never runs over GCS FUSE, and `db.py`/`aiosqlite` WAL semantics are untouched. Durability is provided by the snapshot layer: the container entrypoint runs `python -m coach_web.snapshot boot-restore` **before** `alembic upgrade head` — a confirmed `404` initializes an empty generation-0 store, while a present object is downloaded pinned to its exact generation, authenticated/decrypted with `Fernet(DATA_ENCRYPTION_KEY)` **before SQLite parses any byte**, `PRAGMA integrity_check`-ed, then atomically activated; ANY other outcome (5xx/timeout, 401/403, missing/invalid key, `InvalidToken`, integrity failure, malformed JSON) hard-disables publication and exits non-zero, so an empty database can never boot over the durable copy (C2/C6). Committed writes are checkpointed after a 60 s debounce (`COACH_SNAPSHOT_DEBOUNCE_SECONDS`) and flushed on `SIGTERM`; every upload is a whole-file Fernet token of a WAL-safe `VACUUM INTO` snapshot sent with `ifGenerationMatch`, and a `412` permanently disables the stale instance's uploads rather than overwriting a newer writer. `POST /api/conversation/purge` compacts and synchronously overwrites the live object before answering 200 (redacted 503 otherwise). **Fail-closed initial durability startup (#571):** the app lifespan awaits snapshot-coordinator startup, the initial conversation-retention sweep, and any required republication (bucket configured **and** deletions `> 0`) before readiness; zero deletions needs no upload, and bucket-disabled local lanes remain a no-op. Any initial failure aborts readiness with the fixed sanitized `StartupDurabilityError` (pinned static message; no raw message, SQL, path, user data, key or ciphertext, and no `__cause__`/`__context__`), logs only the original exception class name and fixed non-sensitive event metadata, and attempts cleanup independently (class-only logs; primary error preserved). An initial failure registers no dirty state and causes no same-process retry. **Periodic retention republish (#572, MADR-0032 Amendment 0003):** only after a post-startup retention attempt commits deletions `> 0` and requires publication, the existing `SnapshotCoordinator.mark_dirty()` is called immediately before the immediate `publish_now()` attempt; the strict initial path never registers dirty/background retry, and no duplicate retention-owned pending flag, task, timer, backoff, or retry loop is introduced. On success the upload uses the tracked `ifGenerationMatch` expected generation, advances generation and `flushed_seq` through the captured target, and writes boot state while newer concurrent writes remain dirty; a clean coordinator causes no redundant debounce or shutdown upload. On transient or repeated failure generation/`flushed_seq` stay unchanged, dirty remains set and publication remains enabled; the existing debounce loop repeats at its configured interval and shutdown makes one best-effort flush attempt; periodic retention remains class-only/nonfatal and never logs purge/durability success before confirmed publication. A `412` conflict hard-disables publication and clears pending state through `flushed_seq = dirty_seq`, with no clobber, further upload, or noncurrent fallback; explicit purge still returns static `503`. Later zero-deletion sweeps never clear pending state and are not the recovery driver; explicit user-purge `publish_now`-when-clean behavior is unchanged. Dirty state and timers are memory-only; the deletion-commit→dirty-registration crash window, `SIGKILL` loss of pending state, and best-effort shutdown limits are explicit residuals. Recovery is a fresh entrypoint/`boot-restore` followed by the strict initial attempt, which re-deletes still-expired rows from the restored pre-purge snapshot and republishes before readiness (failure aborts startup). Local SQLite deletion commits before durable generation advancement; failed initial or periodic republication leaves the canonical live object at its previous generation (stale-live ciphertext of purged rows), and a sustained publication outage can leave that live exposure indefinite — the ≤ 14-day-plus-propagation lifecycle horizon applies to historical noncurrent/soft-deleted generations and does not cap live exposure; never claim instant erasure. C6 anti-clobber (`ifGenerationMatch`, `412` hard-disable, no noncurrent fallback) is unchanged. Bucket topology: dedicated regional `EUROPE-WEST6` bucket `coach-web-509209-snapshots` (`UBLA=enabled`, `PAP=enforced`, HTTPS-only JSON API, object key `snapshots/coach.db.fernet`), Versioning bounded by two noncurrent `Delete` rules (`numNewerVersions=2` AND `daysSinceNoncurrentTime=7`) plus 7-day Soft Delete (≤14-day historical horizon; C1/C5). `COACH_SNAPSHOT_BUCKET` is empty by default, so the local Docker lanes keep their pre-#417 behavior with zero regression (C1–C6). Intervals.icu remains the domain SSOT (#190); durable plan storage is the encrypted snapshot store (MADR-0032) — the former GitHub plan-write path is retired (MADR-0033).

### Public static landing surface (MADR-0031 C1–C7; #427)

The public entry surface (`coach-web-landing`, `europe-west6`) serves exactly four static assets — the reused `landing.html`, `disclaimer.html` and `privacy.html` documents plus `landing.css`, and the canonical CTA to the console — from a minimal stdlib-only Go container embedded via `//go:embed` (source assets untouched in git; the build stage rewrites the relative CTA to the CONSTANT `https://coach-web-afff35tqxq-oa.a.run.app/auth/login` and fails the build on drift, and the two legal pages are asserted console-link-free and hash-logged). It holds **no data, no secrets, no API, no cookies and no console path space** (`/auth/*`, `/api/*`, `/health*` → 404), so its blast radius is "public marketing and legal pages", not C2 health data. The console service's IAP posture is bit-for-bit unchanged — the entire point of MADR-0031.

| MADR-0031 condition | Implemented control |
|:---|:---|
| **C1/C2** zero-role identity | Dedicated SA `coach-web-landing@coach-web-509209.iam.gserviceaccount.com` with **ZERO** project-level roles, **ZERO** user-managed keys and an SA policy of exactly the deployer `serviceAccountUser` + `serviceAccountViewer` bridge (Am. 0003 G2 mirror); asserted fail-closed pre-deploy (project policy + SA policy + keys read-backs) |
| **C3** invoker/IAP posture | `coach-web-landing` invoker == exactly `allUsers` (the `--allow-unauthenticated` semantic per https://docs.cloud.google.com/run/docs/authenticating/public), **no** `run.googleapis.com/iap-enabled` annotation; the console invoker stays exactly {IAP service agent} (unchanged gate); any other member/role on the landing policy fails closed |
| **C4** resource-scoped grants | Deploy `roles/run.admin` scoped to the `coach-web-landing` service only; `roles/iap.admin` re-scoped project-level → `coach-web` webServices resource (MADR-0027 Amendment 0005); the `TestIamPermissions` deploy gate asserts neither project-level `run.admin` nor `iap.admin` (`iap.web.setIamPolicy`, `iap.projects.updateSettings` absent) |
| **C5** hardening & bounds | Digest-pinned distroless static:nonroot (UID 65532, no shell), zero env vars / zero `GOOGLE_APPLICATION_CREDENTIALS`, `maxScale=2` + `timeoutSeconds=10` + 128Mi/1000m, explicit `Cache-Control: public, max-age=300` (value-free static content, zero cookies, no CDN in the path) and zero `Set-Cookie` |
| **C6** content provenance | Image pinned by digest at deploy resolution (release-class tags refused — the #411 drift guard applies to the public surface too); served HTML carries the exact canonical CTA, asserted unauthenticated at deploy time; the container logs the served-content SHA-256, matching the build-time hash |
| **C7** CTA safety | Single constant CTA target (the console canonical origin — same origin the deploy lane pins as `AUTH_REDIRECT_URI`); no redirect endpoints on the landing surface (no Host/query influence ⇒ no open redirect); visitors are rejected at the console IAP edge, and the landing copy promises no access |

**Public-surface STRIDE (proportionate, per the #413 verdict 7076175268):** *Spoofing* — no auth surface exists to spoof; the visitor sees zero Google interaction (probed unauthenticated at deploy time: no `accounts.google.com`, no `x-goog-iap` header). *Tampering* — the image is digest-pinned from the release-verified GHCR lane and the served content hash is provenance-logged; a content swap is detectable against the build log. *Repudiation* — no logging of visitor data (static value-free responses; Cloud Run request logs only). *Information disclosure* — the surface carries no data; cookies on the console remain host-only (`#406/#410` middleware), so nothing crosses origins. *Denial of service* — scale-to-zero with `maxScale=2`, 10 s timeout and a bounded 128Mi container; growth beyond static files (API, auth, persistence, cookies, third-party requests, CDN, custom domain, **any role granted to the landing SA**, a second public surface) requires a new MADR.

| Principal (landing surface) | Grants | Explicitly absent |
|:---|:---|:---|
| `coach-web-landing` (public service identity) | **none** — zero project-level roles, zero keys, zero token-minting grants | every role; the platform Cloud Run service agent grant is the only tolerated (recorded) exception |
| `coach-web-deployer` (landing deploy surface) | `run.admin` resource-scoped on `coach-web-landing`; `serviceAccountUser` + `serviceAccountViewer` SA-resource-scoped on `coach-web-landing@` | any project-level `run.*`/`iap.*` admin permission (TestIamPermissions gate), any secret/payload access |

### Secret & storage scoping (MADR-0027 Amendments 0001–0004; audited #317, storage delta ratified #416)

| Principal | Grants | Explicitly absent |
|:---|:---|:---|
| `coach-web-runtime` (service identity) | per-secret `secretmanager.secretAccessor` on exactly the 6 runtime secrets; plus (MADR-0032 C4, #417) bucket-scoped custom role `projects/coach-web-509209/roles/coachWebSnapshotObjectActor` = exactly `{storage.objects.create, storage.objects.delete, storage.objects.get}` on the dedicated `EUROPE-WEST6` snapshot bucket | any project-level role — no project-wide accessor, no invoker/IAP/IAM-mutation, no `storage.objects.list`/`restore`; SA-token minting denied to callers |
| `coach-web-deployer` (deploy identity) | service-scoped `run.admin`, `iap.admin`, `resourcemanager.viewer`, `serviceusage.serviceUsageConsumer`, runtime-SA `serviceAccountUser` + `serviceAccountViewer`; per-secret `secretmanager.viewer` (metadata only); plus (MADR-0032 C4, #417) project-level custom role `projects/coach-web-509209/roles/coachWebProjectIamViewer` = exactly `{resourcemanager.projects.getIamPolicy}` (the predefined `roles/resourcemanager.projectIamViewer` does not exist in GCP; @architect-ratified replacement) and bucket-scoped custom role `projects/coach-web-509209/roles/coachWebSnapshotBucketReader` = exactly `{storage.buckets.get, storage.buckets.getIamPolicy}` | every secret payload-accessor grant (removed by Amendment 0001) and every GCS object-content permission |

Each of the two containers receives only the secrets it needs (coach-web: 5 — `OPENROUTER_API_KEY`, `GOOGLE_OIDC_CLIENT_SECRET`, `AUTH_SESSION_SECRET`, `DATA_ENCRYPTION_KEY`, `COACH_MCP_AUTH_TOKEN`; coach-mcp: 2 — `INTERVALS_API_KEY` plus the **same** `COACH_MCP_AUTH_TOKEN` object, MADR-0034 F1/#467) — the app process cannot see the sidecar credential (live revision env audit, #317; 2-container pod per MADR-0033/#443). The retired v0.6.0 cloud appendix below is the historical record only; the current topology is this section plus MADR-0027.

### Durable snapshot store — implemented controls (#417, MADR-0032 C1–C6)

| Condition | Implemented control | Evidence anchor |
|:---|:---|:---|
| **C1** bucket hardening | Dedicated `gs://coach-web-509209-snapshots`: `EUROPE-WEST6` `locationType=region`, `UBLA=enabled`, `PAP=enforced`, HTTPS-only GCS JSON API v1, non-sensitive key `snapshots/coach.db.fernet` | `tests/test_snapshot.py` (`GCS_BASE_URL` is HTTPS), deploy pre-flight bucket gate |
| **C2** whole-file envelope | WAL-safe `VACUUM INTO` scratch (private `0700` directory, existing empty `0600` target — plaintext never group/other-readable during the vacuum — removed in `finally`) → whole-file `Fernet(DATA_ENCRYPTION_KEY)` → upload; the fixed restore order is **download → Fernet authenticate/decrypt → `PRAGMA integrity_check` → `alembic upgrade head` (on the staged `0600` file) → atomic activation (`os.replace` last)**; `publish_enabled=true` is written only after both the integrity check and the migration succeed | `TestSnapshotEnvelope`, `TestSnapshotScratchPrivacy`, `TestRestoreEnvelope`, `TestDurabilityRoundTrip` |
| **C4** least-privilege IAM | Runtime: zero project-level roles, bucket-scoped `coachWebSnapshotObjectActor` (3 permissions). Deployer: bucket-scoped `coachWebSnapshotBucketReader` (2) + `coachWebProjectIamViewer` (`resourcemanager.projects.getIamPolicy` only) | `cloud-run-deploy.yaml` → "Assert snapshot store hardening and snapshot IAM (C1/C4/C5)" |
| **C5** bounded history & purge | Versioning + `numNewerVersions=2` + `daysSinceNoncurrentTime=7` + 7-day Soft Delete; synchronous purge overwrite before 200; `purge_expired` republishes immediately on a non-empty sweep; strict initial startup aborts readiness on any initial sweep/republish failure (MADR-0032 Am. 0002, #571); post-startup periodic publication marks the existing coordinator dirty before its immediate attempt, with repeating existing debounce and one best-effort shutdown flush (Am. 0003, #572) | `TestSynchronousPurge`, `TestPurgeSnapshotTrigger`, `TestStrictInitialStartup`, `TestPeriodicRepublishDirtyRetry`, `TestSnapshotCoordinator`, `TestLifespanCoordinator`, bucket lifecycle gate |
| **C6** anti-clobber | Only a confirmed `404` initializes empty; every other restore outcome exits non-zero with publication hard-disabled; all uploads use `ifGenerationMatch` and `412` disables the stale instance; no noncurrent fallback | `TestBootRestore`, `TestSnapshotCoordinator` |

**Log/error redaction:** boot and publish telemetry records the error CLASS only (`event=snapshot_boot_failed error=InvalidToken`), the generation and cipher byte count — never database bytes, plaintext, key material or object content. The initial durability startup boundary logs only the original exception class name with fixed non-sensitive event metadata (`event=retention_startup_failed`, `event=startup_failed`, `event=cleanup_failed`); the raised `StartupDurabilityError` carries only the pinned static message with no cause/context, and cleanup failures are class-only logged and never replace the primary startup/body error (#571). Periodic retention sweep failures log only the exception class name, snapshot publish errors degrade class-only, and purge/durability success is never logged before confirmed publication (#572). The purge 503 body is a static string. Boot state (`<COACH_DB_PATH>.gcs_state`) is owner-only `0600` and contains only `{generation, publish_enabled}`.


---

## Secret Boundaries

| Secret | Location (ADR-007 local-first) | Never in |
|:---|:---|:---|
| `INTERVALS_API_KEY` | coach-mcp sidecar env only (per-lane env file, #112) | coach-web app, browser, logs |
| `GITHUB_TOKEN` | **Unwired from the runtime (MADR-0033, #443):** removed from every compose file, `.env.*.example` template, Cloud Run `service.yaml` and both deploy workflows. **Retirement pending post-deploy steps (C3):** the Secret Manager object, the GitHub PAT and its IAM bindings are retired by the PO runbook (`docs/admin_guide.md` → *GITHUB_TOKEN retirement*) after the first healthy 2-container revision is verified; this row flips to **RETIRED** (with evidence) at C3 step (7) | browser, logs |
| `OPENROUTER_API_KEY` | coach-web env only (per-lane env file, #112) | browser, logs |
| `GOOGLE_OIDC_CLIENT_SECRET` | coach-web env only (per-lane env file, #112) | browser, logs, repository |
| `AUTH_SESSION_SECRET` | coach-web env only (≥32 bytes, **distinct per lane**, #112) | browser, logs, repository |
| `COACH_MCP_AUTH_TOKEN` | **Both** containers — ONE shared object (Compose: one per-lane interpolation variable into `coach-web` + `coach-mcp`; Cloud Run: one Secret Manager object referenced by the same `secretKeyRef`, 6 objects / 7 bindings). `SecretStr` at the Pydantic boundary, unwrapped only at client construction; qa/prod/Cloud Run require a non-empty, high-entropy, lane-distinct value and the sidecar healthcheck pins the `401` path (MADR-0034 F1/#467) | browser, logs, repository, SQLite, evidence output |

Secrets are injected via per-lane, per-service environment files (`chmod 600`, gitignored) and are never logged or persisted by the application. Each container receives only the secrets it needs — no shared `.env` injecting all secrets into all containers (#112). The former Secret Manager / IaC-managed secret metadata retired with the cloud topology (#111); no secret material ever reached OpenTofu state.

---

## GitHub Token Scope (retired)

The runtime GitHub Personal Access Token (`GITHUB_TOKEN`) served the retired plan-storage coupling — fetching training plan issues from, and committing approved plan Markdown to, `fpittelo/coach` via the github-mcp sidecar. **MADR-0033 retires both the sidecar and the coupling (#442/#443):** durable plan storage is the Fernet-encrypted snapshot store (MADR-0032), and the app no longer holds or reads any GitHub credential.

- **Runtime wiring:** removed everywhere (compose files, `.env.*.example`, Cloud Run `service.yaml`, both deploy workflows) by #443.
- **Outstanding retirement (C3 steps 3–7, PO runbook):** the Secret Manager object `GITHUB_TOKEN`, the GitHub PAT itself and the per-secret IAM bindings are retired only after the first healthy 2-container Cloud Run revision is verified — see `docs/admin_guide.md` → *GITHUB_TOKEN retirement* (N-1 rollback boundary per MADR-0033 C4).
- **Out of scope:** GitHub Actions' built-in `secrets.GITHUB_TOKEN` (GHCR login) and the developer `GITHUB_PERSONAL_ACCESS_TOKEN` are different credentials and are not part of this retirement.

---

## OpenRouter Cross-Border Assessment (nLPD, issue #112)

> **Status: assessment with recommended actions — not implemented controls.**
> Local-first (ADR-007) fixes **storage** residency; it does **not** change
> **processing** residency. The coach agent sends biometric context to
> OpenRouter (US-based routing to upstream LLM providers), which is the
> dominant residual nLPD risk.

### (a) Transfer inventory — what reaches OpenRouter

| Field | Source | Sensitivity |
|:---|:---|:---|
| Athlete identity (name / Intervals.icu athlete id) | Intervals.icu via coach-mcp | Personal data |
| Training metrics (FTP, HR, HRV, CTL/ATL/TSB, sleep) | Intervals.icu via coach-mcp | **Health/biometric data (nLPD Art. 5(c))** |
| Plan text / prompts (may embed the above) | coach-web agent | Derived personal data |
| Model + attribution headers (`X-Title`, `HTTP-Referer`) | coach-web | Non-personal |

The API key and session material are **never** sent to OpenRouter.

### (b) Legal basis approach

- Single data subject who is also the controller (self-coaching): the
  processing is within the owner's own sphere. Document a **DPIA-lite** note
  recording purpose (athletic coaching), categories (health metrics), recipients
  (OpenRouter + routed LLM provider), and retention (none server-side by the
  app; provider retention governed by its policy).
- Swiss nLPD Art. 6 (lawfulness / good faith) and Art. 31 (data security)
  principles: purpose limitation, proportionality, and appropriate safeguards.
- Cross-border disclosure to a US recipient requires either an adequacy
  decision, standard data-protection clauses, or **explicit consent**; for a
  single self-controller the pragmatic basis is documented legitimate interest
  plus minimization (below).

### (c) Minimization options (candidate follow-up)

1. **Pseudonymize athlete identity** before the LLM call (replace name/athlete
   id with a stable opaque token).
2. **Strip non-essential metrics** — send only the fields the current coaching
   question needs (e.g. omit sleep/HRV when planning intervals).
3. **Local model fallback** for sensitive turns (out of scope now; note as a
   future option).

These are **recommended actions**, tracked as a follow-up; no minimization is
implemented in this change.

### (d) Provider DPA reference requirement

Before relying on OpenRouter for health data, record a reference to the
provider's Data Processing Agreement / sub-processor list and its retention
terms in the project's compliance notes. Until then, treat the transfer as an
**accepted residual risk** for a single-tenant personal application.

---

## Container Hardening

- **Non-root execution**: Runs as unprivileged user `coach-web` (`UID:GID 10001:10001`)
- **Multi-stage build**: Final image contains only runtime dependencies, no build tools
- **Minimal base image**: `python:3.12-slim` (Debian slim, not full)
- **No shell access**: `ENTRYPOINT` runs `uvicorn coach_web.app:create_app --factory`, not `/bin/bash`
- **Read-only filesystem**: Container filesystem mounted read-only where possible
- **Certifi trust-store floor guard (CVE-2026-144304 / GHSA-6q48-6c7w-9gw2, #530, #533):**
  - **Builder and runtime fail-closed checks:** both image stages run explicit non-`assert` Python guards (`python -m coach_web.trust_guard version --site-packages ...`) requiring installed `certifi>=2026.10.19`; `PYTHONOPTIMIZE=1` cannot disable them. The runtime guard runs **after** `COPY --from=builder /install/wheels /app/site-packages` and inspects that shipped distribution.
  - **Built-image trust probe:** `python -m coach_web.trust_guard probe --site-packages /app/site-packages` verifies the installed certifi bundle (the `httpx` default trust store) and the runtime system trust store used by `httpx2`/`truststore`; it enumerates the OS store for the truststore branch and requires a plain `ssl.SSLContext`'s DER fingerprint set to equal the verified system store, so a type check alone is not CA-set evidence. It enumerates binary DER certificates, requires non-empty CA sets, hashes DER values with SHA-256, and fails closed on missing/malformed version metadata, enumeration errors, equivalence failures, or unexpected context types. The revoked `emSign ECC Root CA - G3` identity is rejected by exact DER SHA-256 `86a1ecba089c4a8d3bbe2734c612ba341d813e043cf9e8a862cd5c57a36bbe6b` (commonName is descriptive metadata only). The former `except NotImplementedError: return` success path is removed.
  - **Verification procedure:** build locally with rootless Podman (`podman build -t localhost/coach-web:local .`), then run `podman run --rm --entrypoint python localhost/coach-web:local -m coach_web.trust_guard probe --site-packages /app/site-packages`. Record only redacted evidence: image and runtime base digests, installed certifi version, non-empty CA counts, and fingerprint-absence results.
  - **Residual (mutable-base/floating-pip residual):** `python:3.12-slim` is mutable and the Dockerfile builds the wheel (`python -m build --wheel`) then runs `pip install --no-cache-dir --target=/install/wheels dist/*.whl` without consuming `uv.lock`, so pip resolution can float within `certifi>=2026.10.19` (base-image pinning was not selected with this option). The guard/probe covers the selected certifi/truststore path only; certifi-selected-path clearance remains limited (C1–C9 and COND-1…COND-11 are not waived), and production release/cutover remains gated on separate `@cyber-security` clearance and PO approval. **Re-triage 2027-01-03.**

---

## STRIDE Threat Model — Local Topology (ADR-007, v0.8.0)

> **Authoritative model.** This replaces the v0.6.0 Cloud Run STRIDE analysis as the current threat model. The cloud model is retained as a clearly-delimited historical appendix at the end of this document (it records the retired release's analysis and must not be silently deleted).

### Trust Boundaries

```mermaid
graph TD
    subgraph "Workstation (single user, LUKS full-disk encryption)"
        subgraph "Untrusted local actors"
            LOCAL["Any local process / user"]
            SITE["Malicious website (DNS rebinding)"]
            BROWSER["Owner browser"]
        end
        subgraph "Docker host"
            DOCKERD["dockerd / docker group<br/>root-equivalent"]
            subgraph "Lane bridge network (coach-net)"
                WEB["coach-web :8000<br/>published 127.0.0.1 only"]
                MCP["coach-mcp :8000<br/>no published ports"]
            end
        end
        ENVFILES["Per-lane env files<br/>chmod 600 · gitignored"]
    end
    subgraph "External services"
        GOOGLE["Google OIDC"]
        OPENROUTER["OpenRouter (US routing)"]
        INTERVALS["Intervals.icu"]
    end
    LOCAL -->|"loopback TCP"| WEB
    SITE -->|"DNS rebinding → 127.0.0.1"| WEB
    BROWSER -->|"http loopback + session cookie"| WEB
    DOCKERD -->|"root-equivalent"| WEB
    WEB -->|"bridge DNS"| MCP
    WEB -->|"HTTPS"| GOOGLE
    WEB -->|"HTTPS"| OPENROUTER
    MCP -->|"HTTPS"| INTERVALS
    ENVFILES -->|"env injection"| WEB
```

### Boundary B1 — Local processes/users → loopback service

| STRIDE | Threat | Mitigation |
|:---|:---|:---|
| **Spoofing** | Any local process or user reaches `127.0.0.1:<port>` and impersonates the owner | Loopback binding is the primary control; on prod, Google OIDC + `AUTH_WHITELIST_EMAILS` re-checked on every request (403). Single-user workstation is the trust assumption. |
| **Elevation of Privilege** | A local unprivileged process uses the app as a confused deputy to reach sidecars/secrets | Sidecars publish no host ports; secrets are scoped per service; the app never exposes secret material. |
| **Information Disclosure** | A local process reads biometric data from the API | Accepted local trust assumption (single user); OIDC on prod; no multi-user model. |

### Boundary B2 — DNS rebinding → loopback

| STRIDE | Threat | Mitigation |
|:---|:---|:---|
| **Spoofing** | A malicious website resolves a hostname to `127.0.0.1` and reaches the service same-origin (critical while dev/qa run `AUTH_ENABLED=false`) | `TrustedHostMiddleware` rejects any `Host` not in `TRUSTED_HOSTS` (default `localhost`, `127.0.0.1`) with **400** (implemented #118). |
| **Tampering** | Cross-origin request mutates state | `SameSite=Lax` session cookie; CORS restricted to the lane's loopback origin. |

### Boundary B3 — Docker socket / `docker` group = root-equivalent

| STRIDE | Threat | Mitigation |
|:---|:---|:---|
| **Elevation of Privilege** | Membership in the `docker` group (or access to `/var/run/docker.sock`) is root-equivalent: a member can mount the host filesystem into a container | **Accepted local trust assumption**, documented. The workstation is single-user; the owner is the only `docker` group member. Containers run non-root, read-only rootfs, `cap_drop: ALL`, `no-new-privileges`. |
| **Tampering** | A compromised container escapes to the host | Hardened runtime (non-root, read-only, dropped caps); no privileged containers; no host mounts. |

### Boundary B4 — coach-web → sidecar on the lane bridge network

| STRIDE | Threat | Mitigation |
|:---|:---|:---|
| **Spoofing** | Any container on the lane bridge can reach `coach-mcp` by DNS name | The sidecar publishes nothing to the host; the lane network is per-project (`<project>_coach-net`), so only containers of the same lane share it. **Authenticated since MADR-0034 F1 (#467):** every HTTP request needs `Authorization: Bearer <COACH_MCP_AUTH_TOKEN>` (constant-time compare in the sidecar; `401` otherwise), so reaching the port no longer means being able to call a tool. The token is interpolation-scoped to `coach-web` + `coach-mcp` only. |
| **Information Disclosure** | The sidecar leaks its secret to another container | Per-service secret scoping: `coach-mcp` holds `INTERVALS_API_KEY` plus the **shared** `COACH_MCP_AUTH_TOKEN` (both containers carry that one, by design); `coach-web` never receives `INTERVALS_API_KEY` (2-container pod, MADR-0033/#443 — the former github-mcp PAT scoping row is retired with the sidecar). |
| **Denial of Service** | The sidecar crashes silently passes the gate | Pre-flight asserts the exact two-service set via `docker compose ps -a` (exited containers included) and all healthchecks healthy (#113). |

### Boundary B5 — Browser → app session

| STRIDE | Threat | Mitigation |
|:---|:---|:---|
| **Tampering** | Forged/edited session cookie | HS256 JWT, ≥32-byte secret, pinned `algorithms=["HS256"]`, `iss`/`aud`/`exp`/`iat`/`sub`/`email` required, per-token `jti`. `HttpOnly; Secure; SameSite=Lax`. |
| **Spoofing (CSRF/state)** | Login-CSRF / replayed OIDC state | `state` doubles as nonce, bound to a single-use `cw_oidc_state` cookie, `compare_digest`, deleted on every callback exit. |
| **Information Disclosure** | Session/biometric data leaking to the client | No `localStorage`/`IndexedDB`; cookies carry identity only; sanitized JSON errors. |
| **Spoofing (cookie over loopback)** | `Secure` cookie dropped over plain HTTP | Chromium/Firefox treat loopback as trustworthy and send it; **Safari does not** — Safari users need a TLS front-end. `AUTH_COOKIE_SECURE` must stay `true`. |

### Boundary B6 — Plan approval & direct calendar writes: repudiation

The human-approved write boundary is the weekly batch `POST /api/week/approve` (the legacy single-workout `POST /api/plan/approve` path was retired in #468). It is state-changing (schedules workouts on Intervals.icu). Repudiation is mitigated by:

> **Historical (MADR-0033, #442/#443):** the retired single-workout `POST /api/plan/approve` flow carried a two-leg trail (Intervals.icu record + the `event=plan_approval` log line); it is no longer a write boundary (#468).

1. **Intervals.icu workout records** — scheduled workouts are queryable in the athlete's calendar (the single external write-attestation leg).
2. **Persisted weekly draft** — the approved `plan_drafts` row records the week, its status and the per-day outcomes.
3. **Local structured application logs** — container stdout captured by the Docker host; secrets never logged. **Cloud Logging is gone** (retired with the GCP topology, #111); the local log retention policy is documented in the admin guide (bounded Docker log rotation, secret redaction).

Because a single whitelisted identity is admitted, any approval is attributable to the owner by construction. **Residual:** an unattended unlocked browser could approve on the owner's behalf — accepted for a single-tenant personal app; session TTL bounded (`AUTH_SESSION_TTL_SECONDS=3600`).

**Direct conversational calendar writes (#466, MADR-0034):** `intervals_create_event` /
`intervals_update_event` / `intervals_delete_event` produce **no `plan_approval`
record**. Their trail is the server-owned encrypted transcript (MADR-0025 C2), the
`coach-mcp` audit entry, and Intervals.icu's own event history. The sidecar bearer-token layer is
**wired since F1/#467** (one shared `COACH_MCP_AUTH_TOKEN`, both containers), which closes the
unauthenticated-endpoint risk **R6** — but the audit entry still carries the constant
`caller="anonymous"` (risk **R5**, still open): a shared bearer proves *credential possession*, not
owner/session identity. Attribution therefore rests on the single whitelisted identity and those
three trails, and a claim that the audit log attributes the mutation to the owner would be
inaccurate. `coach-web`'s own write logs are metadata-only (tool name, structurally-safe event id,
status, duration), while the sidecar audit records redacted full arguments including training prose
(risk **R8**, routed to `fpittelo/coach#127`).

### Boundary B7 — Plaintext env secrets on disk

| STRIDE | Threat | Mitigation |
|:---|:---|:---|
| **Information Disclosure** | A local process/user reads `.env.<lane>` and exfiltrates API keys | Per-lane env files are `chmod 600` and gitignored; **LUKS full-disk encryption** is the at-rest expectation; secrets are never committed (gitleaks full-history scan). |
| **Elevation of Privilege** | A leaked lane file grants more than its scope | Per-service secret scoping: a leaked lane file can do no more than the declared `${...}` scope allows. |

### Boundary B8 — OpenRouter cross-border processing

| STRIDE | Threat | Mitigation |
|:---|:---|:---|
| **Information Disclosure** | Biometric context is sent to a US-routed LLM provider | Local-first fixes **storage** residency, not **processing** residency. The transfer inventory, legal-basis approach, minimization options and DPA requirement are assessed in the **OpenRouter Cross-Border Assessment (#112)** section above. Accepted residual risk for a single self-controller; minimization tracked as follow-up. |

**Intra-session metrics context & MADR-0008 C5 ephemerality (implemented in #434/#435 per MADR-0025 Amendment 0002, Epic #432):** Within an active conversation thread, baseline read-only `coach-mcp` payloads already fetched on an earlier turn are retained in strictly in-process RAM (`SessionMetricsLedger`, keyed by `(athlete_id, thread_id)` with `SESSION_METRICS_TTL_SECONDS = 1 800`, `SESSION_METRICS_LRU_MAX_THREADS = 64`, and `SESSION_METRICS_MAX_ENTRY_CHARS = 16 000` — **zero SQLite columns, zero disk files, zero `EUROPE-WEST6` GCS snapshot bytes**, preserving Intervals.icu as sole SSOT under MADR-0008 C5). Cached payloads pass `sanitize_untrusted_text` (`SESSION_METRICS_DOMAIN_MAX_CHARS = 3 000` post-sanitize, `SESSION_METRICS_MAX_CHARS = 12 000` on the final rendered block) inside an unbreakable `"| "` `splitlines()` fence at slot 5 of `assemble_system_prompt` strictly above `REASSERT_CLAUSE` (`C-AM2-01`…`C-AM2-04`), with immediate eviction on `POST /api/conversation/reset`, `POST /api/conversation/purge`, or athlete-reported sync cues. Only telemetry already retrieved in the active thread enters the block (no new B8 data category), while suppressing duplicate follow-up `coach-mcp` tool loops avoids redundant multi-KB JSON re-transfers to OpenRouter.

### Boundary B9 — Untrusted content → DOM (v0.7 markdown rendering, #81 — IMPLEMENTED)

**Status:** implemented and merged in #81 — assistant messages render `DOMPurify.sanitize(marked.parse(text))` via assistant-only `x-html` (user messages stay `x-text`; the plan card stays structured Pydantic→HTML), with `static/vendor/{marked.min.js, DOMPurify.min.js}` vendored and self-hosted. The controls below are the **conditions C1–C7** from the #87 sign-off (the former merge gate) — now **implemented and verified**, pinned by contract tests in `tests/test_static_assets.py` (`TestMarkdownRenderingContract` and the rewritten `test_index_uses_text_interpolation_only`) and `tests/test_security_docs.py` (the C6/C7 records in B10 below).

**Threat sources:** **LLM output** and **MCP tool payloads** (e.g. sidecar tool results) that flow through the agent into assistant tokens.

| STRIDE | Threat | Mitigation |
|:---|:---|:---|
| **Tampering** | LLM/MCP content carries `<script>`, `<img onerror=…>`, a `javascript:` URI, or an Alpine `x-` directive into the assistant bubble | Assistant-only `x-html` bound to `DOMPurify.sanitize(marked.parse(text))`; DOMPurify's default allowlist strips `script`/`style`/`iframe`/`object`/`embed`/`form`, event-handler attributes, `javascript:` URIs and every `x-*`/`@*`/`:*` directive; user messages never render as HTML. **Verified (C1/C4):** contract tests assert the sanitizer helper and assistant-only `x-html` (`TestMarkdownRenderingContract`, the rewritten `test_index_uses_text_interpolation_only`). |
| **Elevation of Privilege** | An injected `x-init`/`@click`/`x-html` directive is evaluated by Alpine's MutationObserver when the sanitized node is inserted | DOMPurify strips non-allowlisted attributes (Alpine directives are not in the default allowlist); CSP `script-src 'self'` blocks inline script; the sanitizer config must **not** add `ALLOWED_ATTR` entries for `x-*`/`@*`/`:*`. |
| **Information Disclosure** | A remote `<img>` in LLM markdown leaks the viewer IP or acts as a tracking pixel | CSP `img-src 'self' data: https://*.googleusercontent.com` blocks every remote origin except the #319 Google CDN family. That exception is **policy-wide, not element-scoped** (CSP cannot scope a source to one element), so sanitized markdown images may load from `*.googleusercontent.com` hosts. **Residual — narrowed, not closed, accepted at n=1:** abuse requires content hosted on a Google-controlled CDN host. Referer: the server-rendered avatar is stamped `referrerpolicy="no-referrer"`; markdown images cannot carry it (DOMPurify strips the attribute) and send the app's own origin as `Referer` — no secrets in it. |
| **Denial of Service** | Pathological markdown (deep nesting, huge token stream) | The **input** is bounded by the message/history caps (8,000 chars × 10 entries); the **output** vector (a huge LLM token stream) is bounded by the model's own output limit plus the synchronous, bounded marked/DOMPurify render — rendering happens client-side only, no server-side render. |

**Mid-stream partial-render safety:** every token render re-sanitizes the **full accumulated raw text** (never appends per-token sanitized fragments), so a construct split across tokens (`<scr` + `ipt>`) is only ever sanitized as a whole at the final render; DOMPurify repairs unclosed tags. **Verified (C3):** the contract tests pin the accumulated-string render path (`test_assistant_binding_sanitizes_the_accumulated_string`).

### Boundary B10 — Server-owned conversation, indirect injection & direct calendar writes (prompt injection, #79 / MADR-0025 / #466)

**Current posture (post-MADR-0025):** the conversation is **server-owned and encrypted**. The
browser no longer replays history; `AgentStreamRequest.history` was deleted and is never read
(`src/coach_web/models.py`), and `ChatMessage` is an internal seam type, not a wire type. Threads,
messages and rolling summaries are stored in SQLite with C2 columns sealed by
`Fernet(DATA_ENCRYPTION_KEY)` ([MADR-0025](adr/0025-conversation-memory-model-retention-and-injection-contract.md)).
The old "client-owned history / no server-side store / no conversation audit" claims are **false and
retired** — they predate MADR-0025.

| STRIDE | Threat | Mitigation |
|:---|:---|:---|
| **Spoofing** | A client forges assistant turns to impersonate the coach | History is not accepted from the wire (MADR-0025); the server decrypts the owner's own stored thread; a forged browser payload cannot inject turns. Residual cross-border processing is assessed in B8. |
| **Tampering** | Stored or prompt-carried content injects instructions (jailbreak / system-prompt override) | Stored messages and every untrusted prompt block pass `sanitize_untrusted_text` at their boundaries (MADR-0025 C2 / MADR-0026); the system prompt is always first in `_build_messages`; entry/length caps bound the stored window. |
| **Tampering / Elevation of Privilege** | Indirect prompt injection through **tool results**: event `description` / `workout_doc` content is appended unsanitized as `role="tool"` content and may drive a calendar mutation | Scoped PO exception: exactly **3** single-event writes (`intervals_create_event` / `intervals_update_event` / `intervals_delete_event`) are directly callable (MADR-0034). The dispatch predicate is fail-closed (MADR-0033 C6, #442): only `coach-mcp__*` allowlisted tools and the synthetic proposal tools dispatch — any foreign or raw name is refused. Deterministic pre-hub guards: `ICU_EVENT_MUTATION_BUDGET = 7` (C1), same-run verified `event_id` for update/delete (C2 — target attribution, not injection mitigation), `athlete_id` pinned to `"0"` (C3), `description`/`workout_doc` preservation guard (C4). Source content must already be inside the owner's own data plane; impact is bounded to the owner's own calendar (risk **R1**, accepted at `n=1`). |
| **Repudiation** | The owner denies a mutation, or a mutation is unattributable | Three-way trail: the server-owned encrypted transcript (MADR-0025 C2), the `coach-mcp` audit entry (tool / athlete id / arguments / outcome / correlation id — **`caller="anonymous"`**, see R5), and Intervals.icu's own event history. A direct write produces no `plan_approval` record, so attribution rests on the single whitelisted identity + those trails (risk **R5**, still open after the F1/#467 bearer wiring — a shared token identifies the channel, not the owner). |
| **Denial of Service** | Oversized, looping or fan-out tool traffic | Stored-window caps; agent tool-iteration cap (`AGENT_MAX_TOOL_ITERATIONS`); `IcuReadBudget`; `ICU_EVENT_MUTATION_BUDGET = 7` per run. |
| **Information Disclosure** | Workout prose or tool-result bodies reach logs | `coach-web` logs metadata only: tool name, structurally-safe `event_id`, outcome status, duration/counts — never `name`, `description`, `workout_doc` or payload bodies (C6a). **Two-tier reality:** `coach-mcp`'s stderr audit records redacted full arguments (training prose included; `redact_structure` strips secrets only) — residual **R8**, routed to `fpittelo/coach#127`; no system-wide "zero prose logged" claim is made (C6b). |

**Human approval remains the security boundary for everything else:** the 7 other `coach-mcp`
writes, batch/activity/wellness writes, and `POST /api/week/approve` (which re-validates the exact
`WeeklyPlanDraft` JSON). The direct-write exception is limited to the three single-event calendar
mutations recorded in [MADR-0034](adr/0034-direct-conversational-calendar-writes.md);
every residual risk **R1–R8** is PO-accepted under the 2026-11-26 `n=1` decision.

**#87 conditions C6/C7 — IMPLEMENTED and verified in code (#148):** **C6** — `ChatMessage.role`
remains `Literal["user", "assistant"]` (never widened to `system`/`tool`):
`src/coach_web/models.py`, pinned by `tests/test_models.py` (`TestChatMessage` rejects a forged
`system` role). **C7** — the stored-window entry/length caps (`AgentStreamRequest` bounds the user
message; the server-owned thread window is bounded in `conversation.py`) and the human approval gate
for non-event writes (`POST /api/week/approve` re-validates the exact `WeeklyPlanDraft`;
`AGENT_MAX_TOOL_ITERATIONS` bounds tool loops) remain, pinned by `tests/test_models.py` and
`tests/test_week_api.py`; any future server-side persistence change requires a new STRIDE review.

### Boundary B11 — Encrypted backup artifacts (MADR-0008 C2, #296/#297)

The backup boundary is the one that actually matters (MADR-0008): the Fernet-encrypted DB artifact (`coach_web.maintenance backup`, #296) leaves the lane volume for a separate/off-host target, and the `DATA_ENCRYPTION_KEY` escrow must never be co-located with it.

| STRIDE | Threat | Mitigation |
|:---|:---|:---|
| **Information Disclosure** | A stolen or copied backup artifact leaks health data | The artifact is a Fernet-encrypted whole-file envelope (ciphertext at rest, #296); the key is never co-located with the backups (C2), so the artifact alone is inert. |
| **Tampering** | A backup artifact is modified or corrupted undetected | Fernet is an authenticated construction (AES-128-CBC + HMAC-SHA256) — a tampered artifact fails decryption with `InvalidToken` at restore, fail-closed with no half-written DB; post-backup verification restores into a scratch path and compares row counts. |
| **Denial of Service** | The `DATA_ENCRYPTION_KEY` is lost — every backup becomes undecryptable | Key escrow per C2: password manager **plus** one offline copy on a separate encrypted medium, never co-located with the DB backups; key recovery is an explicit restore-runbook step, exercised in the quarterly restore rehearsal. |

### CSP Posture (v0.7)

The minimal CSP decided in the #87 sign-off is **shipped as ASGI middleware** — `ContentSecurityPolicyMiddleware` in `src/coach_web/app.py` (#84, STRIDE conditions **C2/C5**) — and stamped on every response: pages, static assets, API/SSE routes and middleware-generated error responses (TrustedHost 400, auth 401/403) alike, pinned by `TestCspMiddleware` in `tests/test_app.py`. The vendored Alpine 3.14.9 is the **standard build**: it compiles `x-` expressions at runtime via `Object.getPrototypeOf(async function(){}).constructor` (`AsyncFunction`), so `script-src` must include `'unsafe-eval'`. **Decision (KIS): ship the minimal defensible CSP**, not the Alpine CSP build — the latter would require rewriting every inline `x-` expression to `Alpine.bind`/`x-data` methods, disproportionate churn for v0.7.

Shipped header (#84) — the middleware stamps this exact single-line value:

```
Content-Security-Policy: default-src 'self'; script-src 'self' 'unsafe-eval'; style-src 'self'; img-src 'self' data: https://*.googleusercontent.com; font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'
```

**Rationale:** `'unsafe-eval'` is required by Alpine and is **contained** — `script-src` has no `'unsafe-inline'`, so an injected inline `<script>` is blocked, and DOMPurify strips `x-` directives, so the eval primitive has no injection vector to reach it. The remaining directives are free defense-in-depth: `object-src 'none'` (plugins), `base-uri 'self'` (base-tag injection), `frame-ancestors 'none'` (clickjacking), `form-action 'self'` (form exfiltration), `img-src 'self' data: https://*.googleusercontent.com` (tracking pixels; the single remote-origin exception #319 grants is **policy-wide** — see below). The Alpine CSP build is tracked as a **future hardening item**, not a v0.7 requirement.

**The #319 `img-src` exception is policy-wide.** `https://*.googleusercontent.com` is allowlisted document-wide — CSP has no per-element scoping — so the header avatar and any sanitized markdown image (B9) may both load from `*.googleusercontent.com` hosts. The residual is **narrowed, not closed**: an attacker would need content hosted on a Google-controlled CDN host to reach the browser; accepted at n=1 (single-tenant personal app, whitelisted owner only). Referer handling: the server-rendered avatar carries `referrerpolicy="no-referrer"` (#319), while markdown images cannot (the attribute is stripped by DOMPurify) and send the app's own origin as `Referer` — no secrets in it.

### Local STRIDE Summary Table

| STRIDE | Primary vector (local topology) | Mitigation (anchor) |
|:---|:---|:---|
| **Spoofing** | Any local process reaches loopback; DNS rebinding; forged session; replayed OIDC state; forged client history (closed — B10) | Loopback binding primary + OIDC whitelist (prod); `TrustedHostMiddleware` Host allowlist (#118); HS256 session with pinned iss/aud; single-use OIDC state/nonce; history no longer accepted from the wire — server-owned encrypted thread (B10) |
| **Tampering** | Cookie/API tampering; container escape; cross-origin mutation; untrusted LLM/MCP content → DOM (B9) or → direct calendar writes (B10); tampered backup artifact (B11) | HS256 signature + algorithm pinning; non-root/read-only/`cap_drop: ALL` containers; `SameSite=Lax` + lane-scoped CORS; DOMPurify sanitization of assistant-only `x-html` (B9 — implemented, #81); CSP middleware stamps the minimal policy on every response (#84); C1–C4 pre-hub event-write guards (B10, MADR-0034); Fernet authenticated envelope — tampered backups fail closed at restore (B11) |
| **Repudiation** | Owner denies an approval or a direct calendar mutation | Intervals.icu records + the persisted `plan_drafts` row + server-owned encrypted transcript + local structured logs (secret-redacted); single whitelisted identity; sidecar audit is `caller="anonymous"` until #467 (R5) |
| **Information Disclosure** | Plaintext env secrets; sidecar secret leakage; biometric data to OpenRouter; backup artifact leaving the host (B11) | `chmod 600` gitignored env files + LUKS; per-service secret scoping; OpenRouter assessment (#112); Fernet-encrypted whole-file backup envelope, key never co-located with backups (B11) |
| **Denial of Service** | Sidecar crash silently passing the gate; upstream stalls; lost `DATA_ENCRYPTION_KEY` (B11) | Pre-flight exact service-set assertion via `ps -a` (#113); upstream timeouts; agent tool-iteration cap; key escrow (password manager + offline copy) + rehearsed key recovery (B11) |
| **Elevation of Privilege** | `docker` group = root-equivalent; leaked lane file; path traversal; Alpine directive injection (B9) | Documented accepted local trust assumption; per-service secret scoping; default-deny path normalization; non-root containers; DOMPurify strips `x-` directives + CSP `script-src 'self'` (B9 — implemented, #81/#84) |

---

## Historical Appendix — v0.6.0 Cloud Run STRIDE Model (retired)

> **⚠️ Historical record only.** The model below is the authoritative STRIDE analysis of the **retired v0.6.0 Cloud Run topology** (unauthenticated edge). It is retained here so the release's analysis is not lost. Do not use it as the current threat model — the current Cloud Run production topology (IAP edge + OIDC whitelist, MADR-0027) is documented in "Cloud Run Zero-Trust Access & Edge Posture" above; for the local baseline see the Local Topology model.

<details>
<summary>Click to expand the retired v0.6.0 Cloud Run STRIDE analysis (issue #68)</summary>

The v0.6.0 release moved the application from a single-container local compose topology to a **serverless multi-container Cloud Run service in `europe-west6`** fronted by an unauthenticated edge, with keyless CI federation and Secret Manager. This section is the authoritative STRIDE analysis of that cloud topology; the table below is the per-boundary summary.

### Trust Boundaries

```mermaid
graph TD
    subgraph "Untrusted"
        INTERNET["Internet / any client"]
        GHACTIONS["GitHub Actions runners"]
    end

    subgraph "Google Cloud (project coach-web-509209, europe-west6)"
        GFE["Cloud Run front-end (GFE)<br/>TLS termination · sole ingress"]
        subgraph "Cloud Run instance (private network namespace)"
            WEB["coach-web :8080<br/>INGRESS container · whitelist boundary"]
            MCP["coach-mcp :8000<br/>localhost-only sidecar"]
            GHMCP["github-mcp :8001<br/>localhost-only sidecar"]
        end
        STS["STS / WIF provider<br/>attribute_condition"]
        DEPLOYER["deployer SA<br/>read-broad / write-narrow"]
        RUNTIME["runtime SA<br/>per-secret accessor"]
        SM["Secret Manager<br/>europe-west6 replicas"]
        STATE["GCS state bucket<br/>EUROPE-WEST6"]
    end

    INTERNET -->|"HTTPS"| GFE --> WEB
    WEB -->|"http://localhost:8000"| MCP
    WEB -->|"http://localhost:8001"| GHMCP
    GHACTIONS -->|"OIDC id-token"| STS -->|"impersonate"| DEPLOYER
    DEPLOYER -->|"tofu apply"| GFE
    RUNTIME -->|"secretAccessor (per-secret)"| SM
    DEPLOYER -->|"objectAdmin (bucket-scoped)"| STATE
```

### Boundary 1 — CI → GCP: Workload Identity Federation (keyless)

| STRIDE | Threat | Mitigation |
|:---|:---|:---|
| **Spoofing** | A foreign GitHub repository or a PR from a fork impersonates the CI deployer | `attribute_condition` pins **both** repository and ref before any IAM evaluation: `assertion.repository == "fpittelo/coach-web"` AND (`refs/heads/main` ∥ `refs/tags/v*`). `refs/pull/*`, feature branches and non-`v` tags are rejected at the **STS token exchange**. `allowed_audiences` is pinned to `https://github.com/fpittelo`; the deployer SA binding uses a repo-scoped `principalSet` (`attribute.repository/fpittelo/coach-web`), not a wildcard. |
| **Elevation of Privilege** | CI mints long-lived credentials | **No service-account keys exist anywhere** — federation only (ADR-06). The deployer is **read-broad / write-narrow**: project READ via `roles/viewer` + `roles/iam.securityReviewer` (both zero-write, needed by `tofu apply`'s refresh phase), while writes stay narrow (`roles/run.admin`, SA-scoped `serviceAccountUser`, bucket-scoped `storage.objectAdmin`). The deployer deliberately holds **no** `secretmanager.secretAccessor` — it never reads secret values. |
| **Tampering** | A compromised workflow deploys an arbitrary image | Deploys are digest-pinned (`ghcr.io/...@sha256:...`) and the production deploy environment is gated on explicit PO approval. |

### Boundary 2 — Internet → Cloud Run: unauthenticated edge

| STRIDE | Threat | Mitigation |
|:---|:---|:---|
| **Spoofing** | Anonymous access to dashboard/API | `INGRESS_TRAFFIC_ALL` + `allUsers` invoker is **only** acceptable because ADR-04 makes the **application-level Google OIDC email whitelist the access-control boundary** (ADR-04, superseded by ADR-007 — loopback binding is primary in the local topology) (`infra/modules/cloud-run/main.tf`, carried review item #2 from #64). The edge is a transport door, not an authorization decision. Default-deny middleware protects every path except `PUBLIC_PATHS = {/ , /health, /healthz}` and `PUBLIC_PREFIXES = (/static/, /auth/)`; `/api/*` returns **401** without a valid session, and a non-whitelisted identity gets **403** on every request. |
| **Elevation of Privilege** | Path traversal to reach a public path | `is_public_path()` normalizes the raw ASGI path with `posixpath.normpath` and fails closed on any residual `..` segment, so `/static/../api/...` cannot be classified public. |

### Boundary 3 — uvicorn proxy-header trust (local posture, #112)

`uvicorn` runs with `--proxy-headers --forwarded-allow-ips='127.0.0.1,::1'`
(Dockerfile). The local topology has **no trusted reverse proxy**: compose
publishes coach-web on `127.0.0.1` only, so only loopback peers may set
`X-Forwarded-*`. A remote client cannot spoof the scheme/host used to derive
the OIDC `redirect_uri` (`_resolve_redirect_uri()` reads `request.base_url`).

- Direct `http://localhost:8000` access derives correct `http://` URLs; no
  `X-Forwarded-Proto` is needed locally.
- **Topology-dependent (review 5260511893, PR #100):** the flag was `'*'` for
  the retired Cloud Run topology, where the GFE was the sole ingress and always
  set `X-Forwarded-Proto` (live incident: redirect_uri mismatch, PR #100).
  **Any future ingress change (proxy, non-loopback publish) must re-validate
  this flag in the same change.**
- `--forwarded-allow-ips` also broadens trust of `X-Forwarded-For` →
  `scope["client"]`; the app makes **no security decision on client IP** (no
  `request.client` / `scope["client"]` usage in `src/`), so there is no impact.

### Boundary 4 — Runtime SA → Secret Manager

Per-secret IAM (`roles/secretmanager.secretAccessor` bound to each secret individually) replaces the former project-level grant (carried review item #1 from #64): the runtime SA can read **exactly the six secrets this stack defines and nothing else** (the 5 app secrets + the shared `COACH_MCP_AUTH_TOKEN`, MADR-0034 F1/#467). The deploy identity keeps metadata-only `roles/secretmanager.viewer` on those six; it never reads a payload, so an enabled-but-EMPTY MCP token is caught app-side instead (`COACH_MCP_AUTH_REQUIRED=true` fails the revision at boot). Replication is **user-managed, pinned to `europe-west6`** — automatic replication would spread health-data access tokens across Google-managed regions (nLPD). No secret version is ever managed by or stored in IaC/state.

### Boundary 5 — coach-web → sidecars: localhost-only

Cloud Run sidecars share the instance's network namespace; `coach-mcp :8000` and `github-mcp :8001` are reachable **only over `http://localhost`**. Sidecars must **not** declare a `ports` block (Cloud Run v2 permits exactly one exposed port — the main ingress container; declaring one is an API-level validation failure, live incidents #66/#96). Sidecar startup probes use **TCP socket probes**, never HTTP:

- `coach-mcp` serves **SSE (`/sse`)**; an HTTP probe would never complete (the stream stays open) and each aborted probe tears the instance down (live incident #66). A TCP probe proves the listener is up without touching the stream.
- `github-mcp` exposes no plain HTTP health endpoint; TCP is the closest safe equivalent.

**Consequence:** the SSE endpoint is **not exposed at the edge** — only the ingress container's port 8080 is routable from outside; `/api/agent/stream` on 8080 is session-gated and re-checked by the whitelist middleware.

### Boundary 6 — Browser → app: session & OIDC state

| STRIDE | Threat | Mitigation |
|:---|:---|:---|
| **Tampering** | Forged/edited session cookie | HS256 JWT with a **≥32-byte** secret (RFC 7518, enforced at boot: `validate_auth_config` raises `AuthConfigError` otherwise); decode pins `algorithms=["HS256"]`, `issuer=coach-web`, `audience=coach-web`, and **requires** `exp`, `iat`, `sub`, `aud`, `email`. A per-token **`jti`** is minted for traceability. `HttpOnly; Secure; SameSite=Lax`. |
| **Spoofing (CSRF/state)** | Login-CSRF / replayed OIDC state | `state = secrets.token_urlsafe(32)` doubles as the ID-token **nonce**; it is bound to a `cw_oidc_state` cookie (`HttpOnly; Secure; SameSite=Lax`, TTL 600 s) and compared with `secrets.compare_digest`. The cookie is **deleted on every callback exit — success and failure** (`_state_cleared`), preserving the single-use guarantee. ID tokens are verified RS256 against the Google JWKS with `kid` lookup, pinned `aud`/`iss`, `email_verified is True`, and nonce match. |
| **Spoofing (logout CSRF)** | Third-party page force-logs-out the owner | `/auth/logout` is **POST-only** (GET → 405). |
| **Information Disclosure** | Session/biometric data leaking to the client | No `localStorage`/`IndexedDB`; cookies carry identity only, never biometric data; error responses are sanitized JSON (`{"detail": ...}`) with no secrets or stack traces. |

### Boundary 7 — Plan approval: repudiation

`POST /api/plan/approve` **is state-changing**: it schedules workouts on Intervals.icu and commits plan Markdown to GitHub. Repudiation is mitigated by a **three-way external audit trail**:

1. **GitHub commit history** — every approved plan is a signed-by-attribution commit in `fpittelo/coach`.
2. **Intervals.icu workout records** — scheduled workouts are queryable in the athlete's calendar.
3. **Structured application logs** — Cloud Logging entries (the runtime SA has `roles/logging.logWriter`), with secrets never logged.

Because a single whitelisted identity is admitted, any approval is attributable to the owner by construction. **Residual:** the boundary is enforced by the session cookie; an unattended unlocked browser could approve on the owner's behalf. This is accepted for a single-tenant personal app and is a PO-checklist item (session TTL is bounded — app default `AUTH_SESSION_TTL_SECONDS=3600`).

### Boundary 8 — Denial of Service & cost

| STRIDE | Threat | Mitigation |
|:---|:---|:---|
| **Denial of Service** | Request floods / upstream stalls / instance teardown | `minScale=0`, `maxScale=2` bounds blast radius and cost; upstream timeouts (OpenRouter, MCP sidecars, Google endpoints, `HTTP_TIMEOUT_SECONDS=30`); agent tool-iteration cap (`AGENT_MAX_TOOL_ITERATIONS`); graceful exception handling. Scale-to-zero also caps the *cost* of a flood to the request-driven price only. |

### Cloud STRIDE Summary Table

| STRIDE | Primary vector (cloud topology) | Mitigation (anchor) |
|:---|:---|:---|
| **Spoofing** | Foreign repo/ref federating into GCP; anonymous edge access; forged session | WIF `attribute_condition` (repo + ref) + pinned `allowed_audiences`; app-level OIDC whitelist **is** the boundary (ADR-04, superseded by ADR-007); HS256 session with pinned iss/aud and required claims; OIDC state/nonce single-use |
| **Tampering** | Cookie/API tampering; arbitrary CI image; spoofed `X-Forwarded-*` | HS256 signature + `algorithms=[...]` pinning; digest-pinned images + gated prod deploy; GFE sole-ingress proxy-header trust (topology-dependent, caveat recorded) |
| **Repudiation** | Owner denies an approval | GitHub commits + Intervals.icu records + structured logs; single whitelisted identity |
| **Information Disclosure** | Biometric data / credential leakage | Data rendered only inside a whitelisted session; secrets env-only via Secret Manager; sanitized errors; no client persistence; per-secret IAM; europe-west6 replication |
| **Denial of Service** | Floods, upstream stalls, SSE probe teardown | `minScale=0`/`maxScale=2`; timeouts; tool-iteration cap; TCP (not HTTP) sidecar probes |
| **Elevation of Privilege** | Secret extraction; path traversal; over-broad CI identity | Per-secret `secretAccessor` (no project-level grant); default-deny path normalization; read-broad/write-narrow deployer with no secret access; non-root container |

### Historical nLPD Compliance Checklist (v0.6.0 cloud topology)

| # | Requirement | Status | Evidence |
|:---|:---|:---|:---|
| 1 | All data-bearing resources in `europe-west6` | ✅ | Cloud Run `location=europe-west6`; Secret Manager user-managed replicas `europe-west6` (×6); GCS state bucket `EUROPE-WEST6`; VPC subnet `europe-west6` |
| 2 | Health/biometric data processed in-region | ✅ | Intervals.icu metrics flow through `coach-mcp` inside the `europe-west6` Cloud Run instance; no cross-region storage |
| 3 | Access control = loopback binding (primary) + OIDC whitelist (defense-in-depth) | ✅ | All lanes publish on `127.0.0.1` only; Google OIDC (RS256, pinned iss/aud, nonce) + `AUTH_WHITELIST_EMAILS`, re-checked every request (403); fail-closed boot |
| 4 | Audit trail available | ✅ | Cloud Audit Logs + Cloud Logging (`roles/logging.logWriter`); GitHub commit history; Intervals.icu records; GCS state versioning |
| 5 | Data minimization | ✅ | Pertinent metrics only; no client-side persistence; secrets never logged |
| 6 | Encryption in transit | ✅ | HTTPS/TLS terminated at the GFE; Google APIs over HTTPS |
| 7 | Encryption at rest | ✅ | Google-managed encryption for Secret Manager, GCS, Cloud Run |
| 8 | No persistent browser storage of personal data | ✅ | No `localStorage`/`IndexedDB`; identity-only cookies |

### Historical Compliance Checklist (v0.6.0 cloud topology)

- [x] No biometric data stored persistently in the browser
- [x] No API key exposed to the client side
- [x] Non-root container execution
- [x] Minimal data fetching (pertinent metrics only)
- [x] Google OIDC whitelist authentication enforced at application level (ADR-04, #65; superseded by ADR-007 — loopback primary, OIDC defense-in-depth)
- [x] Stateless sessions — no server-side session store (scale-to-zero compatible)
- [x] Fail-closed auth configuration (refuses to boot misconfigured)
- [x] Keyless CI (WIF, no service-account keys) with repo+ref-scoped trust (ADR-06)
- [x] Per-secret Secret Manager IAM (no project-level `secretAccessor`)
- [x] All data-bearing resources pinned to `europe-west6` (nLPD)

</details>

---

## Dependency Vulnerability Scanning

- **Python**: `pip-audit --strict` runs in CI (`ci.yaml`, `dependency-scan` job) — zero known CVEs.
- **Docker**: `trivy` image scan runs in CI (`ci.yaml`, `image-scan` job) — fails on **HIGH/CRITICAL** OS/library CVEs (`--exit-code 1 --severity HIGH,CRITICAL`); LOW/MEDIUM are reported but non-failing.
- **Secrets**: `gitleaks` scans the **full commit history** (`fetch-depth: 0`) in CI (`ci.yaml`, `secret-scan` job) — zero leaked credentials.

### Accepted-Risk Register (`.trivyignore`)

The trivy gate stays strict (`--exit-code 1`, no ignore-unfixed) for everything except the time-boxed entries in `.trivyignore` at the repo root. Each entry carries an `# exp: YYYY-MM-DD` comment and is re-triaged at that date; a test in `tests/integration/test_compose_topology.py` enforces that every CVE entry is time-boxed and that no expiry has passed.

Added 2027-01-01 (#566, MADR-0044 COND-7): **CVE-2026-159452** — `libsqlite3-0` 3.46.1-7+deb13u2 (debian 13.8 trixie, HIGH, CWE-787) heap buffer overflow in FTS5 `fts5PoslistFilterCallback()` via position lists with incomplete varints. **Fix status:** upstream fixed in SQLite 3.55.0 (released 2026-12-07; commit `fce5d438`, 2026-12-04); the Debian security tracker marks trixie `3.46.1-7+deb13u2` vulnerable with `<no-dsa>` (minor) — the fix exists only in forky/sid `3.55.0-1`, so no `python:3.12-slim` digest is CVE-clean and the in-image `apt-cache policy libsqlite3-0` shows installed == candidate `3.46.1-7+deb13u2` (2027-01-01): no supported upgrade path exists and sid/forky is out of bounds. **Trigger:** an FTS5 virtual table (malformed index or a shadow-table write) plus a column-filtered `MATCH` query. **Reachability (AC2):** the migrated schema has no FTS5/virtual/shadow table — pinned against the explicit table allowlist by `tests/test_sqlite_schema_allowlist.py` — there is no column-filtered `MATCH`, no arbitrary-SQL interface and no database import/restore endpoint (restore is the owner-run `coach_web.maintenance` CLI plus the operator-driven boot-restore), and the SQLite file is owner-local (single-user, Fernet-encrypted snapshots). **Gate and invalidation (AC4):** the trivy gate stays strict (`HIGH,CRITICAL`, `exit-code 1`, no `--ignore-unfixed`); the exception must be **removed immediately** if a fix becomes reachable or if any FTS5 table, shadow-table write, column-filtered `MATCH`, attacker-controlled SQL, or arbitrary DB import/restore path is introduced — such a change requires fresh security review and cannot inherit this acceptance. **Expiry (AC5):** `# exp: 2027-01-03`, coalesced with the base-image re-triage block; no automatic renewal — renew only with fresh AC1–AC2 evidence and @cyber-security sign-off, otherwise remove the entry and restore the red gate. **Exact-artifact evidence (AC1):** built image `coach-web:scan` manifest `sha256:25ac44f7e76bbd886ecac115911721e65f1cc1b210a6673e1e85f8bc6f12ddbb` (config `sha256:63099cd76b4ce0798cb615be615b1c1a7dfa0d70d49d4d176c24392380fb1834`) built from `python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76`; trivy v0.70.0 JSON finding `CVE-2026-159452` on `libsqlite3-0@3.46.1-7+deb13u2` (Status `affected`, FixedVersion empty, debian 13.8, `os-pkgs`); PR #565 CI run 53133322714 (2027-01-01) and a local reproduction at trunk `96cd99e` (image `sha256:550172a755b4aa0eabe56131bee640de82d825379af251885760f4b0fe6982d6`) show the same single non-ignored finding.

Current acceptances (re-triaged 2026-12-23, #525): 8 unfixed debian 13.7 (trixie) OS packages in the `python:3.12-slim` base image (util-linux, acl, ncurses, systemd, perl — no fixed version available upstream; re-triage 2027-01-03), 3 unfixed `libsqlite3-0` CVEs (FTS5 heap overflow / corrupted-index code execution and crafted session changesets in 3.46.1-7+deb13u2; re-triage 2027-01-03), 2 unfixed openssl/QUIC DoS CVEs (CVE-2026-124709, CVE-2026-107494 — no trixie fix, QUIC unreachable; re-triage 2027-01-03), and 5 debian 13.8 (trixie) HIGH findings with no trixie/trixie-security fix (where a fix exists, it is currently only in sid/unstable; CVE-2026-154739 and CVE-2026-154740 remain unfixed in sid/unstable as well; affected paths unreachable in the runtime image; re-triage 2027-01-03): dpkg 1.22.22 CVE-2026-91094 (quilt source unpacking), glibc `libc-bin`/`libc6` 2.41-12+deb13u6 CVE-2026-146838 (CP1255 `yi_US` locale), and `libsqlite3-0` 3.46.1-7+deb13u2 CVE-2026-119586 (sqlite3 CLI `.recover`), CVE-2026-154739 and CVE-2026-154740 (FTS5 heap overflows). No base-image bump resolves these; the trivy gate stays strict. The pcre2 acceptance was retired at its 2026-11-03 expiry once the fix (`10.46-1~deb13u3`) shipped in the base image, and the two zlib1g CVEs that already have a published fix (`1:1.3.dfsg+really1.3.1-1+deb13u1`, trixie-security) are patched in the image build (`apt-get --only-upgrade zlib1g`) instead of being accepted — the register carries *unfixed* findings only. Python dependencies are clean via `pip-audit --strict`.

---

## nLPD Compliance Checklist (local-first, v0.8.0)

> **Authoritative checklist for the local-first topology.** The retired v0.6.0 cloud checklist is preserved in the historical appendix above.

| # | Requirement | Status | Evidence |
|:---|:---|:---|:---|
| 1 | Loopback-only binding as the primary access control | ✅ | All lanes publish `127.0.0.1` only; sidecars publish no host ports; pre-flight asserts it (`scripts/e2e-preflight.sh`) |
| 2 | Local encryption at rest | ✅ | LUKS full-disk encryption on the workstation (expectation); per-lane env files `chmod 600` and gitignored |
| 3 | Backup policy for persisted biometric data | ✅ | Encrypted backups exist since #296: the `coach_web.maintenance` backup produces a Fernet-encrypted envelope of the SQLite file under the per-lane `DATA_ENCRYPTION_KEY`. Non-co-location of artifact and key escrow + key-recovery/escrow runbook are MADR-0008 C2 requirements (admin guide "Database Maintenance", B11) |
| 4 | Workstation access control | ✅ | Single-user workstation; OS screen lock; `docker` group membership is the documented root-equivalent trust assumption (B3) |
| 5 | Local log retention with secret redaction | ✅ | Container stdout captured by the Docker host with bounded log rotation; secrets never logged; Cloud Logging retired (#111) |
| 6 | OpenRouter cross-border assessment | ✅ | Documented in the OpenRouter Cross-Border Assessment (#112) — accepted residual risk for a single self-controller |
| 7 | Data minimization | ✅ | Pertinent metrics only; no client-side persistence; secrets never logged |
| 8 | No persistent browser storage of personal data | ✅ | No `localStorage`/`IndexedDB`; identity-only cookies |
| 9 | Encryption in transit | ✅ | HTTPS/TLS to Google, OpenRouter, Intervals.icu; loopback plain HTTP accepted (local, single-user) |
| 10 | Audit trail | ✅ | Intervals.icu records + the persisted `plan_drafts` row + local structured logs (secret-redacted); the GitHub-commit leg is retired (MADR-0033, B6) |

---

## Compliance Checklist (local-first, v0.8.0)

- [x] No biometric data stored persistently in the browser
- [x] No API key exposed to the client side
- [x] Non-root container execution (UID:GID 10001:10001)
- [x] Minimal data fetching (pertinent metrics only)
- [x] Loopback-only binding as the primary access control (ADR-007)
- [x] Google OIDC whitelist authentication enforced on the prod lane (defense-in-depth)
- [x] `TrustedHostMiddleware` Host allowlist (DNS-rebinding mitigation, #118)
- [x] Stateless sessions — no server-side session store
- [x] Fail-closed auth configuration (refuses to boot misconfigured)
- [x] Per-lane, per-service secret scoping (`chmod 600`, gitignored env files)
- [x] Local encryption at rest (LUKS full-disk; `chmod 600` env files)
- [x] Full-history secret scanning (gitleaks) + dependency scanning (`pip-audit --strict`) + image scanning (trivy HIGH/CRITICAL)
- [x] OpenRouter cross-border transfer assessed and documented (#112)

---

## Related Documents

| Document | Owner | Content |
|:---|:---|:---|
| [Architecture](architecture.md) | @architect | ArchiMate model, C4 diagrams, ADRs |
| [Admin Guide](admin_guide.md) | @fpittelo | Operations, configuration & release gate |
| [E2E Checklist](e2e-checklist.md) | @fpittelo | Manual prod-lane E2E verification (v0.8.0) |

---

_Last updated: 2026-12-13 (issue #467 — MADR-0034 F1 delivered: one shared `COACH_MCP_AUTH_TOKEN` now authenticates the internal `coach-web` → `coach-mcp` MCP channel (Compose per-lane variable in both services, Cloud Run single Secret Manager object / same `secretKeyRef`, 6 unique objects / 7 per-container bindings), closing **R6**; **R5 stays open** (`caller="anonymous"` — a shared bearer proves credential possession, not owner identity). B4 gains the bearer-auth row, B6/B10 record R6 closed / R5 still open, the Secret Boundaries table gains the shared-token row, and the runtime/deployer secret counts move 5 → 6. prior: 2026-12-12 issue #443 — MADR-0033 as-built rewrite: 2-container pod / 5-secret runtime surface — the Data Flow and local-topology diagrams drop the retired 3rd sidecar, B4/B6 rewritten to the as-built two-leg repudiation trail, the `GITHUB_TOKEN` Secret Boundaries row reads **unwired (#443) / retirement pending post-deploy steps (C3)** and flips to RETIRED with evidence at C3 step 7, GitHub Token Scope rewritten as retired, Secret & storage scoping recount 6 → 5 per MADR-0027 Am. 0006/C5, B10 dispatch predicate fail-closed per #442 C6. prior: 2026-11-26 issue #466 — B10 rewritten from the false pre-MADR-0025 "client-owned history / no server-side store / no conversation audit" claims to the server-owned encrypted thread posture plus the scoped 3-tool direct calendar-write exception (MADR-0034 C1–C7, R1–R8); B6 records the direct-write repudiation trail and the `caller="anonymous"` caveat R5; the Local STRIDE summary rows are corrected; C5 hub gate and C6 two-tier logging documented. prior: 2026-11-24 issue #435 — B8 intra-session note flipped to the shipped state: `SessionMetricsLedger` (`#434`) and the slot-5 `session_metrics_block` dispatch wiring with the Turn 2+ baseline short-circuit (`#435`) are **implemented** per MADR-0025 Amendment 0002 (`C-AM2-01`…`C-AM2-04`), Epic #432; residual `R5` (≤30 min un-signalled sync window) accepted. prior: issues #433/#434 — Amendment 0002 ratified + in-process ledger shipped; prior: 2026-11-22 issue #417 — durable encrypted GCS snapshot store **implemented** per accepted MADR-0032 C1–C6 + MADR-0027 Amendment 0004: the fixed C2 restore order (download → Fernet authenticate/decrypt → `PRAGMA integrity_check` → `alembic upgrade head` on the staged file → atomic activation, with publication enabled only after migration), the private `0700`/`0600` `VACUUM INTO` scratch, boot-restore-before-migrations anti-clobber state machine, debounced WAL-safe whole-file Fernet publisher with `ifGenerationMatch`, synchronous owner purge, bounded versioning/Soft Delete, and the fail-closed bucket/IAM deploy gates are recorded with their test anchors; the deploy identity's project-policy read is the @architect-ratified 1-permission `coachWebProjectIamViewer` custom role (`resourcemanager.projects.getIamPolicy`), replacing the nonexistent predefined `roles/resourcemanager.projectIamViewer`, and the bucket IAM allowlist is exactly the two custom-role bindings live-verified on #417. prior: issue #397 — C5 machine-identity note + C6 precision: "IAP routes all traffic" citation, TRUSTED_HOSTS corrected to the deployed two-host enumeration (#407/#409 supersession); prior: 2026-11-21 issue #317 — "Cloud Run Zero-Trust Access & Edge Posture" section added: two-layer IAP + OIDC-whitelist matrix verified live on `coach-web-509209`, secret-scoping audit per MADR-0027 Amendment 0001, retired v0.6.0 appendix pointer refreshed; prior: issue #351 — accepted-risk register re-triaged after the trivy DB refresh: 3 unfixed `libsqlite3-0` CVEs time-boxed to 2027-01-03, the fixable zlib1g pair patched in the image build instead of accepted, pcre2 retired; prior: issue #319 — img-src allowlists `https://*.googleusercontent.com` as the single remote-origin exception, **policy-wide**: sanitized markdown images load from it too, residual narrowed-not-closed and accepted at n=1 — see B9/CSP posture; avatar fetched with `referrerpolicy="no-referrer"`; prior: issue #297 — backup boundary B11 added + nLPD row #3 refreshed for the #296 encrypted backup; prior: issue #148 — CSP stamped outside the whole ASGI stack incl. unhandled-exception 500s, SSE/401 CSP regression pins, B10 C6/C7 recorded IMPLEMENTED; prior: issue #84 — CSP middleware shipped (C2/C5) & B9 refreshed to the implemented #81 state; prior: issue #87 — v0.7 STRIDE addendum: untrusted-content→DOM sanitization (B9), client-owned replayed history (B10), CSP posture; prior: issue #113 local-topology STRIDE rewrite)_
