# #517 AC6 — Binding sidecar-retirement manifest (prepared, NOT executed)

**Baseline:** `main` @ `c655b33387da0ca630e0973ca90256d08ef74e8e` (2026-12-23; line anchors below are from this commit). **Status:** prepared only — no production runtime/topology/secret/IAM/workflow/deployment change is made by this spike. **Owner mapping:** repo code/tests = #520/#521; docs = #522; production cutover/retirement sequence = #523. **No sidecar fallback, dual-MCP mode, feature flag, old REST/API-key path, or automatic old-revision fallback survives.**

## 0. Target-state contract

- Rendered Compose MUST contain exactly **one service: `coach-web`** (no `coach-mcp`, no `depends_on`, no sidecar healthcheck, no sidecar image/digest).
- Rendered Cloud Run service MUST contain **exactly one container: `coach-web`** (no `coach-mcp`, no sidecar TCP probe, no `COACH_MCP_*` env, no `INTERVALS_API_KEY`/`COACH_MCP_AUTH_TOKEN` `secretKeyRef`).
- Runtime secrets on Cloud Run MUST shrink to **4 unique objects / 4 bindings** (`OPENROUTER_API_KEY`, `GOOGLE_OIDC_CLIENT_SECRET`, `AUTH_SESSION_SECRET`, `DATA_ENCRYPTION_KEY`); `INTERVALS_API_KEY`, `COACH_MCP_AUTH_TOKEN` (and the `COACH_MCP_AUTH_REQUIRED` fail-closed guard) are sidecar-only and removed. OAuth tokens live in the encrypted dedicated GCS token object (MADR-0044), **not** in Secret Manager, SQLite, or the DB snapshot.
- `coach-web` connects only to `https://mcp.intervals.icu/mcp` over Streamable HTTP with OAuth; no `coach-mcp__` namespace, no `COACH_SERVER`, no sidecar params-wrapper/bounded-`$ref`/`response_format` adaptation.
- **Residual-reference check scope and exception (AC6 + @architect review finding, archived in PR #524 review comment 7991531826):** the residual-reference check covers **runtime/config/topology/workflow/script/test/as-built surfaces**. Within that scope, **historical MADR text (`docs/adr/**`) is the only allowed exception**, and no other exception may be added. The immutable #517 spike report deliverables under `docs/spikes/517-intervals-mcp-connector/` are **historical report deliverables (not an as-built surface)** and therefore add no exception to that check.

## 1. Compose, images, and local lanes

| Artifact (exact) | Current reference | Required change | Verification | Owner / child |
| :--- | :--- | :--- | :--- | :--- |
| `compose.yaml:36,41` | `COACH_MCP_URL`, `COACH_MCP_AUTH_TOKEN` in `coach-web` env | Remove; add official endpoint/OAuth settings (no client secret) | `compose config` JSON has no matching env keys; rendered `services` == `{coach-web}` | @developer/#519, @devops/#521 |
| `compose.yaml:74-75` | `coach-web.depends_on.coach-mcp: service_healthy` | Delete `depends_on` block | `docker compose config` renders no dependency; single service | @devops/#521 |
| `compose.yaml:101-172` (whole `coach-mcp:` service) | Sidecar env (`MCP_TRANSPORT/HOST/PORT`), `COACH_MCP_AUTH_TOKEN`, `INTERVALS_API_KEY`, `INTERVALS_ATHLETE_ID`, `INTERVALS_BASE_URL`, `HTTP_TIMEOUT_SECONDS`, `HTTP_MAX_RETRIES`, `CACHE_TTL_*`, healthcheck (bearer-aware `/sse`), resources | Delete entire service; keep `coach-data` volume for `coach-web` | Rendered Compose contains only `coach-web`; `coach-net` remains as needed | @devops/#521 |
| `compose.yaml:16-29` comments | `coach-mcp` service DNS/secret-scoping comments | Rewrite to single-container contract | Doc/comment residual check | @devops/#521 |
| `compose.dev.yml:33-38` | `coach-mcp` service + `COACH_MCP_IMAGE` digest pin `sha256:1fab8ffb…` | Delete service and pin; update lane comment | Lane `compose config` has only `coach-web` | @devops/#521 |
| `compose.qa.yml:33-38` | `coach-mcp` service + pin `sha256:49579bfc…` | Delete service and pin | Same | @devops/#521 |
| `compose.prod.yml:36-41` | `coach-mcp` service + pin `sha256:d2fcb0a5…` | Delete service and pin | Same | @devops/#521 |
| `compose.yaml` `coach-web` hardening | read_only, cap_drop, no-new-privileges, tmpfs, healthcheck, limits | Keep unchanged (single-container posture preserved) | Existing hardening assertions | @devops/#521 |

## 2. Sidecar-only env, secrets, and configuration

| Artifact (exact) | Current reference | Required change | Verification | Owner / child |
| :--- | :--- | :--- | :--- | :--- |
| Contract/runtime secret name `INTERVALS_API_KEY` | coach-mcp env + Cloud Run `secretKeyRef` (`cloud-run-deploy.yaml:338,805-808`) + `.env.*.example` + docs | Remove every runtime/compose/workflow/template reference; Secret Manager object retired by #523 after rollback window | Residual grep/checker; D4 expected-wiring assertion | @devops/#521, #523 |
| Runtime secret `COACH_MCP_AUTH_TOKEN` | shared both containers (`compose.yaml:41,107,142`; Cloud Run `cloud-run-deploy.yaml:753-756,800-803`) | Remove wiring and fail-closed guard; Secret Manager object retired by #523 | D4 expected wiring exact equality; residual check | @devops/#521, #523 |
| `COACH_MCP_AUTH_REQUIRED` | `config.py` (`MCPAuthConfigError`, `validate_mcp_auth_config`), compose env, Cloud Run `cloud-run-deploy.yaml:751,1065-1066` | Delete setting, boot validator, env, assertions; remove `COACH_MCP_AUTH_REQUIRED` from `.env.*.example` and docs | Unit/config tests; D4 guard updated | @developer/#519, @devops/#521 |
| `COACH_MCP_URL`, `COACH_MCP_IMAGE`, `COACH_MCP_CACHE_TTL_SECONDS`, `COACH_MCP_CACHE_TTL_VOLATILE_SECONDS` | `config.py`, compose lanes, `.env*.example` | Delete sidecar settings/templates; add official endpoint/OAuth token-store settings only | `Settings` model test; residual check | @developer/#519, #521 |
| `MCP_TRANSPORT`, `MCP_HOST`, `MCP_PORT`, `INTERVALS_ATHLETE_ID`, `INTERVALS_BASE_URL`, `HTTP_TIMEOUT_SECONDS`, `HTTP_MAX_RETRIES` | `.env.example:120-140` and lane templates/compose `coach-mcp` env | Delete sidecar-only templates/keys | Template residual check | @devops/#521 |
| Secret Manager pre-flight loop | `cloud-run-deploy.yaml:338` (6 names) | Drop `COACH_MCP_AUTH_TOKEN` and `INTERVALS_API_KEY` (loop becomes 4) | Workflow string assertions / negative test | @devops/#521 |
| D4 `expected_wiring` | `cloud-run-deploy.yaml:1031-1041` (2 containers, 7 bindings / 6 objects) | Exact map becomes `{"coach-web": {4 secrets}}`, no `coach-mcp`/`COACH_MCP_AUTH_REQUIRED`; message/comments updated | Post-deploy drift guard test in `tests/integration/test_compose_topology.py` | @devops/#521 |
| IAM / secret-count assertions & comments | `cloud-run-deploy.yaml:34-39,117,328-330,704,1006-1013`; `docs/admin_guide.md:607-611,639-641,646,663,676,899,904,1046-1047` | Reconcile to 4 runtime secrets/4 bindings; runtime SA accessor and deployer viewer grants drop the two sidecar secrets **only in #523 after rollback window** | IAM read-back gates + docs tests | @devops/#521 (assertions), #523 (live grants), #522 (docs) |
| Rollback wording | workflow comments/docs referencing N-1 2-container rollback | Target: previous-release rollback is a documented operational recovery path only; 2-container previous release requires the two retained secrets until #523 step 5; no automatic/runtime rollback | Docs contract test; release runbook review | @devops/#521/#522/#523 |
| `.env.example:79-140` | sidecar MCP/config block | Remove sidecar block; add OAuth endpoint/token-store settings (no secrets) | Template parse test | @devops/#521 |
| `.env.dev.example:11,31,41,48,77-78` | sidecar scope comment, `COACH_MCP_IMAGE`, `INTERVALS_API_KEY`, `COACH_MCP_AUTH_TOKEN`, cache knobs | Remove sidecar keys; add OAuth settings if relevant (dev auth disabled → connect surface disabled) | Template residual check | @devops/#521 |
| `.env.qa.example:11,33,43,50,79-80` | same | Same | Template residual check | @devops/#521 |
| `.env.prod.example:11,43,53,60,63,101-102` | same | Same; keep `AUTH_REDIRECT_URI` canonical for OAuth callback | Template residual check | @devops/#521 |

## 3. Cloud Run rendered service and deploy workflows

| Artifact (exact) | Current reference | Required change | Verification | Owner / child |
| :--- | :--- | :--- | :--- | :--- |
| `.github/workflows/cloud-run-deploy.yaml:291-309` "Resolve sidecar image refs" | resolves `ghcr.io/fpittelo/coach:prod`, outputs `coach_mcp_ref` | Delete step; remove `steps.sidecars` consumers | Workflow lint/grep; rendered service has no sidecar image | @devops/#521 |
| `cloud-run-deploy.yaml:650` `COACH_MCP_REF` env | renders sidecar image | Delete | Render step test | @devops/#521 |
| `cloud-run-deploy.yaml:710-770` coach-web env | includes `COACH_MCP_URL`, `COACH_MCP_AUTH_REQUIRED`, `COACH_MCP_AUTH_TOKEN` secretKeyRef | Remove sidecar env; add OAuth config (endpoint/canonical callback/token-store object) with no secret | Service YAML assertions | @devops/#521, #519 |
| `cloud-run-deploy.yaml:789-818` `coach-mcp` container | image/env/`INTERVALS_API_KEY`/`COACH_MCP_AUTH_TOKEN`/TCP probe/resources | Delete container block; single `coach-web` container with `/health` HTTP startup probe | Post-deploy read-back asserts `containers` length 1 | @devops/#521 |
| `cloud-run-deploy.yaml:1031-1070` D4 guard | expects `coach-mcp` wiring, `COACH_MCP_AUTH_REQUIRED=true`, 2-container text | Update exact expected wiring to 4 secret refs on `coach-web`; assert exactly one container; remove sidecar guard message | `tests/integration/test_compose_topology.py` drift-rejection simulations | @devops/#521 |
| `cloud-run-deploy.yaml:1582` deploy summary row | `coach-mcp image` row | Delete row | Workflow review | @devops/#521 |
| `cloud-run-deploy.yaml:35,117` header comments & secret counts | 6 secrets / 2-container wording | Update to 4 / single container | Grep/review | @devops/#521 |
| `.github/workflows/deploy.yaml:13-14,67,175-195` | verifies sidecar lane image resolves in GHCR | Delete sidecar verification step/lines | Workflow lint/grep | @devops/#521 |
| `.github/workflows/ci.yaml:88-93` | `./scripts/check_sidecar_drift.sh` step | Delete step | CI config review | @devops/#521 |
| `.github/workflows/ci.yaml:97-105` | live `coach-mcp` bearer-auth triple probe step | Delete step | CI config review | @devops/#521 |
| Cloud Run service YAML render (inside `cloud-run-deploy.yaml`) | 2-container pod; coach-mcp TCP probe; `COACH_MCP_*` | One container; preserve `coach-web` hardening, IAP/invoker, snapshot env/volume, startup probe, timeout, scale | Deploy gates + rendered YAML snapshot test | @devops/#521 |

## 4. Scripts and local tooling

| Artifact (exact) | Current reference | Required change | Verification | Owner / child |
| :--- | :--- | :--- | :--- | :--- |
| `scripts/check_sidecar_drift.sh` | resolves/pins `ghcr.io/fpittelo/coach:{dev,qa,prod}` vs compose pins | Delete script and its CI call; add no replacement | Residual check; `tests` no references | @devops/#521 |
| `scripts/ci_mcp_auth_triple.sh` | starts qa `coach-mcp`, probes `/sse` missing/wrong/valid token, writes step summary | Delete script + CI step; tests referencing it deleted/updated | No references; CI green | @devops/#521 |
| `scripts/preflight_auth_token_check.py` | validates `COACH_MCP_AUTH_TOKEN` strength/distinctness per lane | Delete script + call in `e2e-preflight.sh`; delete/replace tests | No references | @devops/#521 |
| `scripts/preflight_env_permissions_check.py:6` | docstring lists `INTERVALS_API_KEY` | Update secret list to remaining lane secrets | Unit test | @devops/#521 |
| `scripts/e2e-preflight.sh:134,140-155,213,253-254,265-268` | asserts `INTERVALS_API_KEY` message, `COACH_MCP_AUTH_TOKEN`, `EXPECTED_SERVICES={coach-web,coach-mcp}`, healthy 2-set, sidecars unpublished | Rewrite to single `coach-web` service, no sidecar token check, remove sidecar error text; keep loopback/no-host-port and auth-probe checks | `tests/integration/test_preflight_loopback.py`, integration tests | @devops/#521 |
| `scripts/lane.sh:13,172,178,220-221` | `EXPECTED_SERVICES={coach-web,coach-mcp}`, wait loop and messages | Single-service expected set; update comments/messages | `tests/integration/test_lane_script.py` | @devops/#521 |
| `scripts/verify_icu_crud.py` (whole file; `DEFAULT_MCP_URL` line 39, Sidecar adapter class lines 285+) | Intervals CRUD gate via `http://coach-mcp:8000/sse` and sidecar tools | Replace with official-connector OAuth release gate or retire it (no sidecar fallback); must not perform writes in spike; dependent child with separate PO approval for any write probe | `tests/test_verify_icu_crud.py` updated/deleted; residual check | @devops/#520/#521 |
| `scripts/prod-install.sh:151` | log expects `coach-web, coach-mcp healthy` | Update to single service | Shell/doc test | @devops/#521 |
| `scripts/prod-update.sh:294,331` | 2/2 healthy `{coach-web, coach-mcp}` messages | Update to 1/1 `{coach-web}` | `tests/test_prod_update.py` | @devops/#521 |
| `scripts/prod_update.py:84,425` | `EXPECTED_SERVICES` includes `coach-mcp`; health verdict "2/2" | Update to `{coach-web}` / "1/1" | `tests/test_prod_update.py` | @devops/#521 |
| `deploy/systemd/*` templates | references to 2-service lane/health text | Update to single container | Template tests/review | @devops/#521 |

## 5. Application code, legacy transport, namespace, guard adaptation

| Artifact (exact) | Current reference | Required change | Verification | Owner / child |
| :--- | :--- | :--- | :--- | :--- |
| `src/coach_web/mcp_client.py` | legacy SSE branch (`ssl?/sse`), static `Authorization: Bearer`, `httpx.AsyncClient`, `sse_client` | Replace with official Streamable HTTP + OAuth client (httpx2); no `sse_client`, no static bearer; C1 redaction | `tests/test_mcp_client.py` rewritten; transport tests | @developer/#519 |
| `src/coach_web/mcp_hub.py` | `COACH_SERVER = "coach-mcp"`, one-server hub, `coach-mcp__` namespace, `COACH_DEFAULT_ARGUMENTS`/`response_format` injection, local `#/$defs` `$ref` gate, sidecar `_serialize` envelope handling | Replace server identity/namespace, remove sidecar params-wrapper/response_format adaptation; new default-deny allow-list; output-schema validation/`$ref` handling per #516 | `tests/test_mcp_hub.py` rewritten; C5 tests | @developer/#519/#520 |
| `src/coach_web/agent.py` | `COACH_SERVER` import, `filter_model_tools`/`_dispatch_allow_list_refusal` sidecar prefix, allow-list 19+3 sidecar tool names, event guards (C1–C4), prompt names, `icu_*` constants, debrief collector | Replace with official tool names/namespace, matrix dispositions, C5 validation/fencing at all call sites, C6 equivalents/disable kill-switches, explicit-watt prompt preserved | `tests/test_agent.py`, integration tests | @developer/#520 |
| `src/coach_web/session_context.py` | `COACH_SERVER` import, sidecar tool-name domain sets, `coach-mcp__` prefix | Map to official tool names/namespace; preserve ledger fences/caps/RAM-only | `tests/test_session_context*.py` | @developer/#520 |
| `src/coach_web/analysis.py` | sidecar tool cost map, `icu_get_*` parsers/card | Replace with official mapping/parsers per matrix (R19 re-scope) | `tests/test_analysis.py` | @developer/#520 |
| `src/coach_web/briefing.py` | `COACH_SERVER` check, `READINESS_TOOL = intervals_get_readiness_dashboard` | Official readiness tool + response parsing | `tests/test_briefing.py` | @developer/#520 |
| `src/coach_web/mirror.py` | `COACH_SERVER`, `COMPLETED_SESSIONS_TOOL = icu_get_completed_sessions`, `ADD_COMMENT_TOOL = icu_add_session_comment`, `confirmed: True`, success-prefix contract | Official `list_activities` + `add_activity_comment`, observed result semantics, no blind retry, three-state outcome preserved | `tests/test_mirror.py` | @developer/#520 |
| `src/coach_web/microcycle.py:6,104` | `COACH_BATCH_CREATE_EVENTS_TOOL = "coach-mcp__icu_batch_create_events"`, batch preview/confirm token | Official `apply_calendar_changes` (or accepted re-scope) with C6 confirmation/idempotency equivalents; draft revalidation intact | `tests/test_microcycle.py`, `tests/test_week_api.py` | @developer/#520 |
| `src/coach_web/config.py:22-45,245-265` | `COACH_MCP_URL`, `COACH_MCP_AUTH_TOKEN`, `COACH_MCP_AUTH_REQUIRED`, `MCPAuthConfigError` | Delete sidecar settings/validator; add OAuth endpoint/canonical callback/token-store settings (no client secret) | `tests/test_config.py`, `tests/test_auth_config.py` | @developer/#519/#521 |
| `src/coach_web/app.py:1539` / hub factory & week approve | sidecar batch comment/reference; hub lifecycle uses sidecar settings | Official hub lifecycle + OAuth connect/callback/disconnect wiring; no sidecar wording | `tests/test_app.py`, `tests/test_week_api.py` | @developer/#519/#520 |
| `src/coach_web/static/app.js:90` | comment mentions `coach-mcp__*` raw tool names | Update to generic/new namespace; UI connection status/connect-disconnect accessibility | `tests/test_static_assets.py` | @developer/#520/#522 |
| `pyproject.toml:111` | ruff exclusion `tests/integration/test_coach_mcp_auth_probe.py` | Remove when the probe test is deleted; add `httpx2` direct dependency if required by #516 | `pyproject`/lock review; gates | @developer/#519/#521 |

## 6. Tests and contract pins

| Artifact (exact) | Current reference | Required change | Verification | Owner / child |
| :--- | :--- | :--- | :--- | :--- |
| `tests/integration/test_ci_mcp_auth_triple.py` | sidecar bearer-auth triple probe tests | Delete | Test suite | @devops/#521 |
| `tests/integration/test_coach_mcp_auth_probe.py` | live sidecar auth probe helper tests | Delete | Test suite + ruff exclusion | @devops/#521 |
| `tests/integration/test_preflight_auth_token_check.py` | tests for sidecar token preflight | Delete | Test suite | @devops/#521 |
| `tests/integration/test_preflight_env_permissions.py:??` | `INTERVALS_API_KEY` env docstring assertion | Update | Test suite | @devops/#521 |
| `tests/integration/test_compose_topology.py` | asserts 2-container compose, sidecar pins, D4 6/7 secret wiring, drift rejection, cloud-run 2-container gates | Rewrite to assert single `coach-web` compose/Cloud Run, 4-secret wiring, no sidecar references/pins/healthchecks; add negative tests for reappearing sidecar/secret wiring | Full test file; CI Compose Lane Validation | @devops/#521 |
| `tests/integration/test_preflight_loopback.py` | expects `coach-mcp` service/no host ports | Rewrite to single service | Test suite | @devops/#521 |
| `tests/integration/test_lane_script.py` | expected service set includes sidecar | Update | Test suite | @devops/#521 |
| `tests/integration/test_prod_install.py` | `INTERVALS_API_KEY` reference | Update | Test suite | @devops/#521 |
| `tests/test_mcp_hub.py` | 77 sidecar/`COACH_SERVER`/`coach-mcp__` references | Rewrite for official hub/default-deny/C5 | Test suite | @developer/#520 |
| `tests/test_mcp_client.py` | SSE/static bearer client tests | Rewrite for official OAuth Streamable HTTP client | Test suite | @developer/#519 |
| `tests/test_config.py` | 24 `COACH_MCP_*` references | Update | Test suite | @developer/#519 |
| `tests/test_agent.py` | 261 sidecar/tool/guard references | Update to official matrix/guards/C5 | Test suite | @developer/#520 |
| `tests/test_analysis.py`, `test_briefing.py`, `test_divergence_digest.py`, `test_microcycle.py`, `test_mirror.py`, `test_session_context.py`, `test_session_context_integration.py`, `test_static_assets.py`, `test_week_api.py`, `test_verify_icu_crud.py`, `test_app.py`, `tests/conftest.py` | sidecar/tool-name references (see counts in spike evidence) | Update/delete per matrix and retirement | Full suite | @developer/#520/#521 |
| `tests/test_prod_update.py` | sidecar service-set/health expectations | Update to 1/1 `{coach-web}` | Test suite | @devops/#521 |

## 7. Documentation and contracts

| Artifact (exact) | Current reference | Required change | Verification | Owner / child |
| :--- | :--- | :--- | :--- | :--- |
| `README.md:36` | topology diagram `coach-mcp` node | Single-container OAuth topology | Docs/Mermaid gate | @developer/#522 |
| `docs/user_guide.md:21,153` | `INTERVALS_API_KEY`, "Coach MCP server" troubleshooting | Update OAuth connect/disconnect/reconnect, connector limitations/Strava/external processing | Docs tests | @developer/#522 |
| `docs/admin_guide.md:20,33,35,37,43,56,93,275,372-394,411-437,513,607-611,646,663,676,899-904,1046-1047,1140,1149-1150` | sidecar env, secret loops, image pinning section, `verify_icu_crud` runbook, 2-container pod contract, troubleshooting | Rewrite final-state; add OAuth connect/disconnect/revocation runbook + C3 ordered retirement runbook; remove Sidecar Image Pinning section; update secret counts 6/7→4/4; `verify_icu_crud` replacement/retirement | Docs contract tests | @developer/#522 |
| `docs/security.md` (multiple lines: 55,131,152,157,185,298-305,315-338,347-353,370-404,516-527, etc.) | sidecar data flow, Secret Boundaries, B4/B6/B8/B10, snapshot/nLPD, historical appendix | Rewrite as-built: external connector flow/provider claims, OAuth/token store, no sidecar; Secret Boundaries remove `INTERVALS_API_KEY`/`COACH_MCP_AUTH_TOKEN`; B4 rewritten to remote connector; B6/B8/B10 fresh MADR-0034 R1–R8 dispositions; remove false local-only/europe-west6 processing claims; snapshot/token-object retention; new residual register | `tests/test_security_docs.py` (fresh assertions) | @developer/#522 |
| `docs/e2e-checklist.md:103,117,145,149` | prod env includes `INTERVALS_API_KEY`, `coach-web + coach-mcp healthy`, `coach-mcp` tool call | Single container, OAuth connect/disconnect/refresh/restart checks, official connector tool activity | Docs tests | @developer/#522 |
| `docs/accessibility.md` | connect/disconnect/status UI accessibility | Add OAuth connection UX accessibility requirements | Accessibility docs tests | @developer/#522 |
| `docs/architecture/arc42/01,02,03` + `README.md` | §1.1/§1.3/§1.5/§3; context/container/runtime/deployment/security diagrams & tables list `coach-mcp` | Rewrite 3 views and index: connector external system, single container, OAuth token store object, runtime connect/refresh/disconnect scenarios, deployment 4 secrets, security/nLPD/C5/C6, fresh MADR-0034 R1–R8 dispositions, back-index ADR-001 disposition | Mermaid + link docs gate; `test_security_docs` | @developer/#522 |
| `docs/adr/README.md` and prior MADRs | index rows 0027/0032/0033/0034; amendment sections | Sync amendments accepted via MADR-0044 (2026-12-23, #517 comment 7992017678); MADR-0044 accepted index row added; prior amendment headers effective | MADR lint/docs tests | @developer/#522 (final-state docs) |
| `src/coach_web/static/privacy.html`, `disclaimer.html`, `landing.html`, `landing/server.go`/`Dockerfile.landing` | privacy/legal copy (current local/Intervals claims) | Disclose official connector external processing, provider terms, Strava limitation, disconnect/retention; verify CTA/landing isolation unchanged; landing hash/CTA guards | Landing tests; legal review | @developer/#522 |
| `tests/test_static_assets.py`, `test_accessibility_docs.py`, `test_security_docs.py`, `test_week_adherence.py`, `test_week_api.py`, other doc-contract tests | sidecar/pinned doc assertions | Update final-state contract assertions | Full suite | @developer/#522 |

## 8. Secret Manager / IAM retirement runbook (dependent child #523 — NOT executed here)

Required sequence (AC6, preserved verbatim in order):

1. **New-release verification** — re-record/revalidate the known-good production release/digest baseline at planning time; deploy the single-container OAuth release under the normal release approval (Rule 5); verify full regression coverage (readiness/fitness/wellness/activity/calendar/library reads, session context, weekly approval, direct writes + guards, explicit-Watt/erasure preservation, debrief mirror, OAuth consent/refresh/restart/disconnect, single-container/secret drift gates) against known-good behavior; zero-warning CI + exact-SHA Deep Validation green.
2. **Single-container / secret drift gates** — rendered Compose == `{coach-web}`; rendered Cloud Run == one container; D4 exact 4-secret wiring; no `coach-mcp`/sidecar secret/drift references; residual-reference check clean (historical MADR text exception only within the runtime/config/topology/workflow/script/test/as-built scope).
3. **Documented rollback window** — keep the previous known-good release/digest **and** the old credentials (`INTERVALS_API_KEY`, `COACH_MCP_AUTH_TOKEN` and its Secret Manager versions/IAM bindings) usable throughout the owner-agreed rollback window. Previous-release rollback is documentation/operations only — never target architecture or automatic fallback.
4. **Old API-key revocation** — PO-owned vendor action at `intervals.icu` Settings → Developer Settings (clear/regenerate replaces the single account-level key). This is the step that closes portfolio MADR-0043 residual **R6**, whose deferral is recorded in portfolio #635 comment `7989740868` (2026-12-23): the key remains intentionally active at the account level while no longer referenced in HOME config; MADR-0043 file text D3 reads as directing revocation while that #635 acceptance record defers it, so coach-web records and follows the deferral and does not edit the other repository. It must NOT happen before both consumers (coach-web single-container release verified + rollback window passed) no longer need the key. Revocation occurs only at **#523 AC6 step 4 after cutover + rollback window**; the key must not be described as compromised (COND-6).
5. **Secret Manager / IAM deletion** — delete Secret Manager objects `INTERVALS_API_KEY` and `COACH_MCP_AUTH_TOKEN` (all versions), remove runtime-SA `secretmanager.secretAccessor` bindings and deployer per-secret `secretmanager.viewer` bindings for both; verify via fresh read-back (redacted) that the runtime SA holds exactly the 4 remaining accessor bindings and the deployer exactly 4 metadata viewers; rollback target after this step is the last healthy single-container revision (2-container previous release can no longer start without the deleted secrets — documented).

## 9. Residual-reference verification expectations

- Rendered Compose contains only `coach-web`.
- Rendered Cloud Run contains one container and exactly 4 secret refs.
- Negative/residual tests assert that a reappearing `coach-mcp` service/container, sidecar env, sidecar secret ref, sidecar healthcheck/pin, or sidecar workflow step fails CI/deploy gates.
- Repository residual scanner scope is **runtime/config/topology/workflow/script/test/as-built surfaces**; within that scope **historical MADR text (`docs/adr/**`) is the only allowed exception**. The immutable #517 spike report deliverables under `docs/spikes/517-intervals-mcp-connector/` are historical report deliverables, not an as-built surface, and add no exception. Exceptions must not be widened; no other exception may be added. (Reconciled per @architect review finding, PR #524 comment 7991531826.)
- COND-6 cross-reference: portfolio #635 comment `7989740868` (R6 deferral; key active at vendor, not compromised); revocation only at #523 AC6 step 4 after cutover + rollback window; keep old credentials/previous release usable through rollback window.
- No production changes are executed by #517; #521/#522 prepare repo state; #523 owns cutover and the ordered live retirement.
