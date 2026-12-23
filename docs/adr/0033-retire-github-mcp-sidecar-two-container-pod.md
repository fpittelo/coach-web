# MADR-0033: Retire the github-mcp sidecar — 2-container pod (coach-web + coach-mcp), no GitHub runtime coupling

- **Status:** accepted
- **Date:** 2026-12-12
- **Deciders:** @architect, @fpittelo (PO, MADR-0033 acceptance + sprint 42 go 2026-12-12); @cyber-security verdict 2026-12-12 (APPROVE WITH CONDITIONS C1–C8 embedded, Appendix B — comment 7651052319 normative)

## Context

The coach-web runtime currently ships as a **3-container pod**: `coach-web` (app), `coach-mcp` (Intervals.icu sidecar, port 8000), and `github-mcp` (upstream `ghcr.io/github/github-mcp-server` sidecar, port 8001, digest-pinned `v1.12.2@sha256:508a08…`). The github-mcp sidecar exists solely to serve the GitHub plan-storage coupling: fetching training-plan issues from and committing approved plan Markdown to `fpittelo/coach`, mediated by a runtime `GITHUB_TOKEN` secret.

This coupling is now obsolete on every axis:

1. **Durability supersession (MADR-0032, #417 — closed completed 2026-11-22).** `plan_drafts`, `athlete_objectives`, and `periodization_phases` are durably persisted in the Fernet-encrypted GCS snapshot store. GitHub-issue plan storage is no longer the SSOT for any data; it is a redundant write target.
2. **Live failure mode.** The sidecar produced real availability incidents at `2026-11-22T05:50Z/05:53Z` (github-mcp unreachable on `localhost:8001`, plan-approval turns degraded). Every pod carries this failure mode for a write path that is no longer needed.
3. **Footprint.** The sidecar reserves **512 MiB RAM** in the Cloud Run pod and in every local lane, for zero remaining product value.
4. **Secret surface.** The pod carries 6 runtime secrets; `GITHUB_TOKEN` exists only to feed the sidecar. Removing the coupling removes the secret and its binding/wiring/drift-guard surface.
5. **Prompt-injection surface (STRIDE B10 — indirect injection).** The model toolset currently admits a pass-through of github-mcp tools, exposing an external GitHub issue-body content vector into the agent loop. Retiring the sidecar and inverting the dispatch predicate to fail-closed eliminates the vector class.
6. **Cross-repo hygiene.** `fpittelo/coach` should stop receiving athlete training-plan commits (cleanup tracked in `fpittelo/coach#126`).

This ADR amends MADR-0027 (Amendment 0006) and the STRIDE boundaries in `docs/security.md`. Downstream implementation: application-layer decoupling = #442 (agent::developer), topology/infra shrink = #443 (agent::devops), both under Epic #440.

## Decision Drivers

- **D1 — Failure-mode elimination:** the `localhost:8001` sidecar dependency (incidents 2026-11-22T05:50Z/05:53Z) must not survive into future revisions.
- **D2 — Least privilege / secret-surface minimization (MADR-0008, home-governance §security):** a runtime secret that serves a retired write path must be retired; every secret in the pod must map to a live capability.
- **D3 — nLPD data-boundary hygiene:** athlete training plans must not be written to a third GitHub repository as a side effect of approval; durable storage stays in the encrypted snapshot store (MADR-0032, europe-west6).
- **D4 — Fail-closed dispatch (STRIDE B10):** with a single sidecar, any tool name that is not a coach-mcp or synthetic tool must be refused by default — the multi-server catalogue scan becomes dead logic and its removal must not weaken refusal behavior.
- **D5 — Rollback safety:** N-1 revision rollback must remain possible after deploy — valid **only until step (7) of condition C3** (C4); the Secret Manager `GITHUB_TOKEN` object is retired per the C3 ordering (owned by #443 + PO runbook).
- **D6 — KIS/YAGNI:** no replacement GitHub integration is built; the capability is deleted, not migrated.
- **D7 — Repudiation trail must not weaken (STRIDE B6):** plan approval keeps an audit trail of equivalent strength after the GitHub commit attestation disappears.

## Considered Options

### Option 1: Retain the 3-container pod, keep GitHub plan commits

- Pros: zero migration work; `plan_drafts.github_issue_ref` stays meaningful.
- Cons: keeps the 05:50Z/05:53Z failure mode, the 512 MiB pod reservation, the `GITHUB_TOKEN` secret and its D4 wiring surface, the B10 injection vector, and the third-party plan-copy data flow — all for a redundant write target. Violates D1–D3, D6.

### Option 2: Retire the sidecar, call GitHub directly from the app

- Pros: removes the sidecar footprint and the localhost hop.
- Cons: keeps the `GITHUB_TOKEN` runtime secret, the GitHub data-boundary flow, and requires building a new HTTP-GitHub client inside coach-web — new code to replace a capability we are deleting. Violates D2, D3, D6.

### Option 3 (chosen): Retire the sidecar AND the GitHub plan-storage coupling entirely

- Pros: eliminates the failure mode, the 3rd container, the 6th secret, the injection vector, and the cross-repo data flow in one decision; the durable store (MADR-0032) is already the SSOT; net-negative LoC (dead code deleted, nothing new built).
- Cons: `POST /api/plan/approve` loses the GitHub-commit attestation leg of its repudiation trail (mitigated, see Consequences); one nullable column (`plan_drafts.github_issue_ref`) becomes vestigial; docs/topology surgery spans two follow-up issues.

## Decision Outcome

Chosen option: **"Option 3 — retire the github-mcp sidecar and the GitHub plan-storage coupling."** The runtime pod becomes **2 containers (`coach-web` + `coach-mcp`)**, runtime secrets drop **6 → 5** (`OPENROUTER_API_KEY`, `GOOGLE_OIDC_CLIENT_SECRET`, `AUTH_SESSION_SECRET`, `DATA_ENCRYPTION_KEY`, `INTERVALS_API_KEY`), and coach-web's model toolset becomes **coach-mcp read tools + synthetic proposal tools only, enforced fail-closed**.

The six decisions below are **binding on #442/#443** (recorded to prevent mid-story re-litigation):

1. **Deletion manifest (appendix A).** The listed settings, plumbing, modules, fixtures, and tests are deleted exactly as enumerated — no "keep for later" residue.
2. **Fail-closed dispatch predicate.** `MCPClientHub` manages only `coach-mcp`. The dispatch predicate inverts to: `server != COACH_SERVER → refuse` AND `raw name ∉ COACH_MCP_ALLOWED_TOOLS → refuse`. The multi-server `servers: set` catalogue scan in `_dispatch_allow_list_refusal` is removed (it is unreachable logic with one server); the refusal drops its `hub_tools` parameter and becomes a pure name predicate with a single standardized refusal message. Synthetic tools dispatch before the refusal (current wiring, agent.py:1256-1271) and are explicitly unaffected — no exemption logic is added.
3. **`PlanApprovalResponse` API contract.** The `"partial"` value is **retained in the Literal but becomes reserved/never-emitted** in the 2-container topology (contract compatibility, zero migration risk; the unreachable branch is deleted). `steps` remains a single-element list. Emitted statuses are `approved | failed` only.
4. **`plan_drafts.github_issue_ref` column.** Deliberately **retained as a nullable column** — no Alembic batch table rebuild (KIS; historical rows may reference it). Follow-up trigger: the next migration that structurally touches `plan_drafts` may drop it; it is not tracked as its own issue (YAGNI).
5. **B6 repudiation post-state (corrected per @cyber-security verdict, condition C2).** For the affected flow — `POST /api/plan/approve` — the post-state trail is **two legs**: (i) the Intervals.icu calendar workout record (externally held, content-bearing) and (ii) a **dedicated structured approval log line mandated as #442 code (condition C1)** — the flow currently emits *no* application log line and writes *no* `plan_drafts` row (that store belongs to the weekly flow `POST /api/week/approve`, which never carried a GitHub commit and is unchanged here). Accepted residual (n=1, single tenant): independent external write-attestation legs drop from two external services to one; attribution rests on the single whitelisted IAP/OIDC identity, the Intervals.icu record, and the app-side log line.
6. **Documentation allocation.** `docs/specifications.md` module-tree lines (73, 83) → #442. arc42 `01/02/03` 3-container descriptions and the full as-built `docs/security.md` rewrite → #443. This ADR records the target state; #443 records the as-built state (Sprint 41 S2 precedent, `docs/adr/0008` "As built (#477)" note).

**Ratified transition mechanism (no code change):** `SettingsConfigDict(extra="ignore")` (config.py:15, already set) absorbs legacy `GITHUB_*` env lines during the transition window between #442 merge and #443 topology shrink — leftover compose env cannot boot-fail the app.

**MADR-0027 Amendment 0006:** the Cloud Run service spec moves to the 2-container pod; the Secret Manager pre-flight loop drops `GITHUB_TOKEN` for the **rendered 2-container spec** (6 → 5; this does not re-prove the N-1 secret's presence — see C4); the D4 `expected_wiring` drift guard asserts exactly `{"coach-web": {4 secrets}, "coach-mcp": {"INTERVALS_API_KEY": "INTERVALS_API_KEY"}}` (the `github-mcp` entry is deleted); the `github-mcp` pinned-digest verification is removed from the sidecar-resolution steps in **both** `.github/workflows/deploy.yaml` **and** `.github/workflows/cloud-run-deploy.yaml`. The `GITHUB_TOKEN` secret is retired in the exact 7-step order of condition C3 (implemented by #443 + PO runbook steps in `docs/admin_guide.md`); N-1 rollback validity **ends** at that retirement's final step (condition C4).

**Doc corrections carried by this revision (conditions C2/C4/C7):** B6 trail statements corrected (plan_drafts is not a leg of the single-plan approval flow); prompt-injection references corrected B9 → B10; rollback statements qualified; `docs/security.md` sections that stay stale until #443's as-built rewrite are enumerated (Secret & storage scoping, Secret Boundaries, GitHub Token Scope, the local-topology diagram, B4, B6) and the Secret Boundaries `GITHUB_TOKEN` row MUST flip from RETIRING to **RETIRED** (with retirement evidence link) as part of C3.

## Consequences

- **Positive:**
  - The 05:50Z/05:53Z sidecar-unreachable failure mode is eliminated by construction; plan approval executes one Intervals.icu call with no intermediary.
  - Pod footprint −512 MiB RAM on Cloud Run and every local lane; one less image to pin, verify, and patch (no more upstream github-mcp-server digest bumps in `deploy.yaml`/compose).
  - Secret surface 6 → 5 (in fact after condition C3 completes); the app process no longer loads or holds `GITHUB_TOKEN` in memory (nLPD minimization).
  - STRIDE B10: the external GitHub issue-body prompt-injection vector into the model loop is eliminated; the toolset is fail-closed by predicate, not by enumeration of a second server (C6 — strictly stronger than the fail-open pre-change behavior).
  - `fpittelo/coach` stops receiving athlete training-plan **new** writes (D3; cleanup `fpittelo/coach#126` unblocks after #443 merges — and per C8 MUST cover deleting the historical `plans/` content, not only stopping new writes).
- **Negative:**
  - Plan approval loses the GitHub-commit attestation leg of B6; external write-attestation drops to one external service (Intervals.icu) plus the C1-mandated app-side structured log line.
  - `plan_drafts.github_issue_ref` is vestigial until an eventual structural migration.
  - Historical plan Markdown already committed to `fpittelo/coach` remains exposed (C8 retained nLPD residual until `coach#126` cleanup).
  - Automatic rollback to a 3-container revision is possible only until C3 step (7) (C4).
- **Mitigations:**
  - B6: C1-mandated structured approval log line (`event=plan_approval`, plan/correlation id, sanitized `intervals_event_id`, outcome, UTC timestamp, `duration_ms` — metadata-only per MADR-0034 C6, regression-tested for field set and prose absence) + Intervals.icu record + single-account IAP/OIDC attribution.
  - Rollback (D5 → C4): the 7-step C3 retirement order keeps N-1 rollback valid until its final step; after that the rollback target is the last healthy 2-container revision (3-container re-bootstrap is a deliberate PO action).
  - Transition: `extra="ignore"` guarantees boot compatibility with legacy env files.

## Appendix A — Binding deletion manifest (for #442; file:line verified @ `e7af9c9`)

| Artifact | Location | Ruling |
|:---|:---|:---|
| `GITHUB_SERVER`, `github_url`/`github_token` params, dual-server `_clients` | `src/coach_web/mcp_hub.py:27,58-60,67-70,80-84` | delete |
| github-mcp tool pass-through + catalogue-scan refusal logic | `src/coach_web/agent.py:846-849,884-892` | delete; invert predicate (Decision 2) |
| "GitHub training-plan issues" prompt phrase | `src/coach_web/agent.py:144` | delete |
| `GITHUB_COMMIT_FILE_TOOL`, `github_commit` approval step, `_commit_markdown` | `src/coach_web/plan_approval.py:28,43,169-195` | delete |
| `build_plan_markdown()`, `_format_target()`, `DEFAULT_PLAN_REPO/BRANCH/DIRECTORY`, `approve_plan` `repo/branch/directory` kwargs | `src/coach_web/plan_approval.py:97-128,223-231,31-38,135-137` | delete (markdown rendering for GitHub storage only) |
| `github_client.py` + `tests/test_github_client.py` | `src/coach_web/`, `tests/` | delete (dead: zero importers in `src/`) |
| `models.TrainingPlan` | `src/coach_web/models.py:92-98` | delete (orphaned after client deletion; only `tests/` importers) — final call in cyber/PR review per Decision 1 |
| 5 `GITHUB_*` Settings fields | `src/coach_web/config.py:25-38` | delete; `extra="ignore"` (config.py:15) stays — ratified transition mechanism |
| conftest GITHUB env + dead `mock_github_client` + `sample_training_plan` fixtures | `tests/conftest.py:133-134,158-159,183-200` | delete/update |
| 6 markdown-only plan tests | `tests/test_plan_approval.py:166-209` | delete/update |
| `GITHUB_*` settings assertions | `tests/test_config.py:21-23,55-68` | delete/update |
| Docstring residue ("github-mcp tools are unaffected…") | `agent.py:791,837,866`, `session_context.py:168`, `app.py:1535` | delete |
| `specifications.md` module-tree github lines | `docs/specifications.md:73,83` | delete (assigned #442, Decision 6) |
| Residual gate | `grep -rIn 'github' src/coach_web` | must return only `alembic/versions/0003_plan_drafts.py` + `microcycle.py:332` |

## Appendix B — Binding conditions C1–C8 (@cyber-security MADR-0008 verdict 2026-12-12; condensed — the verdict on issue #441, comment 7651052319, is normative; ACCEPTANCE GATE)

> Verdict: **APPROVE WITH CONDITIONS** (posted on PR #489 and issue #441). Status may flip to `accepted` only after these conditions are embedded (this revision) and PO sign-off is recorded. #442 carries C1/C6, #443 carries C3/C5/C7 as **binding ACs**.

**C1 (B6 attestation — binding on #442 code).** The generic step logs are **not** sufficient attestation. The `POST /api/plan/approve` path currently emits no application log line (`plan_approval.py` has no logger; the endpoint opens no DB session and writes no `plan_drafts` row), and the only generic trace is the uvicorn access line, which carries no plan identifier, no Intervals.icu event id and no outcome. #442 MUST therefore add a dedicated structured approval log line, emitted on every approval attempt (approved, failed and refused alike), carrying exactly: `event=plan_approval`, `plan_draft_id` (the durable `plan_drafts` id when the flow persists one; otherwise a stable correlation id derived from the approved proposal — ISO week id plus resolved target date), `intervals_event_id` (the event id returned by `coach-mcp__intervals_create_event`, sanitized to the structural `[A-Za-z0-9_-]{1,64}` shape already enforced by `_safe_event_id_for_log`), `outcome`, `timestamp` (UTC ISO-8601) and `duration_ms`. The line MUST NOT contain plan prose, summaries, rationales, workout text, raw arguments, tokens or any other secret or health content (MADR-0034 C6 metadata-only posture). It inherits the existing bounded local log-retention contract (container stdout only; Cloud Logging stays retired) and MUST be covered by a regression test asserting the field set and the absence of prose.

**C2 (B6 trail accuracy).** The B6 post-state is **two legs for `POST /api/plan/approve`**: (i) the Intervals.icu calendar workout record (externally held, content-bearing) and (ii) the dedicated structured approval log line mandated by condition C1. The `plan_drafts` store (MADR-0032) is **not** a leg of this flow: it is written by the weekly approval flow (`POST /api/week/approve`), which never carried a GitHub commit and is unchanged by MADR-0033. Every ADR, PR and issue statement that lists `plan_drafts` as a leg of the retired single-plan approval MUST be corrected. Accepted residual (n=1, single tenant): the number of independent external write-attestation legs drops from two external services to one; attribution rests on the single whitelisted IAP/OIDC identity plus the Intervals.icu record and the app-side log line.

**C3 (secret retirement order — binding on #443 + PO runbook).** The `GITHUB_TOKEN` runtime secret is retired in this exact order; no step may be skipped or reordered: (1) #442 merged (the app no longer reads the token); (2) #443 merged (compose lane env scoping, `.env.*.example`, Cloud Run `service.yaml` and both deploy workflows no longer reference `GITHUB_TOKEN` or `github-mcp`); (3) the first healthy 2-container revision is verified (readiness probe 200, `POST /api/plan/approve` exercised once, D4 drift guard green); (4) the GitHub PAT is revoked at github.com (or reduced to a no-op scope) — retiring the Secret Manager object does **not** revoke the credential; (5) the per-lane env copies (`.env.dev`, `.env.qa`, `.env.prod`, chmod 600) are purged of `GITHUB_TOKEN` and of the now-unused `GITHUB_REPO` / `GITHUB_PLAN_BRANCH` / `GITHUB_PLAN_DIR` entries; (6) the Secret Manager object `GITHUB_TOKEN` and all its versions are deleted; (7) the runtime SA `roles/secretmanager.secretAccessor` binding and the deploy SA `roles/secretmanager.viewer` binding on `GITHUB_TOKEN` are removed, and the read-back of both IAM policies plus the deleted-secret response is recorded in the runbook. Only after step (7) is the runtime secret surface 6 → 5 in fact; until then the secret is merely unwired but still payload-readable by any principal holding the runtime-SA binding. The GitHub Actions built-in `secrets.GITHUB_TOKEN` (GHCR login) is a different credential and is **not** in scope of this retirement.

**C4 (rollback validity boundary).** N-1 rollback remains valid **only until step (7) of condition C3**. The N-1 (3-container) revision references `secretKeyRef: GITHUB_TOKEN` and cannot start once that secret object is deleted. The transition window therefore **closes** at the retirement step: after it, the only supported rollback target is the last healthy **2-container** revision; reverting to a 3-container revision requires deliberately re-creating the secret and the runtime-SA binding (a PO-executed re-bootstrap, outside the automatic rollback path). The pre-flight loop drop (6 → 5) covers the **rendered** 2-container spec only — it does not re-prove the presence of the N-1 secret, which is precisely why the object must outlive the transition window.

**C5 (D4 drift guard).** The tightened `expected_wiring` = `{"coach-web": {4 secrets}, "coach-mcp": {"INTERVALS_API_KEY": "INTERVALS_API_KEY"}}` is asserted by **exact equality** over the per-container `secretKeyRef` map; a re-appearing `github-mcp` container (with or without a token reference), any extra, missing or renamed container, and any `GITHUB_TOKEN` wiring in any container are D4 **violations** that fail the deploy run. This closes the wiring-drift surface; it opens none. Residual recorded: D4 asserts the `secretKeyRef` surface only — a secret inlined as a literal `env.value` in an existing container is not detected by D4 (pre-existing property, unchanged by this amendment). The deploy-lane guard comments/messages stating *6 secrets* MUST be updated to 5 in #443, and MADR-0027 Amendments 0001 (D5/D6), 0002 (D4) and 0004 (D5/D6) MUST be amended from *six per-secret bindings* / *6 secrets* to five so the SSOT carries no contradictory count.

**C6 (fail-closed dispatch predicate — binding on #442).** The dispatch predicate is exactly: refuse iff (`server != COACH_SERVER`) OR (`raw name ∉ COACH_MCP_ALLOWED_TOOLS`), where `server` and `raw name` are the two halves of the `<server>__<tool>` split. A tool name **without** the `__` separator has no server and is therefore **refused** — no raw-name resolution remains. The advertisement filter (`filter_model_tools`) MUST be inverted symmetrically: a schema is advertised only when its namespaced name is `coach-mcp__<tool>` with `tool ∈ COACH_MCP_ALLOWED_TOOLS`; any schema from another server is dropped rather than passed through. Synthetic tools remain dispatched before the refusal by exact equality on the four synthetic tool constants; no exemption logic is added, and no synthetic tool can be reached through a foreign or raw name. This is strictly stronger than the pre-change behaviour (the current predicate is fail-open for foreign servers) and creates no bypass.

**C7 (STRIDE reference accuracy / doc allocation).** The indirect prompt-injection vector described by MADR-0033 is boundary **B10** in `docs/security.md`; **B9** is the untrusted-content → DOM boundary and is unaffected by this ADR. Every MADR-0033, PR #489 and issue #442 reference to *STRIDE B9* for the prompt-injection vector MUST be corrected to B10. MADR-0033 enumerates the `docs/security.md` sections that remain stale until #443's as-built rewrite — *Secret & storage scoping*, *Secret Boundaries*, *GitHub Token Scope*, the local-topology diagram, B4 and B6 — and requires the Secret Boundaries `GITHUB_TOKEN` row to be flipped from *RETIRING* to *RETIRED* (with the retirement evidence link) as part of condition C3, so the SSOT never permanently advertises a retired secret.

**C8 (nLPD data boundary).** The data-boundary improvement is scoped to **new writes only**: after #442/#443 no athlete plan Markdown is written to `fpittelo/coach` and the app's only other GitHub client is deleted. Historical plan Markdown already committed to the public `fpittelo/coach` repository remains exposed and is a retained nLPD residual; `fpittelo/coach#126` MUST therefore cover **deleting the historical `plans/` content** (and any issue-body copies), not only stopping new writes. The nLPD claim MUST NOT be read as a general residency guarantee: the plan summary and workout DSL still cross the border to Intervals.icu, and the `plan_drafts` columns are plaintext inside the Fernet-encrypted local SQLite whose snapshots live in `europe-west6` (MADR-0032).

## References

Epic #440 · downstream #442 (app layer; binding C1/C6) / #443 (topology & infra; binding C3/C5/C7) · MADR-0027 (Amendment 0006 herein) · MADR-0032 (durable encrypted store; #417 closed 2026-11-22) · `docs/security.md` (B4, B6, B10, Secret Boundaries — stale sections per C7, as-built update in #443) · cross-repo cleanup `fpittelo/coach#126` (must include historical content deletion per C8) · incidents 2026-11-22T05:50Z/05:53Z (recorded on #441)

## Amendment 0001 (proposed via MADR-0044, 2026-12-23): retire the remaining coach-mcp sidecar — single-container pod (#517)

**Proposed in the #517 spike; effective only when MADR-0044 is accepted with explicit @fpittelo acceptance linked.** The GitHub-sidecar retirement decisions above **remain in force**; this amendment retires the remaining `coach-mcp` sidecar to reach the mandated target state:

- **Topology:** the 2-container pod (`coach-web` + `coach-mcp`) becomes **one container (`coach-web`)**; `coach-mcp`, its image/digest pins, `depends_on`, healthcheck, env (`INTERVALS_API_KEY`, `COACH_MCP_*`) and the shared internal bearer channel are retired in the same dependent-child sequence as MADR-0027 Amendment 0007 / #517 AC6 manifest.
- **Decision 2 (dispatch predicate) superseded on acceptance:** `MCPClientHub` no longer manages `coach-mcp`; `COACH_SERVER`, the `coach-mcp__` namespace, the sidecar params-wrapper/bounded-`$ref`/`response_format` adaptation and the sidecar allow-list names are replaced by the official connector contract with a default-deny allow-list (unknown = deny, including changelog-added tools) per MADR-0044 / #517 AC5 matrix.
- **Retained:** fail-closed dispatch (no pass-through server), synthetic tools dispatched before refusal, single-server posture (now the official connector), and the B6/B10 documentation posture updated by the final-state docs child (#522).
