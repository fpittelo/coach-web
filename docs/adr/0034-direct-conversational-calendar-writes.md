# MADR-0034: Direct Conversational Intervals.icu Calendar Writes

- **Status:** accepted
- **Date:** 2026-11-26
- **Deciders:** @fpittelo (PO direction 2026-11-26: direct single-event calendar CRUD in the `n=1` cockpit), @architect (specification, issue #466), @cyber-security (MADR-0008 verdict APPROVE-WITH-CONDITIONS C1–C8 and accepted residuals R1–R8, [comment 7199920667](https://github.com/fpittelo/coach-web/issues/466#issuecomment-7199920667)), @developer (implementation)
- **Supersedes:** the cancelled intermediate-UI-approval design of #463 / PR #464 (closed unmerged by PO decision 2026-11-26)
- **Related:** Sprint 39 marker #465 · routed follow-ups #467 (F1), `fpittelo/coach#127` (F2), #468, #469

## Context

Coach Web's agent could read the Intervals.icu calendar but could not edit it conversationally: the
model toolset carried the sidecar's READ family only, and calendar writes were reachable exclusively
through the human approval endpoint `POST /api/plan/approve`. The athlete-owner asked for the natural
cockpit flow — "move Thursday's threshold session to Friday", "write next week's ERG workouts with
explicit Watts", "delete that duplicate event" — to mutate the calendar directly in conversation,
without an intermediate approval card.

The change is deliberately narrow and proportionate to the `n=1` single-tenant posture (Cloud Run
IAP + in-app Google OIDC whitelist). It exposes exactly **three** single-event writes
(`intervals_create_event`, `intervals_update_event`, `intervals_delete_event`), adds no endpoint, no
secret, no ingress, no persistence and no UI surface (the one shared internal bearer token arrived
later with F1/#467 — see the R6 post-state). Every other upstream write stays invisible and is
refused pre-hub. Direct writes are not a new authorization model: the authenticated chat request
itself is the authorization for a single-event mutation, and human approval remains the boundary for
everything else (the 7 other `coach-mcp` writes, batch/activity/wellness writes, and
`POST /api/plan/approve`).

The design converts every prompt-level expectation that a *control* is required into a deterministic
server-side guard: mutation fan-out is budgeted (C1), update/delete targets must have been verified
by a same-run read (C2), the athlete id is pinned to self (C3), the dual-field workout erasure trap
is made unreachable (C4), the transport schema gate is hardened against external/cyclic references
(C5), and logging/doc claims are made truthful (C6/C7). The residual risks are explicitly accepted
by the PO under the 2026-11-26 `n=1` decision and recorded verbatim below (R1–R8).

## Decision Drivers

- **Owner ergonomics:** create/update/delete single calendar events — including explicit-Watt ERG
  `workout_doc` DSL — in the same conversational turn.
- **Least privilege:** exactly three single-event tools; default-deny allow-list at both the
  advertisement and dispatch boundaries; no batch calendar family.
- **Deterministic controls over prompt directives:** budgets, verified targets, pinned identity and
  preservation guards must be enforced server-side, before `hub.execute_tool`.
- **nLPD / Swiss privacy:** `coach-web` logs metadata only (tool name, structurally-safe event id,
  status, duration/counts) — never workout prose or tool-result bodies.
- **KIS & YAGNI:** no new endpoint, secret, migration, UI card or companion-repo change.

## Considered Options

1. **Intermediate approval card per single-event write (rejected — #463 / PR #464).** Adds a UI
   surface and a second confirmation dialog for the highest-frequency calendar operation. Closed
   unmerged by PO decision 2026-11-26 after the `@architect` + `@developer` consensus audit.
2. **Expose the full batch/calendar write family (rejected).** Disproportionate blast radius
   (unbounded fan-out, multi-field overwrite semantics) at `n=1`.
3. **Three direct single-event writes + deterministic server-side guards (chosen).** Smallest change
   that satisfies the conversational intent while keeping fan-out, target attribution, identity and
   data-loss failure modes bounded.

## Decision

Expose `COACH_MCP_EVENT_WRITE_TOOLS = {intervals_create_event, intervals_update_event,
intervals_delete_event}` and set `COACH_MCP_ALLOWED_TOOLS = COACH_MCP_READ_TOOLS |
COACH_MCP_EVENT_WRITE_TOOLS`, enforced identically in `filter_model_tools()` and
`_dispatch_allow_list_refusal()` (raw and namespaced). Enforce the following binding conditions.

### Binding conditions (C1–C7)

- **C1 — Per-user-action mutation budget.** `ICU_EVENT_MUTATION_BUDGET = 7` per agent run
  (`IcuEventMutationBudget`, mirroring `IcuReadBudget`). A call exceeding the cap is refused before
  `hub.execute_tool()` — never executed, never charged. The model-facing refusal and the log carry
  the tool name and counts only.
- **C2 — Server-side read-before-write gate.** `intervals_update_event` and
  `intervals_delete_event` are refused pre-hub unless the exact target `event_id` (flat
  `arguments["event_id"]` or wrapped `arguments["params"]["event_id"]`) was resolved by a
  **successful** `intervals_get_event` call in the same run. Success is strict: the returned payload
  must parse as a JSON `dict` without an `"error"` key — a failed `"Error fetching event..."`
  text, a hub error object or any non-object payload never qualifies. **Honest limitation:** C2 is a
  deterministic target-attribution / correctness control, **not** a prompt-injection barrier; an
  injected instruction can satisfy it by calling `intervals_get_event` first.
- **C3 — `athlete_id` pinned to self.** Before `hub.execute_tool` on all three event writes,
  `coach-web` deep-copies the arguments and pins `athlete_id` to the server-owned self value `"0"`:
  in the wrapped shape inside `params` (stripping any stray top-level `athlete_id`), otherwise
  top-level. A model-emitted `iXXXXX` can never target another athlete's calendar.
- **C4 — `description` / `workout_doc` preservation guard.** `intervals_update_event` is refused
  pre-hub when `description` is present (`not None`) and `workout_doc` is absent (`None`), because
  the sidecar then overwrites the calendar field and silently erases the compiled ERG workout. The
  refusal is static and self-correcting: resend both fields, or pass `workout_doc=""` for a
  prose-only calendar note.
- **C5 — Hardened local-only `$ref` schema gate.** The hub resolves only same-document
  `#/$defs/<Key>` references: no network or filesystem access for any other `$ref` (C5a); a visited
  key set plus a hard cap of 8 hops (C5b); unresolvable or cyclic references fail closed as
  non-permissive — no `response_format` injected — with one WARNING naming the tool only (C5c); and
  caller arguments are `copy.deepcopy`-ed before mutation (C5d). The default is injected into the
  declared container (`params` when wrapped, top level when flat) only when the dereferenced target
  declares `response_format` or is permissive (no properties, `additionalProperties` not `False`).
- **C6 — Two-tier nLPD logging hygiene.** `coach-web` logs metadata only: the allow-list refusal is
  reworded to `"Refused coach-mcp tool outside the allow-list: %s"` (tool name only), and every
  event-write execution/guard log records tool name, `event_id` only when structurally safe, outcome
  status and duration/counts — zero `name`, `description`, `workout_doc` or tool-result body. The
  system-level claim remains a **two-tier reality**: `coach-mcp`'s stderr audit trail records the
  redacted full arguments (including training prose) on every mutation; `redact_structure` removes
  only secret/token/e-mail material (residual R8, routed to F2). "Zero user/workout prose logged" is
  **not** asserted system-wide.
- **C7 — Documentation truthfulness.** `docs/security.md` B10 is rewritten (not amended) to replace
  the false pre-MADR-0025 claims with the server-owned encrypted thread posture and the scoped
  three-tool PO exception; B6 and the Local STRIDE Summary Table record the new path and its
  attribution caveat; `arc42/01` (C4 relationship label + tables), `02` and `03` (§1.1, §1.5, §3)
  are synchronised; `README.md` and `docs/{user_guide,admin_guide,e2e-checklist}.md` describe the
  direct-write flow and the `workout_doc.steps` check.

### PO-accepted residual risks (R1–R8, verbatim)

Recorded as accepted under the PO decision of 2026-11-26 and the single-owner (`n=1`) posture.

**R1 — Indirect prompt injection driving a calendar mutation (accepted).** Untrusted content in the
owner's own Intervals.icu event fields (or in the `fpittelo/coach` repo, until Epic #440 retires
`github-mcp`) is read back by `intervals_get_event` and appended **unsanitized** as `role="tool"`
content (`agent.py:1108`) — the sanitizer covers the 5 prompt blocks only, never tool results. The
model may then emit `intervals_update_event` / `intervals_delete_event`. *Source must already be
inside the owner's own data plane; impact is bounded to the owner's own calendar (training-plan
corruption / deletion — not exfiltration).* Partially mitigated by C2 (target attribution — **not**
an injection control) and by the prompt contract; **not eliminated**. Accepted at `n=1`.

**R2 — LLM intent / target misread (accepted).** The model may mutate the wrong event, or mutate when
the turn was hypothetical. Mitigations: C2 (deterministic verified-id gate), the "clarify before
mutating on hypothetical turns" directive, and truthful outcome reporting (a directive, not a
control). Residual stands.

**R3 — No in-app undo/rollback and no idempotency key (accepted).** `intervals_update_event` /
`intervals_delete_event` are declared `idempotent_hint=False`; a retry after a timeout can duplicate
a create, and there is no in-app rollback. Recovery is Intervals.icu's own calendar UI / history.
Bounded by C1 (mutation budget) and `AGENT_MAX_TOOL_ITERATIONS`.

**R4 — Dual-field `description`/`workout_doc` data-loss trap (mitigated by C4).** Verified semantics
in `coach_mcp/server.py::intervals_update_event`: `workout_doc` omitted + `description` present ⇒ the
calendar field is overwritten and the Intervals.icu-side compiled ERG workout is **erased**. C4 makes
that unreachable; residual = C4 over-constrains prose-only edits on structured events (remedy: resend
both fields, or an empty-string `workout_doc`).

**R5 — Repudiation attribution is by construction, not by identity (accepted; STILL OPEN after F1).**
`coach_mcp/audit.py::_resolve_caller` returns the constant `"anonymous"`; the audit entry records
tool / athlete id / arguments / outcome / correlation id but **not** the session identity.
Attribution rests on (a) the single whitelisted identity, (b) the server-owned encrypted transcript
(MADR-0025 C2), (c) Intervals.icu's own event history. **A MADR-0034 claim that the audit log
attributes the mutation to the owner would be inaccurate** (C6/C7).

**Post-state (F1 delivered, #467, MADR-0034 condition C1):** wiring the shared
`COACH_MCP_AUTH_TOKEN` **does not close R5**. A shared bearer proves *credential possession* by the
calling process, not owner/session identity — the sidecar still records `caller="anonymous"`.
Closing R5 requires a separate caller-identity mapping that puts a non-`anonymous`, owner/session
attributed principal into the audit entry (and a dedicated epic that also defines the mapping's
trust boundary). The shared token must never be described as owner identity.

**R6 — The `coach-mcp` MCP endpoint was unauthenticated inside the Cloud Run instance (CLOSED by
F1, #467).** Pre-F1, `COACH_MCP_AUTH_TOKEN` appeared **nowhere** in this repository;
`coach_mcp/config.py` defaults it to `""` ⇒ `BearerTokenMiddleware` was not applied ⇒ the endpoint
that serves `intervals_delete_event` was reachable by any process in the instance's shared network
namespace, **bypassing the `coach-web` allow-list entirely**. Pre-existing (the same endpoint already
serves `intervals_create_event` for `POST /api/plan/approve`); #466 raised its value, did not create
it.

**Post-state (F1 delivered, #467):** one shared `COACH_MCP_AUTH_TOKEN` Secret Manager object is
bound to **both** containers (same `secretKeyRef`; 6 unique objects / 7 per-container bindings),
Compose lanes interpolate ONE per-lane variable into both services, `coach-web` sends
`Authorization: Bearer …` on both transports (`mcp_client.py`), and the sidecar's constant-time
`BearerTokenMiddleware` rejects everything else with `401`. A process without the token can no
longer reach the MCP endpoint. What this proves is *credential possession* (Spoofing / Tampering /
Elevation of Privilege closed for unauthenticated pod-local access); it does **not** provide caller
identity — see R5, which stays open.

**R7 — Post-mutation drift against the SQLite plan state and the legacy GitHub plan Markdown
(accepted).** A direct write updates neither `plan_drafts` (`approved_week_row` →
`approved_week_digest`, `MorningBriefingCard`, `pending_debriefs`, `divergence_digest`) nor the legacy
`fpittelo/coach` plan Markdown ⇒ the prompt may assert a stale week and the GitHub plan may diverge
from the live calendar. In-scope mitigation: the `approved_week_digest` live-calendar precedence note
+ the "verify with `intervals_list_events`" directive. The divergence itself is **not** reconciled
(explicit PO cut).

**R8 — The sidecar audit log carries workout prose (pre-existing; accepted + routed).**
`coach_mcp/audit.py::build_audit_entry` records the redacted full arguments; `redact_structure`
strips only secret/token/e-mail material ⇒ `name`/`description`/`workout_doc` (training-plan prose,
personal data under nLPD) are written to the sidecar's stderr trail on every event mutation, and land
in the container/Cloud Run log retention. `coach-web`'s own logs must stay metadata-only (C6(a)) and
the system-level claim must be corrected (C6(b)). → **F2**.

## Out of Scope

- **F1 (DELIVERED in #467):** bearer token on the internal `coach-web` → `coach-mcp` MCP channel —
  one Secret Manager object referenced by both Cloud Run containers (6 unique objects / 7
  per-container bindings), one Compose per-lane interpolation variable into both services,
  `SecretStr` at the Pydantic boundary, an auth-aware sidecar healthcheck, a fail-closed
  `COACH_MCP_AUTH_REQUIRED` boot guard for an enabled-but-empty Cloud Run payload, and the D4
  exact-equality drift guard. **Closes R6 only.** R5 (audit attribution) remains open pending a
  separate caller-identity mapping.
- **F2 (routed to `fpittelo/coach#127`):** sidecar audit argument minimization (field names/hashes
  instead of workout values). Closes R8.
- **#468:** `POST /api/plan/approve` / `plan_approval.py` reconciliation; its pre-existing
  prefixed-output defect and the `plan_drafts` reconciliation stay untouched.
- **#469:** `propose_week_plan` / `build_batch_event_draft` weekly and legacy approval-flow changes.
- Zero changes to `src/coach_web/static/*`, FastAPI routes, DB/Alembic migrations,
  `plan_approval.py`, `WeeklyPlanDraft`, or companion repositories. `coach-mcp` container env and
  the D4 secret wiring were out of scope for #466 and were changed **only** by F1/#467 (5 → 6
  unique Secret Manager objects, 4 + 1 → 5 + 2 per-container bindings).

## Consequences

- **Positive:** the owner edits the calendar in conversation with explicit-Watt ERG workouts; the
  three writes are bounded, target-verified, self-pinned and erasure-safe by deterministic server
  code; the toolset remains default-deny; `coach-web` logs stay metadata-only; the security and
  arc42 documents now state the two-tier audit reality accurately.
- **Negative / accepted:** R1–R8 above; in particular, indirect prompt injection within the owner's
  own data plane is not eliminated, the sidecar audit still carries redacted workout prose until F2,
  and the audit trail remains **not identity-attributed** (R5) even after F1 — F1 closes R6 only.
- **Verification:** `tests/test_mcp_hub.py` (C5 real Pydantic/FastMCP schemas, external/cyclic/deep
  refs, immutability), `tests/test_agent.py` (C1–C4, C6, prompt contract),
  `tests/test_microcycle.py` (digest precedence note), `tests/test_mcp_client.py` +
  `tests/test_config.py` + `tests/integration/test_coach_mcp_auth_probe.py` (F1 bearer wiring, C5
  masking, C2 401/200 probe paths), plus the zero-warning pre-flight and the GitHub Actions PR
  checks.

## Links

- [MADR-0008 — Persistence & Data Classification](0008-persistence-data-classification.md)
- [MADR-0025 — Conversation Memory Model, Retention and Injection Contract](0025-conversation-memory-model-retention-and-injection-contract.md)
- [MADR-0026 — Admin Orientation and Agent Settings](0026-admin-orientation-and-agent-settings-prompt-precedence-and-sanitizer-contract.md)
- [MADR-0027 — Cloud Run Production Operating Model](0027-cloud-run-production-operating-model.md)
- [Security model — B6 / B10](../security.md)
- [arc42 — Context & Building Blocks](../architecture/arc42/01-context-and-building-blocks.md)
- [arc42 — Runtime & Delivery](../architecture/arc42/02-runtime-and-delivery.md)
- [arc42 — Cross-Cutting & Security](../architecture/arc42/03-cross-cutting-and-security.md)

## Amendment 0001 (proposed via MADR-0044, 2026-12-23): official Intervals.icu MCP Connector tool mapping and fresh residual dispositions (#517)

**Proposed in the #517 spike; effective only when MADR-0044 is accepted with explicit @fpittelo acceptance linked.** The three-write scope, C1–C6 guard intent, weekly-approval boundary and draft revalidation stand; this amendment re-specifies them on the official connector and dispositions R1–R8:

- **Tool mapping:** `intervals_create_event` → official `schedule_workout` / `schedule_calendar_event` (per #517 AC5 matrix); `intervals_update_event` → `update_planned_workout`; `intervals_delete_event` → `delete_planned_event`; the weekly batch `coach-mcp__icu_batch_create_events` → `apply_calendar_changes` (or a PO-approved re-scope if deterministic confirmation/idempotency cannot be preserved). The sidecar `intervals_*`/`icu_*` names and `coach-mcp__` namespace are removed.
- **C1–C6 guard adequacy:** C1 mutation budget, C2 same-run verified target, C3 self-account scoping (no cross-athlete parameter; OAuth account identity), C4 `description`/`workout_doc` preservation, C5 untrusted-data validations/fencing at every call site (extended per #517 C5 to schemas, descriptions, results, confirmation requests and metadata), C6 metadata-only logging are re-implemented as **verified deterministic equivalents**; connector confirmation or assistant prompting is **not** an equivalent. Any write whose equivalence cannot be verified remains **disabled** (explicit kill-switch); no automatic confirmation; no write target/approval derived solely from tool results; explicit current-turn owner intent bound/revalidated server-side; no blind write retry (fresh status read after timeout before retry). Any direct-write exception requires fresh PO/cyber authorization; residual differences require recorded PO + cyber acceptance within an approved drop/re-scope.
- **Fresh R1–R8 dispositions:** R1 (indirect prompt injection through tool results) remains a residual, hardened by C5 validation/fencing; R2 (LLM intent/target misread) remains, mitigated by C2/C5/explicit-intent; R3 (no in-app undo/idempotency key) remains — no blind retry; R4 (description/workout_doc data-loss trap) requires a verified official-tool equivalent, else update disabled; **R5** (sidecar `caller="anonymous"` audit attribution) **closes with sidecar retirement** — attribution now rests on the server-owned encrypted transcript, the official connector's provider-side pseudonymized metadata claims, and Intervals.icu event history (a claim, not a verified control); **R6** (unauthenticated internal sidecar endpoint) **closes with sidecar removal**; R7 (post-mutation drift vs SQLite plan state) remains; **R8** (sidecar stderr audit carrying workout prose) **closes with sidecar retirement**; new provider-side retention/logging claims become residual (MADR-0044). Weekly `POST /api/week/approve` draft revalidation remains intact.
- **Documentation truthfulness:** `docs/security.md` B6/B10, arc42 and the final-state docs are rewritten by the dependent docs child (#522) with these fresh dispositions; historical text stays historical.
