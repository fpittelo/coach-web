/* Coach Web — Alpine.js chat console and weekly plan approval controller.
 *
 * Consumes the typed SSE stream exposed by POST /api/agent/stream through
 * fetch + ReadableStream (the native SSE browser API cannot POST) and posts
 * approved weekly plans to POST /api/week/approve. The transcript is SERVER-OWNED
 * since #349 (MADR-0025): the server persists every turn, rehydrates the
 * active thread on load (GET /api/conversation) and owns the memory window.
 * The legacy client-side ≤ 10-message history replay is retired on both
 * sides (#349/#380): the request model deletes the field and never reads
 * it, and the client no longer sends it — the server assembles the memory
 * window instead. Message content still only ever travels in a POST body —
 * never in a URL or query string (#79, Swiss nLPD). The rehydrate is a PAGE
 * OPT-IN: only the authenticated `/` variant carries
 * data-conversation-restore="true", so auth-disabled lanes and the public
 * landing page issue no restore call at all (AC4).
 *
 * Reset & clear-memory UX (#351, #560): "New chat" (resetChat) AWAITS the
 * server-owned reset through POST /api/conversation/reset whenever restore
 * is enabled (even with an empty local transcript), adopts the fresh
 * server-issued thread_id, and ONLY THEN clears every client state slice —
 * no thread browser, the archived thread simply leaves the active view.
 * While the reset is in flight, New chat and send stay disabled/guarded;
 * a failure preserves the transcript, thread id and composer behind a
 * static value-free banner (no console output, no fallback thread). The
 * client mirrors the active thread_id from GET /api/conversation and
 * POST /api/conversation/reset and sends it on POST /api/agent/stream
 * once known (omitted only before the first id exists). "Clear memory"
 * (settings modal) is an explicit, confirm-gated destructive action: the
 * dialog states the consequence, Cancel owns the default focus, and only
 * its confirm button POSTs /api/conversation/purge with the explicit
 * {confirm: true} flag.
 *
 * Rendering posture (ADR-006 §9, gated by STRIDE #87): user data is only
 * ever bound with x-text. Assistant messages are the sole HTML-rendered
 * surface, bound to renderMarkdown() — the default-allowlist DOMPurify
 * sanitizer over marked-parsed markdown, re-sanitizing the accumulated raw
 * string on every render (#81).
 *
 * Weekly plan card (#168): the proposed 7-day microcycle renders as a
 * second single-active conversation card pinned via the weekPlan /
 * weekMessageIndex pair (one state pair per card type, so both cards can
 * coexist). Approval posts {week, dates} to POST /api/week/approve — the
 * write is NOT atomic (#163): per-day status chips track proposed →
 * pushing… → approved ✓ / write failed, and a partial failure offers the
 * retry-failed-days subset. Adjust prefills the composer and never
 * auto-sends (PO Q8).
 *
 * Periodization card (#182): the coach-proposed season phase plan renders
 * as a third single-active conversation card pinned via the
 * periodizationPlan / periodizationMessageIndex pair. The card shows the
 * phases (type, name, dates, focus) plus the coach's rationale; Approve
 * posts {plan} to POST /api/periodization/approve — the server re-validates
 * and persists through the #167 repository, so no phase is ever stored
 * without the athlete's explicit approval (#87 C7). Reject dismisses
 * without persisting. The manual settings editor is gone (PO pivot):
 * phases are coach output, not athlete input.
 *
 * Debrief capture (#189): the coach's rpe_request event opens the session
 * check-in card (rpe/rpeMessageIndex pair, #82 replacement rule) — an RPE
 * stepper 1–10 (two real buttons around an aria-live value, #165 a11y)
 * plus optional notes. LOG CHECK-IN posts {plan_session_key, rpe, notes}
 * to POST /api/debrief; the server encrypts the notes (C2 Fernet) and
 * persists per athlete, and the card collapses to the one-line summary
 * carried by the role="status" note. A 401 surfaces "Please sign in." and
 * a 503 renders the fixed encryption vocabulary (DEBRIEF_ERROR_CODES
 * mirror, generic fallback kept). The quick-rate bar (#478) is fetched
 * once at init from GET /api/debrief/pending — passive, dismissible,
 * metadata-only (relative date, title, planned load); the four rating
 * chips post to the dedicated non-LLM endpoint POST /api/debrief/quick-rate
 * and the bar advances with the returned bounded payload.
 *
 * Debrief summary & ICU mirror (#190): the debrief_summary SSE event
 * carries the server-built planned-vs-executed card (built from the
 * fetched ICU compliance report — never agent-claimed numbers, AC1)
 * pinned via the debriefSummary/debriefSummaryMessageIndex pair (#82
 * replacement rule). The card is purely informational: headline, range,
 * report counts and per-session rows with word+token severity chips
 * (#165 — never color alone). The check-in card gains an opt-in
 * "Mirror to Intervals.icu" consent folded into LOG CHECK-IN (no second
 * confirmation card); the POST carries mirror_to_icu and a mirror
 * failure surfaces the server's fixed soft warning in the submitted
 * note while the debrief stays saved (AC3).
 *
 * Settings error reasons (#181): the owner-facing settings saves (objectives
 * PUT, periodization approval) surface the server's structured, owner-safe
 * 422 body {code, message} — the message renders only when its code is in
 * the client's fixed SETTINGS_REASON_CODES vocabulary, else the generic
 * text (fail-safe). A 401 surfaces "Please sign in." with a real /auth/login
 * link in the settings modal (pairs with #180). Every other surface keeps
 * the strict #142 posture: no exception text, no input echo (nLPD).
 *
 * Tool activity indicator (#199): the per-tool status chips are gone — the
 * tooling status line is the single compact activity indicator, carrying
 * the friendly static label "Coach is checking your training data…" while
 * MCP calls are in flight. Tracking is id-based: tool_call adds the call
 * id, tool_result releases it, the last release returns the waiting dots,
 * and finishStream clears the tracker so a failed stream never leaves a
 * lingering indicator. Raw coach-mcp__* tool names are never rendered or
 * stored (nLPD/#142 posture); typed and transport errors keep surfacing
 * through the #84 paths.
 *
 * Stream phases (#84): the UI state carries an explicit plain-string phase —
 * idle | waiting | streaming | tooling | error (KIS: no state-machine
 * framework) — driving the thinking dots, status line and non-blocking
 * error banner. Typed agent errors and transport failures are separate code
 * paths: a typed error keeps the stream alive (agent.py emits error THEN
 * done), while a transport failure or the 90 s no-event watchdog finishes
 * it and leaves a visible, non-blocking banner behind. Status and banner
 * strings are static or server-error text only — never message content or
 * secrets (Swiss nLPD).
 *
 * Auto-follow (#85): the chat log follows the stream only while the
 * viewport is within 60 px of the bottom (stickToBottom, armed by a
 * passive scroll listener); farther away, token arrivals and transcript
 * mutations never move the viewport, and scrolling back near the bottom
 * re-arms following automatically — no "jump to latest" pill (KIS cut).
 * Token-time scrolls are instant (behavior "auto"), and the stylesheet
 * disables looping animations under prefers-reduced-motion.
 *
 * Composer ergonomics (#83): the composer is a single-row textarea that
 * auto-grows with content up to the stylesheet's ~5-line cap (internal
 * scroll beyond) and shrinks back when the input is cleared — one
 * $watch("input") hook drives both directions. Enter sends, Shift+Enter
 * inserts a newline, and an IME composition guard (event.isComposing)
 * keeps the composition-confirm Enter from sending. The send-disabled
 * bindings (empty input / in-flight stream) are unchanged.
 *
 * Onboarding & accessibility (#86): an empty transcript shows the
 * onboarding block — hero monogram, one-line welcome and 3 static
 * endurance starter chips (PO Q2/Q7: domain-correct client-side strings,
 * no personal data). prefillChip() fills the composer and focuses it —
 * never auto-send (PO Q8). The whole-log aria-live is replaced by a
 * visually-hidden status region: a $watch("phase") speaks a short static
 * label per phase transition and the done handler speaks the completed
 * final message — never per token (AC3). The final-message announcement is
 * markdown-stripped plain text (#149 AC2): the status region reads natural
 * prose while the visual x-html path (renderMarkdown → marked + DOMPurify)
 * stays untouched. finishStream() returns focus to
 * the composer (disabling the textarea on send drops it to <body>)
 * without stealing it from a deliberate target such as a plan-card
 * button (AC4).
 *
 * Floating composer (#207, epic #206 phase 1): the composer becomes an
 * enclosed rounded capsule — textarea on top, a single utility dock row
 * inside the capsule (clip + tools left, mic + submit right). The
 * clip/tools/mic buttons are DISABLED placeholders with honest "Coming
 * soon" tooltips — no dummy handlers (Phases 2–4). The submit control
 * morphs into a Stop square while a stream is in flight: stopStreaming()
 * drives the SAME client-side AbortController path resetChat() uses
 * (finishStream finalizes the partial assistant message and clears the
 * stream state; no error banner, no new server endpoint). The greeting
 * (empty thread, no quick-rate bar) carries a time-of-day
 * salutation bound via x-text only (ADR-006 §9) — the client holds no
 * athlete name, so the salutation stays generic.
 *
 * Single dispatch path (#207 AC 1.3): the form's submit event is the ONLY
 * send() entry point. The keydown handler routes a plain Enter through
 * requestSubmit() into the same submit handler (the IME guard returns
 * before the route), so keydown and implicit submit can never both fire
 * send() — the double-send landmine from the #206 study. While a stream is
 * in flight the submit handler branches to stopStreaming() instead: the
 * textarea is disabled then, so the keydown route is dead and the Stop
 * click is the only submit event source.
 *
 * Message bubble grammar (#279): the terminal-style role labels give way
 * to a Sendbird-inspired grammar — assistant messages render as
 * left-aligned rounded neutral cards with the coach monogram avatar, a
 * "Coach" sender label and a client-side receipt time (HH:MM); user
 * messages render as right-aligned accent bubbles. Every message is
 * stamped with a client-clock receipt at push time (stampReceipt); the
 * receipt drives the bubble timestamp and the centered date dividers
 * between messages whose receipt days differ (dateDividerLabel). The
 * stamps are CLIENT-SIDE ONLY (nLPD AC2): in-memory state, never
 * persisted, never transmitted. No chat component
 * library — pure CSS + markup restructuring over the vendored stack.
 *
 * Quick-reply pills (#281, MADR-0011): the terminal done event may carry
 * an optional server-owned `suggestions` array (1–4 constant strings —
 * never model output). The pills render beneath the assistant message
 * that completed the turn: real <button> elements in a role="group"
 * container with aria-label "Suggested replies", siblings of the
 * assistant bubble — never nested inside its x-html subtree (C-5b).
 * Labels bind via x-text only (C-5a); the shape guard
 * (normalizeSuggestions) renders only from a valid payload, so an
 * absent/suppressed field renders nothing (C-5d). A click submits the
 * pill text verbatim through the SINGLE send() dispatch path (the form's
 * submit event via requestSubmit — no double-send) and the pills are
 * cleared when the next send/stream starts (C-5d) and by resetChat().
 * Pill state is volatile client memory only — never persisted (C-6) —
 * and the styling is classes-only under CSP style-src 'self' (C-7).
 *
 * Browser voice dictation phase 1 (#563, MADR-0047): the mic placeholder is
 * a real explicit toggle. The first click after each page load opens an
 * inline privacy notice (volatile acknowledgement, never persisted); Start
 * acknowledges and starts browser SpeechRecognition, Cancel starts nothing.
 * One recognition instance per generation; continuous/interim results with
 * the page language compose into the existing x-model textarea (base text
 * preserved, clean spacing) while the textarea is disabled during
 * listening/stopping and the mic remains the reachable Stop control. User
 * Stop calls stop() without invalidating so a late final still commits;
 * onend drops unfinalized interim. Submit, stream start, reset, pagehide and
 * every composer-mutating helper invalidate the generation BEFORE abort();
 * late callbacks are ignored and planned aborts stay silent. The single
 * onComposerSubmit seam discards interim and re-checks input.trim() so
 * interim-only dictation sends zero POST; recognition callbacks never send.
 * Static mapped errors render in a dedicated visible role="status" voice
 * note — the frozen chat liveAnnouncement/announce() contract is untouched.
 * No backend/audio surface, dependency, secret, CSP change, or logs.
 */

// 90 s no-event watchdog (AC3, #84): a backstop ABOVE the server's own
// deadlines — the 60 s OpenRouter completion timeout (config.py
// OPENROUTER_TIMEOUT_SECONDS) and the 30 s MCP tool-call timeout — so it
// only fires when the stream is truly wedged: no agent event of any kind
// for 90 s.
const WATCHDOG_TIMEOUT_MS = 90000;

// Conversation-memory failures (#351): static, value-free strings. The
// archive runs after the view already cleared, so its failure must stay
// visible; neither string ever carries content or server detail (nLPD/#142).
const ARCHIVE_FAILED_BANNER =
  "Could not start a new chat. The previous conversation was not archived.";
const PURGE_FAILED_MESSAGE = "Could not clear memory. Try again.";

// Conversation persistence degrade warning (#559, MADR-0025 C3/C7): the
// server emits a redacted `warning` frame with this fixed code (available
// before the stream or as a trailing frame after `done`). The client renders
// only this static, value-free string keyed by the code — never the server's
// message, transcript content, exception detail or key material (nLPD/#142).
const CONVERSATION_PERSISTENCE_DEGRADED_CODE = "conversation_persistence_degraded";
const CONVERSATION_PERSISTENCE_DEGRADED_BANNER =
  "Conversation memory is unavailable — this conversation is not being saved.";

// Bounded soft-finish window (#559 AC2): after `done` the composer is
// released immediately, but the same stream's transport stays open briefly
// for the server's trailing persistence warning frame (emitted after the
// assistant-write finalization). The timer aborts the transport if it does
// not close on its own, so a soft-finished connection can never linger.
const STREAM_TRAILING_WARNING_WINDOW_MS = 5000;

// Auto-follow proximity band (#85): the log follows the stream only while
// the viewport is within 60 px of the bottom; farther away, following
// pauses so scrolling up to re-read is never hijacked (AC1). Scrolling
// back near the bottom re-arms following automatically (AC2).
const STICK_THRESHOLD_PX = 60;

// Week-card label vocabulary (#168): static client-side strings for the
// per-day status chips (word + color, never color alone — #165) and the
// compact day labels rendered in the day table.
const WEEK_DAY_STATUS_WORDS = {
  proposed: "proposed",
  pushing: "pushing…",
  approved: "approved ✓",
  failed: "write failed",
};

const WEEK_DAY_LABELS = {
  mon: "Mon",
  tue: "Tue",
  wed: "Wed",
  thu: "Thu",
  fri: "Fri",
  sat: "Sat",
  sun: "Sun",
};

// Debrief-card severity vocabulary (#190): static client-side words for the
// server-assigned severity tokens (word + tokenized color, never color alone
// — #165). "missed" names the critical outcome (the planned work did not
// happen); "drift" names a completed session whose executed structure
// diverged from the plan.
const DEBRIEF_SEVERITY_WORDS = {
  ok: "ok",
  warn: "drift",
  critical: "missed",
};

const WEEK_DAY_FULL_NAMES = {
  mon: "Monday",
  tue: "Tuesday",
  wed: "Wednesday",
  thu: "Thursday",
  fri: "Friday",
  sat: "Saturday",
  sun: "Sunday",
};

const MONTH_LABELS = [
  "Jan", "Feb", "Mar", "Apr", "May", "Jun",
  "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
];

// Settings reason vocabulary (#181): the client mirror of the server's fixed
// enum (coach_web.errors.SettingsReason). The settings 422 body is
// {code, message}; the server-provided message renders ONLY when its code is
// in this vocabulary — an unknown or missing code (vocabulary drift, a
// non-settings error shape) falls back to the current generic text
// (fail-safe). Fixed vocabulary only: no exception text, no input echo (nLPD).
const SETTINGS_REASON_CODES = {
  coverage_target_date: true,
  overlap: true,
  invalid_dates: true,
  invalid_values: true,
};

function settingsReasonMessage(body, fallback) {
  // Owner-safe 422 rendering (#181): return the server-provided message when
  // the body carries a KNOWN reason code and a non-empty string message;
  // anything else returns the caller's generic fallback unchanged. The
  // hasOwnProperty guard keeps prototype keys out of the vocabulary check.
  if (
    body &&
    typeof body.code === "string" &&
    Object.prototype.hasOwnProperty.call(SETTINGS_REASON_CODES, body.code) &&
    typeof body.message === "string" &&
    body.message
  ) {
    return body.message;
  }
  return fallback;
}

// Orientation cap (#363, MADR-0026): the client mirror of the server's
// agent_settings CHECK (coach_web.agent_settings.AGENT_ORIENTATION_MAX_CHARS).
// The HTML maxlength/counter carry the same number; the server cap remains
// the boundary — an oversize payload still answers the field-only 422 (#362).
const AGENT_ORIENTATION_MAX_CHARS = 1500;

// Standing preferences cap (#419, MADR-0032 C8): the client mirror of the
// server's agent_settings CHECK (STANDING_PREFERENCES_MAX_CHARS). Same
// posture as the orientation cap — the server remains the boundary.
const STANDING_PREFERENCES_MAX_CHARS = 1000;

// Starter athlete-habit preset (#439, MADR-0032 C8): the one-click "Load
// starter habits" template — non-medical schedule/modality habits only
// (MADR-0026 C1) and well inside the standing-preferences cap. It only
// fills the form; nothing is persisted until the owner clicks Save.
const STARTER_STANDING_PREFERENCES = "Mondays and Wednesdays are mandatory rest days; train Tue/Thu/Fri/Sat/Sun. Natural self-selected cadence — avoid high-RPM spin drills. Mix Zwift structured workouts, races, Fondos, and RoboPacers with Kettlebell functional strength.";

// Debrief error vocabulary (#189): the client mirror of the server's fixed
// encryption-failure enum (coach_web.errors.EncryptionReason). The debrief
// 503 body is {code, message}; the server-provided message renders ONLY when
// its code is in this vocabulary — an unknown or missing code falls back to
// the generic text (fail-safe). Fixed vocabulary only: no exception text, no
// input echo, never key material (nLPD).
const DEBRIEF_ERROR_CODES = {
  key_unavailable: true,
};

function debriefReasonMessage(body, fallback) {
  // Owner-safe 503 rendering (#189): same guard shape as
  // settingsReasonMessage — known code + non-empty string message, else the
  // caller's generic fallback unchanged.
  if (
    body &&
    typeof body.code === "string" &&
    Object.prototype.hasOwnProperty.call(DEBRIEF_ERROR_CODES, body.code) &&
    typeof body.message === "string" &&
    body.message
  ) {
    return body.message;
  }
  return fallback;
}

function parsePayload(event) {
  try {
    const raw = typeof event === "string" ? JSON.parse(event) : JSON.parse(event.data);
    if (raw && typeof raw.data === "object" && raw.data !== null) {
      return raw.data;
    }
    return raw || {};
  } catch (err) {
    return {};
  }
}

// Markdown → plain text for the live-region announcement (#149 AC2): the
// done handler speaks the completed final message, and raw markdown source
// ("**bold**", "- item", "```fences```") reads as syntax noise. The stripper
// removes the common emphasis/list/heading/link/fence markers and keeps the
// content, so the announcement reads as natural prose. KIS: a fixed regex
// chain, no new dependency, NOT a markdown parser — the visual rendering
// path (renderMarkdown → marked + DOMPurify) is untouched and remains the
// sole on-screen source of truth. Known limits: table pipes and horizontal
// rules pass through, paired intra-word underscores are read as emphasis,
// and raw HTML tags are not stripped (the sanitizer handles those on
// screen only).
function stripMarkdown(text) {
  return text
    .replace(/```[a-z]*\n?/gi, "") // fenced code blocks: drop the fence lines
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, "$1") // links/images: keep the label
    .replace(/`([^`]*)`/g, "$1") // inline code: keep the content
    .replace(/(\*\*|__)(.*?)\1/g, "$2") // strong: **bold** / __bold__
    .replace(/(\*|_)(.*?)\1/g, "$2") // emphasis: *italic* / _italic_
    .replace(/~~(.*?)~~/g, "$1") // strikethrough
    .replace(/^[ \t]{0,3}#{1,6}[ \t]+/gm, "") // ATX headings
    .replace(/^[ \t]{0,3}[-*+][ \t]+/gm, "") // bullet list markers
    .replace(/^[ \t]{0,3}\d+\.[ \t]+/gm, "") // ordered list markers
    .replace(/^[ \t]{0,3}>[ \t]?/gm, "") // blockquote markers
    .trim();
}

// Browser voice dictation error vocabulary (#563, MADR-0047): fixed,
// owner-safe strings keyed by the browser's recognition error code. Raw
// event.error text, exception detail and dictation content never reach the
// DOM or console (nLPD/#142 posture unchanged).
const VOICE_ERROR_MESSAGES = {
  "not-allowed": "Microphone access was not allowed. You can keep typing.",
  "service-not-allowed": "Speech recognition is not allowed in this context. You can keep typing.",
  "no-speech": "No speech was detected. You can keep typing.",
  "network": "Speech recognition could not reach its service. You can keep typing.",
  "audio-capture": "No microphone could be captured. You can keep typing.",
  "language-not-supported": "Your browser language is not supported for dictation. You can keep typing.",
};
const VOICE_ERROR_GENERIC = "Voice input failed. You can keep typing.";

function voiceErrorMessage(code) {
  if (
    typeof code === "string" &&
    Object.prototype.hasOwnProperty.call(VOICE_ERROR_MESSAGES, code)
  ) {
    return VOICE_ERROR_MESSAGES[code];
  }
  return VOICE_ERROR_GENERIC;
}

// Dictation composition helper (#563 AC4): preserve the text present at
// dictation start and append committed/interim speech with clean spacing.
// Empty additions are no-ops returning the base unchanged.
function appendDictation(base, addition) {
  const text = typeof addition === "string" ? addition.trim() : "";
  if (!text) {
    return base;
  }
  if (!base) {
    return text;
  }
  return /\s$/.test(base) ? base + text : base + " " + text;
}

// Receipt timestamp helper (#279): client-side only (nLPD AC2).
// stampReceipt records the client clock at push time into the in-memory
// message; nothing is persisted or transmitted — the transcript stays
// ephemeral client state (#380 retired the history replay that once
// carried it).
function stampReceipt(message) {
  message.receipt = Date.now();
  return message;
}

// Rehydrate mapping (#351 AC1): the server's GET /api/conversation payload is
// reduced to the {role, content} shape the existing message components render,
// in SERVER ORDER (seq), never re-sorted. Restored messages carry no receipt
// stamp: receipts stay client-side only (nLPD), so a reload shows no
// fabricated timestamps and the date dividers stay silent for server rows.
function restoredMessages(messages) {
  if (!Array.isArray(messages)) {
    return [];
  }
  return messages
    .filter(
      (message) =>
        message &&
        (message.role === "user" || message.role === "assistant") &&
        typeof message.content === "string"
    )
    .map((message) => ({ role: message.role, content: message.content }));
}

// Quick-reply pill shape guard (#281, MADR-0011): the server never emits an
// invalid suggestions payload (Pydantic-capped server-side), but the client
// renders only from a valid shape — an array of non-empty strings capped at
// four. Anything else degrades to no pills (C-5d: absent/suppressed → none).
// The strings are server-owned constants rendered via x-text only (C-5a).
function normalizeSuggestions(value) {
  if (!Array.isArray(value)) {
    return [];
  }
  return value
    .filter((item) => typeof item === "string" && item.trim() !== "")
    .slice(0, 4);
}

function blankGoalForm() {
  // Blank goal form factory (N4, PR #171): shared by the initial state, the
  // add-goal action and the empty-profile load path — the settings form is
  // never empty, so a blank primary goal renders before any load completes.
  return {
    objective_type: "outcome",
    title: "",
    description: "",
    target_metric: "",
    targetValue: null,
    target_date: "",
  };
}

function coachApp() {
  return {
    messages: [],
    input: "",
    streaming: false,
    streamEpoch: 0,
    // Soft-finish / deferred-abort state (#559 AC2): done releases the
    // composer immediately but keeps the same stream's transport open for a
    // bounded trailing-warning window. softFinishEpoch names the single
    // stream epoch still allowed to render a post-done warning.
    streamSoftFinished: false,
    softFinishEpoch: 0,
    deferredController: null,
    streamAbortTimer: null,
    // Explicit stream phase (#84): idle | waiting | streaming | tooling |
    // error. A plain string guarded by the existing compound checks — no
    // state-machine framework (KIS).
    phase: "idle",
    statusText: "",
    // Persistent, non-blocking error banner text (#84). Static or
    // server-error text only — never message content or secrets (nLPD).
    // Survives finishStream so a failure stays visible; cleared on the next
    // send or reset.
    errorBanner: "",
    // Sign-in action for the banner (#180): armed only when a stream fails
    // with 401 (expired/missing session) — the banner then carries a real
    // /auth/login link next to the message. Every other banner writer keeps
    // it off, so the action never outlives its 401 cause.
    errorBannerSignin: false,
    // 90 s no-event watchdog (#84): timer id plus the epoch and assistant
    // bubble index of the stream that armed it.
    watchdog: null,
    watchdogEpoch: 0,
    watchdogIndex: -1,
    // Auto-follow flag (#85): armed by proximity (STICK_THRESHOLD_PX) via
    // the scroll listener on the log. Defaults to armed — a fresh,
    // non-scrollable log sits at the bottom by definition.
    stickToBottom: true,
    thoughts: [],
    tools: [],
    // Weekly plan card (#168): the proposed 7-day microcycle renders as a
    // single conversation card pinned to the proposing message via the
    // weekPlan/weekMessageIndex pair (#82 replacement rule — a new
    // week_plan event replaces the card). Per-day write statuses ride
    // their own map keyed by ISO date (proposed | pushing | approved |
    // failed — #165 chips, word + color never color alone); the card-level
    // approval state mirrors the plan card's plain-string machine.
    weekPlan: null,
    weekMessageIndex: -1,
    weekApproval: { state: "idle", message: "" },
    weekDayStatus: {},
    // Periodization card (#182): the coach-proposed season phase plan
    // renders as a third single-active conversation card pinned via the
    // periodizationPlan/periodizationMessageIndex pair (#82 replacement
    // rule — a new periodization_plan event replaces the card). The payload
    // carries the validated plan (its phases) plus the coach's rationale;
    // Approve posts {plan} to POST /api/periodization/approve — the
    // human-in-the-loop gate (#87 C7) — and Reject dismisses without
    // persisting. The manual settings editor is gone (PO pivot): phases are
    // coach output, not athlete input.
    periodizationPlan: null,
    periodizationMessageIndex: -1,
    periodizationApproval: { state: "idle", message: "" },
    // Debrief capture (#189): the coach's rpe_request event opens the
    // session check-in card (rpe/rpeMessageIndex pair, #82 replacement
    // rule). The stepper value and notes ride their own slices; LOG
    // CHECK-IN posts {plan_session_key, rpe, notes} to POST /api/debrief
    // and the card collapses to the one-line summary carried by the
    // role="status" note.
    rpe: null,
    rpeMessageIndex: -1,
    rpeApproval: { state: "idle", message: "" },
    rpeValue: 5,
    rpeNotes: "",
    // Quick-rate bar (#478, epic #474 S3): the bounded nudge payload
    // (primary_nudge + remaining_count, #476) rendered as ONE compact row.
    // A chip posts to the dedicated non-LLM endpoint and the response
    // carries the next bounded payload, so the bar advances in one round
    // trip. quickRating is the in-flight guard (null = chips enabled),
    // quickRateDiscuss is the server's anomaly verdict (#478 AC4), and
    // composerFocused/quickRateSuppressed step the bar aside (AC5).
    // Metadata only — the payload never carries notes or RPE (nLPD).
    quickRateNudge: null,
    quickRateRemaining: 0,
    quickRateChips: [
      { rating: "easy", label: "Easy" },
      { rating: "on_target", label: "On target" },
      { rating: "tough", label: "Tough" },
      { rating: "wrecked", label: "Wrecked" },
    ],
    quickRating: null,
    quickRateError: "",
    quickRateDiscuss: false,
    quickRateDiscussKey: "",
    quickRateDiscussTitle: "",
    composerFocused: false,
    quickRateSuppressed: false,
    // Debrief summary card (#190): the server-built planned-vs-executed
    // card arrives on the debrief_summary SSE event — pinned to the
    // message that fetched it (#82 replacement rule). mirrorToIcu is the
    // athlete's per-check-in consent to mirror the debrief to
    // Intervals.icu (#190 AC3) — strictly opt-in, reset whenever a new
    // check-in opens or the card is dismissed.
    debriefSummary: null,
    debriefSummaryMessageIndex: -1,
    mirrorToIcu: false,
    // Morning briefing card (#262): the server-rendered greeting card
    // arrives on the morning_briefing SSE event — pinned to the message
    // that opened the stream (#82 replacement rule). The request is
    // gated by the client-side date flag (R3 — not a security boundary).
    morningBriefing: null,
    morningBriefingMessageIndex: -1,
    // Quick-reply pills (#281, MADR-0011): the server-owned suggestion
    // strings delivered on the terminal done event, pinned to the message
    // that completed the turn (#82 grammar). Volatile client memory only
    // (C-6) — cleared when the next send/stream starts (C-5d) and by
    // resetChat(); never persisted.
    suggestions: [],
    suggestionsMessageIndex: -1,
    // Visually-hidden live-region text (#86 AC3): phase labels and the
    // completed final message — never per token. Static strings or final
    // message content only (nLPD).
    liveAnnouncement: "",
    // Browser voice dictation phase 1 (#563, MADR-0047): volatile page state
    // only — the notice acknowledgement is never persisted. voiceState is
    // idle | listening | stopping; voiceGeneration invalidates every late
    // recognition callback before abort. voiceCommitted holds the reviewed
    // text at dictation start plus committed finals; interim text renders in
    // the disabled textarea and is dropped on onend/error/cancel.
    voiceSupported: false,
    voiceNoticeOpen: false,
    voiceAcknowledged: false,
    voiceState: "idle",
    voiceError: "",
    voiceCommitted: "",
    voiceFinalizedCount: 0,
    voiceGeneration: 0,
    recognition: null,
    // Static endurance starter chips (#86 AC1, PO Q2/Q7): domain-correct
    // client-side strings — no personal data in onboarding (nLPD).
    starterChips: [
      "Plan my next training week",
      "How ready am I today?",
      "Review last week's training load",
    ],
    controller: null,
    // Objectives settings panel (#166, AC1): toggled from the identity bar.
    // The form mirrors the ObjectiveProfile API shape — goals[0] is the
    // primary goal, goals[1:] the secondaries; optional numerics ride as
    // strings in the inputs and normalize to null on save. All bindings are
    // x-text/x-model (structured Pydantic→HTML, no x-html).
    settingsOpen: false,
    settingsSaving: false,
    settingsMessage: "",
    // Sign-in action for the settings note (#181 AC2): armed only when a
    // settings API call fails with 401 — the note then carries a real
    // /auth/login link next to "Please sign in." (pairs with #180). Every
    // other writer keeps it off, so the action never outlives its 401 cause.
    settingsSignin: false,
    objectivesForm: {
      goals: [blankGoalForm()],
      weeklyAvailabilityHours: 0,
      priorityDisciplines: "",
    },
    // Orientation & agent preferences (#363, MADR-0026): the admin section in
    // the settings modal. agentSettingsForm mirrors the AgentSettings API
    // shape — nulls ride as "" in the segmented radios and normalize back to
    // null on save (the full representation). agentSettingsSaved is the
    // last-loaded/saved snapshot the unsaved-changes flag compares against
    // (internal state, never bound in the markup). All bindings are
    // x-text/x-model (structured Pydantic→HTML, no x-html).
    agentSettingsForm: {
      orientation: "",
      verbosity: "",
      tone: "",
      environment_preference: "",
      standing_preferences: "",
    },
    agentSettingsSaved: {
      orientation: "",
      verbosity: "",
      tone: "",
      environment_preference: "",
      standing_preferences: "",
    },
    agentSettingsSaving: false,
    // Confirm gate (AC3): the reset button arms, only the confirm button
    // DELETEs; disarmed on open/close and after a successful reset.
    agentSettingsResetArmed: false,
    // Starter-habit preset confirm gate (#439): armed when the standing
    // textarea already holds text, so the preset never clobbers it silently.
    agentSettingsStarterArmed: false,
    // Conversation memory (#351, MADR-0025): the server-owned transcript.
    // conversationRestoreEnabled mirrors the root data attribute the / route
    // sets for an authenticated session only — false on the static file, so
    // auth-disabled and unauthenticated pages never call GET
    // /api/conversation (AC4). clearMemory* drive the destructive confirm
    // dialog (message + busy flag are dialog-local state).
    conversationRestoreEnabled: false,
    // Deterministic New chat handoff (#560): threadId mirrors the
    // server-issued active thread id from GET /api/conversation and
    // POST /api/conversation/reset (null only before the first id is known);
    // resetInFlight gates New chat and send during the awaited reset.
    threadId: null,
    resetInFlight: false,
    clearMemoryOpen: false,
    clearMemoryBusy: false,
    clearMemoryMessage: "",

    init() {
      this.$watch("messages", () => this.scrollToBottom());
      // Auto-grow composer (#83): every input mutation — typing, paste,
      // and the programmatic clears in send()/resetChat() — re-fits the
      // textarea height. The measurement runs on the next tick so the
      // x-model DOM write lands before scrollHeight is read; measuring
      // synchronously would read the stale value and never shrink.
      this.$watch("input", () => this.$nextTick(() => this.autoGrowTextarea()));
      // Live-region announcements (#86 AC3): every phase transition speaks
      // a short static label to the visually-hidden status region; the
      // completed final message is announced by the done handler. Tokens
      // never announce.
      this.$watch("phase", (phase) => this.announcePhase(phase));
      // Browser voice dictation capability detection (#563 AC2): API presence
      // plus a secure context only — never proof of on-device processing,
      // privacy behavior, or a support matrix, and never a permission prompt.
      this.voiceSupported = Boolean(
        window.isSecureContext &&
          (window.SpeechRecognition || window.webkitSpeechRecognition)
      );
      // Page lifecycle (#563 AC6): abandoning the page invalidates and aborts
      // any active recognition silently — no error, no announcement.
      window.addEventListener("pagehide", () => this.cancelVoiceRecognition());
      // Pending-debrief nudge (#189 AC3, MADR-0010): fetched once at init —
      // the only non-SSE data path (#165). Passive: any failure degrades
      // to no bar, never to an error surface.
      this.loadPendingDebriefs();
      // Conversation rehydrate (#351 AC1/AC4): the server opts the page into
      // the restore ONLY for an authenticated session. The flag is read from
      // the root element — the static default is "false", so an
      // auth-disabled or unauthenticated page makes no restore call at all.
      this.conversationRestoreEnabled =
        this.$el.dataset.conversationRestore === "true";
      if (this.conversationRestoreEnabled) {
        this.restoreConversation();
      }
      this.$nextTick(() => {
        const log = this.$refs.log;
        if (!log) {
          return;
        }
        // Proximity arming (#85): every scroll of the log re-evaluates the
        // follow flag — within 60 px of the bottom (re-)arms following
        // (AC2, self-healing), farther away pauses it (AC1). The listener
        // is passive: the handler never calls preventDefault.
        log.addEventListener("scroll", () => this.updateStickToBottom(), {
          passive: true,
        });
        this.updateStickToBottom();
      });
    },

    scrollToBottom() {
      // Proximity-gated follow (#85): the flag is armed by the scroll
      // listener on the log. While it is false — the user scrolled farther
      // than 60 px from the bottom — token arrivals and transcript
      // mutations never move the viewport (AC1).
      if (!this.stickToBottom) {
        return;
      }
      this.$nextTick(() => {
        const log = this.$refs.log;
        if (log) {
          // Instant scroll (AC3): behavior "auto" is never animated, so a
          // rapid token stream cannot stack eased scrolls into jank.
          log.scrollTo({ top: log.scrollHeight, behavior: "auto" });
        }
      });
    },

    updateStickToBottom() {
      // Proximity arming (#85): within 60 px of the bottom ⇒ follow;
      // farther ⇒ pause. Scrolling back near the bottom re-arms following
      // without any action beyond the scroll itself (AC2, self-healing —
      // no "jump to latest" pill, KIS cut locked in #85).
      const log = this.$refs.log;
      if (!log) {
        return;
      }
      this.stickToBottom =
        log.scrollHeight - log.scrollTop - log.clientHeight <= STICK_THRESHOLD_PX;
    },

    renderMarkdown(text) {
      // Sanitizer helper — the ONLY path from message text to HTML
      // (ADR-006 §9, STRIDE #87 conditions C1/C3). marked parses the
      // accumulated raw string and DOMPurify sanitizes the result with its
      // default allowlist — no allow-list additions of any kind, so
      // script/style/iframe/object/embed/form, event handlers, javascript:
      // URIs and every Alpine x-*/@*/:* directive are stripped. The Alpine
      // x-html binding calls this on every render with the FULL accumulated
      // content — never per-token sanitized fragments — so a construct split
      // across tokens (<scr|ipt>) is only ever sanitized as a whole, and
      // DOMPurify repairs unclosed tags mid-stream.
      return window.DOMPurify.sanitize(window.marked.parse(text));
    },

    autoGrowTextarea() {
      // Auto-grow composer (AC1, #83; #207 recap): reset to the intrinsic
      // single-row height first so scrollHeight reflects the current
      // content, then size the box to fit it. The border correction reads
      // the computed border widths — scrollbar-blind, unlike a
      // client/offset box delta, which would absorb a horizontal
      // scrollbar's height (~15px) and over-size the box if one ever
      // appeared (#130 review). overflow-y: auto only engages past the
      // stylesheet's ~8-line max-height cap — never at the fitted size.
      // Clearing the input (send / reset) shrinks the box back through the
      // same $watch("input") path.
      const textarea = this.$refs.composer;
      if (!textarea) {
        return;
      }
      const style = getComputedStyle(textarea);
      const borders =
        parseFloat(style.borderTopWidth) + parseFloat(style.borderBottomWidth);
      textarea.style.height = "auto";
      textarea.style.height = textarea.scrollHeight + borders + "px";
    },

    onComposerKeydown(event) {
      // Enter-to-send (AC2, #83; single dispatch #207): plain Enter
      // prevents the newline and routes through the form's submit event —
      // the ONE send() dispatch path (keydown and implicit submit can
      // never both fire send()). Shift+Enter fails the !event.shiftKey
      // half and falls through to the textarea's default action (newline
      // inserted). The IME composition guard returns early while an input
      // method editor is composing (e.g. Japanese kana conversion) — the
      // composition-confirm Enter must never send.
      if (event.isComposing) {
        return;
      }
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        this.$refs.composerForm.requestSubmit();
      }
    },

    onComposerSubmit() {
      // Single dispatch entry (#207 AC 1.3): the form's submit event —
      // reached from the submit button's activation AND from the keydown
      // handler's requestSubmit() route — is the only send() call site.
      // While a stream is in flight the submit control IS the Stop button
      // (AC 1.5): the branch drives the client-side abort instead. The
      // textarea is disabled during a stream, so the keydown route is dead
      // then and the Stop activation is the only submit source.
      if (this.streaming) {
        this.stopStreaming();
        return;
      }
      // Browser voice dictation (#563 AC5): invalidate/abort and discard
      // unfinalized interim FIRST, then re-check the deliverable input —
      // interim-only dictation sends nothing and produces zero POST.
      this.cancelVoiceRecognition();
      if (this.input.trim() === "") {
        return;
      }
      this.send();
    },

    stopStreaming() {
      // Stop control (AC 1.5, #207): the user-visible stop affordance
      // drives the SAME client-side AbortController path resetChat() uses
      // — no new server endpoint. finishStream() aborts the in-flight
      // request AFTER finalizing the stream state (phase idled, watchdog
      // cleared), so the partial assistant message stays exactly as
      // streamed; the resulting AbortError rejection is swallowed
      // explicitly in startStream's catch (a deliberate local abort — no
      // error banner).
      if (!this.streaming) {
        return;
      }
      // The in-flight assistant placeholder is the last message (send()
      // is the only stream starter and is guarded by this.streaming). An
      // empty bubble (Stop pressed before the first token) is dropped —
      // unless an inline card is pinned to it (a card may arrive before
      // any token; removing the bubble would re-pin the card to the wrong
      // message).
      const index = this.messages.length - 1;
      const bubble = this.messages[index];
      const pinnedCard =
        this.weekMessageIndex === index ||
        this.periodizationMessageIndex === index ||
        this.rpeMessageIndex === index ||
        this.debriefSummaryMessageIndex === index ||
        this.morningBriefingMessageIndex === index;
      this.finishStream();
      if (bubble && bubble.role === "assistant" && !bubble.content && !pinnedCard) {
        this.messages.splice(index, 1);
      }
    },

    get greetingLine() {
      // Time-of-day salutation (#207 AC 1.2): bound via x-text only
      // (ADR-006 §9 — the greeting is plain text, never HTML). The client
      // holds no athlete name (nLPD posture; no backend change in Phase 1
      // scope), so the salutation stays generic — a future name source
      // must ride this same x-text path, never an HTML binding.
      const hour = new Date().getHours();
      if (hour < 12) {
        return "Good morning";
      }
      if (hour < 18) {
        return "Good afternoon";
      }
      return "Good evening";
    },

    receiptTime(message) {
      // Client-side receipt time (#279 AC1): HH:MM in the viewer's locale,
      // derived from the in-memory receipt stamp — never persisted, never
      // transmitted (nLPD AC2).
      if (!message.receipt) {
        return "";
      }
      return new Date(message.receipt).toLocaleTimeString(undefined, {
        hour: "2-digit",
        minute: "2-digit",
      });
    },

    dateDividerLabel(index) {
      // Date divider (#279 AC3): a plain localized date labels the first
      // message and every message whose client receipt day differs from
      // the previous one. Client-side only (nLPD AC2) — derived from the
      // in-memory receipt stamps.
      const message = this.messages[index];
      if (!message || !message.receipt) {
        return "";
      }
      const day = new Date(message.receipt).toDateString();
      const previous = this.messages[index - 1];
      if (previous && previous.receipt && new Date(previous.receipt).toDateString() === day) {
        return "";
      }
      return new Date(message.receipt).toLocaleDateString(undefined, {
        year: "numeric",
        month: "long",
        day: "numeric",
      });
    },

    announce(text) {
      // Write the visually-hidden status region (#86 AC3). The only two
      // call sites are announcePhase (phase labels) and the done handler
      // (the final message, markdown-stripped #149) — tokens never announce.
      this.liveAnnouncement = text;
    },

    announcePhase(phase) {
      // Phase labels (#86 AC3): one short static announcement per phase
      // transition — never per token. Static strings only: no message
      // content, no secrets (nLPD). "idle" is silent: the done handler
      // has already announced the final message.
      const phaseLabels = {
        waiting: "Waiting for the coach",
        streaming: "The coach is responding",
        tooling: "The coach is checking your training data",
        error: "The coach hit an error",
      };
      if (phaseLabels[phase]) {
        this.announce(phaseLabels[phase]);
      }
    },

    prefillChip(chip) {
      // Starter chips (AC2, #86; PO Q8): prefill-and-focus — NEVER
      // auto-send. The composer is filled and focused; sending stays an
      // explicit Enter / Send action. The $watch("input") hook grows the
      // textarea to fit the prefilled text. An active dictation is
      // invalidated first so old interim/final callbacks cannot overwrite
      // the prefilled chip (#563 AC6).
      this.cancelVoiceRecognition();
      this.input = chip;
      this.$nextTick(() => this.$refs.composer.focus());
    },

    sendSuggestion(suggestion) {
      // Quick-reply pill (#281 AC2, MADR-0011): the click submits the pill
      // text verbatim as a user turn IMMEDIATELY — through the SINGLE
      // send() dispatch path (the form's submit event, #207 AC 1.3). The
      // composer is filled and the form submitted via requestSubmit(), the
      // same route the Enter key uses; there is no direct send() call here,
      // so keydown, submit button and pill activation can never double-send.
      // The submit rides $nextTick so requestSubmit() observes the submit
      // button AFTER Alpine's reactive DOM write clears its empty-input
      // :disabled binding (a disabled default button blocks requestSubmit).
      // The pills are cleared by startStream() when the submit opens the
      // new stream (C-5d). Dictation is invalidated before the input write
      // (#563 AC6).
      this.cancelVoiceRecognition();
      this.input = suggestion;
      this.$nextTick(() => this.$refs.composerForm.requestSubmit());
    },

    // ------------------------------------------------------------------
    // Browser voice dictation — phase 1 (#563, MADR-0047). Text only in
    // the existing composer; no raw audio reaches Coach Web, no backend
    // route, no auto-send/restart, and the frozen chat announce contract
    // is untouched (the voice note is a separate visible role="status").
    // ------------------------------------------------------------------

    onVoiceClick() {
      if (!this.voiceSupported || this.streaming) {
        return;
      }
      if (!this.voiceAcknowledged) {
        this.openVoiceNotice();
        return;
      }
      if (this.voiceState === "idle") {
        this.startVoiceRecognition();
      } else if (this.voiceState === "listening") {
        this.stopVoiceRecognition();
      }
      // voiceState === "stopping": repeated Stop is idempotent (no-op).
    },

    openVoiceNotice() {
      this.voiceNoticeOpen = true;
      this.$nextTick(() => {
        const start = this.$refs.voiceStart;
        if (start) {
          start.focus();
        }
      });
    },

    startVoiceFromNotice() {
      if (!this.voiceSupported || this.streaming || this.voiceState !== "idle") {
        return;
      }
      this.voiceAcknowledged = true;
      this.voiceNoticeOpen = false;
      this.$nextTick(() => this.focusVoiceMic());
      this.startVoiceRecognition();
    },

    cancelVoiceNotice() {
      this.voiceNoticeOpen = false;
      this.$nextTick(() => this.focusVoiceMic());
    },

    focusVoiceMic() {
      const mic = this.$refs.micButton;
      if (mic) {
        mic.focus();
      }
    },

    startVoiceRecognition() {
      if (!this.voiceSupported || this.streaming || this.voiceState !== "idle") {
        return;
      }
      const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
      if (!Recognition) {
        return;
      }
      this.voiceGeneration += 1;
      const generation = this.voiceGeneration;
      this.voiceError = "";
      this.voiceCommitted = this.input;
      this.voiceFinalizedCount = 0;
      this.voiceState = "listening";
      const recognition = new Recognition();
      this.recognition = recognition;
      recognition.continuous = true;
      recognition.interimResults = true;
      recognition.lang = document.documentElement.lang || navigator.language;
      recognition.onresult = (event) => this.handleVoiceResult(event, generation);
      recognition.onerror = (event) => this.handleVoiceError(event, generation);
      recognition.onend = () => this.handleVoiceEnd(generation);
      try {
        recognition.start();
      } catch {
        if (generation === this.voiceGeneration) {
          this.recognition = null;
          this.voiceState = "idle";
          this.voiceError = VOICE_ERROR_GENERIC;
          this.input = this.voiceCommitted;
        }
      }
    },

    stopVoiceRecognition() {
      if (this.voiceState !== "listening") {
        return;
      }
      this.voiceState = "stopping";
      const recognition = this.recognition;
      if (!recognition) {
        this.voiceState = "idle";
        return;
      }
      try {
        recognition.stop();
      } catch {
        this.recognition = null;
        this.voiceState = "idle";
        this.voiceError = VOICE_ERROR_GENERIC;
        this.input = this.voiceCommitted;
      }
    },

    cancelVoiceRecognition() {
      const active = this.voiceState !== "idle" || this.recognition !== null;
      // Invalidate BEFORE abort() (#563 AC5): any synchronous or late
      // result/error/end from the old generation is ignored, including
      // browser aborted errors and announcements.
      this.voiceGeneration += 1;
      const recognition = this.recognition;
      this.recognition = null;
      this.voiceState = "idle";
      this.voiceError = "";
      this.voiceNoticeOpen = false;
      if (active) {
        // Discard unfinalized interim text; keep reviewed/committed text.
        this.input = this.voiceCommitted;
      }
      if (recognition) {
        try {
          recognition.abort();
        } catch {
          // Planned cancellation: abort failures stay silent (no error/log).
        }
      }
    },

    handleVoiceResult(event, generation) {
      if (generation !== this.voiceGeneration) {
        return;
      }
      if (!event || !event.results || event.results.length === 0) {
        return;
      }
      let interim = "";
      for (let i = this.voiceFinalizedCount; i < event.results.length; i += 1) {
        const result = event.results[i];
        const transcript =
          result && result[0] && typeof result[0].transcript === "string"
            ? result[0].transcript
            : "";
        if (result && result.isFinal) {
          this.voiceCommitted = appendDictation(this.voiceCommitted, transcript);
          this.voiceFinalizedCount = i + 1;
        } else {
          interim = appendDictation(interim, transcript);
        }
      }
      this.input = appendDictation(this.voiceCommitted, interim);
    },

    handleVoiceError(event, generation) {
      if (generation !== this.voiceGeneration) {
        return;
      }
      const code = event && typeof event.error === "string" ? event.error : "";
      if (this.voiceState === "stopping" && code === "aborted") {
        return;
      }
      this.voiceError = voiceErrorMessage(code);
      this.recognition = null;
      this.voiceState = "idle";
      this.input = this.voiceCommitted;
    },

    handleVoiceEnd(generation) {
      if (generation !== this.voiceGeneration) {
        return;
      }
      this.recognition = null;
      this.voiceState = "idle";
      this.input = this.voiceCommitted;
    },

    // ------------------------------------------------------------------
    // Objectives settings panel (#166, AC1). The panel loads the persisted
    // ObjectiveProfile on open and saves it via PUT /api/objectives. All
    // bindings are structured x-text/x-model. Error surfaces (#181): the
    // owner-safe structured reason message renders for known codes, the
    // generic text is the fallback, and a 401 surfaces the sign-in prompt
    // with a real /auth/login link — no other server detail is echoed
    // (nLPD, #142 posture unchanged for everything else).
    // ------------------------------------------------------------------

    toggleSettings() {
      if (this.settingsOpen) {
        this.closeSettings();
      } else {
        this.openSettings();
      }
    },

    openSettings() {
      this.settingsOpen = true;
      this.settingsMessage = "";
      this.settingsSignin = false;
      this.loadObjectives();
      // Orientation & agent preferences (#363): the section loads on panel
      // open too, and the confirm gates never survive the modal.
      this.loadAgentSettings();
      this.agentSettingsResetArmed = false;
      this.agentSettingsStarterArmed = false;
      // Move focus into the dialog (keyboard accessibility): the panel is
      // tabindex="-1" so it is programmatically focusable without entering
      // the tab order.
      this.$nextTick(() => {
        const panel = this.$refs.settingsPanel;
        if (panel) {
          panel.focus();
        }
      });
    },

    closeSettings() {
      // Guard: the window-level Escape binding fires even when the panel is
      // closed — closing must never steal focus in that case.
      if (!this.settingsOpen) {
        return;
      }
      this.settingsOpen = false;
      this.agentSettingsResetArmed = false;
      this.agentSettingsStarterArmed = false;
      // The destructive confirm never outlives the modal (#351 AC3).
      if (this.clearMemoryOpen) {
        this.clearMemoryOpen = false;
        this.clearMemoryMessage = "";
      }
      const toggle = this.$refs.settingsToggle;
      if (toggle) {
        toggle.focus();
      }
    },

    trapSettingsFocus(event) {
      // Focus trap (a11y, PR #171 N3): Tab cycles within the dialog —
      // Shift+Tab on the first focusable wraps to the last, Tab on the last
      // wraps to the first; preventDefault keeps focus from escaping to the
      // page behind the modal. Keyboard-only logic, no motion involved.
      // Hidden controls (x-show, e.g. the primary goal's remove button) and
      // disabled buttons are not Tab stops and never take the wrap.
      const panel = this.$refs.settingsPanel;
      if (!panel) {
        return;
      }
      const focusables = Array.from(
        panel.querySelectorAll("button, input, select, textarea, a[href]")
      ).filter((el) => el.offsetParent !== null && !el.disabled);
      if (focusables.length === 0) {
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    },

    formFromProfile(profile) {
      // API → form: goals[0] is the primary goal, the rest are secondaries.
      const toGoalForm = (goal) => ({
        objective_type: (goal && goal.objective_type) || "outcome",
        title: (goal && goal.title) || "",
        description: (goal && goal.description) || "",
        target_metric: (goal && goal.target_metric) || "",
        targetValue: goal && goal.target_value !== null && goal.target_value !== undefined
          ? goal.target_value
          : null,
        target_date: (goal && goal.target_date) || "",
      });
      if (!profile) {
        return {
          goals: [blankGoalForm()],
          weeklyAvailabilityHours: 0,
          priorityDisciplines: "",
        };
      }
      return {
        goals: [profile.primary_goal].concat(profile.secondary_goals || []).map(toGoalForm),
        weeklyAvailabilityHours:
          profile.weekly_availability_hours === null || profile.weekly_availability_hours === undefined
            ? 0
            : profile.weekly_availability_hours,
        priorityDisciplines: (profile.priority_disciplines || []).join(", "),
      };
    },

    loadObjectives() {
      fetch("/api/objectives")
        .then(async (response) => {
          if (!response.ok) {
            // 401 (#181 AC2): an expired or missing session is a sign-in
            // problem, not a data problem — surface the prompt and arm the
            // /auth/login link. Any other failure keeps the generic text.
            if (response.status === 401) {
              this.settingsSignin = true;
              this.settingsMessage = "Please sign in.";
              return;
            }
            this.settingsMessage = "Could not load objectives.";
            return;
          }
          const body = await response.json();
          this.objectivesForm = this.formFromProfile(body.profile);
        })
        .catch(() => {
          this.settingsMessage = "Could not load objectives.";
        });
    },

    payloadFromForm() {
      // Form → API: empty optional numerics/dates serialize as null (the API
      // validates strict types — an empty string would be a 422); the
      // comma-separated disciplines input becomes a trimmed, filtered list.
      const fromGoalForm = (goal) => ({
        objective_type: goal.objective_type,
        title: goal.title,
        description: goal.description.trim() === "" ? null : goal.description,
        target_metric: goal.target_metric.trim() === "" ? null : goal.target_metric,
        target_value:
          goal.targetValue === "" || goal.targetValue === null
            ? null
            : Number(goal.targetValue),
        target_date: goal.target_date === "" ? null : goal.target_date,
      });
      const goals = this.objectivesForm.goals.map(fromGoalForm);
      const disciplines = this.objectivesForm.priorityDisciplines
        .split(",")
        .map((item) => item.trim())
        .filter((item) => item !== "");
      return {
        primary_goal: goals[0],
        secondary_goals: goals.slice(1),
        weekly_availability_hours: Number(this.objectivesForm.weeklyAvailabilityHours) || 0,
        priority_disciplines: disciplines,
      };
    },

    saveObjectives() {
      if (this.settingsSaving) {
        return;
      }
      this.settingsSaving = true;
      this.settingsMessage = "";
      this.settingsSignin = false;
      fetch("/api/objectives", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(this.payloadFromForm()),
      })
        .then(async (response) => {
          if (!response.ok) {
            // 401 (#181 AC2): an expired or missing session is a sign-in
            // problem, not a data problem — never "check the values".
            if (response.status === 401) {
              this.settingsSignin = true;
              this.settingsMessage = "Please sign in.";
              return;
            }
            // 422 (#181 AC1): the owner-safe structured reason body
            // {code, message} renders for known codes; unknown/missing codes
            // fall back to the generic text (fail-safe). The generic detail
            // body is never read (nLPD #142 posture for everything else).
            const body = await response.json().catch(() => ({}));
            this.settingsMessage = settingsReasonMessage(
              body,
              "Could not save objectives. Check the values and retry."
            );
            return;
          }
          const body = await response.json();
          this.objectivesForm = this.formFromProfile(body.profile);
          this.settingsMessage = "Objectives saved.";
        })
        .catch(() => {
          // Transport failure: the generic text — no server detail echoed.
          this.settingsMessage = "Could not save objectives. Check the values and retry.";
        })
        .finally(() => {
          this.settingsSaving = false;
        });
    },

    addGoal() {
      this.objectivesForm.goals.push(blankGoalForm());
    },

    removeGoal(index) {
      // The primary goal (index 0) is never removable — the profile requires
      // exactly one primary goal; the remove button is hidden for it.
      if (index > 0) {
        this.objectivesForm.goals.splice(index, 1);
      }
    },

    // ------------------------------------------------------------------
    // Orientation & agent preferences (#363, MADR-0026): the admin section
    // in the settings modal. GET on open, PUT with the FULL representation
    // (all three fields, JSON null for the "default (unset)" segmented
    // options — an omitted field is a malformed payload, never an implicit
    // clear), confirm-gated DELETE reset. Success/failure rides the shared
    // settingsMessage note (role="status" aria-live); the 401 flow inherits
    // the modal's sign-in affordance (#181 AC2) unchanged. Bindings are
    // structured x-text/x-model — the orientation text is DATA, never
    // markup.
    // ------------------------------------------------------------------

    get agentSettingsDirty() {
      // Unsaved-changes state (AC1): any form field differing from the
      // last-loaded/saved snapshot. The snapshot shares the form's shape, so
      // the comparison is a plain field-by-field inequality.
      return (
        this.agentSettingsForm.orientation !== this.agentSettingsSaved.orientation ||
        this.agentSettingsForm.verbosity !== this.agentSettingsSaved.verbosity ||
        this.agentSettingsForm.tone !== this.agentSettingsSaved.tone ||
        this.agentSettingsForm.environment_preference !==
          this.agentSettingsSaved.environment_preference ||
        this.agentSettingsForm.standing_preferences !==
          this.agentSettingsSaved.standing_preferences
      );
    },

    get agentSettingsOrientationOverflow() {
      // Client-side cap guard (AC4): maxlength normally prevents overflow;
      // this disables Save for programmatic/loaded oversize values. The
      // server cap remains the boundary (#362 answers the field-only 422).
      return this.agentSettingsForm.orientation.length > AGENT_ORIENTATION_MAX_CHARS;
    },

    get agentSettingsStandingOverflow() {
      // Client-side cap guard (#419): same posture for the standing
      // preferences (server remains the 1000-char boundary).
      return (
        this.agentSettingsForm.standing_preferences.length > STANDING_PREFERENCES_MAX_CHARS
      );
    },

    formFromAgentSettings(settings) {
      // API → form: nulls ride as "" so the segmented radios bind (x-model
      // compares against the value attribute); the same shape backs the
      // unsaved-changes snapshot.
      return {
        orientation: (settings && settings.orientation) || "",
        verbosity: (settings && settings.verbosity) || "",
        tone: (settings && settings.tone) || "",
        environment_preference: (settings && settings.environment_preference) || "",
        standing_preferences: (settings && settings.standing_preferences) || "",
      };
    },

    payloadFromAgentSettings() {
      // Form → API: the FULL representation (#362/#419). Empty/whitespace-only
      // free text and "" radios serialize as null (the API validates strict
      // enums — an empty string would be a 422).
      return {
        orientation:
          this.agentSettingsForm.orientation.trim() === ""
            ? null
            : this.agentSettingsForm.orientation,
        verbosity: this.agentSettingsForm.verbosity === "" ? null : this.agentSettingsForm.verbosity,
        tone: this.agentSettingsForm.tone === "" ? null : this.agentSettingsForm.tone,
        environment_preference:
          this.agentSettingsForm.environment_preference === ""
            ? null
            : this.agentSettingsForm.environment_preference,
        standing_preferences:
          this.agentSettingsForm.standing_preferences.trim() === ""
            ? null
            : this.agentSettingsForm.standing_preferences,
      };
    },

    loadAgentSettings() {
      fetch("/api/admin/agent-settings")
        .then(async (response) => {
          if (!response.ok) {
            // 401 (#181 AC2): the section inherits the modal's sign-in flow —
            // surface the prompt and arm the /auth/login link.
            if (response.status === 401) {
              this.settingsSignin = true;
              this.settingsMessage = "Please sign in.";
              return;
            }
            this.settingsMessage = "Could not load agent preferences.";
            return;
          }
          const body = await response.json();
          this.agentSettingsForm = this.formFromAgentSettings(body);
          this.agentSettingsSaved = this.formFromAgentSettings(body);
        })
        .catch(() => {
          this.settingsMessage = "Could not load agent preferences.";
        });
    },

    saveAgentSettings() {
      if (this.agentSettingsSaving || this.agentSettingsOrientationOverflow || this.agentSettingsStandingOverflow) {
        return;
      }
      this.agentSettingsSaving = true;
      this.settingsMessage = "";
      this.settingsSignin = false;
      fetch("/api/admin/agent-settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(this.payloadFromAgentSettings()),
      })
        .then(async (response) => {
          if (!response.ok) {
            if (response.status === 401) {
              this.settingsSignin = true;
              this.settingsMessage = "Please sign in.";
              return;
            }
            // 422 (#362): the field-only reason body {code, message} renders
            // for known codes via the shared helper (#181); unknown/missing
            // codes fall back to the generic text (fail-safe, no echo).
            const body = await response.json().catch(() => ({}));
            this.settingsMessage = settingsReasonMessage(
              body,
              "Could not save agent preferences. Check the values and retry."
            );
            return;
          }
          const body = await response.json();
          // The response echoes the normalized stored text (#362) — re-forming
          // from it keeps the textarea, snapshot and dirty flag honest (e.g.
          // the save-time sanitizer's zero-width defusion).
          this.agentSettingsForm = this.formFromAgentSettings(body);
          this.agentSettingsSaved = this.formFromAgentSettings(body);
          this.settingsMessage = "Preferences saved.";
        })
        .catch(() => {
          // Transport failure: the generic text — no server detail echoed.
          this.settingsMessage = "Could not save agent preferences. Check the values and retry.";
        })
        .finally(() => {
          this.agentSettingsSaving = false;
        });
    },

    armAgentSettingsReset() {
      // Confirm gate (AC3): arming only swaps the affordance — no fetch.
      this.agentSettingsResetArmed = true;
    },

    cancelAgentSettingsReset() {
      this.agentSettingsResetArmed = false;
    },

    loadStarterHabits() {
      // Starter preset (#439): ONE action fills the editable fields — the
      // owner still reviews and clicks Save (never auto-persisted). Existing
      // non-empty text is never clobbered silently: the action arms the
      // confirm step instead (same grammar as the reset gate).
      if (this.agentSettingsForm.standing_preferences.trim() !== "") {
        this.agentSettingsStarterArmed = true;
        return;
      }
      this.applyStarterHabits();
    },

    applyStarterHabits() {
      this.agentSettingsForm.environment_preference = "indoor_first";
      this.agentSettingsForm.standing_preferences = STARTER_STANDING_PREFERENCES;
      this.agentSettingsStarterArmed = false;
      this.settingsMessage = "Example schedule loaded — review and save.";
    },

    cancelStarterHabits() {
      this.agentSettingsStarterArmed = false;
    },

    resetAgentSettings() {
      if (this.agentSettingsSaving) {
        return;
      }
      this.agentSettingsSaving = true;
      this.settingsMessage = "";
      this.settingsSignin = false;
      fetch("/api/admin/agent-settings", { method: "DELETE" })
        .then(async (response) => {
          if (!response.ok) {
            if (response.status === 401) {
              this.settingsSignin = true;
              this.settingsMessage = "Please sign in.";
              return;
            }
            this.settingsMessage = "Could not reset agent preferences.";
            return;
          }
          const body = await response.json();
          // The DELETE response is the post-reset defaults shape (#362) —
          // the textarea clears to the default state and the dirty flag
          // resets with it.
          this.agentSettingsForm = this.formFromAgentSettings(body);
          this.agentSettingsSaved = this.formFromAgentSettings(body);
          this.agentSettingsResetArmed = false;
          this.settingsMessage = "Preferences reset to defaults.";
        })
        .catch(() => {
          this.settingsMessage = "Could not reset agent preferences.";
        })
        .finally(() => {
          this.agentSettingsSaving = false;
        });
    },

    send() {
      this.cancelVoiceRecognition();
      const message = this.input.trim();
      if (!message || this.streaming) {
        return;
      }
      // Awaited reset guard (#560 AC3): while New chat is awaiting its
      // reset response, a send can never race the thread handoff.
      if (this.resetInFlight) {
        return;
      }
      // Quick-rate bar (#478 AC5): a sent message steps the bar out of the
      // way for the rest of the conversation — the coach owns the surface
      // now (it can still open the check-in from the prompt digest). A new
      // nudge payload (init / dismissal refetch / quick-rate response)
      // re-arms it via applyDebriefNudge().
      this.quickRateSuppressed = true;
      // A sent message also retires the anomaly affordance (review #485): it
      // was offered for the session being left behind, and the athlete is now
      // driving the conversation explicitly.
      this.quickRateDiscuss = false;
      // Receipt stamp (#279 AC2): client clock at push time — in-memory
      // only, never transmitted.
      this.messages.push(stampReceipt({ role: "user", content: message }));
      this.input = "";
      this.startStream(message);
    },

    briefingFlagStale() {
      // First-load-of-the-day flag (#262, R3): client-derived and NOT a
      // security boundary — a forged or absent flag only re-renders the
      // same read-only, server-derived card. UTC day granularity; storage
      // unavailability fails open (the card may re-render, harmlessly).
      try {
        const today = new Date().toISOString().slice(0, 10);
        return window.localStorage.getItem("coachBriefingDate") !== today;
      } catch (error) {
        return true;
      }
    },

    markBriefingShown() {
      // Marked at REQUEST time (#262): repeated sends on the first load
      // never re-request the briefing (the server derives statelessly and
      // the readiness read is TTL-cached — but one request per day is the
      // contract). A failed stream loses the day's briefing (accepted).
      try {
        const today = new Date().toISOString().slice(0, 10);
        window.localStorage.setItem("coachBriefingDate", today);
      } catch (error) {
        // Storage unavailable — the flag stays stale; the card is read-only.
      }
    },

    startStream(message) {
      // Browser voice dictation (#563 AC6): any stream start invalidates and
      // aborts recognition before the request is dispatched.
      this.cancelVoiceRecognition();
      // Stale-event hardening: every SSE handler below captures the epoch at
      // registration and bails unless it is still current. resetChat() aborts
      // the fetch mid-flight, but frames already buffered can still dispatch
      // afterwards — and a bare `this.streaming` check would even let them
      // through once a NEW stream is active again. The epoch half rejects
      // anything from an older stream; the `this.streaming` half rejects late
      // same-stream events after done/the catch handler ended it. One guard
      // idiom, applied consistently to every stream handler.
      // A new stream supersedes any previous soft-finish trailing window
      // (#559 AC3) before its epoch is bumped.
      this.cancelDeferredAbort();
      this.streamEpoch += 1;
      const epoch = this.streamEpoch;
      this.streaming = true;
      // AC4: the waiting phase (pulsing dots) is set synchronously — before
      // the fetch is even dispatched, hence before any SSE event arrives.
      this.phase = "waiting";
      this.statusText = "Connecting";
      // A new attempt clears the previous failure banner (AC3: retry by
      // sending again, no reload) and any sign-in action armed by it (#180).
      this.errorBanner = "";
      this.errorBannerSignin = false;
      this.thoughts = [];
      this.tools = [];
      // The weekly card follows the same replacement posture (#82): a new
      // stream clears the previous card; the agent's week_plan event (if
      // any) re-pins a fresh one.
      this.weekPlan = null;
      this.weekMessageIndex = -1;
      this.weekApproval = { state: "idle", message: "" };
      this.weekDayStatus = {};
      // The periodization card (#182) follows the same replacement posture:
      // a new stream clears the previous card; the agent's periodization_plan
      // event (if any) re-pins a fresh one.
      this.periodizationPlan = null;
      this.periodizationMessageIndex = -1;
      this.periodizationApproval = { state: "idle", message: "" };
      // The check-in card (#189) follows the same posture: a new stream
      // clears the previous card; the agent's rpe_request event (if any)
      // re-pins a fresh one.
      this.rpe = null;
      this.rpeMessageIndex = -1;
      this.rpeApproval = { state: "idle", message: "" };
      // The morning briefing card (#262) follows the same posture: a new
      // stream clears the previous card; the morning_briefing event (if
      // any) re-pins a fresh one.
      this.morningBriefing = null;
      this.morningBriefingMessageIndex = -1;
      // Quick-reply pills (#281, C-5d): a new send/stream start clears the
      // previous turn's pills explicitly — the done event of the new turn
      // (if any) re-pins a fresh set.
      this.suggestions = [];
      this.suggestionsMessageIndex = -1;

      // Morning briefing request (#262): the FIRST stream of the day
      // carries briefing=true; the flag is marked at request time so
      // repeated sends never re-request it.
      const requestBriefing = this.briefingFlagStale();
      if (requestBriefing) {
        this.markBriefingShown();
      }

      // The client no longer replays history (#380): the server owns the
      // memory window (#349/MADR-0025), so only the in-flight assistant
      // placeholder is pushed before the stream starts.
      this.messages.push({ role: "assistant", content: "" });
      const index = this.messages.length - 1;
      // Receipt stamp (#279 AC2): client clock at push time — in-memory
      // only, never transmitted.
      stampReceipt(this.messages[index]);

      const controller = new AbortController();
      this.controller = controller;
      const handlers = this.streamHandlers(index, epoch);
      // Arm the 90 s no-event watchdog before the fetch dispatches, so a
      // connection that never establishes is covered too (AC3).
      this.armWatchdog(epoch, index);

      // Server-issued thread handoff (#560 AC2): once the active thread id
      // is known it always rides the stream request; it is omitted only in
      // the initial unknown (null) case so the server resolves or opens the
      // athlete's active thread. The server stays fail-closed on unknown
      // (404) or archived (409) ids — the client never retries with a
      // different id.
      const payload = {
        message: message,
        briefing: requestBriefing,
      };
      if (this.threadId !== null) {
        payload.thread_id = this.threadId;
      }
      fetch("/api/agent/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal: controller.signal,
      })
        .then(async (response) => {
          if (!response.ok || !response.body) {
            // The status rides the error (#180): a 401 arms the banner's
            // sign-in action in the catch below.
            const failure = new Error("Stream unavailable (" + response.status + ")");
            failure.status = response.status;
            throw failure;
          }
          await this.consumeSse(response.body, handlers);
          this.finishStream();
        })
        .catch((error) => {
          if (error && error.name === "AbortError") {
            // Explicit swallow (#207 AC 1.5): an AbortError here ALWAYS
            // means the stream was ended on purpose, client-side —
            // resetChat() or the composer's Stop control (stopStreaming)
            // called finishStream(), which aborts this fetch only AFTER
            // the stream state is finalized (partial assistant message
            // kept, phase idled, watchdog cleared). The rejection is the
            // transport echo of that deliberate local abort: swallowing it
            // is the contract — no error banner, no state write.
            return;
          }
          if (epoch === this.streamEpoch) {
            if (this.streaming) {
              // Transport-error path (#84) — separate from the typed agent
              // error handler in streamHandlers: this one finishes the
              // stream, because no done event will follow a dead transport.
              // Surface the underlying transport error message when the
              // browser provides one (e.g. "Stream unavailable (500)" or
              // "Failed to fetch"), falling back to the generic "Connection
              // failed" string; the assistant bubble prefixes it with ⚠️ and
              // the banner keeps the failure visible after finishStream
              // clears the status line (AC5: no silent error path).
              this.phase = "error";
              this.statusText = error.message || "Connection failed";
              this.errorBanner =
                error.message || "Connection failed. You can send another message.";
              // 401 sign-in action (#180): an expired or missing session
              // surfaces a real /auth/login link next to the banner message
              // (defense-in-depth for the server-injected identity-bar
              // link). Any other failure keeps the action hidden. The
              // banner stays non-blocking (#84): the composer is untouched.
              this.errorBannerSignin = error.status === 401;
              if (!this.messages[index].content) {
                this.messages[index].content = "⚠️ " + this.statusText;
              }
            }
            this.finishStream();
          }
        });
    },

    async consumeSse(body, handlers) {
      // Minimal SSE frame parser over a fetch ReadableStream. sse-starlette
      // terminates lines with \r\n, so the pending buffer is normalised to
      // \n before frames (delimited by a blank line) are split off. A \r\n
      // split across chunk boundaries is handled because the whole pending
      // buffer is re-normalised on every read before any frame is
      // dispatched. Ping comment frames (": ping …") carry no event/data
      // lines and are skipped by dispatchSseFrame.
      const reader = body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      for (;;) {
        const { done, value } = await reader.read();
        if (done) {
          break;
        }
        buffer = (buffer + decoder.decode(value, { stream: true })).replace(/\r\n/g, "\n");
        let boundary = buffer.indexOf("\n\n");
        while (boundary !== -1) {
          this.dispatchSseFrame(buffer.slice(0, boundary), handlers);
          buffer = buffer.slice(boundary + 2);
          boundary = buffer.indexOf("\n\n");
        }
      }
      const tail = (buffer + decoder.decode()).replace(/\r\n/g, "\n").trim();
      if (tail) {
        this.dispatchSseFrame(tail, handlers);
      }
    },

    dispatchSseFrame(frame, handlers) {
      let type = "";
      let data = "";
      for (const line of frame.split("\n")) {
        if (line.startsWith("event:")) {
          type = line.slice("event:".length).trim();
        } else if (line.startsWith("data:")) {
          data += (data ? "\n" : "") + line.slice("data:".length).trim();
        }
      }
      if (type) {
        // Any typed event — known or not — proves the agent is alive:
        // restart the 90 s no-event watchdog (AC3). Ping comment frames
        // carry no event line and deliberately do NOT reset it, so a wedged
        // agent behind a live transport still trips the watchdog.
        this.resetWatchdog();
      }
      if (type && Object.prototype.hasOwnProperty.call(handlers, type)) {
        // Same payload shape as a native SSE event object, so parsePayload
        // and every handler stay transport-agnostic.
        handlers[type]({ data: data });
      }
    },

    streamHandlers(index, epoch) {
      return {
        status: (event) => {
          if (!this.streaming || epoch !== this.streamEpoch) {
            return; // stale event from an ended or superseded stream
          }
          const data = parsePayload(event);
          this.statusText = data.phase === "thinking" ? "Thinking" : (data.phase || "");
          if (data.phase === "thinking") {
            // A new agent iteration is thinking (e.g. after a tool round):
            // back to the waiting dots until the next token arrives (AC1).
            this.phase = "waiting";
          }
        },

        thought: (event) => {
          if (!this.streaming || epoch !== this.streamEpoch) {
            return; // stale event from an ended or superseded stream
          }
          const data = parsePayload(event);
          if (data.text) {
            this.thoughts.push(data.text);
          }
        },

        token: (event) => {
          if (!this.streaming || epoch !== this.streamEpoch) {
            return; // stale event from an ended or superseded stream
          }
          const data = parsePayload(event);
          if (data.text) {
            // First token ends the waiting dots (AC1: streaming is distinct).
            this.phase = "streaming";
            this.messages[index].content += data.text;
            this.scrollToBottom();
          }
        },

        tool_call: (event) => {
          if (!this.streaming || epoch !== this.streamEpoch) {
            return; // stale event from an ended or superseded stream
          }
          const data = parsePayload(event);
          this.phase = "tooling"; // AC1: MCP tools running
          // #199: the friendly static label — raw tool names never render.
          this.statusText = "Coach is checking your training data…";
          // In-flight tracking (#199): the call id joins the tracker; the
          // indicator clears when tool_result releases the last id. The
          // raw tool name is NOT stored — internal tool names never
          // surface (nLPD/#142 posture). Unidentifiable calls are not
          // tracked (they could never be released).
          if (data.id && !this.tools.includes(data.id)) {
            this.tools.push(data.id);
          }
        },

        tool_start: (event) => {
          if (!this.streaming || epoch !== this.streamEpoch) {
            return; // stale event from an ended or superseded stream
          }
          this.phase = "tooling"; // AC1: MCP tools running
          // #199: the friendly static label — raw tool names never render.
          this.statusText = "Coach is checking your training data…";
        },

        tool_result: (event) => {
          if (!this.streaming || epoch !== this.streamEpoch) {
            return; // stale event from an ended or superseded stream
          }
          const data = parsePayload(event);
          // Release the call (#199): the id leaves the tracker; when the
          // last in-flight call finishes, the indicator clears and the
          // phase returns to the waiting dots — the coach reasons over
          // the results next (AC1: no lingering tool chatter).
          this.tools = this.tools.filter((id) => id !== data.id);
          if (this.tools.length === 0) {
            this.phase = "waiting";
            this.statusText = "Thinking";
          } else {
            this.phase = "tooling"; // AC1: tool events keep the tooling sub-state
            this.statusText = "Coach is checking your training data…";
          }
        },

        week_plan: (event) => {
          if (!this.streaming || epoch !== this.streamEpoch) {
            return; // stale event from an ended or superseded stream
          }
          const data = parsePayload(event);
          // Weekly plan card (#168): the validated draft arrives as
          // data.draft; the card replaces any previous week card (#82
          // rule) and every day chip starts as "proposed".
          this.weekPlan = data.draft || null;
          this.weekMessageIndex = index;
          this.weekApproval = { state: "idle", message: "" };
          const statuses = {};
          (this.weekPlan && this.weekPlan.days ? this.weekPlan.days : []).forEach(
            (day) => {
              statuses[day.date] = "proposed";
            }
          );
          this.weekDayStatus = statuses;
          this.scrollToBottom();
        },

        periodization_plan: (event) => {
          if (!this.streaming || epoch !== this.streamEpoch) {
            return; // stale event from an ended or superseded stream
          }
          const data = parsePayload(event);
          // Periodization card (#182): the validated plan arrives as
          // data.plan with the coach's rationale alongside; the card
          // replaces any previous periodization card (#82 rule). BOTH are
          // consumed into state — storing only the plan would silently
          // drop the rationale line the card renders (PR #184 review).
          this.periodizationPlan = data.plan
            ? { plan: data.plan, rationale: data.rationale || "" }
            : null;
          this.periodizationMessageIndex = index;
          this.periodizationApproval = { state: "idle", message: "" };
          this.scrollToBottom();
        },

        rpe_request: (event) => {
          if (!this.streaming || epoch !== this.streamEpoch) {
            return; // stale event from an ended or superseded stream
          }
          const data = parsePayload(event);
          // Check-in card (#189): the coach opened the debrief for one
          // session; the card replaces any previous check-in card (#82
          // rule) and the stepper starts at the midpoint value. The
          // payload is session metadata only (key + title) — debrief
          // notes and RPE values never travel through the agent loop.
          this.rpe = data.checkin || null;
          this.rpeMessageIndex = index;
          this.rpeApproval = { state: "idle", message: "" };
          this.rpeValue = 5;
          this.rpeNotes = "";
          // Mirror consent (#190 AC3): strictly opt-in — every newly opened
          // check-in starts with the consent OFF.
          this.mirrorToIcu = false;
          this.scrollToBottom();
        },

        debrief_summary: (event) => {
          if (!this.streaming || epoch !== this.streamEpoch) {
            return; // stale event from an ended or superseded stream
          }
          const data = parsePayload(event);
          // Debrief summary card (#190): the server built the card from the
          // fetched ICU compliance data — the client only renders it
          // (structured x-text, #165). A new card replaces the previous
          // one (#82 rule).
          this.debriefSummary = data.summary || null;
          this.debriefSummaryMessageIndex = index;
          this.scrollToBottom();
        },

        morning_briefing: (event) => {
          if (!this.streaming || epoch !== this.streamEpoch) {
            return; // stale event from an ended or superseded stream
          }
          const data = parsePayload(event);
          // Morning briefing card (#262): the server derived the card
          // statelessly (readiness band + today's session + cues) — the
          // client only renders it (structured x-text, ADR-006 §9). A new
          // card replaces the previous one (#82 rule).
          this.morningBriefing = data.briefing || null;
          this.morningBriefingMessageIndex = index;
          this.scrollToBottom();
        },

        error: (event) => {
          if (!this.streaming || epoch !== this.streamEpoch) {
            return; // stale event from an ended or superseded stream
          }
          const data = parsePayload(event);
          // Typed agent error path (#84, AC2) — separate from the
          // transport-error catch in startStream. agent.py emits a typed
          // error FOLLOWED BY done on its OpenRouterError path, so this
          // handler must NOT end the stream: ending it here would flip the
          // compound guards and truncate the follow-up done. The done
          // handler ends the stream; the banner keeps the failure visible
          // after the status line is cleared (AC5).
          this.phase = "error";
          this.statusText = data.message || "Error";
          this.errorBanner =
            data.message || "The coach hit an error. You can send another message.";
          // A typed agent error is never a 401 (the middleware rejects those
          // before the stream exists) — keep the sign-in action off (#180).
          this.errorBannerSignin = false;
          if (!this.messages[index].content) {
            this.messages[index].content = "⚠️ " + this.statusText;
          }
        },

        warning: (event) => {
          // Persistence-degrade warning (#559, MADR-0025 C7): accepted while
          // this stream is live OR during its bounded post-done soft-finish
          // window (the server's trailing warning after done). Any other
          // stream — superseded, reset, deliberately aborted, or a newer
          // epoch — is rejected so a stale banner can never resurrect.
          const current = epoch === this.streamEpoch;
          const live = current && this.streaming;
          const trailing = current && this.softFinishEpoch === epoch;
          if (!live && !trailing) {
            return; // stale event from an ended, aborted or superseded stream
          }
          const data = parsePayload(event);
          // Static client string keyed by the fixed server code only: an
          // unknown or malformed code never renders server-provided text
          // (AC3/AC4 — no message, detail, content or key material).
          if (data.code !== CONVERSATION_PERSISTENCE_DEGRADED_CODE) {
            return;
          }
          // Non-blocking banner; the reply stream is never ended or altered.
          this.errorBanner = CONVERSATION_PERSISTENCE_DEGRADED_BANNER;
          this.errorBannerSignin = false;
        },

        done: (event) => {
          if (!this.streaming || epoch !== this.streamEpoch) {
            return; // stale event from an ended or superseded stream
          }
          const data = parsePayload(event);
          if (!this.messages[index].content && data.message) {
            this.messages[index].content = data.message;
          }
          // Quick-reply pills (#281, MADR-0011): the terminal done event may
          // carry the optional server-owned suggestions array. The shape
          // guard renders only from a valid payload — an absent or
          // suppressed field renders nothing (C-5d). The pills pin to this
          // message (#82 grammar); the state is volatile client memory only
          // (C-6) and is cleared when the next send/stream starts.
          this.suggestions = normalizeSuggestions(data.suggestions);
          this.suggestionsMessageIndex = this.suggestions.length > 0 ? index : -1;
          // Announce the completed FINAL message (AC3, #86): the full
          // text, once — never per token. Markdown-stripped (#149 AC2):
          // the status region speaks plain prose — raw markdown source
          // ("**bold**", list markers) reads as syntax noise. The visual
          // x-html path (renderMarkdown → marked + DOMPurify) is untouched.
          if (this.messages[index].content) {
            this.announce(stripMarkdown(this.messages[index].content));
          }
          // Soft finish (#559 AC2): release the composer now but keep this
          // stream's transport open for the bounded trailing-warning window
          // so a post-done persistence warning frame still renders.
          this.streamSoftFinished = true;
          this.finishStream();
        },
      };
    },

    armWatchdog(epoch, index) {
      // Arm (or re-arm) the 90 s no-event watchdog for this stream (AC3).
      // Defensive clear first: a new stream must never inherit a pending
      // timer from a superseded one.
      if (this.watchdog !== null) {
        clearTimeout(this.watchdog);
      }
      this.watchdogEpoch = epoch;
      this.watchdogIndex = index;
      this.watchdog = setTimeout(() => this.handleWatchdogTimeout(), WATCHDOG_TIMEOUT_MS);
    },

    resetWatchdog() {
      // Restart the watchdog on every received typed event (dispatchSseFrame).
      // A no-op once the stream ended — finishStream cleared the timer — so
      // late frames cannot resurrect it.
      if (this.watchdog !== null) {
        clearTimeout(this.watchdog);
        this.watchdog = setTimeout(() => this.handleWatchdogTimeout(), WATCHDOG_TIMEOUT_MS);
      }
    },

    clearWatchdog() {
      if (this.watchdog !== null) {
        clearTimeout(this.watchdog);
        this.watchdog = null;
      }
    },

    handleWatchdogTimeout() {
      this.watchdog = null;
      if (!this.streaming || this.watchdogEpoch !== this.streamEpoch) {
        return; // stale timer from an ended or superseded stream
      }
      // No agent event for 90 s (AC3): surface a visible, non-blocking
      // error and release the composer — the user can retry by sending
      // again, no reload. Banner text is static: no message content (nLPD).
      this.phase = "error";
      this.statusText = "Timed out";
      this.errorBanner =
        "The coach stopped responding (no updates for 90 s). You can send another message.";
      // A timeout is not a 401 — keep the sign-in action off (#180).
      this.errorBannerSignin = false;
      if (!this.messages[this.watchdogIndex].content) {
        this.messages[this.watchdogIndex].content = "⚠️ " + this.statusText;
      }
      this.finishStream();
    },

    cancelDeferredAbort() {
      // Invalidate any pending soft-finish window (#559 AC3): superseding,
      // reset, deliberate stop/abort, error, watchdog and EOF all end the
      // single epoch allowed to render a trailing warning.
      if (this.streamAbortTimer !== null) {
        clearTimeout(this.streamAbortTimer);
        this.streamAbortTimer = null;
      }
      if (this.deferredController) {
        this.deferredController.abort();
        this.deferredController = null;
      }
      this.softFinishEpoch = 0;
    },

    finishStream() {
      this.streaming = false;
      this.statusText = "";
      this.phase = "idle";
      // In-flight tool tracker (#199): a finished or failed stream can
      // never leave a lingering activity indicator behind.
      this.tools = [];
      this.clearWatchdog();
      this.cancelDeferredAbort();
      if (this.controller) {
        if (this.streamSoftFinished) {
          // Bounded soft finish (#559 AC2): done already released the
          // composer above; defer the transport abort briefly so a
          // same-stream trailing warning frame can still be consumed.
          const controller = this.controller;
          const epoch = this.streamEpoch;
          this.controller = null;
          this.deferredController = controller;
          this.softFinishEpoch = epoch;
          this.streamAbortTimer = setTimeout(() => {
            this.streamAbortTimer = null;
            this.deferredController = null;
            this.softFinishEpoch = 0;
            controller.abort();
          }, STREAM_TRAILING_WARNING_WINDOW_MS);
        } else {
          this.controller.abort();
          this.controller = null;
        }
      }
      this.streamSoftFinished = false;
      // Return focus to the composer (AC4, #86): disabling the textarea
      // on stream start drops focus to <body>; when the stream ends,
      // keyboard users get the composer back without re-tabbing. Focus
      // is never stolen from a deliberate target (e.g. a plan-card
      // button tabbed to while streaming). The $nextTick lets the reactive
      // disabled binding clear before focusing (#563 AC6).
      this.$nextTick(() => {
        const active = document.activeElement;
        if ((!active || active === document.body) && this.$refs.composer) {
          this.$refs.composer.focus();
        }
      });
    },

    async resetChat() {
      // "New chat" (#351 AC2; deterministic handoff #560 AC3-AC5): the
      // transcript is server-owned, so starting a fresh chat AWAITS the
      // reset that archives the active thread and returns a fresh
      // server-issued thread id — whenever restore is enabled, even with an
      // empty local transcript. Nothing clears before a successful response;
      // while the request is in flight resetInFlight disables New chat/send.
      // On failure the transcript, thread id and composer stay intact
      // behind the static value-free banner; the client never logs or falls
      // back to another thread.
      if (this.resetInFlight) {
        return;
      }
      // Browser voice dictation (#563 AC6): New chat clears listening/
      // stopping/error/notice state and invalidates recognition before change.
      this.cancelVoiceRecognition();
      this.voiceNoticeOpen = false;
      this.voiceError = "";
      this.finishStream();
      if (this.conversationRestoreEnabled) {
        this.resetInFlight = true;
        let body = null;
        try {
          body = await this.archiveConversation();
        } finally {
          this.resetInFlight = false;
        }
        if (!body) {
          return;
        }
        if (typeof body.thread_id !== "number") {
          this.errorBanner = ARCHIVE_FAILED_BANNER;
          this.errorBannerSignin = false;
          return;
        }
        this.threadId = body.thread_id;
      }
      this.messages = [];
      this.thoughts = [];
      this.tools = [];
      this.weekPlan = null;
      this.weekMessageIndex = -1;
      this.weekApproval = { state: "idle", message: "" };
      this.weekDayStatus = {};
      this.periodizationPlan = null;
      this.periodizationMessageIndex = -1;
      this.periodizationApproval = { state: "idle", message: "" };
      // Check-in card (#189): a chat reset clears the debrief state — the
      // quick-rate nudge is page-level state and survives (MADR-0010).
      this.rpe = null;
      this.rpeMessageIndex = -1;
      this.rpeApproval = { state: "idle", message: "" };
      this.rpeValue = 5;
      this.rpeNotes = "";
      // Quick-rate slices (#478): the bar's nudge survives a reset, the
      // in-flight chip guard and the anomaly affordance do not.
      this.quickRating = null;
      this.quickRateError = "";
      this.quickRateDiscuss = false;
      this.quickRateDiscussKey = "";
      this.quickRateDiscussTitle = "";
      this.quickRateSuppressed = false;
      // Debrief summary card + mirror consent (#190): a chat reset clears
      // both — the quick-rate nudge is page-level state and survives.
      this.debriefSummary = null;
      this.debriefSummaryMessageIndex = -1;
      this.mirrorToIcu = false;
      // Morning briefing card (#262): a chat reset clears the card; the
      // date flag is request-time state and is NOT reset (the briefing
      // was already requested today).
      this.morningBriefing = null;
      this.morningBriefingMessageIndex = -1;
      // Quick-reply pills (#281, C-5d/C-6): a chat reset clears the pill
      // state — volatile client memory only.
      this.suggestions = [];
      this.suggestionsMessageIndex = -1;
      this.input = "";
      this.errorBanner = "";
      this.errorBannerSignin = false;
      this.liveAnnouncement = "";
      this.phase = "idle";
      // Re-arm following (#85): the emptied log cannot fire a scroll event
      // (nothing left to scroll), so a fresh chat re-arms explicitly —
      // otherwise a follow paused on the old transcript would leak into
      // the new one (AC2).
      this.stickToBottom = true;
    },

    // ------------------------------------------------------------------
    // Conversation memory — rehydrate, archive, purge (#351, MADR-0025).
    // The transcript is server-owned: this client restores it on load,
    // archives it on "New chat" and erases it only through the explicit
    // confirm dialog. All three calls are session-scoped server-side; the
    // page opt-in only decides whether the UI participates at all (AC4).
    // ------------------------------------------------------------------

    restoreConversation() {
      // Rehydrate the active thread (AC1). Passive by contract: a failed or
      // forbidden read degrades to the empty state — no banner, no status
      // line, no console output (AC4, #142 posture).
      if (!this.conversationRestoreEnabled) {
        return;
      }
      // A live transcript (or an in-flight turn) is never clobbered by a
      // restore: there is exactly one transcript, and the client already has
      // one. The guard is repeated after the await below.
      if (this.streaming || this.messages.length > 0) {
        return;
      }
      fetch("/api/conversation", { cache: "no-store" })
        .then(async (response) => {
          if (!response.ok) {
            return;
          }
          const body = await response.json();
          // Re-check after the await: a turn typed while the restore was in
          // flight must never be reordered or duplicated (AC1).
          if (this.streaming || this.messages.length > 0) {
            return;
          }
          // Adopt the server-issued active thread id even when the restored
          // transcript is empty (#560 AC1): the id is the handoff token for
          // the next stream request.
          this.threadId = typeof body.thread_id === "number" ? body.thread_id : null;
          // The restored transcript IS the active transcript: follow it to
          // its end before the transcript watcher scrolls.
          this.stickToBottom = true;
          // Server order is seq order — never re-sorted client-side. The
          // restored rows carry no receipt stamp (receipts are client-side
          // only, nLPD), so no fabricated timestamps appear.
          this.messages = restoredMessages(body.messages);
        })
        .catch(() => {
          // Passive restore (AC4): leave the empty state untouched.
        });
    },

    archiveConversation() {
      // Archive the active thread behind "New chat" (AC2; awaited by
      // resetChat since #560). Body-less POST; resolves to the parsed reset
      // body on success or null on failure. A failure stays visible in the
      // static value-free banner and the caller preserves the current view
      // untouched (a reload rehydrates the surviving thread — no silent
      // loss and no console output).
      return fetch("/api/conversation/reset", {
        method: "POST",
        cache: "no-store",
      })
        .then((response) => {
          if (!response.ok) {
            this.errorBanner = ARCHIVE_FAILED_BANNER;
            this.errorBannerSignin = response.status === 401;
            return null;
          }
          return response.json();
        })
        .catch(() => {
          this.errorBanner = ARCHIVE_FAILED_BANNER;
          this.errorBannerSignin = false;
          return null;
        });
    },

    openClearMemory() {
      // Destructive confirm (AC3): opening moves focus to CANCEL — the safe
      // action is the default one. No request is made here.
      this.clearMemoryOpen = true;
      this.clearMemoryMessage = "";
      this.$nextTick(() => {
        const cancel = this.$refs.clearMemoryCancel;
        if (cancel) {
          cancel.focus();
        }
      });
    },

    cancelClearMemory() {
      // Cancel is a pure dismissal: nothing is transmitted, and focus
      // returns to the trigger that opened the dialog.
      if (!this.clearMemoryOpen) {
        return;
      }
      this.clearMemoryOpen = false;
      this.clearMemoryMessage = "";
      const trigger = this.$refs.clearMemoryTrigger;
      if (trigger) {
        trigger.focus();
      }
    },

    confirmClearMemory() {
      // The ONLY path to the destructive purge (AC3): the explicit confirm
      // flag is the server-required contract (MADR-0025 C4/C6) — a missing
      // or false flag answers a static 422.
      if (this.clearMemoryBusy) {
        return;
      }
      this.clearMemoryBusy = true;
      this.clearMemoryMessage = "";
      fetch("/api/conversation/purge", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirm: true }),
      })
        .then((response) => {
          if (!response.ok) {
            this.clearMemoryMessage =
              response.status === 401 ? "Please sign in." : PURGE_FAILED_MESSAGE;
            return;
          }
          this.clearMemoryOpen = false;
          // The purge deleted every thread and message server-side. Empty
          // the transcript first so the view reset archives nothing (no
          // second POST — there is nothing left to archive).
          this.messages = [];
          this.resetChat();
          this.settingsMessage = "Conversation memory cleared.";
          // The closed dialog cannot keep focus on a hidden button: return
          // it to the trigger, where the destructive flow started.
          const trigger = this.$refs.clearMemoryTrigger;
          if (trigger) {
            trigger.focus();
          }
        })
        .catch(() => {
          this.clearMemoryMessage = PURGE_FAILED_MESSAGE;
        })
        .finally(() => {
          this.clearMemoryBusy = false;
        });
    },

    trapConfirmFocus(event) {
      // Keyboard containment (#351 AC3): Tab cycles inside the alertdialog
      // only, mirroring the settings modal's trap. Hidden and disabled
      // controls are never Tab stops.
      const dialog = this.$refs.clearMemoryDialog;
      if (!dialog) {
        return;
      }
      const focusables = Array.from(
        dialog.querySelectorAll("button, input, select, textarea, a[href]")
      ).filter((el) => el.offsetParent !== null && !el.disabled);
      if (focusables.length === 0) {
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    },

    // ------------------------------------------------------------------
    // Weekly plan card (#168). The proposed 7-day microcycle is approved
    // as one POST (/api/week/approve) that writes one Intervals.icu event
    // per day — NOT atomic (#163): every day reports its own outcome, a
    // partial failure stays retryable via the failed-days subset, and the
    // card state mirrors the plan card's plain-string machine. Adjust
    // prefills the composer and NEVER auto-sends (PO Q8).
    // ------------------------------------------------------------------

    setDayStatus(date, status) {
      // Immutable update: reassign the map so Alpine's reactivity sees the
      // per-day chip change (word + color, never color alone — #165).
      this.weekDayStatus = Object.assign({}, this.weekDayStatus, { [date]: status });
    },

    weekDayStatusText(day) {
      // Chip word per state (#165): proposed → pushing… → approved ✓ /
      // write failed. Unknown days default to "proposed".
      return WEEK_DAY_STATUS_WORDS[this.weekDayStatus[day.date] || "proposed"];
    },

    weekDayChipClass(day) {
      // Chip color class per state — always rendered NEXT TO the word.
      return "day-chip--" + (this.weekDayStatus[day.date] || "proposed");
    },

    weekDayLabel(day) {
      // Compact day label, e.g. "Mon 06 Oct" (#165 wireframe). Built from
      // the ISO parts — no Date parsing, no timezone drift.
      const parts = day.date.split("-");
      const month = MONTH_LABELS[Number(parts[1]) - 1] || "";
      return (WEEK_DAY_LABELS[day.day_of_week] || "") + " " + parts[2] + " " + month;
    },

    weekDayFocus(day) {
      // Focus/zones cell: zones joined, falling back to the focus line.
      if (day.rest_day) {
        return "—";
      }
      const zones = (day.zones || []).join("–");
      return zones || day.focus || "—";
    },

    weekDayIntensityText(day) {
      // Per-day intensity badge (#235 AC4): "Rest" for rest days, "Hard"
      // when the day's delivered zones include Z4 or harder, "Easy"
      // otherwise. Pure function of the delivered week_plan payload — no
      // new I/O (AC2). The word carries the meaning; the color class
      // returned by weekDayIntensityClass() only reinforces it (#165:
      // never color alone).
      if (day.rest_day) {
        return "Rest";
      }
      const hard = (day.zones || []).some((zone) => /^Z[4-9]$/i.test(zone));
      return hard ? "Hard" : "Easy";
    },

    weekDayIntensityClass(day) {
      // Chip color class per intensity — always rendered NEXT TO the word,
      // derived from the same text the chip renders (never color alone).
      return "zone-chip--" + this.weekDayIntensityText(day).toLowerCase();
    },

    get weekSummaryLine() {
      // Week summary (#165): "520 TSS · 2 hard · 4 easy · 1 rest". The
      // rest count is derived from the day slots (the ground truth).
      if (!this.weekPlan) {
        return "";
      }
      const rest = this.weekPlan.days.filter((day) => day.rest_day).length;
      return (
        this.weekPlan.total_tss +
        " TSS · " +
        this.weekPlan.hard_days +
        " hard · " +
        this.weekPlan.easy_days +
        " easy · " +
        rest +
        " rest"
      );
    },

    approveWeek(dates) {
      // Approve All (dates = null) or retry the failed-days subset. Target
      // days flip to "pushing" synchronously — before the fetch — and a
      // failed request returns them to "proposed" so no day is ever stuck.
      if (!this.weekPlan || this.weekApproval.state === "submitting") {
        return;
      }
      const targetDays = this.weekPlan.days.filter(
        (day) => !dates || dates.indexOf(day.date) !== -1
      );
      if (targetDays.length === 0) {
        return;
      }
      targetDays.forEach((day) => this.setDayStatus(day.date, "pushing"));
      this.weekApproval = {
        state: "submitting",
        message: dates ? "Retrying failed days…" : "Pushing weekly plan…",
      };

      fetch("/api/week/approve", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ week: this.weekPlan, dates: dates || null }),
      })
        .then(async (response) => {
          const body = await response.json().catch(() => ({}));
          if (!response.ok) {
            throw new Error(body.detail || "Approval failed");
          }
          let failed = 0;
          body.results.forEach((result) => {
            this.setDayStatus(result.date, result.success ? "approved" : "failed");
            if (!result.success) {
              failed += 1;
            }
          });
          if (failed === 0) {
            this.weekApproval = {
              state: "approved",
              message: "Weekly plan approved and pushed.",
            };
          } else {
            this.weekApproval = {
              state: "partially_failed",
              message:
                failed + " of " + body.results.length + " days failed to write. Retry the failed days.",
            };
          }
        })
        .catch((error) => {
          targetDays.forEach((day) => {
            if (this.weekDayStatus[day.date] === "pushing") {
              this.setDayStatus(day.date, "proposed");
            }
          });
          this.weekApproval = { state: "error", message: error.message };
        });
    },

    retryFailedDays() {
      // Retry affordance (#163): post ONLY the failed dates subset —
      // succeeded days are never re-written (no duplicate calendar events).
      if (!this.weekPlan) {
        return;
      }
      const failedDates = this.weekPlan.days
        .map((day) => day.date)
        .filter((date) => this.weekDayStatus[date] === "failed");
      this.approveWeek(failedDates);
    },

    adjustDay(day) {
      // Per-day Adjust (PO Q8): prefill-and-focus — NEVER auto-send. The
      // agent's next turn emits a fresh week_plan that replaces the card
      // (#82 rule), keeping one approval contract. Dictation is invalidated
      // before the input write (#563 AC6).
      this.cancelVoiceRecognition();
      this.input = "Adjust " + (WEEK_DAY_FULL_NAMES[day.day_of_week] || "that") + "'s session: ";
      this.$nextTick(() => this.$refs.composer.focus());
    },

    rejectWeek() {
      // Dismiss the weekly card and clear every week state slice.
      this.weekPlan = null;
      this.weekMessageIndex = -1;
      this.weekApproval = { state: "idle", message: "" };
      this.weekDayStatus = {};
    },

    // ------------------------------------------------------------------
    // Periodization card (#182). The coach-proposed season phase plan is
    // approved as one POST (/api/periodization/approve) — the server
    // re-validates the plan and persists it through the #167 repository
    // (coverage-validated). The explicit approval is the human-in-the-loop
    // gate (#87 C7): no phase persistence without the athlete's consent.
    // Reject dismisses the card without persisting.
    // ------------------------------------------------------------------

    approvePeriodization() {
      if (!this.periodizationPlan || this.periodizationApproval.state === "submitting") {
        return;
      }
      this.periodizationApproval = { state: "submitting", message: "Saving phases…" };

      fetch("/api/periodization/approve", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ plan: this.periodizationPlan.plan }),
      })
        .then(async (response) => {
          if (!response.ok) {
            // 401 (#181 AC2): an expired or missing session is a sign-in
            // problem, not a plan problem — never "try again".
            if (response.status === 401) {
              this.periodizationApproval = {
                state: "error",
                message: "Please sign in.",
              };
              return;
            }
            // 422 (#181 AC1): the owner-safe structured reason body
            // {code, message} renders for known codes (the live coverage
            // case); unknown/missing codes fall back to the generic text
            // (fail-safe). The generic detail body is never read and no
            // error text is echoed (nLPD #142 posture for everything else).
            const body = await response.json().catch(() => ({}));
            this.periodizationApproval = {
              state: "error",
              message: settingsReasonMessage(body, "Could not save the phase plan. Try again."),
            };
            return;
          }
          this.periodizationApproval = {
            state: "approved",
            message: "Periodization approved.",
          };
        })
        .catch(() => {
          // Transport failure: the same generic message — no server detail
          // and no error text echoed (nLPD #142 posture).
          this.periodizationApproval = {
            state: "error",
            message: "Could not save the phase plan. Try again.",
          };
        });
    },

    rejectPeriodization() {
      // Dismiss the card and clear the periodization state (#82 AC2): the
      // pin goes with it, and nothing is persisted.
      this.periodizationPlan = null;
      this.periodizationMessageIndex = -1;
      this.periodizationApproval = { state: "idle", message: "" };
    },

    // ------------------------------------------------------------------
    // Debrief capture (#189). The coach's rpe_request event opens the
    // session check-in card; LOG CHECK-IN posts {plan_session_key, rpe,
    // notes} to POST /api/debrief — the server encrypts the notes (C2)
    // and persists per athlete. The card collapses to the one-line
    // summary carried by the role="status" note; Skip dismisses without
    // persisting. The quick-rate bar (#478) is fetched once at init and
    // stays passive: chips save through the non-LLM fast endpoint, × and
    // Skipped persist the S2 dismissal flags, and the anomaly affordance
    // only prefills the composer (never auto-send).
    // ------------------------------------------------------------------

    stepRpe(delta) {
      // Stepper (#165): two real buttons clamping the value into 1..10 —
      // no range input, no drag, keyboard-operable by construction.
      if (!this.rpe || this.rpeApproval.state === "submitted") {
        return;
      }
      this.rpeValue = Math.min(10, Math.max(1, this.rpeValue + delta));
    },

    logRpe() {
      if (
        !this.rpe ||
        this.rpeApproval.state === "submitting" ||
        this.rpeApproval.state === "submitted"
      ) {
        return;
      }
      this.rpeApproval = { state: "submitting", message: "Saving check-in…" };

      fetch("/api/debrief", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          plan_session_key: this.rpe.plan_session_key,
          rpe: this.rpeValue,
          notes: this.rpeNotes.trim() === "" ? null : this.rpeNotes,
          mirror_to_icu: this.mirrorToIcu === true,
        }),
      })
        .then(async (response) => {
          if (!response.ok) {
            // 401 (#180): an expired or missing session is a sign-in
            // problem, not a check-in problem — never "try again".
            if (response.status === 401) {
              this.rpeApproval = { state: "error", message: "Please sign in." };
              return;
            }
            // 503 (#189 AC2): the fixed encryption vocabulary renders for
            // the known code; unknown codes and other failures keep the
            // generic text. No error text is echoed (nLPD #142 posture).
            const body = await response.json().catch(() => ({}));
            this.rpeApproval = {
              state: "error",
              message: debriefReasonMessage(body, "Could not save the check-in. Try again."),
            };
            return;
          }
          // Collapsed summary (#165 §4.2): the card's editing controls
          // hide and the role="status" note carries the one-line
          // confirmation — metadata only, the notes are never echoed.
          // The ICU mirror outcome (#190 AC3) rides the same note: a
          // successful mirror appends its confirmation, a failed mirror
          // appends the server's fixed soft warning — the debrief stays
          // saved either way (the message leads with the saved line).
          const body = await response.json().catch(() => ({}));
          let note = "Logged: RPE " + this.rpeValue + " · " + this.rpe.plan_session_key;
          // Weekly adherence (#234 AC3): the save response carries the
          // debriefed session's ISO-week metric (counts + percentage, C3) —
          // rendered on this same card's collapsed summary, no new fetch.
          if (body.week_adherence) {
            note +=
              " · Week adherence " +
              body.week_adherence.adherence_pct +
              "% (" +
              body.week_adherence.completed_count +
              "/" +
              body.week_adherence.planned_count +
              ")";
          }
          if (body.mirror && body.mirror.status === "mirrored") {
            note += " · Mirrored to Intervals.icu.";
          } else if (body.mirror && body.mirror.status === "failed") {
            note += " · " + body.mirror.message;
          }
          this.rpeApproval = {
            state: "submitted",
            message: note,
          };
        })
        .catch(() => {
          // Transport failure: the same generic message — no server detail
          // and no error text echoed (nLPD #142 posture).
          this.rpeApproval = {
            state: "error",
            message: "Could not save the check-in. Try again.",
          };
        });
    },

    skipRpe() {
      // Dismiss the check-in card and clear every debrief slice: nothing
      // is persisted (the session stays pending for a later greeting).
      this.rpe = null;
      this.rpeMessageIndex = -1;
      this.rpeApproval = { state: "idle", message: "" };
      this.rpeValue = 5;
      this.rpeNotes = "";
      this.mirrorToIcu = false;
    },

    severityWord(severity) {
      // Severity chip word (#190, #165): static vocabulary for the
      // server-assigned token — word + tokenized color, never color alone.
      return DEBRIEF_SEVERITY_WORDS[severity] || severity;
    },

    loadPendingDebriefs() {
      // Quick-rate bar loader (#189 AC3, MADR-0010; bounded payload #476,
      // compact bar #478): fetched once at init. The payload carries at most
      // ONE nudge (primary_nudge) plus a remainder count — a silent revert to
      // the retired unbounded `body.pending` array would render ZERO nudges.
      // Passive by contract — a 401 (not signed in yet), a server failure or
      // a transport error all degrade to no bar, never to an error surface
      // (MADR-0010: degrade to silence).
      fetch("/api/debrief/pending")
        .then(async (response) => {
          if (!response.ok) {
            return;
          }
          const body = await response.json();
          this.applyDebriefNudge(body);
        })
        .catch(() => {
          // Passive reminder: silence is the failure mode.
        });
    },

    applyDebriefNudge(body) {
      // Bounded payload → bar state (#476 AC4, #478 AC3): one nudge plus the
      // remainder count. An absent/malformed body clears the bar. A fresh
      // payload also re-arms the bar after a send stepped it aside (AC5).
      this.quickRateNudge = body && body.primary_nudge ? body.primary_nudge : null;
      this.quickRateRemaining = body && body.remaining_count ? body.remaining_count : 0;
      this.quickRating = null;
      this.quickRateError = "";
      this.quickRateSuppressed = false;
      // The textarea is DISABLED while streaming, which can skip the blur
      // event (review #485): recompute the focus flag from the DOM whenever
      // a payload arrives, so the bar can never be hidden by a stale true.
      const composer = this.$refs.composer;
      this.composerFocused = !!(composer && document.activeElement === composer);
    },

    relativeDayLabel(key) {
      // Memory anchor (#478 AC2): whole-day distance from the client's
      // calendar day — "Yesterday" is the common case, older sessions name
      // the count. Pure formatting of the server-owned key; no clock is
      // persisted and nothing is transmitted.
      if (!key) {
        return "";
      }
      const then = new Date(key + "T00:00:00");
      if (Number.isNaN(then.getTime())) {
        return "";
      }
      const now = new Date();
      const dayMs = 86400000;
      const todayUtc = Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
      const thenUtc = Date.UTC(then.getFullYear(), then.getMonth(), then.getDate());
      const days = Math.round((todayUtc - thenUtc) / dayMs);
      if (days === 1) {
        return "Yesterday";
      }
      if (days > 1) {
        return days + " days ago";
      }
      return "Today";
    },

    quickRate(rating) {
      // One-click save (#478 AC3): the dedicated fast endpoint bypasses the
      // LLM entirely (no agent, no hub). The in-flight guard blocks double
      // submits; the response carries the next bounded payload, so the bar
      // advances to the next eligible nudge — or disappears — in this single
      // round trip. A failure restores the chips and stays passive (no error
      // banner: MADR-0010 degrade-to-silence).
      if (!this.quickRateNudge || this.quickRating !== null) {
        return;
      }
      const key = this.quickRateNudge.plan_session_key;
      const title = this.quickRateNudge.session_title;
      this.quickRating = rating;
      fetch("/api/debrief/quick-rate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ plan_session_key: key, rating: rating }),
      })
        .then(async (response) => {
          if (!response.ok) {
            this.quickRating = null;
            this.quickRateError = "Could not save the rating. Try again.";
            return;
          }
          const body = await response.json();
          this.applyDebriefNudge(body.next_nudge);
          if (body.discuss_with_coach) {
            // Anomaly affordance (#478 AC4): offered AFTER the save, never a
            // chat turn on a normal rating.
            this.quickRateDiscussKey = key;
            this.quickRateDiscussTitle = title;
            this.quickRateDiscuss = true;
          }
        })
        .catch(() => {
          this.quickRating = null;
          this.quickRateError = "Could not save the rating. Try again.";
        });
    },

    dismissQuickRateDiscuss() {
      // Review #485: the anomaly affordance is dismissible — clearing it
      // persists nothing and never starts a turn.
      this.quickRateDiscuss = false;
      this.quickRateDiscussKey = "";
      this.quickRateDiscussTitle = "";
    },

    discussWithCoach() {
      // Single-click, non-blocking (#478 AC4): prefill-and-focus the
      // composer — NEVER auto-send (the athlete owns the turn). Dismissing
      // the affordance persists nothing. Dictation is invalidated before
      // the input write (#563 AC6).
      if (!this.quickRateDiscussKey) {
        return;
      }
      this.cancelVoiceRecognition();
      this.input =
        "Let's talk about " +
        this.quickRateDiscussTitle +
        " on " +
        this.quickRateDiscussKey +
        " — it felt harder than the plan prescribed. How should I adjust? ";
      this.quickRateDiscuss = false;
      this.quickRateDiscussKey = "";
      this.quickRateDiscussTitle = "";
      this.$nextTick(() => this.$refs.composer.focus());
    },

    skipQuickRate() {
      // Skipped (#478 AC2): the same persisted dismissal as the × (S2
      // endpoint) — the session never resurfaces and the bar advances to the
      // next eligible nudge on the refetch.
      if (!this.quickRateNudge) {
        return;
      }
      this.dismissPendingDebrief(this.quickRateNudge.plan_session_key);
    },

    dismissPendingDebrief(key) {
      // Persisted dismissal (#477 AC1/AC2): the × (and Skipped) hides the
      // bar optimistically and posts the key to the lightweight, non-LLM
      // dismissal endpoint — the dismissal then survives reloads and later
      // logins. The bar then refetches its bounded payload so it advances to
      // the next eligible nudge, or disappears (#478 AC3). A failed write
      // keeps the passive posture (MADR-0010: degrade to silence, never an
      // error banner); the reminder may reappear on the next page load.
      if (this.quickRateNudge && this.quickRateNudge.plan_session_key === key) {
        this.quickRateNudge = null;
        this.quickRateRemaining = 0;
      }
      fetch("/api/debrief/nudge/dismiss", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ plan_session_key: key }),
      })
        .then(() => this.loadPendingDebriefs())
        .catch(() => {
          // Passive reminder: silence is the failure mode.
        });
    },

    skipAllNudges() {
      // `+N older` (#478 AC2 overflow): the bounded payload carries no list
      // to expand, so this control clears the whole backlog through S2's bulk
      // dismissal endpoint (metadata-only flags — no debrief row, no LLM).
      this.quickRateNudge = null;
      this.quickRateRemaining = 0;
      fetch("/api/debrief/nudge/dismiss-all", {
        method: "POST",
      }).catch(() => {
        // Passive reminder: silence is the failure mode.
      });
    },

  };
}

if (typeof document !== "undefined") {
  document.addEventListener("alpine:init", () => {
    if (window.Alpine) {
      window.Alpine.data("coachApp", coachApp);
    }
  });
  window.coachApp = coachApp;
}
