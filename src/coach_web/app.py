"""FastAPI application factory for Coach Web."""

import asyncio
import hashlib
import html
import logging
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Literal

import uvicorn
from cryptography.fernet import Fernet, InvalidToken
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sse_starlette import EventSourceResponse, ServerSentEvent
from starlette.datastructures import MutableHeaders
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from coach_web.agent import (
    DEFAULT_SYSTEM_PROMPT,
    AgentEvent,
    CoachAgent,
    apply_temporal_anchor,
    assemble_system_prompt,
    create_agent,
    sanitize_untrusted_text,
)
from coach_web.agent_settings import (
    AGENT_ORIENTATION_MAX_CHARS,
    STANDING_PREFERENCES_MAX_CHARS,
    AgentSettings,
    AgentSettingsSaveRequest,
    delete_agent_settings,
    get_agent_settings,
    save_agent_settings,
)
from coach_web.analysis import WeekAdherenceMetric
from coach_web.auth.middleware import (
    PROBE_EXEMPT_PATHS,
    SESSION_COOKIE,
    AuthMiddleware,
    CanonicalHostMiddleware,
    validate_auth_config,
)
from coach_web.auth.router import router as auth_router
from coach_web.auth.tokens import TokenError, verify_session_token
from coach_web.briefing import (
    BRIEFING_DERIVE_TIMEOUT_SECONDS,
    MorningBriefingCard,
    derive_morning_briefing,
)
from coach_web.config import Settings, get_settings, validate_mcp_auth_config
from coach_web.conversation import (
    ConversationThreadRow,
    archive_thread,
    create_thread,
    get_active_thread,
    list_last_messages,
)
from coach_web.conversation_api import (
    DEGRADE_WARNING_CODE,
    DEGRADE_WARNING_MESSAGE,
    REHYDRATE_MESSAGE_LIMIT,
    ConversationMessageOut,
    ConversationPurgeRequest,
    ConversationPurgeResponse,
    ConversationResetResponse,
    ConversationResponse,
    SessionFactory,
    TurnPersistence,
    log_persistence_degrade,
    open_turn_thread,
    purge_athlete_conversations,
    record_assistant_turn,
    record_user_turn,
)
from coach_web.conversation_context import (
    build_cross_thread_brief,
    build_turn_memory_block,
    produce_thread_summary,
    refresh_thread_summary_if_due,
)
from coach_web.db import build_db_engine, build_session_factory
from coach_web.debrief import (
    DEFAULT_ATHLETE_ID,
    QUICK_RATE_RPE,
    DebriefMirrorOutcome,
    DebriefNudgeDismissRequest,
    DebriefNudgeDismissResponse,
    DebriefQuickRateRequest,
    DebriefQuickRateResponse,
    DebriefSaveRequest,
    DebriefSaveResponse,
    PendingDebriefResponse,
    athlete_id_from_email,
    build_debrief_cipher,
    build_divergence_digest,
    decrypt_rpe,
    dismiss_debrief_nudges,
    divergence_digest_text,
    filter_fresh_pending,
    find_prescribed_zone,
    is_significant_divergence,
    list_debrief_rpes,
    list_pending_debriefs,
    parse_plan_day_rows,
    pending_debrief_digest,
    save_debrief,
    select_debrief_nudge_payload,
    upsert_week_adherence,
)
from coach_web.errors import (
    MIRROR_REASON_MESSAGES,
    EncryptionUnavailableError,
    MirrorReason,
    SettingsReason,
    SettingsValidationError,
    encryption_reason_payload,
    settings_reason_from_errors,
    settings_reason_payload,
)
from coach_web.maintenance import (
    ConversationRetentionCoordinator,
    StartupDurabilityError,
)
from coach_web.mcp_hub import MCPClientHub, MCPHubError
from coach_web.microcycle import (
    DayWriteResult,
    PlanDraftRow,
    WeekApprovalRequest,
    WeekApprovalResponse,
    adjusted_future_days,
    approved_week_digest,
    build_week_markdown,
    list_drafts_by_week,
    moved_session_origins,
    past_days_render_identically,
    transition_draft_status,
    upsert_week_draft,
    week_bounds,
    write_week_days,
)
from coach_web.mirror import mirror_debrief_to_icu
from coach_web.models import AgentStreamRequest
from coach_web.objectives import (
    ObjectiveProfile,
    ObjectiveProfileResponse,
    get_active_objective_row,
    get_objective_profile,
    objectives_digest,
    save_objective_profile,
)
from coach_web.periodization import (
    PeriodizationApprovalRequest,
    PeriodizationPhase,
    PeriodizationPlanResponse,
    list_phases,
    replace_phases,
    resolve_phase_status,
    validate_plan_coverage,
)
from coach_web.session_context import (
    SessionMetricsLedger,
    SessionMetricsTurnContext,
    build_session_metrics_block,
    has_fresh_data_signal,
)
from coach_web.snapshot import SnapshotCoordinator
from coach_web.suggestions import TurnOutcome

logger = logging.getLogger("coach_web")

STATIC_DIR = Path(__file__).parent / "static"
SERVICE_NAME = "coach-web"
PACKAGE_NAME = "coach-web"
FALLBACK_VERSION = "0.0.0"

GENERIC_VALIDATION_DETAIL = "Invalid request payload"
"""Static 422 detail — validation errors stay server-side (nLPD, #142).

Chat/model-facing surfaces keep this strict posture UNCHANGED (#181 AC3);
the owner-facing settings paths answer with the structured reason body.
"""

SETTINGS_REASON_PATHS = frozenset(
    {"/api/objectives", "/api/periodization/approve", "/api/admin/agent-settings"}
)
"""The owner-facing settings endpoints whose 422s carry the reason body (#181).

The #142 threat model is the LLM/prompt-injection surface — not the
authenticated owner's own settings form, where the requester IS the data
owner and a validation reason is not sensitive data. Only these paths get
the structured ``{code, message}`` body; every other 422 (agent stream, plan
approval, week approval) keeps the generic detail verbatim. #362 adds the
admin agent-settings CRUD (MADR-0026).
"""

GENERIC_PERSISTENCE_DETAIL = "Service temporarily unavailable"
"""Static 503 detail for persistence outages — no internals echoed (nLPD)."""

PURGE_DURABLE_STORAGE_DETAIL = (
    "Conversation purge could not be committed to durable storage; retry shortly."
)
"""Static 503 detail for a purge the durable store did not confirm (C5).

MADR-0032 C5: the owner purge must overwrite the live encrypted snapshot
before answering 200. The body stays value-free (no bucket, object, status
or content — nLPD) and deterministic for the UI.
"""

WEEK_ADJUSTMENT_PAST_DAYS_DETAIL = "Week adjustment rejected: past days are immutable"
"""Static 422 detail for an adjustment touching a past day (#225 C2, AC3).

Past-day immutability is a security property: the body stays value-free
(no dates, no titles, no draft content) per the GENERIC_VALIDATION_DETAIL
precedent.
"""

WEEK_ADJUSTMENT_AVAILABILITY_DETAIL = "Week adjustment rejected: weekly availability exceeded"
"""Static 422 detail for an adjustment over the availability budget (#225 C2, D2)."""

WEEK_ADJUSTMENT_EMPTY_WRITE_SET_DETAIL = "Week adjustment rejected: no future days to adjust"
"""Static 422 detail for an adjustment whose write set is empty (#225 C2, D3.4)."""

WEEK_ADJUSTMENT_PHASE_BOUNDARY_DETAIL = (
    "Week adjustment rejected: session moved across a phase boundary"
)
"""Static 422 detail for an adjustment moving a session out of the approved
week's phase (#233 AC1). Value-free like the other adjustment bodies."""

WEEK_ADJUSTMENT_PEAK_DATE_DETAIL = (
    "Week adjustment rejected: session scheduled after the objective peak date"
)
"""Static 422 detail for an adjustment placing a session past the active
objective's target date (#233 AC2). Value-free like the other bodies."""


def _safe_validation_errors(errors: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Project validation errors to their value-free fields (#352 AC1).

    Pydantic v2 error dicts embed the offending ``input`` (and sometimes
    ``ctx`` carrying the validator's exception instance), and custom validator
    messages can interpolate the input (``models.validate_iso_date`` does), so
    ``msg`` is dropped too. Only ``loc`` and ``type`` are safe to log: the
    request path and the error count ride the log message itself, keeping the
    diagnostic value (which field, which rule) without the value (nLPD, epic
    #346 C3 — journald is not an approved store for health-adjacent content).
    """
    return [{"loc": error.get("loc"), "type": error.get("type")} for error in errors]


_AVATAR_SLOT = (
    "<!-- #319 avatar-slot: swapped for the profile avatar by the / route"
    " when it renders an authenticated session (auth enabled). -->"
)
"""Inert marker comment in index.html's identity bar (the injection anchor).

The raw static file keeps the comment, so /static/index.html and
auth-disabled lanes stay byte-identical to the pre-#319 page.
"""

_CONVERSATION_RESTORE_OFF = 'data-conversation-restore="false"'
"""Root-element attribute default: the page issues NO rehydrate call (#351).

The static file is the no-memory default, so auth-disabled lanes and the
public landing page never call ``GET /api/conversation`` (AC4): there is no
session to scope a transcript to, and an unauthenticated call would only
earn a 401. The attribute is a UI opt-in, never a security boundary — every
``/api/*`` route stays session-scoped server-side.
"""

_CONVERSATION_RESTORE_ON = 'data-conversation-restore="true"'
"""Authenticated-session substitution for the root attribute (#351 AC1)."""

NO_STORE_CACHE_CONTROL = "no-store"
"""``Cache-Control`` value for the identity-sensitive ``/`` renders (#412 AC1).

``/`` branches on the session cookie (landing vs. console), so its body is
session-variant. Without ``Cache-Control`` the ``ETag``/``Last-Modified`` that
``FileResponse`` emits make the response heuristically cacheable (RFC 9111
§4.2): the browser reused the cached unauthenticated landing shell after a
successful login (forensics comment 7075893715 on #406). ``no-store`` forbids
storing either render path — the ETag headers stay untouched (no other header
change). Static assets are cache-safe and keep their current behavior (AC3).
"""


def _no_store(response: Response) -> Response:
    """Stamp a session-variant ``/`` render as non-cacheable (#412 AC1)."""
    response.headers["Cache-Control"] = NO_STORE_CACHE_CONTROL
    return response


LEGAL_CACHE_CONTROL = "public, max-age=300"
"""Short public caching for the value-free legal pages (#457 AC4).

The bodies are static and identical for every visitor, exactly like the
public landing container's headers (MADR-0031 C5): no cookie, no session
variant, no data.
"""


def _legal_page(filename: str) -> Response:
    """Serve one static legal document with the pinned public cache header."""
    response = FileResponse(STATIC_DIR / filename)
    response.headers["Cache-Control"] = LEGAL_CACHE_CONTROL
    return response


def _notify_snapshot_dirty(request: Request) -> None:
    """Schedule the debounced durable checkpoint after a committed write (C5).

    One call site per committed mutation family (turns, reset, debriefs,
    nudge dismissals, objectives, phases, week drafts, settings). With the
    snapshot bucket unset the coordinator is disabled and this is a no-op —
    local lanes are byte-for-byte unchanged (AC4). Never raises: a scheduling
    failure must not fail the request (the durable store is a checkpoint,
    MADR-0025 C7).
    """
    coordinator = getattr(request.app.state, "snapshot_coordinator", None)
    if coordinator is not None:
        coordinator.mark_dirty()


def _avatar_html(claims: dict[str, Any]) -> str:
    """Build the identity-bar avatar markup from session claims (#319, #323).

    The verified session carries the owner's Google profile claims: a
    ``picture`` renders as a no-referrer ``<img>``; its absence degrades to
    a deterministic initial-letter avatar from the email local-part; a
    missing ``name`` degrades the native ``title`` tooltip to the email
    address. Every interpolated value is HTML-escaped (Swiss nLPD: no user
    data is ever rendered as raw HTML) and nothing is logged.

    #323 extends the substitution into a minimal Alpine dropdown: the
    avatar (#319 markup contract preserved verbatim) is the toggle of a
    hidden menu whose single item submits ``POST /auth/logout`` through a
    native form — POST-only stays binding (logout-CSRF,
    :mod:`coach_web.auth.router`). Click-outside and Escape close the menu;
    the toggle carries ``aria-haspopup``/``aria-expanded``. Unauthenticated
    and auth-disabled lanes never reach this function and stay byte-identical.
    """
    email = str(claims["email"])
    name = claims.get("name")
    picture = claims.get("picture")
    label = html.escape(str(name) if name else email, quote=True)
    if picture:
        avatar = (
            f'<img class="avatar" src="{html.escape(str(picture), quote=True)}"'
            f' referrerpolicy="no-referrer" alt="{label}" title="{label}">'
        )
    else:
        initial = html.escape(email.split("@", 1)[0][:1].upper())
        avatar = f'<span class="avatar avatar--fallback" title="{label}">{initial}</span>'
    return f"""<div
              class="avatar-menu"
              x-data="{{ open: false }}"
              @click.outside="open = false"
              @keydown.escape="open = false"
            >
              <button
                class="avatar-menu__toggle"
                type="button"
                aria-haspopup="menu"
                :aria-expanded="open ? 'true' : 'false'"
                @click="open = !open"
              >{avatar}</button>
              <div
                class="avatar-menu__panel"
                role="menu"
                x-show="open"
                x-cloak
              >
                <form method="post" action="/auth/logout">
                  <button type="submit" role="menuitem" class="avatar-menu__item">Sign out</button>
                </form>
              </div>
            </div>"""


def _verified_session_claims(request: Request, settings: Settings) -> dict[str, Any] | None:
    """Return the verified session claims, or None when absent/invalid (#180, #319).

    Verification reuses the auth session logic (HS256
    :func:`coach_web.auth.tokens.verify_session_token` — the same check the
    whitelist middleware applies). Fail-safe by contract: ANY error reading
    or verifying the cookie (missing cookie, bad signature, expiry, malformed
    header) resolves to None, so the public landing page renders the
    unauthenticated variant instead of ever raising.
    """
    try:
        token = request.cookies.get(SESSION_COOKIE)
        if not token:
            return None
        return verify_session_token(token, settings.AUTH_SESSION_SECRET)
    except Exception:  # noqa: BLE001 - fail-safe: the landing page must never 500
        return None


def _athlete_id_for_session(settings: Settings, session_cookie: str | None) -> int:
    """Resolve the debrief athlete id from the request context (#189 AC4).

    Auth-disabled lanes (dev/qa) map to the single local athlete. Auth-enabled
    requests derive the id from the verified session email — the middleware
    has already admitted the request, so the defensive branches below are a
    fail-safe against a crash, never an access-control decision: an
    unverifiable cookie degrades to the default athlete instead of raising.
    """
    if not settings.AUTH_ENABLED:
        return DEFAULT_ATHLETE_ID
    if not session_cookie:
        return DEFAULT_ATHLETE_ID
    try:
        claims = verify_session_token(session_cookie, settings.AUTH_SESSION_SECRET)
    except TokenError:
        return DEFAULT_ATHLETE_ID
    return athlete_id_from_email(claims.get("email"))


def _normalize_untrusted_text_for_save(
    text: str | None, *, max_chars: int, label: str
) -> str | None:
    """Sanitize then validate one free-text settings field for persistence.

    MADR-0026 C2 / MADR-0032 C8 save call site: the seam sanitizer
    (:func:`coach_web.agent.sanitize_untrusted_text` — one generalised
    sanitizer, no forks) is IMPORTED and reused — its result is what gets
    stored, never a forked transform. Validation then runs on the SANITIZED
    result (validate-after-sanitize, #361 review binding): the sanitizer caps
    BEFORE zero-width defusion, so a payload that fits the cap raw can
    sanitize PAST it (a defused role token inserts a character) — storing
    that would trip the ``agent_settings`` CHECK and surface as a 500, so the
    cap check answers 422 instead (via :class:`SettingsValidationError`, the
    typed reason the endpoint maps to the owner-safe body). The submission
    itself is also capped (AC2): an oversize payload is rejected field-only
    rather than silently clamped, so the echoed text never surprises the
    owner.

    An empty sanitized text (unset preference) normalizes to ``None``,
    matching the seam model's unset shape and the GET defaults body.
    """
    sanitized = sanitize_untrusted_text(text, max_chars=max_chars)
    if len(sanitized) > max_chars:
        raise SettingsValidationError(
            SettingsReason.INVALID_VALUES,
            f"Sanitized {label} exceeds the agent_settings cap ({max_chars} characters)",
        )
    if text is not None and len(text) > max_chars:
        raise SettingsValidationError(
            SettingsReason.INVALID_VALUES,
            f"{label.capitalize()} exceeds the agent_settings cap ({max_chars} characters)",
        )
    return sanitized if sanitized.strip() else None


def _normalize_orientation_for_save(text: str | None) -> str | None:
    """Sanitize then validate the owner orientation for persistence (#362)."""
    return _normalize_untrusted_text_for_save(
        text, max_chars=AGENT_ORIENTATION_MAX_CHARS, label="orientation"
    )


def _normalize_standing_preferences_for_save(text: str | None) -> str | None:
    """Sanitize then validate the standing preferences for persistence (#419).

    Same save-time contract as the orientation (C8 second call site): the
    seam sanitizer with the 1000-character cap, validate-after-sanitize, and
    blank/whitespace-only normalizes to ``None``. An over-cap submission is
    rejected field-only — the value is never echoed (MADR-0026 / C8).
    """
    return _normalize_untrusted_text_for_save(
        text, max_chars=STANDING_PREFERENCES_MAX_CHARS, label="standing preferences"
    )


def _journal_agent_settings_change(
    *,
    athlete_id: int,
    action: Literal["save", "reset"],
    orientation: str | None,
    standing_preferences: str | None,
    environment_preference: str | None,
    updated_at: str,
) -> None:
    """Emit the agent-settings audit-journal line — metadata only (MADR-0026 C3).

    One line per successful mutation (``save``/``reset``): athlete, action,
    the environment enum, orientation/standing length and sha256 prefix
    (≤8 hex) and updated_at. Neither free-text CONTENT ever reaches journald
    (#354 log-hygiene posture, nLPD, MADR-0032 C8): integrity is provable
    from the length + hash alone.
    """
    stored = orientation or ""
    standing = standing_preferences or ""
    digest = hashlib.sha256(stored.encode("utf-8")).hexdigest()[:8]
    standing_digest = hashlib.sha256(standing.encode("utf-8")).hexdigest()[:8]
    logger.info(
        "Agent settings %s: athlete=%d environment_preference=%s length=%d sha256=%s "
        "standing_length=%d standing_sha256=%s updated_at=%s",
        action,
        athlete_id,
        environment_preference or "unset",
        len(stored),
        digest,
        len(standing),
        standing_digest,
        updated_at,
    )


async def _default_debrief_mirror(
    settings: Settings,
    *,
    plan_session_key: str,
    rpe: int,
    notes: str | None,
) -> DebriefMirrorOutcome:
    """Mirror one saved debrief to Intervals.icu through the real hub (#190 AC3).

    Thin adapter over :func:`coach_web.mirror.mirror_debrief_to_icu` matching
    the ``app.state.debrief_mirror`` hook signature, so tests can inject a
    fake (ZERO network) while production routes through the MCP hub. The
    resolved activity id is deliberately dropped: linking the debrief row to
    its ICU mirror is not required by any #190 AC (KIS/YAGNI) — the outcome
    alone rides the response.
    """
    outcome, _activity_id = await mirror_debrief_to_icu(
        MCPClientHub.from_settings,
        settings,
        plan_session_key=plan_session_key,
        rpe=rpe,
        notes=notes,
    )
    return outcome


def _covering_phase(phases: list[PeriodizationPhase], day: str) -> PeriodizationPhase | None:
    """The phase whose date range covers ``day``, or None when uncovered.

    ISO date strings compare lexicographically, so the range check works
    directly on the phase model's string dates (#233 AC1).
    """
    return next((phase for phase in phases if phase.start_date <= day <= phase.end_date), None)


# Minimal v0.7 Content-Security-Policy (STRIDE #87 sign-off, conditions
# C2/C5 — shipped as middleware in #84). 'unsafe-eval' is required by the
# vendored Alpine standard build (it compiles x- expressions via AsyncFunction
# at runtime) and is contained: script-src has no 'unsafe-inline', so injected
# inline scripts are blocked, and DOMPurify strips every Alpine directive
# (#81). The Alpine CSP build remains a future hardening item.
CSP_POLICY = (
    "default-src 'self'; script-src 'self' 'unsafe-eval'; style-src 'self'; "
    "img-src 'self' data: https://*.googleusercontent.com; font-src 'self'; "
    "connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; "
    "form-action 'self'"
)


class ContentSecurityPolicyMiddleware:
    """Stamp every response with the minimal v0.7 CSP header (#84, C2/C5).

    Pure ASGI middleware (no ``BaseHTTPMiddleware``) so the header is applied
    to every response — pages, static assets, API/SSE routes and
    middleware-generated error responses alike — without buffering or
    otherwise touching the SSE stream. Registered by :class:`CoachWebApp`
    around the ENTIRE ASGI stack (#148), so the 500 that Starlette's
    ``ServerErrorMiddleware`` renders for an unhandled exception is stamped
    too.
    """

    def __init__(self, app: ASGIApp, policy: str = CSP_POLICY) -> None:
        self.app = app
        self.policy = policy

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_with_csp(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Content-Security-Policy"] = self.policy
            await send(message)

        await self.app(scope, receive, send_with_csp)


class CoachWebApp(FastAPI):
    """FastAPI app with the CSP stamp outside the entire Starlette stack (#148).

    Starlette always builds ``ServerErrorMiddleware`` as the outermost layer
    of its middleware stack, so a middleware registered via ``add_middleware``
    runs inside it and cannot stamp the response ``ServerErrorMiddleware``
    renders for an unhandled exception — the bare 500 shipped without the CSP
    header (#127 review advisory). Overriding the ASGI entrypoint wraps the
    fully built stack with :class:`ContentSecurityPolicyMiddleware`, so every
    response — 200, SSE stream, 401/403, TrustedHost 400 and the
    unhandled-exception 500 — carries the exact #87 policy from a single
    stamping point, and the pure-ASGI send wrapper keeps the SSE stream
    unbuffered.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._csp_wrapped: ASGIApp = ContentSecurityPolicyMiddleware(super().__call__)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._csp_wrapped(scope, receive, send)


VERSION_ENV_OVERRIDE = "COACH_WEB_VERSION"
"""Build-time version override (#198): the single source of truth for images.

CI derives the value from the git ref — the release tag with the leading
``v`` stripped for release builds, ``<lane>-<short-sha>`` for dev/qa lane
builds — and passes it as the ``COACH_WEB_VERSION`` Docker build-arg, which
the Dockerfile bakes into the runtime environment. No manual ``pyproject``
bump ever participates, so the reported version can never drift from the
built ref again.
"""


def resolve_version() -> str:
    """Resolve the reported version: build override, metadata, honest fallback.

    Resolution order (#198):
    1. the ``COACH_WEB_VERSION`` env override (set at image build time),
    2. the installed distribution metadata (local/editable installs),
    3. ``0.0.0`` — the honest "unknown" sentinel for bare source checkouts.
    """
    override = os.environ.get(VERSION_ENV_OVERRIDE, "")
    if override:
        return override
    try:
        return version(PACKAGE_NAME)
    except PackageNotFoundError:
        return FALLBACK_VERSION


class HealthResponse(BaseModel):
    """Healthcheck payload returned by ``/health`` and ``/healthz``."""

    status: str
    service: str
    version: str
    uptime_seconds: float


HEALTH_PROBE_PATHS = PROBE_EXEMPT_PATHS
"""Exact paths exempt from trusted-host validation (#316, probe-only).

The Cloud Run startup HTTP probe sends a Host header outside TRUSTED_HOSTS
(e.g. the platform-internal 169.254.169.126) and was rejected with 400 on
every startup attempt. Exact-match only — no prefixes, no normalization —
so traversal variants (``/healthz/../api/x``) never bypass the allowlist;
every other route stays fail-closed.
"""


class ProbeExemptTrustedHostMiddleware(TrustedHostMiddleware):
    """TrustedHostMiddleware exempting the exact health-probe paths (#316).

    Host validation stays fail-closed on every other route (DNS-rebinding
    mitigation, #112); ``/health`` and ``/healthz`` answer regardless of the
    Host header so the Cloud Run startup probe can observe readiness.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Exempt exact health paths from the allowlist; delegate the rest."""
        if scope["type"] == "http" and scope["path"] in HEALTH_PROBE_PATHS:
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manage application startup and shutdown.

    Startup is fail-closed for the durability chain (#571 AC1/AC2): the
    durable snapshot coordinator (MADR-0032, #417) starts before traffic —
    with ``COACH_SNAPSHOT_BUCKET`` configured and no valid boot state it
    refuses readiness (the entrypoint's ``boot-restore`` is the primary gate;
    this is the in-process enforcement). The initial conversation retention
    sweep (#548) and every publication it requires must complete before the
    first yield, so readiness never precedes the initial durability attempt.
    Any initial startup/sweep/republish failure aborts with the fixed
    sanitized :class:`StartupDurabilityError` (no raw data, no cause/context)
    and creates no periodic retention task.

    The cleanup boundary begins before snapshot startup and covers retention
    startup and the first yield. Cleanup independently attempts every
    initialized resource — retention stop, snapshot stop and engine dispose —
    even after individual/multiple failures; cleanup failures are logged
    class-only and never replace the primary startup/body error. With no
    primary error, every step runs before the first cleanup error surfaces.
    On shutdown both tasks are stopped BEFORE the engine is disposed — the
    coordinator flushes any still-pending write (Cloud Run delivers SIGTERM
    here; MADR-0032 R3, #449).
    """
    settings: Settings = app.state.settings
    app.state.started_at = time.monotonic()
    logger.info(
        "Starting %s v%s on %s:%s",
        SERVICE_NAME,
        app.version,
        settings.APP_HOST,
        settings.APP_PORT,
    )
    coordinator: SnapshotCoordinator | None = getattr(app.state, "snapshot_coordinator", None)
    retention: ConversationRetentionCoordinator | None = getattr(
        app.state, "retention_coordinator", None
    )
    primary_error: BaseException | None = None
    first_cleanup_error: BaseException | None = None
    try:
        if coordinator is None:
            coordinator = SnapshotCoordinator(settings)
            app.state.snapshot_coordinator = coordinator
        if retention is None:
            retention = ConversationRetentionCoordinator(settings, snapshot_coordinator=coordinator)
            app.state.retention_coordinator = retention
        startup_failure_name: str | None = None
        try:
            await coordinator.start()
        except Exception as exc:  # noqa: BLE001 - startup boundary, class-only log
            startup_failure_name = type(exc).__name__
            logger.error("event=startup_failed stage=snapshot error=%s", startup_failure_name)
        if startup_failure_name is None:
            try:
                await retention.start()
            except StartupDurabilityError:
                # The retention coordinator already logged the original class name.
                startup_failure_name = "retention_already_logged"
            except Exception as exc:  # noqa: BLE001 - startup boundary, class-only log
                startup_failure_name = type(exc).__name__
                logger.error("event=startup_failed stage=retention error=%s", startup_failure_name)
        if startup_failure_name is not None:
            # Raised OUTSIDE any except block: __cause__/__context__ stay None.
            raise StartupDurabilityError()
        yield
    except BaseException as exc:  # noqa: BLE001 - primary error captured for cleanup
        primary_error = exc
    finally:
        logger.info("Stopping %s", SERVICE_NAME)
        cleanup_steps: list[tuple[str, Callable[[], Awaitable[object]]]] = []
        if retention is not None:
            cleanup_steps.append(("retention", retention.stop))
        if coordinator is not None:
            cleanup_steps.append(("snapshot", coordinator.stop))
        cleanup_steps.append(("engine", app.state.db_engine.dispose))
        for stage, cleanup in cleanup_steps:
            try:
                await cleanup()
            except BaseException as exc:  # noqa: BLE001 - every step must be attempted
                logger.error("event=cleanup_failed stage=%s error=%s", stage, type(exc).__name__)
                if first_cleanup_error is None:
                    first_cleanup_error = exc
    if primary_error is not None:
        raise primary_error
    if first_cleanup_error is not None:
        raise first_cleanup_error


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the Coach Web FastAPI application."""
    resolved = settings or get_settings()

    # Fail closed: refuse to boot with auth enabled but incomplete credentials.
    if resolved.AUTH_ENABLED:
        validate_auth_config(resolved)

    # Fail closed: an MCP channel declared authenticated must carry its token
    # (MADR-0034 F1 C3, #467). Checked here — before the startup probe can ever
    # pass — so an enabled-but-empty Cloud Run secret payload kills the revision
    # instead of silently serving the sidecar unauthenticated.
    validate_mcp_auth_config(resolved)

    application = CoachWebApp(
        title="Coach Web",
        version=resolve_version(),
        lifespan=lifespan,
    )
    application.state.settings = resolved
    application.state.started_at = time.monotonic()
    application.state.agent_factory = create_agent
    application.state.hub_factory = MCPClientHub.from_settings
    application.state.debrief_mirror = _default_debrief_mirror
    # Intra-session metrics (MADR-0025 Am. 0002, #434): strictly in-process RAM
    # (MADR-0008 C5) — zero table, file or GCS write. Keys are
    # (athlete_id, thread_id); reset/purge evict through the API hooks below.
    application.state.session_metrics_ledger = SessionMetricsLedger(
        ttl_seconds=resolved.SESSION_METRICS_TTL_SECONDS,
        lru_max_threads=resolved.SESSION_METRICS_LRU_MAX_THREADS,
        max_entry_chars=resolved.SESSION_METRICS_MAX_ENTRY_CHARS,
    )

    # Persistence (MADR-008, #166): one async engine per app instance over the
    # configured SQLite file. Engine construction is lazy — no filesystem
    # access happens until a connection is opened — and the lifespan disposes
    # the pool on shutdown.
    db_engine = build_db_engine(resolved.COACH_DB_PATH)
    application.state.db_engine = db_engine
    application.state.db_session_factory = build_session_factory(db_engine)

    application.add_middleware(
        CORSMiddleware,
        allow_origins=resolved.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    if resolved.AUTH_ENABLED:
        # Auth middleware is added last => outermost: the whitelist boundary
        # is enforced before any route, mount or CORS logic runs.
        application.include_router(auth_router)
        application.add_middleware(AuthMiddleware)

    # Canonical entry (#406, architect ruling part 2): Cloud Run serves the
    # app under two URL families while the OIDC state cookie is host-scoped
    # (#339 class). Any non-canonical entry is 302-redirected to the same path
    # on the AUTH_REDIRECT_URI origin BEFORE auth runs, so a login can only
    # start on the host that receives the callback. Added after AuthMiddleware
    # => inside it (no 401 before the redirect) and before the host allowlist
    # => inside it (a bad Host still 400s; no open redirector). Fail-safe:
    # unset/invalid AUTH_REDIRECT_URI or AUTH_ENABLED=false => no redirect.
    application.add_middleware(CanonicalHostMiddleware)

    # Host allowlist (DNS-rebinding mitigation, #112): a malicious page that
    # resolves a hostname to 127.0.0.1 must not reach the loopback service
    # same-origin. Added last => outermost, so a bad Host is rejected before
    # auth/CORS. Critical while dev/qa run AUTH_ENABLED=false. The exact
    # health paths are exempt so the Cloud Run startup probe (non-public
    # Host) observes readiness (#316); all other routes stay fail-closed.
    application.add_middleware(
        ProbeExemptTrustedHostMiddleware,
        allowed_hosts=resolved.TRUSTED_HOSTS,
        www_redirect=False,
    )

    # Content-Security-Policy (STRIDE #87 conditions C2/C5, #84; #148): the
    # minimal v0.7 policy is stamped by the CoachWebApp ASGI wrapper, which
    # sits OUTSIDE the entire Starlette stack — so every response, including
    # the TrustedHost 400, the auth 401/403 and the ServerErrorMiddleware 500,
    # carries the header from a single stamping point.
    application.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @application.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """Reject malformed payloads with a static 422 body (nLPD, #142 + #181).

        FastAPI's default validation handler echoes the rejected input back to
        the client; the nLPD posture keeps validation detail server-side only —
        the log carries a value-free projection of each error (``loc``/``type``
        and the count, #352 — never ``input``/``ctx``/``msg``) and the
        response carries a static string. On the owner-facing settings paths
        (#181) the body is instead the structured reason ``{code, message}``:
        the reason is threaded through the validators as a typed exception
        attribute (never string-matched)
        and unattributed errors map to the ``invalid_values`` catch-all, so
        the body shape stays consistent for the UI contract.
        """
        errors = exc.errors()
        safe_errors = _safe_validation_errors(errors)
        logger.warning(
            "Rejected malformed request on %s: %d validation error(s): %s",
            request.url.path,
            len(safe_errors),
            safe_errors,
        )
        if request.url.path in SETTINGS_REASON_PATHS:
            reason = settings_reason_from_errors(errors)
            return JSONResponse(status_code=422, content=settings_reason_payload(reason))
        return JSONResponse(status_code=422, content={"detail": GENERIC_VALIDATION_DETAIL})

    @application.get("/", include_in_schema=False)
    async def index(request: Request) -> Response:
        """Serve the public landing page or the console with identity chrome.

        ``/`` is public (AC4 #65) and renders three ways (#398): with auth
        enabled and no valid session, the static landing page
        (``static/landing.html``) pitches the product with a single Sign in
        CTA to /auth/login — no console markup, no JavaScript, no external
        requests; with a valid session, the console gains the owner's Google
        profile avatar built from the session's name/picture claims (#319 —
        deterministic fallbacks, never a broken image) AND opts into the
        server-owned conversation rehydrate (#351:
        ``data-conversation-restore="true"`` — only a session-scoped page may
        restore a transcript); AUTH_ENABLED=false lanes (dev/qa) get the
        static file byte-for-byte, i.e. the no-restore default. Fail-safe:
        any cookie or validation error resolves to the landing variant — the
        page can never 500. No auto-redirect: the public-landing posture is
        preserved (rejected-by-default option 3, #180).

        Every session-variant render (landing and console) is stamped
        ``Cache-Control: no-store`` (#412): the body depends on the session
        cookie, so no cache may store it — a heuristic-freshness hit served
        the landing shell after a successful login.
        """
        settings: Settings = request.app.state.settings
        if not settings.AUTH_ENABLED:
            return FileResponse(STATIC_DIR / "index.html")
        claims = _verified_session_claims(request, settings)
        if claims is None:
            return _no_store(FileResponse(STATIC_DIR / "landing.html"))
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        if _AVATAR_SLOT in html:
            # The authenticated variant owns both substitutions: the #319
            # avatar and the #351 rehydrate opt-in. A static bundle without
            # the avatar anchor keeps the static file — and therefore the
            # no-restore default (fail-safe).
            return _no_store(
                Response(
                    content=html.replace(_AVATAR_SLOT, _avatar_html(claims)).replace(
                        _CONVERSATION_RESTORE_OFF, _CONVERSATION_RESTORE_ON
                    ),
                    media_type="text/html",
                )
            )
        return _no_store(FileResponse(STATIC_DIR / "index.html"))

    @application.get("/disclaimer", include_in_schema=False)
    async def disclaimer() -> Response:
        """Serve the public Disclaimer page (#457 AC3/AC4).

        A pure static document, identical for every visitor: public by design
        (``PUBLIC_PATHS``) and short publicly cacheable — ``Cache-Control:
        public, max-age=300`` matches the landing container's pinned header.
        """
        return _legal_page("disclaimer.html")

    @application.get("/privacy", include_in_schema=False)
    async def privacy() -> Response:
        """Serve the public Privacy Policy page (#457 AC3/AC4)."""
        return _legal_page("privacy.html")

    @application.get("/health", response_model=HealthResponse, tags=["ops"])
    @application.get("/healthz", response_model=HealthResponse, include_in_schema=False)
    async def health(request: Request) -> HealthResponse:
        """Report service liveness and uptime."""
        started_at: float = getattr(request.app.state, "started_at", time.monotonic())
        return HealthResponse(
            status="healthy",
            service=SERVICE_NAME,
            version=request.app.version,
            uptime_seconds=round(time.monotonic() - started_at, 3),
        )

    @application.post("/api/agent/stream", tags=["agent"])
    async def agent_stream(
        request: Request,
        payload: AgentStreamRequest,
    ) -> EventSourceResponse:
        """Stream the coach agent's reasoning, tool calls and plan over SSE.

        The conversation is SERVER-OWNED (MADR-0025, #349): the request
        body carries the current ``message`` plus the optional server-issued
        ``thread_id`` — the legacy client-owned ``history`` replay is
        retired (deleted and never read, cached clients tolerated via
        ``extra="ignore"``). The server resolves or opens the athlete's
        active thread (unknown/non-owned → 404 fail-closed, archived →
        409), assembles the turn's fenced conversation-memory block from
        the thread's stored messages and rolling summary (#350 — through
        :func:`coach_web.agent.assemble_system_prompt`, the MADR-0026-pinned
        slot), persists the user message BEFORE streaming, and persists the
        assistant message exactly once on the clean ``done`` marker — the
        finalization write after the event loop, never a partial, never on
        a disconnect (the turn did not complete). Persistence failures
        never abort the stream (C7): they degrade to stateless chat with a
        redacted ``warning`` frame (static code + text, no content, no key
        material). Message content travels in the POST body — never in the
        URL or query string (#79). Native ``fetch``/ReadableStream clients
        consume the typed events emitted by
        :meth:`coach_web.agent.CoachAgent.run`.
        """
        settings: Settings = request.app.state.settings
        factory = getattr(request.app.state, "agent_factory", create_agent)
        agent: CoachAgent = factory(settings)

        # Objectives digest (AC3, #166; phase extension #167): the coach
        # system prompt gains a compact, token-budgeted digest of the
        # persisted athlete objectives when they exist, plus the calendar-
        # computed periodization state (current phase, target countdown,
        # load hint) when phases exist. Absent objectives — or a persistence
        # layer that is momentarily unreadable, or a stored row tampered into
        # a Pydantic-invalid shape (raw SQL bypasses the CHECK constraints) —
        # degrade to no digest, so the chat never depends on the database's
        # health (graceful empty state). Both reads share one boundary: any
        # failure yields no digest at all.
        #
        # Pending-debrief digest (MADR-0010 greeting hook, #189 AC3): the
        # prompt also gains the athlete's pending debriefs (completed plan
        # sessions without a debrief row — metadata only: date + title) so
        # the coach opens the debrief flow with the request_rpe tool. The
        # same failure boundary applies: an unreadable store yields no
        # pending digest and never breaks the turn.
        #
        # Approved-week digest (D4, #225): when the CURRENT ISO week already
        # has an approved draft, the prompt gains its compact metadata
        # digest (week id, title, per-day date/title/TSS/rest marker) so a
        # mid-week adjustment request can be grounded in what is already on
        # the calendar (past days are locked server-side). Since #233 (AC4)
        # the digest also carries the guardrail facts (current phase window,
        # peak/target date — metadata only) so adjustment proposals are
        # shaped within the season structure. The identical failure
        # boundary applies: an unreadable store yields no digest at all and
        # never breaks the turn.
        #
        # Divergence digest (#236 AC1): when the current week has an
        # approved draft, the prompt also gains the plan-vs-reality
        # divergence facts — missed sessions (planned slots so far without
        # a debrief row) and flagged-exertion sessions (the debrief RPE
        # mapped to a severity band server-side; only the band label is
        # emitted — the numeric RPE and the notes never leave the
        # database). Read-only context (MADR-0010 pull model): the digest
        # proposes nothing itself. Same failure boundary: an unreadable
        # store yields no digest and never breaks the turn.
        #
        # Temporal anchor (#220): the model is never told today's date by any
        # digest, so it infers the date from tool payloads and can anchor on
        # the wrong time of year. The anchor is applied to the base prompt
        # UNCONDITIONALLY — before the digest boundary below — so a
        # persistence failure (no digest at all) still leaves the coach with
        # the correct date on every turn. The clock is resolved ONCE here
        # (N3, PR #173) — the same request-scoped boundary the digests use —
        # and passed down; the agent never reads the clock itself.
        today = date.today()
        # Duck-typed agents (test stubs) may not carry the attribute; the
        # default prompt is the base every real agent is built with.
        base_prompt = getattr(agent, "system_prompt", DEFAULT_SYSTEM_PROMPT)
        core_prompt = apply_temporal_anchor(base_prompt, today)
        iso_year, iso_week, _ = today.isocalendar()
        current_week_start, _ = week_bounds(f"{iso_year}-W{iso_week:02d}")
        athlete_id = _athlete_id_for_session(settings, request.cookies.get(SESSION_COOKIE))
        # Conversation persistence boundary (MADR-0025 C7, #349): thread
        # resolution and the user-message write happen HERE, before the
        # stream exists. Any infra failure degrades to stateless chat —
        # the turn streams with a redacted warning frame instead of
        # failing; the request-validation outcomes (unknown/non-owned →
        # 404, archived → 409) are NOT infra failures and fail closed
        # before any stream. The lane cipher joins this boundary: a
        # missing/invalid key degrades exactly like an unreadable store.
        session_factory: SessionFactory = request.app.state.db_session_factory
        cipher: Fernet | None = None
        try:
            cipher = build_debrief_cipher(settings)
        except EncryptionUnavailableError as exc:
            log_persistence_degrade(exc)
        turn_thread: ConversationThreadRow | None = None
        memory_block: str | None = None
        cross_thread_brief: str | None = None
        if cipher is not None:
            turn_outcome = await open_turn_thread(
                session_factory,
                athlete_id=athlete_id,
                thread_id=payload.thread_id,
            )
            turn_thread = turn_outcome.thread
            if turn_thread is not None:
                # Server-owned memory assembly (MADR-0025, #350): the turn's
                # memory block is built from the thread's stored messages +
                # rolling summary BEFORE the user turn is recorded, so the
                # window replays the PRIOR context and the current message
                # enters only as the live user turn. The read is
                # degrade-wrapped (C7): a failure yields no memory block and
                # the turn streams with the no-memory prompt.
                memory_block = await build_turn_memory_block(
                    session_factory,
                    athlete_id=athlete_id,
                    thread=turn_thread,
                    cipher=cipher,
                    bound=settings.MEMORY_CONTEXT_MAX_CHARS,
                )
                # Cross-thread longitudinal brief (MADR-0032 §2 / C7, #418):
                # the SEPARATE fenced historical block — prior threads'
                # summaries, recent debriefs and open actions, active thread
                # excluded. Same degrade posture: a failure yields no brief
                # (the reply is the product) and the store failure logs the
                # exception class name only (zero content, C3).
                cross_thread_brief = await build_cross_thread_brief(
                    session_factory,
                    athlete_id=athlete_id,
                    thread_id=turn_thread.id,
                    cipher=cipher,
                    today=today,
                    freshness_hours=settings.DEBRIEF_NUDGE_FRESHNESS_HOURS,
                )
                user_write = await record_user_turn(
                    session_factory,
                    athlete_id=athlete_id,
                    thread=turn_thread,
                    cipher=cipher,
                    content=payload.message,
                )
                if user_write.persisted:
                    # Committed transcript write => schedule the durable
                    # checkpoint (MADR-0032 C5; no-op on local lanes).
                    _notify_snapshot_dirty(request)
            else:
                user_write = TurnPersistence(persisted=False, degraded=True)
        else:
            user_write = TurnPersistence(persisted=False, degraded=True)
        conversation_degraded = user_write.degraded or (cipher is None)
        approved_week_row: PlanDraftRow | None = None
        debrief_rpes: dict[str, int] = {}
        store_ok = True
        try:
            async with request.app.state.db_session_factory() as session:
                profile = await get_objective_profile(session)
                objective_row = await get_active_objective_row(session)
                phases = (
                    await list_phases(session, objective_row.id)
                    if objective_row is not None
                    else []
                )
                pending_debriefs = await list_pending_debriefs(
                    session,
                    athlete_id=athlete_id,
                    today=today,
                )
                # Freshness window (#478, S1-routed deferral): the digest and
                # the inline nudge share ONE filter. Before #478 the digest
                # consumed the unfiltered derivation, so a months-old unrated
                # session could still open the request_rpe flow from the chat
                # prompt while the inline bar (correctly) stayed silent. A
                # stale session now leaves BOTH surfaces: it stays unrated,
                # and the adherence/divergence digests keep counting it as
                # missed (no data is destroyed — only the prompt is bounded).
                pending_debriefs = filter_fresh_pending(
                    pending_debriefs,
                    today=today,
                    freshness_hours=settings.DEBRIEF_NUDGE_FRESHNESS_HOURS,
                )
                # The divergence digest's executed side (#236, #243): key →
                # RPE, decrypted SERVER-SIDE from the stored Fernet tokens —
                # the notes_encrypted column is never selected (C-S2-2). A
                # missing/invalid key degrades to no digest like any other
                # unreadable store (the turn must survive); #259 R5 joins
                # InvalidToken (a tampered non-NULL token) to the same
                # degrade family — the projection skips such rows itself,
                # this catch is the boundary backstop.
                cipher = build_debrief_cipher(settings)
                debrief_rpes = await list_debrief_rpes(
                    session, athlete_id=athlete_id, cipher=cipher
                )
                approved_rows = [
                    row
                    for row in await list_drafts_by_week(session, current_week_start)
                    if row.status == "approved"
                ]
                approved_week_row = approved_rows[-1] if approved_rows else None
                # Owner orientation & response preferences (MADR-0026, #361):
                # the per-athlete settings row joins the SAME read boundary —
                # any failure (unreadable store, or an out-of-band-corrupted
                # row failing the seam-boundary validation) degrades to no
                # settings at all: the prompt falls back to the anchored
                # immutable core, extending the digest-degrade family (fail
                # open, cyber C6). No row → defaults, byte-equivalent to the
                # pre-settings prompt (AC4 regression). The orientation text
                # is untrusted input — sanitized inside the seam at assembly.
                agent_settings = await get_agent_settings(session, athlete_id=athlete_id)
        except (
            OSError,
            SQLAlchemyError,
            ValidationError,
            EncryptionUnavailableError,
            InvalidToken,
        ) as exc:
            logger.warning("Objectives digest unavailable: %s", exc)
            profile = None
            phases = []
            pending_debriefs = []
            approved_week_row = None
            agent_settings = None
            store_ok = False
        # Prompt assembly through the single seam (MADR-0026, #361; memory #350):
        # the digest bodies are collected in the legacy order and handed to
        # assemble_system_prompt together with the (possibly None) settings
        # row and the turn's fenced conversation-memory block. With no
        # settings content and no memory block the output is byte-identical
        # to the pre-#361 apply_* chain (AC4 regression); with content the
        # fenced blocks sit in the pinned MADR-0026 order and the re-assert
        # clause closes the prompt (structural last word — block-agnostic
        # predicate, MADR-0025 C5).
        #
        # Intra-session metrics (MADR-0025 Amendment 0002 §1/§3, #435): the
        # turn's ephemeral ledger view is bound to the ACTIVE thread only.
        # A deterministic local sync cue evicts the thread's entries BEFORE
        # any block is built, so the turn runs cold against live coach-mcp and
        # a stale block is never re-injected (AC4). No thread (C7 degrade) =>
        # the ledger is bypassed entirely and the turn runs stateless (AC5b).
        fresh_signal = has_fresh_data_signal(payload.message)
        ledger: SessionMetricsLedger | None = getattr(
            request.app.state, "session_metrics_ledger", None
        )
        session_metrics_block: str | None = None
        if turn_thread is not None and ledger is not None:
            if fresh_signal:
                ledger.evict_thread(athlete_id, turn_thread.id)
                logger.info("session_metrics_invalidated invalidated_by_sync_signal=True")
            else:
                session_metrics_block = build_session_metrics_block(
                    ledger.snapshot(athlete_id, turn_thread.id),
                    domain_max_chars=settings.SESSION_METRICS_DOMAIN_MAX_CHARS,
                    max_chars=settings.SESSION_METRICS_MAX_CHARS,
                )
        digests: list[str] = []
        if profile is not None:
            # The digest's phase resolution takes the same explicit ``today``
            # so the call site owns the clock boundary (N3, PR #173).
            digests.append(objectives_digest(profile, phases=phases, today=today))
        if pending_debriefs:
            pending_digest = pending_debrief_digest(pending_debriefs)
            if pending_digest is not None:
                digests.append(pending_digest)
        if approved_week_row is not None:
            # Adjustment guardrail facts (#233 AC4): the proposal context
            # carries the current phase window and the objective's peak date
            # (metadata only — no health data) so mid-week proposals are
            # shaped within the season structure the approval gates enforce.
            adjustment_target = profile.primary_goal.target_date if profile is not None else None
            adjustment_phase = resolve_phase_status(phases, adjustment_target, today).phase
            digests.append(
                approved_week_digest(
                    approved_week_row,
                    phase=adjustment_phase,
                    target_date=adjustment_target,
                )
            )
            # Divergence digest (#236 AC1): the approved week's day slots vs
            # this athlete's debrief RPEs — a pure function of the rows
            # already read in this request scope. Missed sessions (no
            # debrief recorded) and flagged-exertion sessions (RPE mapped to
            # a severity band server-side; the numeric RPE and the notes
            # never leave the database — C-S2-1/C-S2-2) reach the prompt as
            # metadata facts + severity chips only. Read-only context (pull
            # model): the digest proposes nothing itself.
            divergence = build_divergence_digest(
                planned=parse_plan_day_rows(approved_week_row.content),
                debrief_rpes=debrief_rpes,
                today=today,
            )
            if divergence is not None:
                digests.append(divergence_digest_text(divergence))
        agent.system_prompt = assemble_system_prompt(
            core_prompt,
            agent_settings,
            digests,
            memory_block,
            cross_thread_brief,
            session_metrics_block=session_metrics_block,
        )
        # Bind the turn's ledger view to the agent loop (Agent-Component
        # operation, Am. 0002 §4): reuse/record happens only through this
        # context, so a degraded turn carries no ledger access at all (AC5b).
        if turn_thread is not None and ledger is not None:
            agent.session_metrics_context = SessionMetricsTurnContext(
                ledger=ledger,
                athlete_id=athlete_id,
                thread_id=turn_thread.id,
                today=today,
                fresh_data_signal=fresh_signal,
            )

        # Morning briefing card (#262, epic #215-A): on the FIRST page load
        # of the day (the client-derived date flag — R3, not a security
        # boundary) the stream opens with a server-rendered briefing card.
        # C-BR-3 (binding): the card is Pydantic→HTML on a dedicated SSE
        # event — readiness data NEVER enters the LLM prompt. C-BR-4: a
        # pending-debrief greeting claims the slot first and suppresses the
        # briefing; an unreadable store suppresses it too (the digest
        # boundary's degrade family — the greeting slot's state is unknown).
        # C-BR-7: the derivation joins this degrade boundary — a failing or
        # slow ICU read yields no briefing event and never delays first
        # paint (the whole derivation is bounded; the read itself is
        # TTL-cached per C-BR-6 so repeated loads issue no ICU call).
        briefing: MorningBriefingCard | None = None
        if payload.briefing and store_ok and not pending_debriefs:
            hub_factory = getattr(request.app.state, "hub_factory", MCPClientHub.from_settings)
            try:
                briefing = await asyncio.wait_for(
                    derive_morning_briefing(
                        hub_factory,
                        settings,
                        content=(
                            approved_week_row.content if approved_week_row is not None else None
                        ),
                        today=today,
                    ),
                    timeout=BRIEFING_DERIVE_TIMEOUT_SECONDS,
                )
            except (
                OSError,
                SQLAlchemyError,
                ValidationError,
                EncryptionUnavailableError,
                InvalidToken,
                MCPHubError,
                TimeoutError,
            ) as exc:
                logger.warning("Morning briefing unavailable: %s", exc)
                briefing = None

        # Quick-reply suggestions (MADR-0011, #281): the endpoint-emitted
        # morning_briefing greeting is a SUPPRESSING turn outcome (C-4) — the
        # fact feeds the agent loop's outcome tracker via pre_emitted_outcomes,
        # so a briefing turn never carries suggestion pills.
        pre_emitted_outcomes: Sequence[TurnOutcome] = (
            ("morning_briefing",) if briefing is not None else ()
        )

        # Completion tracking for the finalization write (#349, AC2): the
        # terminal ``done`` event is the completed-turn marker; a typed
        # ``error`` event marks a failed turn whose (partial) done message
        # must never be persisted. The assistant write itself runs in the
        # generator's finalization path — after the event loop ended
        # NORMALLY. A client disconnect closes the generator mid-turn: the
        # turn did not complete, so nothing assistant-side is persisted and
        # the already-persisted user row remains the in-flight record
        # (documented decision, MADR-0025 slice #349).
        assistant_reply: str | None = None
        saw_error = False

        def _degrade_warning_event() -> AgentEvent:
            """Build the stable, redacted persistence-degrade frame (C7)."""
            return AgentEvent(
                type="warning",
                data={"code": DEGRADE_WARNING_CODE, "message": DEGRADE_WARNING_MESSAGE},
            )

        async def event_generator() -> AsyncIterator[ServerSentEvent]:
            nonlocal assistant_reply, saw_error
            try:
                async with agent:
                    if conversation_degraded:
                        warning = _degrade_warning_event()
                        yield ServerSentEvent(event=warning.type, data=warning.model_dump_json())
                    if briefing is not None:
                        greeting = AgentEvent(
                            type="morning_briefing",
                            data={"briefing": briefing.model_dump()},
                        )
                        yield ServerSentEvent(event=greeting.type, data=greeting.model_dump_json())
                    async for event in agent.run(
                        payload.message,
                        pre_emitted_outcomes=pre_emitted_outcomes,
                    ):
                        if event.type == "error":
                            saw_error = True
                        elif event.type == "done" and isinstance(event.data.get("message"), str):
                            assistant_reply = event.data["message"]
                        yield ServerSentEvent(event=event.type, data=event.model_dump_json())
                    # Finalization (normal loop exit only — a disconnect or a
                    # mid-stream exception never reaches this point): persist
                    # the assistant message exactly once. The write path is
                    # degrade-wrapped and cannot raise into the generator
                    # (C7); a degrade surfaces as a trailing warning frame.
                    # An empty ``done`` message (the model streamed nothing)
                    # persists nothing — an empty assistant row would be
                    # transcript noise.
                    if (
                        turn_thread is not None
                        and cipher is not None
                        and not saw_error
                        and assistant_reply
                    ):
                        completion = await record_assistant_turn(
                            session_factory,
                            athlete_id=athlete_id,
                            thread=turn_thread,
                            cipher=cipher,
                            content=assistant_reply,
                        )
                        if completion.degraded:
                            warning = _degrade_warning_event()
                            yield ServerSentEvent(
                                event=warning.type, data=warning.model_dump_json()
                            )
                        elif completion.persisted:
                            # Layer-2 refresh trigger (MADR-0025, #350 AC3):
                            # once the thread exceeds ~20 stored turns the
                            # rolling summary is regenerated from the
                            # (sanitized) transcript. Degrade-wrapped and
                            # log-only — the reply and its persistence are
                            # unaffected (C7: the summary is convenience).
                            await refresh_thread_summary_if_due(
                                session_factory,
                                athlete_id=athlete_id,
                                thread_id=turn_thread.id,
                                cipher=cipher,
                            )
                            # The completed turn (and any summary refresh) is
                            # committed: schedule the durable checkpoint.
                            _notify_snapshot_dirty(request)
            except Exception as exc:  # noqa: BLE001 - the SSE boundary must never leak
                logger.warning("Agent stream failed: %s", exc)
                failure = AgentEvent(type="error", data={"message": str(exc)})
                yield ServerSentEvent(event=failure.type, data=failure.model_dump_json())

        return EventSourceResponse(event_generator())

    @application.get("/api/conversation", response_model=ConversationResponse, tags=["agent"])
    async def get_conversation(request: Request) -> ConversationResponse:
        """Rehydrate the active conversation thread (MADR-0025, #349 AC3).

        Returns the session athlete's ACTIVE thread metadata plus its last
        N messages, oldest→newest, decrypted server-side (the stored copies
        stay encrypted at rest, C1). No open thread → the empty state (null
        metadata, no messages). Scoping is the session ``athlete_id`` only
        (C4); a wrong/rotated key or an unreadable/tampered store fails
        CLOSED with the static 503 (no partial garbage is ever served).
        """
        settings: Settings = request.app.state.settings
        athlete_id = _athlete_id_for_session(settings, request.cookies.get(SESSION_COOKIE))
        try:
            async with request.app.state.db_session_factory() as session:
                cipher = build_debrief_cipher(settings)
                thread = await get_active_thread(session, athlete_id=athlete_id)
                if thread is None:
                    return ConversationResponse()
                messages = await list_last_messages(
                    session,
                    athlete_id=athlete_id,
                    thread_id=thread.id,
                    limit=REHYDRATE_MESSAGE_LIMIT,
                    cipher=cipher,
                )
        except (
            OSError,
            SQLAlchemyError,
            ValidationError,
            EncryptionUnavailableError,
            InvalidToken,
        ) as exc:
            # Fail-closed read boundary: the rehydrate is a convenience —
            # a broken store answers 503, never partial or garbage content.
            logger.warning("Conversation rehydrate unavailable (%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail=GENERIC_PERSISTENCE_DETAIL) from exc
        return ConversationResponse(
            thread_id=thread.id,
            started_at=thread.started_at,
            last_active_at=thread.last_active_at,
            messages=[
                ConversationMessageOut(
                    role=message.role,
                    content=message.content,
                    seq=message.seq,
                    created_at=message.created_at,
                )
                for message in messages
            ],
        )

    @application.post(
        "/api/conversation/reset", response_model=ConversationResetResponse, tags=["agent"]
    )
    async def reset_conversation(request: Request) -> ConversationResetResponse:
        """Archive the active thread and open a fresh one (MADR-0025, #349 AC4).

        Backs "New chat": the old thread becomes read-only (its id keeps
        answering 409 on write attempts), the response returns the new
        active thread id. With no open thread this simply opens the first
        one (``archived_thread_id: null``). The session athlete's rows
        only (C4). Fails closed with the static 503 on an unreadable store.
        """
        settings: Settings = request.app.state.settings
        athlete_id = _athlete_id_for_session(settings, request.cookies.get(SESSION_COOKIE))
        try:
            async with request.app.state.db_session_factory() as session:
                thread = await get_active_thread(session, athlete_id=athlete_id)
                archived_id: int | None = None
                if thread is not None:
                    archived = await archive_thread(
                        session, athlete_id=athlete_id, thread_id=thread.id
                    )
                    archived_id = archived.id if archived is not None else None
                fresh = await create_thread(session, athlete_id=athlete_id)
        except (
            OSError,
            SQLAlchemyError,
            ValidationError,
            EncryptionUnavailableError,
            InvalidToken,
        ) as exc:
            logger.warning("Conversation reset unavailable (%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail=GENERIC_PERSISTENCE_DETAIL) from exc
        # The archived thread is read-only from here on: its ephemeral session
        # metrics must not linger (MADR-0025 Am. 0002 §3 eviction hook, #434).
        if archived_id is not None:
            request.app.state.session_metrics_ledger.evict_thread(athlete_id, archived_id)
        # Layer-2 production trigger (MADR-0025, #350 AC3): the ARCHIVED
        # thread's rolling summary is generated by the fixed server-side
        # summarizer and stored encrypted. The archive+create transaction
        # above has already committed; a summary failure must NOT fail the
        # reset — the degrade-wrapped service logs and returns False (C7
        # family; the summary is convenience).
        if archived_id is not None:
            reset_cipher: Fernet | None = None
            try:
                reset_cipher = build_debrief_cipher(settings)
            except EncryptionUnavailableError as exc:
                log_persistence_degrade(exc)
            if reset_cipher is not None:
                await produce_thread_summary(
                    request.app.state.db_session_factory,
                    athlete_id=athlete_id,
                    thread_id=archived_id,
                    cipher=reset_cipher,
                )
        # Archive + fresh thread (+ any archived-thread summary) committed.
        _notify_snapshot_dirty(request)
        return ConversationResetResponse(archived_thread_id=archived_id, thread_id=fresh.id)

    @application.post(
        "/api/conversation/purge", response_model=ConversationPurgeResponse, tags=["agent"]
    )
    async def purge_conversation(
        request: Request,
        payload: ConversationPurgeRequest,
    ) -> ConversationPurgeResponse:
        """Delete ALL threads and messages of the session athlete (AC4, C4/C6).

        Destructive and irrevocable — the body MUST carry the explicit
        ``confirm: true`` flag (validated on the model; anything else
        answers the static 422). The delete is strictly scoped by the
        session ``athlete_id`` and reports COUNTS only (C3 — no content
        ever leaves the store). Fails closed with the static 503 on an
        unreadable store.

        **Durable store (MADR-0032 C5, #417):** when the snapshot bucket is
        active, the delete is followed by a synchronous compaction +
        encrypted republish BEFORE the 200 — the purge is only reported once
        the live GCS object no longer holds the purged rows. A failed upload
        (or a hard-disabled publication state) answers the static, redacted
        503 so the owner can retry; a 200 from this endpoint always means
        the durable copy was overwritten.
        """
        settings: Settings = request.app.state.settings
        athlete_id = _athlete_id_for_session(settings, request.cookies.get(SESSION_COOKIE))
        try:
            async with request.app.state.db_session_factory() as session:
                threads_deleted, messages_deleted = await purge_athlete_conversations(
                    session, athlete_id=athlete_id
                )
        except (
            OSError,
            SQLAlchemyError,
            ValidationError,
            EncryptionUnavailableError,
            InvalidToken,
        ) as exc:
            logger.warning("Conversation purge unavailable (%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail=GENERIC_PERSISTENCE_DETAIL) from exc
        # Every thread of the athlete is gone (or becoming so): drop its
        # ephemeral session metrics immediately (Am. 0002 §3, #434). The
        # eviction precedes the durable publish so a 503 retry never serves
        # ledger entries whose store rows no longer exist.
        request.app.state.session_metrics_ledger.evict_athlete(athlete_id)
        coordinator: SnapshotCoordinator | None = getattr(
            request.app.state, "snapshot_coordinator", None
        )
        if coordinator is not None and coordinator.enabled:
            # publish_now() compacts (VACUUM INTO) and uploads under
            # ifGenerationMatch; False covers upload failure, a 412 stale
            # instance, and a hard-disabled boot state — all of which must
            # NOT report purge success (C5/C6).
            if not await coordinator.publish_now():
                logger.warning("Conversation purge could not be committed to durable storage")
                raise HTTPException(status_code=503, detail=PURGE_DURABLE_STORAGE_DETAIL)
        return ConversationPurgeResponse(
            threads_deleted=threads_deleted,
            messages_deleted=messages_deleted,
        )

    @application.post("/api/week/approve", response_model=WeekApprovalResponse, tags=["plan"])
    async def approve_week_endpoint(
        request: Request,
        payload: WeekApprovalRequest,
    ) -> WeekApprovalResponse:
        """Approve a weekly plan and write its days as one batch upsert (#225).

        The draft is persisted first (MADR-008 ``plan_drafts``: create-or-reuse
        per week, replacement rule, ``submitted`` while the write is in
        flight), then the requested days are written through the confirm-
        gated ``coach-mcp__icu_batch_create_events`` upsert (D1 — idempotent
        per ``external_id``, so re-approvals never duplicate events). Every
        day yields its own :class:`~coach_web.microcycle.DayWriteResult`;
        the draft only transitions to ``approved`` when every requested day
        succeeded, so a partial failure stays ``submitted`` for the
        retry-failed-days affordance (AC5: no silent partial calendar).

        Adjusting an already-approved week (D3): the current approved row is
        captured BEFORE the upsert supersedes it, and a changed incoming
        draft is validated as a mid-week adjustment — past days must render
        byte-identically to the stored rows, the write set is restricted to
        days strictly after today (both 422 with a static body, C2), the
        adjusted week must fit the active objective's weekly availability
        budget (D2), and the season structure is preserved (#233): a moved
        session's new date must stay within the phase containing the
        approved week (AC1) and no adjusted session may be placed after the
        objective's target/peak date (AC2) — both 422 with a static body.
        ``today`` is resolved ONCE here and passed down (D3.5).
        The explicit POST is the approval gate — human-in-the-loop preserved
        (#87 C7).
        """
        settings: Settings = request.app.state.settings
        factory = getattr(request.app.state, "hub_factory", MCPClientHub.from_settings)
        hub = factory(settings)
        session_factory = request.app.state.db_session_factory

        # Clock boundary (D3.5): resolved ONCE per request, passed down —
        # helpers never read the clock themselves.
        today = date.today()

        # 1. Capture the CURRENT approved draft BEFORE the upsert supersedes
        # it (D3.1), plus the active objective profile for the availability
        # gate (D2) and the objective row + phase plan for the season-
        # structure guardrails (#233). The profile and guardrail reads
        # degrade to None/[] on failure (graceful, same posture as the
        # agent_stream digests); the drafts read is required — a persistence
        # outage answers the static 503.
        week_start, _ = week_bounds(payload.week.week_id)
        try:
            async with session_factory() as session:
                stored_rows = await list_drafts_by_week(session, week_start)
                try:
                    profile = await get_objective_profile(session)
                except (OSError, SQLAlchemyError, ValidationError):
                    logger.warning("Week adjustment availability gate unavailable")
                    profile = None
                try:
                    objective_row = await get_active_objective_row(session)
                    phases = (
                        await list_phases(session, objective_row.id)
                        if objective_row is not None
                        else []
                    )
                except (OSError, SQLAlchemyError, ValidationError):
                    logger.warning("Week adjustment guardrail context unavailable")
                    objective_row = None
                    phases = []
        except (OSError, SQLAlchemyError) as exc:
            logger.warning("Week draft persistence failed (%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail=GENERIC_PERSISTENCE_DETAIL) from exc
        approved_rows = [row for row in stored_rows if row.status == "approved"]
        stored = approved_rows[-1] if approved_rows else None

        # 2. Adjustment detection (D3.2): an approved row whose stored
        # content DIFFERS from the incoming draft is a mid-week adjustment;
        # identical content keeps the unchanged approval path below.
        write_dates = payload.dates
        if stored is not None and build_week_markdown(payload.week) != stored.content:
            # 2a. Past-day immutability (D3.3, AC3): every past day must
            # render byte-identically to its stored day-table row.
            if not past_days_render_identically(payload.week, stored.content, today):
                raise HTTPException(status_code=422, detail=WEEK_ADJUSTMENT_PAST_DAYS_DETAIL)
            # 2b. Write-set exclusion (D3.4): the batch may touch ONLY days
            # strictly after today; an explicit request targeting a past day
            # is rejected outright.
            if payload.dates is not None and any(
                requested_date <= today.isoformat() for requested_date in payload.dates
            ):
                raise HTTPException(status_code=422, detail=WEEK_ADJUSTMENT_PAST_DAYS_DETAIL)
            requested_days = (
                payload.week.days
                if payload.dates is None
                else [day for day in payload.week.days if day.date in set(payload.dates)]
            )
            write_set = [day for day in requested_days if day.date > today.isoformat()]
            if not write_set:
                raise HTTPException(status_code=422, detail=WEEK_ADJUSTMENT_EMPTY_WRITE_SET_DETAIL)
            # 2c. Availability gate (D2, AC6): the adjusted week must fit the
            # athlete's weekly availability budget; no active objective
            # degrades to no gate (the digests' graceful posture).
            if (
                profile is not None
                and sum(day.duration_minutes for day in payload.week.days)
                > profile.weekly_availability_hours * 60
            ):
                logger.warning("Rejected week adjustment over the availability budget")
                raise HTTPException(status_code=422, detail=WEEK_ADJUSTMENT_AVAILABILITY_DETAIL)
            # 2d. Phase-boundary guardrail (#233 AC1 ruling): every moved
            # session's new date must fall in the SAME phase as the
            # session's original date in the approved draft (title-identity
            # detection via moved_session_origins) — a cross-phase move in
            # either direction is rejected. Sessions edited in place keep
            # their date and are never moves. A date outside every phase
            # compares as no phase: two uncovered dates pass, one uncovered
            # side is a crossing. No phases at all degrades to no gate (the
            # availability posture — coaching structure, not security).
            origins = moved_session_origins(payload.week, stored.content, today)
            if any(
                _covering_phase(phases, original) is not _covering_phase(phases, moved)
                for moved, original in origins.items()
            ):
                logger.warning("Rejected week adjustment moving a session across a phase boundary")
                raise HTTPException(status_code=422, detail=WEEK_ADJUSTMENT_PHASE_BOUNDARY_DETAIL)
            # 2e. Peak-date guardrail (#233 AC2): every adjusted session date
            # must not pass the active objective's target/peak date — the
            # peak lives in the objective and is never modified here. No
            # objective target date degrades to no gate.
            if objective_row is not None and objective_row.target_date is not None:
                peak_date = objective_row.target_date
                if any(
                    day.date > peak_date
                    for day in adjusted_future_days(payload.week, stored.content, today)
                ):
                    logger.warning("Rejected week adjustment placing a session after the peak date")
                    raise HTTPException(status_code=422, detail=WEEK_ADJUSTMENT_PEAK_DATE_DETAIL)
            write_dates = [day.date for day in write_set]

        # 3. Persist the draft before any side effect (MADR-008, AC4) — on
        # the adjustment path the upsert SUPERSEDES the captured approved row
        # and lands the replacement as ``submitted`` (AC2).
        try:
            async with session_factory() as session:
                row = await upsert_week_draft(session, payload.week)
                draft_id = row.id
        except (OSError, SQLAlchemyError) as exc:
            logger.warning("Week draft persistence failed (%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail=GENERIC_PERSISTENCE_DETAIL) from exc
        # The week draft (create/supersede) is committed: schedule the
        # durable checkpoint (C5). A later approval transition notifies again.
        _notify_snapshot_dirty(request)

        # Terminal-state short-circuit (PR #174 F3): an already-APPROVED
        # matching draft means the week was fully written to the calendar —
        # re-issuing the events would create duplicates. Report the existing
        # success without any tool call. A REJECTED draft was promoted back
        # to submitted by the upsert, so the write proceeds below.
        if row.status == "approved":
            requested = (
                payload.week.days
                if payload.dates is None
                else [day for day in payload.week.days if day.date in set(payload.dates)]
            )
            return WeekApprovalResponse(
                results=[DayWriteResult(date=day.date, success=True) for day in requested]
            )

        # 4. Two-phase batch calendar writes (D1) — on the adjustment path
        # the batch already excludes every day on or before today (2b).
        try:
            async with hub:
                results = await write_week_days(hub, payload.week, write_dates)
        except MCPHubError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        # 5. Transition on outcome: approved only when EVERY requested day
        # succeeded; a partial failure stays submitted for retry. A
        # transition failure after successful writes must not mask the
        # per-day results — it is logged and the response still reports them.
        if all(result.success for result in results):
            transitioned = False
            try:
                async with session_factory() as session:
                    stored = await session.get(PlanDraftRow, draft_id)
                    if stored is not None and stored.status == "submitted":
                        await transition_draft_status(session, stored, "approved")
                        transitioned = True
            except (OSError, SQLAlchemyError) as exc:
                logger.warning("Week draft approval transition failed (%s)", type(exc).__name__)
            if transitioned:
                # The approved-status transition is its own committed write:
                # schedule a checkpoint covering it (C5, #449).
                _notify_snapshot_dirty(request)

        return WeekApprovalResponse(results=results)

    @application.get(
        "/api/objectives",
        response_model=ObjectiveProfileResponse,
        tags=["objectives"],
    )
    async def get_objectives_endpoint(request: Request) -> ObjectiveProfileResponse:
        """Return the persisted athlete objective profile (null when absent).

        Auth-gated by the whitelist middleware when AUTH_ENABLED; the profile
        is the coach's strategic anchor (epic #161 story 1.1, MADR-008 C1).
        """
        session_factory = request.app.state.db_session_factory
        async with session_factory() as session:
            profile = await get_objective_profile(session)
        return ObjectiveProfileResponse(profile=profile)

    @application.put(
        "/api/objectives",
        response_model=ObjectiveProfileResponse,
        tags=["objectives"],
    )
    async def put_objectives_endpoint(
        request: Request,
        payload: ObjectiveProfile,
    ) -> ObjectiveProfileResponse:
        """Validate and persist the athlete objective profile (PUT replaces).

        Strict Pydantic validation runs at the boundary; malformed payloads
        are rejected 422 with a generic detail (nLPD #142 precedent). The
        profile upserts the single active ``athlete_objectives`` row.
        """
        session_factory = request.app.state.db_session_factory
        async with session_factory() as session:
            saved = await save_objective_profile(session, payload)
        _notify_snapshot_dirty(request)
        return ObjectiveProfileResponse(profile=saved)

    @application.post(
        "/api/periodization/approve",
        response_model=PeriodizationPlanResponse,
        tags=["objectives"],
    )
    async def approve_periodization_endpoint(
        request: Request,
        payload: PeriodizationApprovalRequest,
    ) -> PeriodizationPlanResponse | JSONResponse:
        """Approve the coach-proposed periodization plan and persist it (#182).

        The explicit POST is the approval gate — human-in-the-loop preserved
        (#87 C7): no phase reaches the database without the athlete's
        explicit approval of the inline card. The plan is re-validated at the
        boundary (strict Pydantic — the browser round-trip is as untrusted as
        the agent) and the #167 coverage cross-check runs against the active
        objective's target date before the repository replaces the phase set
        wholesale. Validation failures answer the owner with the structured
        reason body (#181): the threaded ``SettingsValidationError`` (coverage)
        is caught in the endpoint and mapped to its fixed reason, while
        unattributed boundary errors map to the ``invalid_values`` catch-all.

        The athlete-facing GET/PUT ``/api/periodization`` endpoints were
        removed with the manual settings editor (#182 PO pivot): the coach
        proposes, the athlete approves — there is no athlete write path.
        """
        session_factory = request.app.state.db_session_factory
        async with session_factory() as session:
            objective_row = await get_active_objective_row(session)
            if objective_row is None:
                # Phases hang off the active objective; without one the plan
                # has nowhere to live. No #181 reason fits (the plan is not
                # invalid — there is nothing to attach it to), so this stays
                # the generic detail; the UI's unknown-code fallback renders
                # the generic text (fail-safe, no state echo — nLPD).
                raise HTTPException(status_code=422, detail=GENERIC_VALIDATION_DETAIL)
            try:
                validate_plan_coverage(payload.plan, objective_row.target_date)
            except SettingsValidationError as exc:
                # The threaded coverage reason (#181): the typed condition
                # becomes the owner-safe body — no string-matching, no
                # exception text in the response (nLPD).
                logger.warning("Rejected periodization approval: %s", exc)
                return JSONResponse(status_code=422, content=settings_reason_payload(exc.reason))
            objective_id = objective_row.id
            phases = await replace_phases(session, objective_id, payload.plan)
        _notify_snapshot_dirty(request)
        return PeriodizationPlanResponse(objective_id=objective_id, phases=phases)

    @application.post(
        "/api/debrief",
        response_model=DebriefSaveResponse,
        response_model_exclude_none=True,
        status_code=201,
        tags=["debrief"],
    )
    async def post_debrief_endpoint(
        request: Request,
        payload: DebriefSaveRequest,
    ) -> DebriefSaveResponse | JSONResponse:
        """Persist one post-session debrief with C2-encrypted notes (#189 AC1).

        The Fernet cipher is resolved from ``DATA_ENCRYPTION_KEY`` BEFORE any
        persistence: a missing or invalid key answers 503 with the fixed
        ``{code, message}`` vocabulary (#189 AC2) and nothing is written —
        there is no plaintext fallback. The notes are encrypted inside the
        repository call, so no plaintext bytes ever reach a database file
        (AC1); the 201 confirmation carries metadata only — the notes are
        never echoed (nLPD). The debrief row is scoped to the request's
        athlete (AC4): derived from the verified session email on auth-enabled
        lanes, the single local athlete otherwise. The debriefed session's
        ISO-week adherence metric (#234) is recomputed and upserted on the
        same path — best-effort, counts/percentages only (C3). When the
        athlete consented (``mirror_to_icu``), the saved debrief is mirrored
        to Intervals.icu as a session comment (#190 AC3) — non-blocking: a
        mirror failure keeps the 201 and rides the fixed soft warning in the
        response body.
        """
        settings: Settings = request.app.state.settings
        try:
            cipher = build_debrief_cipher(settings)
        except EncryptionUnavailableError as exc:
            # Fail-safe (#189 AC2): the typed reason becomes the fixed 503
            # body — no exception text, no key material, nothing persisted.
            logger.warning("Debrief save unavailable: %s", exc)
            return JSONResponse(status_code=503, content=encryption_reason_payload(exc.reason))
        athlete_id = _athlete_id_for_session(settings, request.cookies.get(SESSION_COOKIE))
        session_factory = request.app.state.db_session_factory
        try:
            async with session_factory() as session:
                row = await save_debrief(
                    session, athlete_id=athlete_id, payload=payload, cipher=cipher
                )
        except (OSError, SQLAlchemyError) as exc:
            logger.warning("Debrief persistence failed (%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail=GENERIC_PERSISTENCE_DETAIL) from exc
        # The encrypted debrief row is committed: schedule the durable
        # checkpoint before the derived/best-effort steps below (C5).
        _notify_snapshot_dirty(request)
        # Weekly adherence metric (#234 AC2): event-driven recompute + upsert
        # on the debrief-save path — counts/percentages only (C3). Best-effort
        # by contract: the debrief is already durable and the metric is
        # derived data (the next save recomputes the whole week), so a
        # failure degrades to no metric on the response while the 201 stands.
        week_adherence: WeekAdherenceMetric | None = None
        try:
            async with session_factory() as session:
                week_adherence = await upsert_week_adherence(
                    session, athlete_id=athlete_id, plan_session_key=payload.plan_session_key
                )
        except (OSError, SQLAlchemyError) as exc:
            logger.warning("Week adherence upsert failed (%s)", type(exc).__name__)
        if week_adherence is not None:
            # The adherence upsert is its own committed write: schedule a
            # checkpoint covering it (C5, #449).
            _notify_snapshot_dirty(request)
        # ICU session-comment mirror (#190 AC3): strictly opt-in and
        # NON-BLOCKING on the save — the debrief row is already durable when
        # the mirror starts, and every mirror failure degrades to the fixed
        # soft warning while the 201 stands. The hook is injectable
        # (app.state.debrief_mirror) so tests fake it with zero network.
        mirror: DebriefMirrorOutcome | None = None
        if payload.mirror_to_icu:
            mirror_hook = getattr(request.app.state, "debrief_mirror", _default_debrief_mirror)
            try:
                mirror = await mirror_hook(
                    settings,
                    plan_session_key=payload.plan_session_key,
                    rpe=payload.rpe,
                    notes=payload.notes,
                )
            except Exception:  # noqa: BLE001 - the mirror must never break the save (AC3)
                logger.warning("Debrief ICU mirror hook raised — degrading to the soft warning")
                mirror = DebriefMirrorOutcome(
                    status="failed",
                    code=MirrorReason.POST_FAILED,
                    message=MIRROR_REASON_MESSAGES[MirrorReason.POST_FAILED],
                )
        stored_rpe_token = row.rpe
        if stored_rpe_token is None:
            # Unreachable via save_debrief (it always writes a token); a
            # tampered store fails closed instead of echoing a bogus RPE
            # (#243 — the API surface keeps consuming INTEGER RPE, decrypted
            # server-side, and no token/plaintext value is ever logged).
            raise HTTPException(status_code=503, detail=GENERIC_PERSISTENCE_DETAIL)
        try:
            rpe_value = decrypt_rpe(cipher, stored_rpe_token)
        except InvalidToken as exc:
            # A tampered non-NULL token fails closed with the same 503
            # posture (#259 R5): the response never echoes a bogus RPE and
            # never 500s — save_debrief always writes a fresh token, so this
            # branch is defense-in-depth for an unreadable store.
            logger.warning("Debrief save response RPE undecryptable: %s", exc)
            raise HTTPException(status_code=503, detail=GENERIC_PERSISTENCE_DETAIL) from exc
        return DebriefSaveResponse(
            status="saved",
            plan_session_key=row.plan_session_key,
            rpe=rpe_value,
            mirror=mirror,
            week_adherence=week_adherence,
        )

    @application.post(
        "/api/debrief/quick-rate",
        response_model=DebriefQuickRateResponse,
        status_code=201,
        tags=["debrief"],
    )
    async def post_debrief_quick_rate_endpoint(
        request: Request,
        payload: DebriefQuickRateRequest,
    ) -> DebriefQuickRateResponse | JSONResponse:
        """Save one quick-rate chip in a single fast, NON-LLM call (#478 AC3).

        The compact bar's chips post here directly: the endpoint maps the chip
        to the fixed RPE of :data:`coach_web.debrief.QUICK_RATE_RPE`, persists
        it through the SAME encrypted repository call as the full check-in
        (C2 ciphertext at rest, no plaintext fallback — a missing/invalid key
        answers the fixed 503 vocabulary and writes nothing), and returns the
        recomputed bounded nudge payload so the bar advances (or disappears)
        without a second round trip. No agent, no MCP hub and no
        Intervals.icu call happen on this path (AC3).

        The anomaly verdict (#478 AC4) is computed here from the planned day
        row's prescribed zone vs the reported RPE: only a significant
        divergence offers the non-blocking discuss affordance — a normal
        rating never starts a chat turn. The week adherence metric rides
        along best-effort, exactly like the full save path (#234, C3).
        """
        settings: Settings = request.app.state.settings
        try:
            cipher = build_debrief_cipher(settings)
        except EncryptionUnavailableError as exc:
            logger.warning("Quick rate unavailable: %s", exc)
            return JSONResponse(status_code=503, content=encryption_reason_payload(exc.reason))
        athlete_id = _athlete_id_for_session(settings, request.cookies.get(SESSION_COOKIE))
        rpe = QUICK_RATE_RPE[payload.rating]
        session_factory = request.app.state.db_session_factory
        today = date.today()
        try:
            async with session_factory() as session:
                row = await save_debrief(
                    session,
                    athlete_id=athlete_id,
                    payload=DebriefSaveRequest(
                        plan_session_key=payload.plan_session_key,
                        rpe=rpe,
                    ),
                    cipher=cipher,
                    # The chip path carries no notes: never NULL an existing
                    # full check-in's encrypted note on a re-rating (#478 review).
                    preserve_notes=True,
                )
                prescribed_zone = await find_prescribed_zone(
                    session, plan_session_key=payload.plan_session_key
                )
                pending = await list_pending_debriefs(session, athlete_id=athlete_id, today=today)
        except (OSError, SQLAlchemyError) as exc:
            logger.warning("Quick rate persistence failed (%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail=GENERIC_PERSISTENCE_DETAIL) from exc
        # The encrypted debrief row is committed: schedule the durable
        # checkpoint before the derived/best-effort steps below (C5).
        _notify_snapshot_dirty(request)
        stored_rpe_token = row.rpe
        if stored_rpe_token is None:
            # Unreachable via save_debrief; a tampered store fails closed
            # instead of echoing a bogus RPE (#243 posture).
            raise HTTPException(status_code=503, detail=GENERIC_PERSISTENCE_DETAIL)
        try:
            rpe_value = decrypt_rpe(cipher, stored_rpe_token)
        except InvalidToken as exc:
            logger.warning("Quick rate response RPE undecryptable: %s", exc)
            raise HTTPException(status_code=503, detail=GENERIC_PERSISTENCE_DETAIL) from exc
        # Weekly adherence metric (#234 AC2): the quick rating IS a debrief,
        # so the event-driven recompute runs on this path too — counts and
        # percentages only (C3), best-effort like the full save.
        week_adherence: WeekAdherenceMetric | None = None
        try:
            async with session_factory() as session:
                week_adherence = await upsert_week_adherence(
                    session, athlete_id=athlete_id, plan_session_key=payload.plan_session_key
                )
        except (OSError, SQLAlchemyError) as exc:
            logger.warning("Week adherence upsert failed (%s)", type(exc).__name__)
        if week_adherence is not None:
            _notify_snapshot_dirty(request)
        return DebriefQuickRateResponse(
            status="saved",
            plan_session_key=row.plan_session_key,
            rpe=rpe_value,
            next_nudge=select_debrief_nudge_payload(
                pending, today=today, freshness_hours=settings.DEBRIEF_NUDGE_FRESHNESS_HOURS
            ),
            discuss_with_coach=is_significant_divergence(
                prescribed_zone=prescribed_zone, rpe=rpe_value
            ),
            week_adherence=week_adherence,
        )

    @application.get(
        "/api/debrief/pending",
        response_model=PendingDebriefResponse,
        tags=["debrief"],
    )
    async def get_pending_debriefs_endpoint(request: Request) -> PendingDebriefResponse:
        """Return the athlete's single bounded inline debrief nudge (#189, #476).

        The derivation is per-athlete (AC4) and metadata-only (MADR-0010
        privacy posture: date, title, planned load — never notes or RPE).
        The selection policy (#476) is PURE — budget 1, freshness TTL from
        ``DEBRIEF_NUDGE_FRESHNESS_HOURS``, newest-first ordering with a
        planned-load tie-break — so this endpoint never invokes the LLM
        (AC5) and never returns an unbounded banner array (AC4). A
        persistence failure degrades to the empty payload — the nudge is a
        passive reminder and must never break the page (MADR-0010 latency
        contract: degrade to silence, never to a slow or failing page).
        """
        settings: Settings = request.app.state.settings
        athlete_id = _athlete_id_for_session(settings, request.cookies.get(SESSION_COOKIE))
        session_factory = request.app.state.db_session_factory
        today = date.today()
        try:
            async with session_factory() as session:
                pending = await list_pending_debriefs(session, athlete_id=athlete_id, today=today)
        except (OSError, SQLAlchemyError) as exc:
            logger.warning("Pending debrief derivation failed (%s)", type(exc).__name__)
            pending = []
        return select_debrief_nudge_payload(
            pending, today=today, freshness_hours=settings.DEBRIEF_NUDGE_FRESHNESS_HOURS
        )

    @application.post(
        "/api/debrief/nudge/dismiss",
        response_model=DebriefNudgeDismissResponse,
        tags=["debrief"],
    )
    async def post_debrief_nudge_dismiss_endpoint(
        request: Request,
        payload: DebriefNudgeDismissRequest,
    ) -> DebriefNudgeDismissResponse:
        """Persist one nudge dismissal — local write, NO LLM (#477 AC1/AC2).

        The inline nudge's ``×`` posts the visible ``plan_session_key``; the
        dismissal persists in the local MADR-008 store as metadata only
        (athlete + session key + timestamp — MADR-008 C3) and the pending
        derivation excludes the session forever after (reload or next
        login). No cipher, no debrief row, no agent and no Intervals.icu
        call happen on this path (AC1); an idempotent repeat answers 200 with
        ``dismissed_count`` 0. A failed commit answers the fixed 503 body
        (no internals echoed — nLPD).
        """
        settings: Settings = request.app.state.settings
        athlete_id = _athlete_id_for_session(settings, request.cookies.get(SESSION_COOKIE))
        session_factory = request.app.state.db_session_factory
        try:
            async with session_factory() as session:
                dismissed_count = await dismiss_debrief_nudges(
                    session,
                    athlete_id=athlete_id,
                    plan_session_keys=[payload.plan_session_key],
                )
        except (OSError, SQLAlchemyError) as exc:
            logger.warning("Nudge dismissal failed (%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail=GENERIC_PERSISTENCE_DETAIL) from exc
        if dismissed_count:
            _notify_snapshot_dirty(request)
        return DebriefNudgeDismissResponse(status="dismissed", dismissed_count=dismissed_count)

    @application.post(
        "/api/debrief/nudge/dismiss-all",
        response_model=DebriefNudgeDismissResponse,
        tags=["debrief"],
    )
    async def post_debrief_nudge_dismiss_all_endpoint(
        request: Request,
    ) -> DebriefNudgeDismissResponse:
        """Persist dismissal for the whole pending backlog in ONE request (#477 AC3).

        The **Skip all** overflow action sends no key set: the bounded nudge
        payload only exposes the primary nudge, so the endpoint derives the
        pending sessions server-side (``list_pending_debriefs`` — every
        completed unrated, undebriefed, undismissed session, the TTL slice
        included) and writes all flags in one transaction. Same posture as
        the single dismissal: metadata only, no cipher, no debrief row, no
        LLM (AC1); nothing pending is a 200 no-op.
        """
        settings: Settings = request.app.state.settings
        athlete_id = _athlete_id_for_session(settings, request.cookies.get(SESSION_COOKIE))
        session_factory = request.app.state.db_session_factory
        today = date.today()
        try:
            async with session_factory() as session:
                pending = await list_pending_debriefs(session, athlete_id=athlete_id, today=today)
                dismissed_count = await dismiss_debrief_nudges(
                    session,
                    athlete_id=athlete_id,
                    plan_session_keys=[item.plan_session_key for item in pending],
                )
        except (OSError, SQLAlchemyError) as exc:
            logger.warning("Nudge bulk dismissal failed (%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail=GENERIC_PERSISTENCE_DETAIL) from exc
        if dismissed_count:
            _notify_snapshot_dirty(request)
        return DebriefNudgeDismissResponse(status="dismissed", dismissed_count=dismissed_count)

    @application.get(
        "/api/admin/agent-settings",
        response_model=AgentSettings,
        tags=["agent-settings"],
    )
    async def get_agent_settings_endpoint(request: Request) -> AgentSettings:
        """Return the athlete's agent settings, or the defaults shape (MADR-0026, #362).

        Auth-gated by the whitelist middleware when AUTH_ENABLED; the response
        is the seam-boundary view (:class:`coach_web.agent_settings.AgentSettings`)
        of the persisted row, or the defaults shape when no row exists (AC1).
        A failed or corrupted read degrades to the defaults shape (fail open,
        the digest-degrade family — MADR-0026 failure posture, cyber C6): the
        admin surface never 500s on store trouble, and the next save heals
        the row.
        """
        settings: Settings = request.app.state.settings
        athlete_id = _athlete_id_for_session(settings, request.cookies.get(SESSION_COOKIE))
        session_factory = request.app.state.db_session_factory
        try:
            async with session_factory() as session:
                agent_settings = await get_agent_settings(session, athlete_id=athlete_id)
        except (OSError, SQLAlchemyError, ValidationError) as exc:
            logger.warning("Agent settings read failed (%s)", type(exc).__name__)
            agent_settings = None
        return agent_settings if agent_settings is not None else AgentSettings()

    @application.put(
        "/api/admin/agent-settings",
        response_model=AgentSettings,
        tags=["agent-settings"],
    )
    async def put_agent_settings_endpoint(
        request: Request,
        payload: AgentSettingsSaveRequest,
    ) -> AgentSettings | JSONResponse:
        """Validate, sanitize and persist the athlete's agent settings (#362, AC1/AC2).

        The seam sanitizer runs FIRST (MADR-0026 C2 save call site) and the
        SANITIZED result is validated against the DB CHECK cap before
        persistence (validate-after-sanitize — the #361 review binding): a
        payload that survives sanitization can never trip the CHECK, so
        violations answer 422 with the owner-safe reason body (#352 posture:
        field-only detail, no value echo, no orientation content) instead of
        a 500. The enum fields are boundary-validated as CHECK-enum literals
        and mapped to the same reason body by the settings-path validation
        handler. The response echoes the normalized stored text; the journal
        line carries metadata only (MADR-0026 C3).
        """
        settings: Settings = request.app.state.settings
        athlete_id = _athlete_id_for_session(settings, request.cookies.get(SESSION_COOKIE))
        try:
            stored_orientation = _normalize_orientation_for_save(payload.orientation)
            stored_standing = _normalize_standing_preferences_for_save(payload.standing_preferences)
        except SettingsValidationError as exc:
            # The typed reason becomes the owner-safe body (#181) — no
            # exception text, no payload echo in the response (nLPD).
            logger.warning("Rejected agent settings save on %s: %s", request.url.path, exc)
            return JSONResponse(status_code=422, content=settings_reason_payload(exc.reason))
        session_factory = request.app.state.db_session_factory
        try:
            async with session_factory() as session:
                row = await save_agent_settings(
                    session,
                    athlete_id=athlete_id,
                    orientation=stored_orientation,
                    verbosity=payload.verbosity,
                    tone=payload.tone,
                    environment_preference=payload.environment_preference,
                    standing_preferences=stored_standing,
                )
        except (OSError, SQLAlchemyError) as exc:
            # Defense-in-depth (MADR-0026): the CHECK constraints must never
            # surface as a 500 — the validate-after-sanitize gate above makes
            # this branch unreachable for API-driven writes.
            logger.warning("Agent settings persistence failed (%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail=GENERIC_PERSISTENCE_DETAIL) from exc
        _journal_agent_settings_change(
            athlete_id=athlete_id,
            action="save",
            orientation=stored_orientation,
            standing_preferences=stored_standing,
            environment_preference=payload.environment_preference,
            updated_at=row.updated_at,
        )
        _notify_snapshot_dirty(request)
        return AgentSettings(
            orientation=stored_orientation,
            verbosity=payload.verbosity,
            tone=payload.tone,
            environment_preference=payload.environment_preference,
            standing_preferences=stored_standing,
        )

    @application.delete(
        "/api/admin/agent-settings",
        response_model=AgentSettings,
        tags=["agent-settings"],
    )
    async def delete_agent_settings_endpoint(request: Request) -> AgentSettings:
        """Reset the athlete's agent settings to the defaults (#362, AC1).

        The reset path is a row delete (MADR-0026) and idempotent by store
        contract: a missing row still answers the defaults shape with 200.
        The journal line rides successful changes only, metadata-only
        (MADR-0026 C3). The response is the post-reset settings state, so
        the admin surface can re-render without a follow-up GET.
        """
        settings: Settings = request.app.state.settings
        athlete_id = _athlete_id_for_session(settings, request.cookies.get(SESSION_COOKIE))
        session_factory = request.app.state.db_session_factory
        try:
            async with session_factory() as session:
                deleted = await delete_agent_settings(session, athlete_id=athlete_id)
        except (OSError, SQLAlchemyError) as exc:
            logger.warning("Agent settings reset failed (%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail=GENERIC_PERSISTENCE_DETAIL) from exc
        if deleted:
            _journal_agent_settings_change(
                athlete_id=athlete_id,
                action="reset",
                orientation=None,
                standing_preferences=None,
                environment_preference=None,
                updated_at=datetime.now(UTC).isoformat(),
            )
            _notify_snapshot_dirty(request)
        return AgentSettings()

    return application


def run() -> None:
    """Run the Coach Web ASGI application with uvicorn."""
    settings = get_settings()
    uvicorn.run(
        "coach_web.app:create_app",
        factory=True,
        host=settings.APP_HOST,
        port=settings.APP_PORT,
        log_level=settings.LOG_LEVEL.lower(),
    )
