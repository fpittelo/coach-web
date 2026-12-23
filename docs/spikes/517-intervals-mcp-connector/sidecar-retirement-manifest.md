# #517 AC6 — Binding sidecar-retirement manifest (prepared, NOT executed)

**Baseline:** `main` @ `b92273775d295b3558ddc555695aea7ecfc891fb` (2026-12-23; line anchors below validated against this commit — #525/#526 changed `.trivyignore`, `docs/security.md:605`, `pyproject.toml`, `uv.lock` and `Dockerfile.landing` without shifting any sidecar anchor). **Status:** prepared only — no production runtime/topology/secret/IAM/workflow/deployment change is made by this spike. **Owner mapping:** repo code/tests = #520/#521; docs = #522; production cutover/retirement sequence = #523. **No sidecar fallback, dual-MCP mode, feature flag, old REST/API-key path, or automatic old-revision fallback survives.**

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
| `deploy/systemd/coach-web.service.in`, `deploy/systemd/coach-web-update.service.in`, `deploy/systemd/coach-web-update.timer.in` | **No sidecar reference** — `grep -nE 'coach-mcp\|COACH_MCP\|INTERVALS_API_KEY\|COACH_SERVER\|coach-mcp__' deploy/systemd/*.in` returns 0 matches; the unit templates reference only `coach-web`/`coach-web-prod` and invoke the lane compose files (`coach-web.service.in:58,62` ExecStart/ExecStop use `compose.yaml` + `compose.prod.yml`) | **No change required — verified** (compose changes handled in §1) | Re-run the grep → 0 matches; template tests unchanged | @devops/#521 |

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
| `src/coach_web/config.py:22-45,244-262` | `COACH_MCP_URL`, `COACH_MCP_AUTH_TOKEN`, `COACH_MCP_AUTH_REQUIRED`, `MCPAuthConfigError`, `validate_mcp_auth_config` | Delete sidecar settings/validator; add OAuth endpoint/canonical callback/token-store settings (no client secret) | `tests/test_config.py`, `tests/test_auth_config.py` | @developer/#519/#521 |
| `src/coach_web/app.py:1539` / hub factory & week approve | sidecar batch comment/reference; hub lifecycle uses sidecar settings | Official hub lifecycle + OAuth connect/callback/disconnect wiring; no sidecar wording | `tests/test_app.py`, `tests/test_week_api.py` | @developer/#519/#520 |
| `src/coach_web/static/app.js:90` | comment mentions `coach-mcp__*` raw tool names | Update to generic/new namespace; UI connection status/connect-disconnect accessibility | `tests/test_static_assets.py` | @developer/#520/#522 |
| `pyproject.toml:117-119` | ruff per-file-ignores for sidecar test files: `test_preflight_auth_token_check.py` (117), `test_coach_mcp_auth_probe.py` (118), `test_ci_mcp_auth_triple.py` (119) | Remove each exclusion when the corresponding test file is deleted; add `httpx2` direct dependency if required by #516 | `pyproject`/lock review; gates | @developer/#519/#521 |

## 6. Tests and contract pins

| Artifact (exact) | Current reference | Required change | Verification | Owner / child |
| :--- | :--- | :--- | :--- | :--- |
| `tests/integration/test_ci_mcp_auth_triple.py` | sidecar bearer-auth triple probe tests | Delete | Test suite | @devops/#521 |
| `tests/integration/test_coach_mcp_auth_probe.py` | live sidecar auth probe helper tests | Delete | Test suite + ruff exclusion | @devops/#521 |
| `tests/integration/test_preflight_auth_token_check.py` | tests for sidecar token preflight | Delete | Test suite | @devops/#521 |
| `tests/integration/test_preflight_env_permissions.py:5-6` | **Docstring-only mention** of the lane secret list (`OPENROUTER_API_KEY`, `GITHUB_TOKEN`, `INTERVALS_API_KEY`, `AUTH_SESSION_SECRET`, ...); **no assertion pins the secret list** (the module tests the mode-600 checker contract) | Update docstring prose to the remaining lane secrets; no test-logic change required | Docstring residual grep; test suite | @devops/#521 |
| `tests/integration/test_compose_topology.py` | asserts 2-container compose, sidecar pins, D4 6/7 secret wiring, drift rejection, cloud-run 2-container gates | Rewrite to assert single `coach-web` compose/Cloud Run, 4-secret wiring, no sidecar references/pins/healthchecks; add negative tests for reappearing sidecar/secret wiring | Full test file; CI Compose Lane Validation | @devops/#521 |
| `tests/integration/test_preflight_loopback.py` | expects `coach-mcp` service/no host ports | Rewrite to single service | Test suite | @devops/#521 |
| `tests/integration/test_lane_script.py` | expected service set includes sidecar | Update | Test suite | @devops/#521 |
| `tests/integration/test_prod_install.py:40` | `INTERVALS_API_KEY` entry in the installed-env secret list fixture | Remove from the fixture/expectations | Test suite | @devops/#521 |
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
| `docs/admin_guide.md:20,33,35,37,43,56,93,95,275,372-394,411-437,513,607-611,639-642,646,663,676,899-904,1046-1047,1140,1149-1150` | sidecar env, secret loops, image pinning section, `verify_icu_crud` runbook, 2-container pod contract, troubleshooting | Rewrite final-state; add OAuth connect/disconnect/revocation runbook + C3 ordered retirement runbook; remove Sidecar Image Pinning section; update secret counts 6/7→4/4; `verify_icu_crud` replacement/retirement | Docs contract tests | @developer/#522 |
| `docs/security.md:55,131,152,157,185-186,255,298-305,315-338,347-353,370-404,463,516-527,570,656` (validated at `b922737`; #525 re-triaged line 605 without shifting these anchors) | sidecar data flow, Secret Boundaries, B4/B6/B8/B10, snapshot/nLPD, historical appendix | Rewrite as-built: external connector flow/provider claims, OAuth/token store, no sidecar; Secret Boundaries remove `INTERVALS_API_KEY`/`COACH_MCP_AUTH_TOKEN`; B4 rewritten to remote connector; B6/B8/B10 fresh MADR-0034 R1–R8 dispositions; remove false local-only/europe-west6 processing claims; snapshot/token-object retention; new residual register | `tests/test_security_docs.py` (fresh assertions) | @developer/#522 |
| `docs/e2e-checklist.md:103,117,145,149` | prod env includes `INTERVALS_API_KEY`, `coach-web + coach-mcp healthy`, `coach-mcp` tool call | Single container, OAuth connect/disconnect/refresh/restart checks, official connector tool activity | Docs tests | @developer/#522 |
| `docs/accessibility.md` | connect/disconnect/status UI accessibility | Add OAuth connection UX accessibility requirements | Accessibility docs tests | @developer/#522 |
| `docs/architecture/arc42/01,02,03` + `README.md` | §1.1/§1.3/§1.5/§3; context/container/runtime/deployment/security diagrams & tables list `coach-mcp` | Rewrite 3 views and index: connector external system, single container, OAuth token store object, runtime connect/refresh/disconnect scenarios, deployment 4 secrets, security/nLPD/C5/C6, fresh MADR-0034 R1–R8 dispositions, back-index ADR-001 disposition | Mermaid + link docs gate; `test_security_docs` | @developer/#522 |
| `docs/adr/README.md` and prior MADRs | index rows 0027/0032/0033/0034; amendment sections | Sync amendments accepted via MADR-0044 (2026-12-23, #517 comment 7992017678); MADR-0044 accepted index row added; prior amendment headers effective | MADR lint/docs tests | @developer/#522 (final-state docs) |
| `src/coach_web/static/privacy.html`, `disclaimer.html`, `landing.html`, `landing/server.go`/`Dockerfile.landing` | privacy/legal copy (current local/Intervals claims) | Disclose official connector external processing, provider terms, Strava limitation, disconnect/retention; verify CTA/landing isolation unchanged; landing hash/CTA guards | Landing tests; legal review | @developer/#522 |
| Doc-contract test files — exact exhaustive enumeration: (a) `tests/test_static_assets.py`; (b) `tests/test_security_docs.py`; (c) `tests/test_accessibility_docs.py`; (d) `tests/integration/test_compose_topology.py`; (e) `tests/test_week_api.py` (docstring only) | (a) pins sidecar/tool strings at `tests/test_static_assets.py:137,145,1190,1375,1381` (comments/docstrings naming `coach-mcp__icu_get_workout_compliance` / `coach-mcp__*`) and `assert "coach-mcp__" not in html` at line 1441 (`TestToolStatusIndicatorContract.test_raw_tool_names_are_never_rendered_or_stored`); (b) no sidecar/tool literal — pins `docs/security.md` B9/B10/CSP/landing contract via `TestB9ImplementedState`, `TestC6C7ImplementedState` (requires B10 `C6`/`C7`/`IMPLEMENTED`/`Literal["user", "assistant"]`/`AgentStreamRequest`/`approval gate`/`STRIDE review`/`test_week_api.py`), `TestCspPostureShipped`, `TestPublicLandingAssetNote`; (c) no sidecar/tool literal — pins `docs/accessibility.md` AT verification section (`test_at_verification_section_exists_with_tool_matrix`); (d) doc-contract classes `TestLocalTopologySecurityDocs` (security markers `LUKS`, `chmod 600`, `OpenRouter`, `loopback`, `trivy`, `HIGH/CRITICAL`), `TestReleaseGateDocs` (`admin_guide.md` `Release Gate`/`trivy`/`e2e-checklist`; checklist steps `OIDC login`, `Agent chat`, `Tool calls`, `Plan approval`), `TestDurableSnapshotDocs` (security/admin `MADR-0032`, `COACH_SNAPSHOT_BUCKET`, no "not yet implemented"/"PLANNED", `coachWebProjectIamViewer`), `test_adrs_carry_the_ratified_iam_viewer_role` (0032/0027/0031); (e) `tests/test_week_api.py:5` docstring mentions `coach-mcp` only (no sidecar-term assertion) | (a) update comments and replace the `coach-mcp__` assertion with the new official namespace/generic raw-tool-name contract; (b) no sidecar-term change — final-state docs rewrite must preserve or update its recorded B9/B10/CSP assertions; (c) not affected by sidecar retirement — extend only if connection UX docs require; (d) no sidecar-term doc assertion — final docs content update (sidecar/secret/timeout wording) must keep these markers or update coincident assertions; compose/pin/D4 sidecar assertions in the same file are covered in the tests row above; (e) update docstring only | Full suite; docs/mermaid/link gate | @developer/#522 (with #520 for static assertion) |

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

## 10. Exact residual-scan inventory (binding scope)

**Scan roots (exact file sets; run from repo root, excluding `.git/**`, `.venv/**`, `**/__pycache__/**`, `.mypy_cache/**`, `.pytest_cache/**`, `.ruff_cache/**`, `.coverage`, and binary files):**

| File set | Exact paths / globs |
| :--- | :--- |
| Runtime | `src/coach_web/**/*.py`, `src/coach_web/static/**` |
| Tests | `tests/**/*.py` |
| Config / topology / images | `compose.yaml`, `compose.dev.yml`, `compose.qa.yml`, `compose.prod.yml`, `.env.example`, `.env.dev.example`, `.env.qa.example`, `.env.prod.example`, `Dockerfile`, `Dockerfile.landing`, `pyproject.toml`, `uv.lock`, `landing/**`, `deploy/**/*.in` |
| Workflows | `.github/workflows/*.yml`, `.github/workflows/*.yaml` |
| Scripts | `scripts/**/*.sh`, `scripts/**/*.py` |
| As-built docs | `README.md`, `docs/**/*.md` **excluding only `docs/spikes/517-intervals-mcp-connector/**`** (covers top-level `docs/*.md` incl. `accessibility.md`, `admin_guide.md`, `architecture.md`, `e2e-checklist.md`, `license.md`, `security.md`, `user_guide.md`; `docs/architecture/**/*.md`; `docs/adr/**/*.md` subject to the sole exception below; and every other `docs/**` path remains inside the scan roots — no other `docs/spikes/**` path is excluded) |

**Sole allowed exception inside the scan roots:** `docs/adr/**/*.md` — historical MADR text (including MADR-0044 and amended MADRs 0027/0032/0033/0034). **Historical MADR text is the only allowed exception within the residual scan scope; exceptions must not be widened.**

**Outside the scan roots (excluded by scope definition — not exceptions, never scanned):** `docs/spikes/517-intervals-mcp-connector/**` — immutable #517 historical report deliverables (not an as-built surface; they add no exception and cannot trigger a gate failure). **No other `docs/spikes/**` path is excluded**; every other scan-root path remains subject to the gate. Also excluded by scope definition: `.git/**`, `.venv/**`, `**/__pycache__/**`, `.mypy_cache/**`, `.pytest_cache/**`, `.ruff_cache/**`, `.coverage`, binary files, and any path not listed in the scan-roots table above.

**Gate failure condition:** **any residual match inside the scan roots outside `docs/adr/**` fails the gate.** Matches inside `docs/adr/**` are the sole allowed historical-MADR exception; the out-of-scope directory `docs/spikes/517-intervals-mcp-connector/**` cannot trigger a failure; no other exception and no other `docs/spikes/**` exclusion exists.

**Residual patterns scanned (exact token-aware regex set; case-sensitive, `re.search` over UTF-8 file text):**
`coach-mcp`, `COACH_MCP_[A-Z_]+`, `COACH_SERVER`, `coach-mcp__`, `INTERVALS_API_KEY`, `(?<![A-Za-z0-9])(?:icu_get_(?:completed_sessions|trends|wellness|workout_compliance)|icu_add_session_comment|icu_batch_create_events|intervals_(?:get|list)_[a-z_]+|intervals_(?:create|update|delete)_event)(?![A-Za-z0-9_])`, `(?<![A-Za-z0-9])coach_mcp(?![A-Za-z0-9])`, `verify_icu_crud`, `ghcr\.io/fpittelo/coach`.
The legacy tool patterns are **token-aware** and match only the actual sidecar tool identifiers (`icu_get_*`, `icu_add_session_comment`, `icu_batch_create_events`, `intervals_get_*`, `intervals_list_*`, `intervals_create_event`, `intervals_update_event`, `intervals_delete_event`); they do **not** match legitimate non-sidecar identifiers such as `test_mirror_to_icu_defaults_to_false` / `test_mirror_to_icu_accepts_true` in `tests/test_debrief.py:278,284` (verified: no match; no rename needed). **Post-retirement expectation:** zero matches inside the scan roots outside `docs/adr/**`; any match inside the scan roots outside `docs/adr/**` fails the gate.

**Reproducible ref-aware scanner command (run per ref; verified with `REF=b92273775d295b3558ddc555695aea7ecfc891fb` and `REF=HEAD`):**
```bash
cd /home/frede/projects/HOME/coach-web && REF=b92273775d295b3558ddc555695aea7ecfc891fb python3 - <<'PY'
import os, re, subprocess
ref = os.environ["REF"]
P = [
    r"coach-mcp", r"COACH_MCP_[A-Z_]+", r"COACH_SERVER", r"coach-mcp__", r"INTERVALS_API_KEY",
    r"(?<![A-Za-z0-9])(?:icu_get_(?:completed_sessions|trends|wellness|workout_compliance)|icu_add_session_comment|icu_batch_create_events|intervals_(?:get|list)_[a-z_]+|intervals_(?:create|update|delete)_event)(?![A-Za-z0-9_])",
    r"(?<![A-Za-z0-9])coach_mcp(?![A-Za-z0-9])", r"verify_icu_crud", r"ghcr\.io/fpittelo/coach",
]
rx = re.compile("|".join(P))
ROOT_FILES = {
    "compose.yaml", "compose.dev.yml", "compose.qa.yml", "compose.prod.yml",
    ".env.example", ".env.dev.example", ".env.qa.example", ".env.prod.example",
    "Dockerfile", "Dockerfile.landing", "pyproject.toml", "uv.lock", "README.md",
}
SPIKE_PREFIX = "docs/spikes/517-intervals-mcp-connector/"
def in_scope(path):
    if path in ROOT_FILES: return True
    if path.startswith("src/coach_web/static/"): return True
    if path.startswith("src/coach_web/") and path.endswith(".py"): return True
    if path.startswith("tests/") and path.endswith(".py"): return True
    if path.startswith("landing/"): return True
    if path.startswith("deploy/") and path.endswith(".in"): return True
    if path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml")): return True
    if path.startswith("scripts/") and path.endswith((".sh", ".py")): return True
    if path.startswith("docs/") and path.endswith(".md"):
        return not path.startswith(SPIKE_PREFIX)
    return False
names = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", ref], text=True).splitlines()
hits = []
for path in sorted(n for n in names if in_scope(n)):
    try: raw = subprocess.check_output(["git", "show", f"{ref}:{path}"])
    except subprocess.CalledProcessError: continue
    if b"\x00" in raw[:4096]: continue
    if rx.search(raw.decode("utf-8", errors="ignore")): hits.append(path)
asbuilt = [h for h in hits if not h.startswith("docs/adr/")]
adr = [h for h in hits if h.startswith("docs/adr/")]
print(f"REF={ref} TOTAL_SCOPED_FILES={sum(1 for n in names if in_scope(n))}")
print(f"AS_BUILT_HITS={len(asbuilt)}"); print("\n".join(asbuilt))
print(f"ADR_EXCEPTION_HITS={len(adr)}"); print("\n".join(adr))
PY
```

**Verified per-ref inventories (regenerated with the ref-aware scanner command above; `tests/test_debrief.py` does not match the corrected token-aware patterns at either ref and is not listed):**

- **`main` `b92273775d295b3558ddc555695aea7ecfc891fb`:** `TOTAL_SCOPED_FILES=181`; **`AS_BUILT_HITS=66`**; **`ADR_EXCEPTION_HITS=9`**.
- **Feature head `80663dc64b445340895671510ca9cc65a112471e`:** `TOTAL_SCOPED_FILES=182`; **`AS_BUILT_HITS=66`** (as-built inventory identical to `main` — this PR adds only `docs/adr/0044-…md` and `docs/spikes/517-intervals-mcp-connector/**`); **`ADR_EXCEPTION_HITS=10`** (the `main` 9 + `docs/adr/0044-…md`).

**As-built inventory (identical at both `main` `b922737` and feature head; 66 files):** the as-built files containing at least one residual token are exactly: `.env.dev.example`, `.env.example`, `.env.prod.example`, `.env.qa.example`, `.github/workflows/ci.yaml`, `.github/workflows/cloud-run-deploy.yaml`, `.github/workflows/deploy.yaml`, `README.md`, `compose.dev.yml`, `compose.prod.yml`, `compose.qa.yml`, `compose.yaml`, `docs/admin_guide.md`, `docs/architecture/arc42/01-context-and-building-blocks.md`, `docs/architecture/arc42/02-runtime-and-delivery.md`, `docs/architecture/arc42/03-cross-cutting-and-security.md`, `docs/e2e-checklist.md`, `docs/security.md`, `docs/user_guide.md`, `pyproject.toml`, `scripts/check_sidecar_drift.sh`, `scripts/ci_mcp_auth_triple.sh`, `scripts/e2e-preflight.sh`, `scripts/lane.sh`, `scripts/preflight_auth_token_check.py`, `scripts/preflight_env_permissions_check.py`, `scripts/prod-install.sh`, `scripts/prod-update.sh`, `scripts/prod_update.py`, `scripts/verify_icu_crud.py`, `src/coach_web/agent.py`, `src/coach_web/analysis.py`, `src/coach_web/app.py`, `src/coach_web/briefing.py`, `src/coach_web/config.py`, `src/coach_web/mcp_client.py`, `src/coach_web/mcp_hub.py`, `src/coach_web/microcycle.py`, `src/coach_web/mirror.py`, `src/coach_web/session_context.py`, `src/coach_web/static/app.js`, `tests/conftest.py`, `tests/integration/test_ci_mcp_auth_triple.py`, `tests/integration/test_coach_mcp_auth_probe.py`, `tests/integration/test_compose_topology.py`, `tests/integration/test_lane_script.py`, `tests/integration/test_preflight_auth_token_check.py`, `tests/integration/test_preflight_env_permissions.py`, `tests/integration/test_preflight_loopback.py`, `tests/integration/test_prod_install.py`, `tests/test_agent.py`, `tests/test_analysis.py`, `tests/test_app.py`, `tests/test_briefing.py`, `tests/test_config.py`, `tests/test_divergence_digest.py`, `tests/test_mcp_client.py`, `tests/test_mcp_hub.py`, `tests/test_microcycle.py`, `tests/test_mirror.py`, `tests/test_prod_update.py`, `tests/test_session_context.py`, `tests/test_session_context_integration.py`, `tests/test_static_assets.py`, `tests/test_verify_icu_crud.py`, `tests/test_week_api.py`. (`deploy/systemd/*.in` has zero matches — verified.)

**ADR-exception inventories (allowed historical MADR text inside scan roots):**
- **`main` `b922737` — 9 files:** `docs/adr/0008-persistence-data-classification.md`, `docs/adr/0010-proactivity-model.md`, `docs/adr/0024-always-on-prod-lane-release-verified-auto-update.md`, `docs/adr/0025-conversation-memory-model-retention-and-injection-contract.md`, `docs/adr/0027-cloud-run-production-operating-model.md`, `docs/adr/0033-retire-github-mcp-sidecar-two-container-pod.md`, `docs/adr/0034-direct-conversational-calendar-writes.md`, `docs/adr/0035-release-triggered-cloud-run-deploy.md`, `docs/adr/README.md`.
- **Feature head `80663dc` — 10 files:** the 9 above plus `docs/adr/0044-transition-coach-web-to-the-official-intervals-icu-mcp-connector-with-oauth-and-retire-the-coach-mcp-sidecar.md`.

Matches in out-of-scope `docs/spikes/517-intervals-mcp-connector/**` are never scanned and cannot trigger a failure; no other `docs/spikes/**` path is excluded.
