# MADR-0033: Retire the github-mcp sidecar — 2-container pod (coach-web + coach-mcp), no GitHub runtime coupling

- **Status:** proposed
- **Date:** 2026-12-12
- **Deciders:** @architect, @fpittelo (PO, sprint 42 go 2026-12-12); @cyber-security verification required before acceptance (MADR-0008 routing)

## Context

The coach-web runtime currently ships as a **3-container pod**: `coach-web` (app), `coach-mcp` (Intervals.icu sidecar, port 8000), and `github-mcp` (upstream `ghcr.io/github/github-mcp-server` sidecar, port 8001, digest-pinned `v1.12.2@sha256:508a08…`). The github-mcp sidecar exists solely to serve the GitHub plan-storage coupling: fetching training-plan issues from and committing approved plan Markdown to `fpittelo/coach`, mediated by a runtime `GITHUB_TOKEN` secret.

This coupling is now obsolete on every axis:

1. **Durability supersession (MADR-0032, #417 — closed completed 2026-11-22).** `plan_drafts`, `athlete_objectives`, and `periodization_phases` are durably persisted in the Fernet-encrypted GCS snapshot store. GitHub-issue plan storage is no longer the SSOT for any data; it is a redundant write target.
2. **Live failure mode.** The sidecar produced real availability incidents at `2026-11-22T05:50Z/05:53Z` (github-mcp unreachable on `localhost:8001`, plan-approval turns degraded). Every pod carries this failure mode for a write path that is no longer needed.
3. **Footprint.** The sidecar reserves **512 MiB RAM** in the Cloud Run pod and in every local lane, for zero remaining product value.
4. **Secret surface.** The pod carries 6 runtime secrets; `GITHUB_TOKEN` exists only to feed the sidecar. Removing the coupling removes the secret and its binding/wiring/drift-guard surface.
5. **Prompt-injection surface (STRIDE B9).** The model toolset currently admits a pass-through of github-mcp tools, exposing an external GitHub issue-body content vector into the agent loop. Retiring the sidecar and inverting the dispatch predicate to fail-closed eliminates the vector class.
6. **Cross-repo hygiene.** `fpittelo/coach` should stop receiving athlete training-plan commits (cleanup tracked in `fpittelo/coach#126`).

This ADR amends MADR-0027 (Amendment 0006) and the STRIDE boundaries in `docs/security.md`. Downstream implementation: application-layer decoupling = #442 (agent::developer), topology/infra shrink = #443 (agent::devops), both under Epic #440.

## Decision Drivers

- **D1 — Failure-mode elimination:** the `localhost:8001` sidecar dependency (incidents 2026-11-22T05:50Z/05:53Z) must not survive into future revisions.
- **D2 — Least privilege / secret-surface minimization (MADR-0008, home-governance §security):** a runtime secret that serves a retired write path must be retired; every secret in the pod must map to a live capability.
- **D3 — nLPD data-boundary hygiene:** athlete training plans must not be written to a third GitHub repository as a side effect of approval; durable storage stays in the encrypted snapshot store (MADR-0032, europe-west6).
- **D4 — Fail-closed dispatch (STRIDE B9):** with a single sidecar, any tool name that is not a coach-mcp or synthetic tool must be refused by default — the multi-server catalogue scan becomes dead logic and its removal must not weaken refusal behavior.
- **D5 — Rollback safety:** N-1 revision rollback must remain possible after deploy; therefore the Secret Manager `GITHUB_TOKEN` object is retired only **after** the first healthy 2-container revision is verified (ordering constraint, owned by #443).
- **D6 — KIS/YAGNI:** no replacement GitHub integration is built; the capability is deleted, not migrated.
- **D7 — Repudiation trail must not weaken (STRIDE B6):** plan approval keeps an audit trail of equivalent strength after the GitHub commit attestation disappears.

## Considered Options

### Option 1: Retain the 3-container pod, keep GitHub plan commits

- Pros: zero migration work; `plan_drafts.github_issue_ref` stays meaningful.
- Cons: keeps the 05:50Z/05:53Z failure mode, the 512 MiB pod reservation, the `GITHUB_TOKEN` secret and its D4 wiring surface, the B9 injection vector, and the third-party plan-copy data flow — all for a redundant write target. Violates D1–D3, D6.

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
5. **B6 repudiation post-state.** The approval trail is 3-way **without GitHub**: (i) the Intervals.icu calendar workout record, (ii) the durable Fernet-encrypted `plan_drafts` store (MADR-0032), (iii) the existing structured secret-redacted application logs (approval flow: tool dispatch, status, durations). **Condition C1 (binding on #442 pending @cyber-security verification):** if the cyber verification rules that the generic step logs are insufficient attestation, a dedicated structured approval log line (`plan_draft_id`, `intervals_event_id`, outcome) is #442 code, mandated by that verdict — silence is not an option; the default recorded here is that the existing three trails suffice pending that ruling.
6. **Documentation allocation.** `docs/specifications.md` module-tree lines (73, 83) → #442. arc42 `01/02/03` 3-container descriptions and the full as-built `docs/security.md` rewrite → #443. This ADR records the target state; #443 records the as-built state (Sprint 41 S2 precedent, `docs/adr/0008` "As built (#477)" note).

**Ratified transition mechanism (no code change):** `SettingsConfigDict(extra="ignore")` (config.py:15, already set) absorbs legacy `GITHUB_*` env lines during the transition window between #442 merge and #443 topology shrink — leftover compose env cannot boot-fail the app.

**MADR-0027 Amendment 0006:** the Cloud Run service spec moves to the 2-container pod; the Secret Manager pre-flight loop drops `GITHUB_TOKEN` (6 → 5 secrets); the D4 `expected_wiring` drift guard asserts exactly `{"coach-web": {4 secrets}, "coach-mcp": {"INTERVALS_API_KEY": "INTERVALS_API_KEY"}}` (the `github-mcp` entry is deleted); the `github-mcp` pinned-digest verification in `deploy.yaml`'s sidecar-resolution step is removed. The `GITHUB_TOKEN` Secret Manager object and its IAM bindings are retired manually **after** the first healthy 2-container revision is verified (D5) — runbook step in `docs/admin_guide.md` (#443).

## Consequences

- **Positive:**
  - The 05:50Z/05:53Z sidecar-unreachable failure mode is eliminated by construction; plan approval executes one Intervals.icu call with no intermediary.
  - Pod footprint −512 MiB RAM on Cloud Run and every local lane; one less image to pin, verify, and patch (no more upstream github-mcp-server digest bumps in `deploy.yaml`/compose).
  - Secret surface 6 → 5; the app process no longer loads or holds `GITHUB_TOKEN` in memory (nLPD minimization).
  - STRIDE B9: the external GitHub issue-body prompt-injection vector into the model loop is eliminated; the toolset is fail-closed by predicate, not by enumeration of a second server.
  - `fpittelo/coach` stops receiving athlete training-plan commits (D3; cleanup `fpittelo/coach#126` unblocks after #443 merges).
- **Negative:**
  - Plan approval loses the GitHub-commit attestation leg of B6; the trail rests on Intervals.icu + the encrypted store + app logs (D7 mitigations below).
  - `plan_drafts.github_issue_ref` is vestigial until an eventual structural migration.
  - Historical plan Markdown already committed to `fpittelo/coach` remains there (out of scope to purge; data boundary applies to new writes only).
- **Mitigations:**
  - B6: three-way trail retained (Intervals.icu record, MADR-0032 encrypted durable store, structured redacted logs); single-account IAP + OIDC whitelist attribution unchanged; C1 condition routes any cyber-mandated approval-log line into #442.
  - Rollback (D5): Secret Manager object retirement strictly post-verification; N-1 revisions keep their wiring valid during the transition window.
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

## References

Epic #440 · downstream #442 (app layer) / #443 (topology & infra) · MADR-0027 (Amendment 0006 herein) · MADR-0032 (durable encrypted store; #417 closed 2026-11-22) · `docs/security.md` (B4, B6, B9, Secret Boundaries — as-built update in #443) · cross-repo cleanup `fpittelo/coach#126` · incidents 2026-11-22T05:50Z/05:53Z (recorded on #441)
