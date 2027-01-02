# 🧪 E2E Checklists

Two complementary verification tracks:

1. **Agent journey verification (dev/qa lanes)** — autonomous, executed by `@developer`/`@devops` via the `BROWSER` MCP tools (MADR-0009, epic #133). See [Agent Journey Verification](#agent-journey-verification-devqa-lanes) below.
2. **Manual prod-lane release gate** — credential-dependent happy path executed by @fpittelo (below). Agents never operate the prod lane.

---

# 🤖 Agent Journey Verification (dev/qa lanes)

**Owner:** @developer (TDD cycles) / @devops (lane validation)  
**Lane:** dev (`compose.yaml` + `compose.dev.yml`, `127.0.0.1:8100`) or qa (`compose.qa.yml`, `127.0.0.1:8200`)  
**Tooling:** `scripts/lane.sh` (lifecycle) + `BROWSER_*` MCP tools (browsing) — MADR-0009  
**Epic:** #133

## Containment convention (binding for all agents)

- Container operations **only** via `scripts/lane.sh` — compose projects `coach-web-dev` / `coach-web-qa` exclusively; never stop, inspect, or remove unrelated Docker resources on the host.
- Browser navigation **only** to the lane URLs (`http://127.0.0.1:8100`, `http://127.0.0.1:8200`). No external sites, no other localhost services, no other projects' ports.
- **Prod lane is out of agent scope** — manual procedure only (see the prod checklist below).
- These rules are convention-enforced (PO decision, MADR-0009 residual risks) and audited by `@code-reviewer` on every PR whose report shows a violation.

## Lifecycle

```bash
./scripts/lane.sh dev up      # build + start + wait healthy → prints lane URL
./scripts/lane.sh dev status  # service states (lane project only)
./scripts/lane.sh dev logs coach-web
./scripts/lane.sh dev down    # scoped teardown (--remove-orphans)
```

`scripts/e2e-preflight.sh` remains the **validation** gate (it tears down after checking); `lane.sh` is the **lifecycle** tool that keeps a lane running for journey execution.

## Agent-executable journeys (dev lane @ `127.0.0.1:8100`)

Execute with `BROWSER_*` tools: `browser_navigate` → `browser_snapshot` (accessibility tree) → `browser_click` / `browser_type` → `browser_console_messages`. Assert against the **snapshot**, not screenshots.

| # | Journey | Steps | Expected UI state |
|---|---|---|---|
| J1 | Onboarding empty state | Navigate to `/` with no stored conversation (fresh browser/athlete); snapshot | Hero monogram + welcome line ("Hello! I'm your coach — what should we work on today?") + exactly 3 starter chips |
| J2 | Chip prefill (no auto-send) | Click chip 1; snapshot | Composer contains the chip text and holds focus; **nothing sent**; no new message in the log |
| J3 | Send + stream | Type a short coaching question; press Enter; poll snapshots while streaming | User bubble appears; assistant response streams; phase indicator transitions (waiting → streaming); final message rendered once |
| J4 | Multi-turn follow-up | Send a follow-up referencing the previous answer | Coherent reply referencing conversation context (history contract #79) |
| J5 | Plan proposal + approval card | Ask for a weekly plan; snapshot after proposal | Inline plan card beneath the proposing message with Approve/Reject; exactly one active card |
| J6 | Plan reject | Click Reject; snapshot | Card dismissed; no plan state residue |
| J7 | New chat reset & deterministic thread handoff (#351, #560) | Click New chat mid- or post-stream; then run the safe J7 checks below (rapid New chat → send; intercepted reset 503); snapshot; reload; read console messages | Log cleared and empty state returns; New chat and send are disabled while reset is in flight (a rapid send attempt is blocked — no stream request); the next send carries the fresh server-issued thread_id and reload restores only that fresh thread (the archived thread never resurrects); a reset failure preserves transcript, thread id and composer behind the static value-free banner "Could not start a new chat. The previous conversation was not archived."; no app console errors/warnings |
| J8 | XSS sanitization | Send `<script>alert(1)</script>`, `<img src=x onerror=alert(1)>`, `[x](javascript:alert(1))`, and `<scr` + `ipt>` as two consecutive messages (accumulated-string re-sanitization across stream chunks, STRIDE C3) | All inert in assistant bubble (sanitized markdown); user bubble plain text; no execution; no console errors |
| J9 | Console hygiene | After J1–J8, read console messages | No uncaught errors/warnings attributable to the app (browser-extension noise excluded) |
| J10 | Coach Style save → next reply → reset (#363) | Open Settings → Coach Style; type a Coaching approach, pick verbosity/tone, watch the counter; click Save preferences in Coach Style; send a coaching message; then Training Schedule & Habits → Reset to Coach defaults → Confirm reset | "Preferences saved." note; counter ≤ 1500; the NEXT reply reflects the saved orientation (MADR-0026); the reset required the confirm click, then the textarea returned to the default state |
| J11 | Conversation memory: rehydrate, archive, purge (#351) | After J3, reload `/`; snapshot. Then Settings → Data & Privacy → Clear memory (do not confirm yet); snapshot. Press Escape; re-open; click Cancel; re-open; click Delete memory permanently | Reload restores the same transcript in order with no duplication or fabricated receipt times; "Clear memory" states that it permanently deletes every thread and message; the dialog's Cancel holds the default focus, Escape and Cancel leave the transcript intact, and only the confirm deletes it (empty state afterwards) |
| J12 | Conversation persistence warning frames (#559, MADR-0025 C3/C7) | With the lane serving at `127.0.0.1:<port>`, use the safe browser-boundary fault-injection runbook below for BOTH positions (A: `warning → token → done`; B: `token → done → warning`); send one synthetic message per position; snapshot; then read console messages | Both positions render the static value-free banner "Conversation memory is unavailable — this conversation is not being saved."; the streamed reply stays intact and the composer is released; the synthetic server `message` canary is never rendered; no console errors/warnings |

**Pass criterion:** every journey's snapshot assertions hold and J9 is clean. A failed journey blocks sign-off and is filed as `type::bug` with the snapshot excerpt.

### Safe fault-injection runbook — persistence warning frames (#559)

Fault injection is **browser-boundary only** (Playwright route fulfillment): no
server, database, environment-variable or secret mutation, no new endpoint,
and no real athlete/LLM/Intervals.icu traffic. It runs against the dev/qa lane
URL only, with synthetic strings only; never run it against prod.

1. Start the lane (`./scripts/lane.sh dev up` or `qa up`) and open its URL in
   the browser.
2. Intercept only `POST /api/agent/stream` in the browser session and fulfill
   it with synthetic SSE frames. Do **not** modify any other request. The
   warning frame shape/order is the server contract pinned by
   `tests/test_conversation_api.py::TestC7Degrade`; the `message` value is a
   synthetic canary (e.g. `"CANARY-SERVER-TEXT"`) that must never appear.
   - **Position A (pre-stream warning):**
     `event: warning` (`code: conversation_persistence_degraded`), then
     `event: token` (synthetic reply text), then `event: done`.
   - **Position B (post-done trailing warning):**
     `event: token` (synthetic reply text), then `event: done`, then
     `event: warning` (same fixed code).
3. For each position: type a synthetic message and send; wait for the stream
   to finish; snapshot the accessibility tree and read console messages.
4. Assert both runs: the banner text is the static client string above
   (never the canary), the synthetic reply is rendered intact, the composer
   is enabled again promptly, and no console error/warning is app-attributable.
5. Remove the route intercept / close the page, then tear the lane down
   (`./scripts/lane.sh <lane> down`) and post only the redacted summary
   (journey, position, pass/fail — no page content or personal data).

### Manual browser voice dictation evidence matrix (#563, MADR-0047)

**Evidence status:** AC9 merge/closeout-review evidence is complete with the
explicit PO residual decision and security concurrence linked below. This is
**not production release/deploy approval**; the remaining #579 production
gates are separate. No browser support matrix is claimed. Every browser claimed as
supported in future requires its own completed row and current official vendor
terms. Use only synthetic, non-sensitive dictation and redacted evidence;
record **not determined** when vendor routing or the recognition provider is
unobservable. Feature detection, DevTools and CSP do not prove locality or
privacy behavior.

| Evidence area | Required record | Disposition / evidence |
| :--- | :--- | :--- |
| Environment | Browser/version/OS, secure context, language and relevant settings; exact vendor terms for every browser claimed as supported | **Pass for the attested environment only** — Chrome 159.0.8154.113 (Official Build, 64-bit), Windows 11 26H2, `http://127.0.0.1:8100`, `en-US`; [PO attestation][ac9-attestation] and [PO residual decision][ac9-po-residual]. **No support claim**; current official terms are required before any future support claim. |
| Notice and consent | Inline notice visible before first capture after each page load; Start acknowledges and starts; Cancel starts nothing and returns focus to the mic; fresh explicit mic click for every later session; acknowledgement is volatile (not persisted) | **Pass (harness + PO attestation)** — [harness evidence][ac9-harness] and [PO residual decision][ac9-po-residual]. |
| Permission | Microphone grant, denial and revocation behavior with static owner-safe messaging | **PO-accepted residual** — real grant/denial/revocation and resulting static messages were not tested; [PO residual decision][ac9-po-residual] and [security concurrence][ac9-security]. |
| Availability | Unsupported/insecure-context state: disabled mic, static honest explanation, no recognition attempt or permission prompt; typed fallback remains | **Pass (simulated only)** for unsupported/insecure fallback — [harness evidence][ac9-harness]. **PO-accepted residual** for non-simulated behavior — [PO residual decision][ac9-po-residual] and [security concurrence][ac9-security]. |
| Transcript behavior | Interim/final composition, preservation of text present at dictation start, clean spacing, empty-result no-op, live interim in disabled textarea, Stop commits a final delivered before onend, Stop/edit/Cancel behavior | **Pass (deterministic harness + PO attestation)** — [harness evidence][ac9-harness] and [PO residual decision][ac9-po-residual]. |
| Send boundary | No auto-send; recognition callbacks never submit; exactly one existing same-origin `POST /api/agent/stream` after explicit Send and after Enter | **Pass (deterministic harness)** — [harness evidence][ac9-harness]. |
| Empty submit (interim-only) | Interim-only submit invalidates/aborts and discards interim first, re-checks `input.trim()`, and sends zero POST | **Pass (deterministic harness)** — [harness evidence][ac9-harness]. |
| Lifecycle invalidation | Submit, stream start, reset/new chat, pagehide and helper cancellation invalidate before `abort()`; late result/error/end callbacks are ignored; planned aborts are silent | **Pass (deterministic harness)** — [harness evidence][ac9-harness]. |
| Errors and restart | Static mappings for not-allowed, service-not-allowed, no-speech, network, audio-capture, language-not-supported and generic failures; no automatic restart or permission-prompt loop | **Pass (simulated static mappings)** — [harness evidence][ac9-harness]. **PO-accepted residual** for non-simulated unsupported/error/no-restart behavior — [PO residual decision][ac9-po-residual] and [security concurrence][ac9-security]. |
| Stop residual (missing-onend watch) | Watch for a browser that does not fire `onend` after Stop; record any persistent stopping lock as residual evidence and file a follow-up — phase 1 adds no timeout/fallback state machine | **Pass (simulated watch only)** — [harness evidence][ac9-harness]. **PO-accepted residual** for the real-browser missing-`onend` watch — [PO residual decision][ac9-po-residual] and [security concurrence][ac9-security]. No timeout framework added. |
| Network timing | No Coach Web request during recognition; only the existing same-origin POST after explicit Send/Enter | **Pass (real Chromium no-request check + deterministic POST harness)** — [harness evidence][ac9-harness]. |
| Vendor routing | Observed browser/OS recognition provider and applicable terms, or **not determined** when unobservable; never inferred from DevTools or CSP | **Not determined** — no provider, locality, retention, region or vendor-privacy claim and no support matrix. Current official terms are indispensable before any future support claim. |

**Provenance and SHA boundary:** the [PO residual decision][ac9-po-residual]
and [security concurrence][ac9-security] bind implementation head
`667d358da20007d38bf8e2a2431979cdcb25ae2e`. Harness/simulated passes are not
represented as real-browser passes, and residual rows are not marked simply
Pass. The documentation-only checklist head's SHA carry-forward is recorded
separately in the PR #574 conversation. Production release/deploy remains
subject to the separate #579 production gates.

[ac9-attestation]: https://github.com/fpittelo/coach-web/pull/574#issuecomment-8286310060
[ac9-po-residual]: https://github.com/fpittelo/coach-web/pull/574#issuecomment-8286348190
[ac9-security]: https://github.com/fpittelo/coach-web/pull/574#issuecomment-8286370312
[ac9-harness]: https://github.com/fpittelo/coach-web/pull/574#issuecomment-8284850497

### Safe fault-injection runbook — deterministic New chat handoff (#560)

Fault injection is **browser-boundary only** (Playwright route fulfillment): no
server, database, environment-variable or secret mutation and no real
athlete/LLM/Intervals.icu traffic. It runs against the dev/qa lane URL only,
with synthetic strings only; never run it against prod.

1. Start the lane (`./scripts/lane.sh dev up` or `qa up`) and open its URL in
   the browser.
2. **Rapid New chat → send:** after one synthetic turn, click New chat and
   immediately attempt to send a second synthetic message. Assert New chat and
   send are disabled while the reset request is in flight and no stream request
   is issued; after the reset settles send the message and confirm the stream
   request carries the fresh server-issued `thread_id`; reload and confirm only
   the fresh thread's turns are restored (the archived thread never reappears
   and no turn splits across archived/fresh threads); read console messages
   (must be clean).
3. **Reset failure:** intercept only `POST /api/conversation/reset` and
   fulfill it with a synthetic `503` (value-free body). With a transcript
   present and text in the composer, click New chat; snapshot. Assert the
   transcript, active thread id and composer draft stay intact, the static
   value-free banner "Could not start a new chat. The previous conversation was
   not archived." renders, and no console error/warning is app-attributable.
4. Remove the route intercept / close the page, tear the lane down
   (`./scripts/lane.sh <lane> down`) and post only the redacted summary
   (journey, checks, pass/fail — no page content or personal data).

## Prod-lane auto-update verification (MADR-0024 — signed in the release issue)

| ID | Check | How | Expected |
|---|---|---|---|
| U1 | Zero-touch release convergence | Tag + publish the release; poll `/healthz` and `journalctl --user -u coach-web-update` | `/healthz` reports the release version ≤10 min after publishing, 2/2 services healthy, `outcome=success lane=healthy` in the state file |
| U2 | Reboot recovery | Reboot the host; observe the lane without login | Boot unit starts the lane (checkout guard passes), `/healthz` 200 on the pinned version, no manual step |
| U3 | Rollback drill | `scripts/prod-update.sh --rollback`, then `--force` (timer stopped during the drill) | `/healthz` shows the previous version, then the pinned version again; 2/2 healthy after each swap; streak reset |
| U4 | Restore rehearsal | `python -m coach_web.maintenance restore <snapshot> --output <scratch>` inside the container | Command prints `Database restored to <scratch path>`; follow with an operator row-count check on the scratch DB to confirm data (admin_guide restore runbook); live DB untouched |

## PR-comment report template (post in the validating agent's PR thread)

```markdown
### 🧪 Agent Journey Verification Report

- **Lane:** dev | qa — `http://127.0.0.1:<port>`
- **Image:** `<image>@sha256:<digest>` (from `docker compose images` or the release notes)
- **Journeys:** J1 ✅ · J2 ✅ · J3 ✅ · J4 ✅ · J5 ✅ · J6 ✅ · J7 ✅ · J8 ✅ · J9 ✅
- **Console errors:** none | <list>
- **Failures:** none | <journey # + snapshot excerpt + filed issue>
- **Teardown:** ✅ `lane.sh <lane> down` executed — host clean (verified via `lane.sh status` empty)
- **Verdict:** PASS | FAIL
```

**Redaction rule (MADR-0009, binding):** reports and PR comments must **not** include console/page content containing personal or health data, credentials, or tokens — summarize, redact, or omit. Snapshot excerpts quoted in failure reports are limited to the minimum lines needed to demonstrate the failing assertion.

## DoD hook

The closing DoD verification for any story validated this way gains the item:

- [ ] **Environment cleaned:** test lane torn down (`lane.sh <lane> down`) and confirmed in the journey report.

> Rider: the canonical DoD template in the `github-scrum-board` skill carries the same item once the pending skill revision lands (see epic #133); until then this section is the governing checklist for epic #133 stories.

---

# 🧪 Manual E2E Checklist — prod lane (v0.8.0)

**Owner:** @fpittelo  
**Lane:** prod (`compose.yaml` + `compose.prod.yml`, `127.0.0.1:8000`)  
**Issue:** #113 (release gate for v0.8.0)

> This checklist covers the **credential-dependent happy path** that cannot run in CI:
> **OIDC login → agent chat → tool calls → plan approval**. The automatable parts
> (401 without a session, healthchecks, loopback-only publishing, exact service-set
> presence) are covered by `tests/` and `scripts/e2e-preflight.sh`.

## Prerequisites

- [ ] `.env.prod` exists, is `chmod 600`, and carries: `COACH_WEB_IMAGE` (digest-pinned), `OPENROUTER_API_KEY`, `INTERVALS_API_KEY`, `GOOGLE_OIDC_CLIENT_ID`, `GOOGLE_OIDC_CLIENT_SECRET`, a lane-distinct `AUTH_SESSION_SECRET` (≥32 bytes), `AUTH_WHITELIST_EMAILS` (2-container pod, MADR-0033/#443 — no GitHub entries).
- [ ] Google OAuth client registers redirect URI `http://localhost:8000/auth/callback` **and** `http://127.0.0.1:8000/auth/callback`.
- [ ] `docker login ghcr.io` with a `read:packages` PAT.
- [ ] Use a browser with the loopback `Secure`-cookie exception (Chromium/Firefox). **Safari will not store the session cookie over plain HTTP.**

## Step 0 — Bring up the lane and run the automated gate

```bash
docker compose -p coach-web-prod -f compose.yaml -f compose.prod.yml --env-file .env.prod pull
docker compose -p coach-web-prod -f compose.yaml -f compose.prod.yml --env-file .env.prod up -d
./scripts/e2e-preflight.sh prod
```

- [ ] Pre-flight exits `0` and reports both services present and healthy.
- [ ] `docker compose -p coach-web-prod ps -a` shows `coach-web`, `coach-mcp` both `healthy`.

## Step 1 — Anonymous access is denied (auth boundary)

```bash
curl -sS -o /dev/null -w '%{http_code}\n' -X POST -H 'Content-Type: application/json' \
  -d '{"message":"probe"}' http://127.0.0.1:8000/api/agent/stream
```

- [ ] Returns **401** (no session). The stream endpoint is POST-only (#79).
- [ ] `curl -sS -o /dev/null -w '%{http_code}\n' -H 'Host: evil.example' http://127.0.0.1:8000/` returns **400** (TrustedHostMiddleware, DNS-rebinding mitigation).

## Step 2 — OIDC login

1. Open `http://localhost:8000/` in the browser.
2. Click **Sign in** → redirected to Google.
3. Authenticate as the whitelisted account (`AUTH_WHITELIST_EMAILS`).

- [ ] Redirected back to `http://localhost:8000/` with a session cookie (`cw_session`) set.
- [ ] DevTools → Application → Cookies shows `cw_session` with `HttpOnly`, `Secure`, `SameSite=Lax`.
- [ ] A non-whitelisted Google account is rejected (403), not admitted.

## Step 3 — Agent chat

1. Open the coach chat panel.
2. Ask a coaching question (e.g. *“How is my training load trending this week?”*).

- [ ] The agent streams a response (SSE) without error.
- [ ] The response references real Intervals.icu metrics (proves the `coach-mcp` tool call succeeded).

## Step 4 — Tool calls

- [ ] The agent invokes `coach-mcp` (Intervals.icu metrics) — visible in the streamed tool activity. (The former `github-mcp` plan-issue calls are retired, MADR-0033/#443.)
- [ ] No secret material (API keys, tokens) appears in the UI, network responses, or container logs:
  ```bash
  docker compose -p coach-web-prod logs --tail 200 | grep -iE 'sk-or-|ghp_|api[_-]?key' || echo 'no secrets in logs'
  ```

## Step 5 — Plan approval

1. Ask the agent to draft a weekly plan.
2. Review the plan approval card and click **Approve**.

- [ ] `POST /api/week/approve` returns success (weekly batch).
- [ ] The workouts appear on the Intervals.icu calendar (the durable plan record lives in the encrypted store — the GitHub commit leg is retired, MADR-0033/#443).
- [ ] The approval is attributable to the owner (single whitelisted identity).

## Step 5b — Direct calendar write (ERG `workout_doc.steps`)

Single-event calendar edits are direct — no approval card (MADR-0034).

1. In Chat, ask: *"Create a 60-minute sweet-spot workout tomorrow with explicit watts."*
2. Verify the created event in Intervals.icu.
3. Then ask: *"Add 10 minutes to the warm-up of that workout."*

- [ ] The agent calls `intervals_create_event` / `intervals_update_event` directly (no approval card).
- [ ] The created event's `workout_doc.steps` is **non-empty** — the ERG steps are present with explicit Watts (not a prose-only description).
- [ ] The follow-up update verifies the target via `intervals_get_event` first and keeps the structured `workout_doc.steps` non-empty.
- [ ] `docker compose -p coach-web-prod logs --tail 200 coach-web` shows metadata-only mutation lines (tool, event id, status, duration) with no workout prose.

## Step 6 — Teardown

```bash
docker compose -p coach-web-prod -f compose.yaml -f compose.prod.yml --env-file .env.prod down
```

- [ ] Lane torn down; no orphan containers (`docker compose -p coach-web-prod ps -a` is empty).

## Sign-off

| Field | Value |
|:---|:---|
| Verified by | @fpittelo |
| Date | |
| Result | ☐ pass ☐ fail |
| Notes | |

> Record the sign-off in the v0.8.0 release issue. A failed step blocks the release gate (see `docs/admin_guide.md` § Release Gate).
