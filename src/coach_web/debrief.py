"""Post-session debrief — C2-encrypted capture & pending derivation (#189).

Story 3.1 (epic #161) completes the capture half of the debrief loop: after a
completed planned session, the athlete submits an RPE (1–10) with optional
free-text notes, and the debrief persists in the ``debriefs`` table (MADR-008
class C2 — SENSITIVE health data, nLPD Art. 5(c)) with the notes AND the RPE
as Fernet ciphertext (the RPE column's encryption was restored by #243 after
a classification drift). The analysis half (planned-vs-executed + ICU
mirror) is Story 3.2; this module is deliberately ICU-free.

Encryption posture (MADR-008 X3 + security conditions C5/C6): the Fernet key
travels in ``DATA_ENCRYPTION_KEY`` (per-lane secret, loaded as
``pydantic.SecretStr``). A missing or invalid key raises
:class:`~coach_web.errors.EncryptionUnavailableError`, which the API boundary
maps to the fixed 503 ``{code, message}`` vocabulary — there is NO plaintext
fallback code path: the notes are encrypted here or not persisted at all.

Proactivity posture (MADR-0010): the pending derivation is a pure function of
(approved plan drafts, today, the athlete's debrief rows, the athlete's
dismissal flags) — completed (strictly past) non-rest day slots of approved
drafts without a debrief row for THIS athlete AND without a persisted
dismissal flag (#477). The coach digest injects the pending list (metadata
only: date + title) into the system prompt so the coach opens the debrief flow
with the ``request_rpe`` tool; the inline composer nudge renders from the same
derivation through the BOUNDED selection policy of #476
(:func:`select_debrief_nudge_payload`): at most one fresh, highest-priority
nudge plus a remainder count — never an unbounded banner array, and never an
LLM call. Since #478 BOTH consumers share one freshness filter
(:func:`filter_fresh_pending`), closing the S1-routed deferral: a stale
session can no longer open the RPE flow from the coach prompt while the bar
stays silent.

Quick rate (#478, epic #474 S3): the compact bar's four chips save through
:data:`QUICK_RATE_RPE` (the documented chip → RPE rubric) and the SAME
encrypted repository call as the full check-in; the anomaly affordance is
:func:`is_significant_divergence`, a pure rubric over the prescribed zone of
the plan's day row — never an automatic chat turn.

Dismissal (#477): the athlete's explicit "do not nudge this session again"
decision persists in ``debrief_dismissal_flags`` — metadata only (athlete,
planned-session key, timestamp; MADR-008 C3), idempotent per (athlete,
session). A dismissal is NOT a debrief: the adherence metric and the
divergence digest keep consuming only real ``debriefs`` rows.

Per-athlete isolation (#189 AC4): every query is scoped by ``athlete_id`` —
derived from the authenticated session email (auth-enabled lanes) or the
single local athlete default (auth-disabled dev/qa lanes). Athlete B cannot
read or write athlete A's debriefs.

Weekly adherence metric (#234, epic #213 S4): the debrief-save path is also
the metric's event-driven write trigger — :func:`upsert_week_adherence`
recomputes the ISO week of the debriefed session from the existing DB
compliance data (approved drafts' day rows vs the athlete's debriefs) and
upserts the C3 ``week_adherence`` row (COUNTS AND PERCENTAGES ONLY — no
health content; the pure computation lives in :mod:`coach_web.analysis`).
"""

import hashlib
import logging
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Literal

from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import CheckConstraint, Float, Integer, Text, UniqueConstraint, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from coach_web.analysis import WeekAdherenceMetric, compute_week_adherence, iso_week_key
from coach_web.auth.whitelist import normalize_email
from coach_web.config import Settings
from coach_web.db import Base
from coach_web.errors import (
    EncryptionReason,
    EncryptionUnavailableError,
    MirrorReason,
)
from coach_web.microcycle import (
    MAX_SESSION_TITLE_LENGTH,
    PlanDraftRow,
    _digest_single_line,
    week_bounds,
)
from coach_web.models import validate_iso_date

logger = logging.getLogger(__name__)

DEFAULT_ATHLETE_ID = 1
"""Athlete id for auth-disabled lanes (dev/qa): the single local athlete."""

MAX_DEBRIEF_NOTES_LENGTH = 2000
"""Cap on the optional free-text debrief notes (prompt-injection surface bound)."""

PENDING_DEBRIEF_DIGEST_HEADER = (
    "Pending session debriefs (the athlete completed these planned sessions "
    "without a debrief — greet the athlete by opening the check-in for the "
    "most recent one with the request_rpe tool, asking how the session went):"
)
"""System-prompt header for the pending-debrief digest (MADR-0010 greeting hook)."""

_REST_DAY_LOAD = "—"
"""The load-column marker build_week_markdown renders for rest days."""

_DAY_ROW_PATTERN = re.compile(
    r"^\|\s*(?:mon|tue|wed|thu|fri|sat|sun)\s*"
    r"\|\s*(?P<date>\d{4}-\d{2}-\d{2})\s*"
    r"\|\s*(?P<title>.+?)\s*"
    r"\|\s*(?P<focus>.*?)\s*"
    r"\|\s*(?P<load>.*?)\s*"
    r"\|\s*(?P<duration>.*?)\s*\|\s*$"
)
"""Day-table row shape rendered by :func:`coach_web.microcycle.build_week_markdown`."""


class DebriefSaveRequest(BaseModel):
    """Payload for ``POST /api/debrief`` (#189 AC1).

    One structured submission per planned session: the RPE is a strict
    integer 1–10 and the optional notes are length-capped. The notes are
    encrypted at the persistence boundary — they exist in plaintext only
    inside the request handling process, never at rest and never in a
    response, log or SSE payload (nLPD).

    ``mirror_to_icu`` is the athlete's explicit, per-save consent to mirror
    the debrief to Intervals.icu as a session comment (#190 AC3): strictly
    opt-in (default ``False`` — the plain save never touches ICU), and the
    mirror itself is non-blocking on the save (the debrief is durable before
    the mirror starts).
    """

    plan_session_key: str = Field(
        ...,
        description="Planned-session key (the session's ISO date, YYYY-MM-DD)",
    )
    rpe: int = Field(
        ...,
        ge=1,
        le=10,
        strict=True,
        description="Session RPE, 1 (effortless) to 10 (maximal effort)",
    )
    notes: str | None = Field(
        default=None,
        max_length=MAX_DEBRIEF_NOTES_LENGTH,
        description="Optional free-text session notes (stored Fernet-encrypted)",
    )
    mirror_to_icu: bool = Field(
        default=False,
        description=(
            "Athlete's explicit per-save consent to mirror this debrief to "
            "Intervals.icu as a session comment (#190 AC3) — strictly opt-in."
        ),
    )

    @field_validator("plan_session_key")
    @classmethod
    def _validate_plan_session_key(cls, value: str) -> str:
        """Validate the key as a real ISO calendar date (shared rule)."""
        return validate_iso_date(value) or value


class DebriefSaveResponse(BaseModel):
    """Response payload for ``POST /api/debrief`` (201).

    Metadata only — the notes are never echoed back (nLPD posture: the
    athlete just wrote them; the confirmation carries no copy). The optional
    ``mirror`` outcome rides along when the athlete asked for the ICU
    session-comment mirror (#190 AC3): ``None`` when no mirror was
    requested, so the pre-#190 body shape is byte-identical on that path.
    The optional ``week_adherence`` (#234 AC3) rides along when the
    debriefed session's ISO week has planned sessions — the metric computed
    and upserted on this same save path; ``None`` (excluded from the body)
    keeps the pre-#234 shape byte-identical when the week has no planned
    sessions or the best-effort upsert degraded.
    """

    status: Literal["saved"] = Field(..., description="Fixed confirmation status")
    plan_session_key: str = Field(..., description="The debriefed session key")
    rpe: int = Field(..., ge=1, le=10, description="The stored RPE")
    mirror: "DebriefMirrorOutcome | None" = Field(
        default=None,
        description=(
            "ICU session-comment mirror outcome (#190 AC3) — present only when "
            "the athlete asked for the mirror; None keeps the body shape "
            "byte-identical to the pre-#190 contract."
        ),
    )
    week_adherence: WeekAdherenceMetric | None = Field(
        default=None,
        description=(
            "The debriefed session's ISO-week plan adherence (#234) — counts "
            "and percentage only (C3); None when the week has no planned "
            "sessions (no metric row) or the best-effort upsert degraded."
        ),
    )


class DebriefMirrorOutcome(BaseModel):
    """The debrief ICU session-comment mirror outcome (#190 AC3).

    ``status`` is ``mirrored`` when the comment was posted upstream and
    ``failed`` otherwise; ``code`` carries the fixed-vocabulary reason on
    failure (``None`` when mirrored); ``message`` is the fixed friendly
    text — always leading with the saved-confirmation so a mirror failure
    can never read as a lost debrief.
    """

    status: Literal["mirrored", "failed"]
    code: MirrorReason | None = None
    message: str


class PendingDebrief(BaseModel):
    """One completed planned session awaiting this athlete's debrief (#189 AC3).

    Metadata only (MADR-0010 privacy posture): date, title and the PLANNED
    load of the draft slot — never telemetry, never another athlete's debrief
    content, never notes or RPE. The planned load (``planned_tss``) is C3
    workout metadata: since #478 it rides the wire as the compact bar's key
    metric (AC2 memory anchor) AND stays the server-side same-day priority
    signal of the nudge ordering rubric (#476 AC3).

    ``prescribed_zone`` is the planned-intensity signal the quick-rate anomaly
    rubric reads (#478 AC4) — server-side only (excluded from the wire): the
    bar never needs it, the endpoint resolves it from the draft row.
    """

    plan_session_key: str = Field(..., description="The session's ISO date (YYYY-MM-DD)")
    session_title: str = Field(..., description="Planned session title from the draft")
    planned_tss: float | None = Field(
        default=None,
        description=(
            "Planned session load (TSS) from the draft's day row — the "
            "compact bar's key metric (#478 AC2) and the server-side "
            "same-day priority signal of the nudge rubric (#476 AC3); None "
            "when the cell is not numeric."
        ),
    )
    prescribed_zone: int | None = Field(
        default=None,
        exclude=True,
        description=(
            "Highest planned training zone (1-6) parsed from the day row's "
            "Focus/Zones cell — the quick-rate anomaly rubric's prescribed "
            "intensity (#478 AC4). None when the row carries no zone token "
            "and no endurance keyword. Excluded from the wire."
        ),
    )


class PendingDebriefResponse(BaseModel):
    """Response payload for ``GET /api/debrief/pending`` (#189 AC3, #476 AC4).

    A BOUNDED structure: at most one ``primary_nudge`` plus the count of the
    further eligible sessions. The former unbounded ``pending`` banner array
    is gone (#476) — the composer can never render a stack of reminder cards
    from this payload.
    """

    primary_nudge: PendingDebrief | None = Field(
        default=None,
        description="The single inline nudge, or None when nothing is fresh.",
    )
    remaining_count: int = Field(
        default=0,
        ge=0,
        description="Eligible unrated sessions beyond the primary nudge.",
    )


class DebriefNudgeDismissRequest(BaseModel):
    """Payload for ``POST /api/debrief/nudge/dismiss`` (#477 AC1).

    One planned-session key — the dismissed nudge's ``plan_session_key``.
    The key is validated as a real ISO calendar date (the shared rule); the
    write itself is idempotent and scoped to the requesting athlete.
    """

    plan_session_key: str = Field(
        ...,
        description="Planned-session key of the dismissed nudge (YYYY-MM-DD)",
    )

    @field_validator("plan_session_key")
    @classmethod
    def _validate_plan_session_key(cls, value: str) -> str:
        """Validate the key as a real ISO calendar date (shared rule)."""
        return validate_iso_date(value) or value


class DebriefNudgeDismissResponse(BaseModel):
    """Response payload for the dismissal endpoints (#477 AC1/AC3).

    ``dismissed_count`` is the number of NEW dismissal rows this call wrote
    (0 for an idempotent repeat or an empty Skip-all set) — metadata only,
    no session titles are echoed.
    """

    status: Literal["dismissed"] = Field(..., description="Fixed confirmation status")
    dismissed_count: int = Field(
        ...,
        ge=0,
        description="Newly persisted dismissal rows (idempotent repeats count 0).",
    )


QuickRate = Literal["easy", "on_target", "tough", "wrecked"]
"""The quick-rate chip vocabulary (#478 AC2) — a closed enum, never free text."""


class DebriefQuickRateRequest(BaseModel):
    """Payload for ``POST /api/debrief/quick-rate`` (#478 AC3).

    One chip click: the planned-session key plus the rated chip. The chip is
    mapped SERVER-SIDE to the fixed RPE of :data:`QUICK_RATE_RPE` (the
    documented rubric) and persisted through the SAME encrypted repository
    call as the full check-in — the plaintext RPE never reaches the SQL
    layer. There is no notes field: the quick path is deliberately one click.
    """

    plan_session_key: str = Field(
        ...,
        description="Planned-session key of the rated session (YYYY-MM-DD)",
    )
    rating: QuickRate = Field(
        ...,
        description="The clicked chip: easy, on_target, tough or wrecked",
    )

    @field_validator("plan_session_key")
    @classmethod
    def _validate_plan_session_key(cls, value: str) -> str:
        """Validate the key as a real ISO calendar date (shared rule)."""
        return validate_iso_date(value) or value


class DebriefQuickRateResponse(BaseModel):
    """Response payload for ``POST /api/debrief/quick-rate`` (#478 AC3/AC4).

    Metadata only — no notes exist on this path. ``next_nudge`` is the
    recomputed bounded payload (freshness TTL + budget 1), so the bar can
    advance to the next eligible nudge — or disappear — in a single round
    trip. ``discuss_with_coach`` is the server-computed anomaly verdict
    (:func:`is_significant_divergence`): True only when the rating diverges
    significantly from the prescribed intensity, so a normal rating can never
    spawn a chat turn. ``week_adherence`` mirrors the full save path
    (counts/percentages only, C3) and is ``None`` when the week has no
    planned sessions or the best-effort upsert degraded.
    """

    status: Literal["saved"] = Field(..., description="Fixed confirmation status")
    plan_session_key: str = Field(..., description="The rated session key")
    rpe: int = Field(..., ge=1, le=10, description="The stored RPE (decrypted server-side)")
    next_nudge: PendingDebriefResponse = Field(
        ...,
        description="The recomputed bounded nudge payload after this save.",
    )
    discuss_with_coach: bool = Field(
        ...,
        description=(
            "True when the rating diverges significantly from the prescribed "
            "intensity (#478 AC4) — the bar offers a non-blocking single-click "
            "discuss affordance; never an automatic chat turn."
        ),
    )
    week_adherence: WeekAdherenceMetric | None = Field(
        default=None,
        description=(
            "The rated session's ISO-week plan adherence (#234) — counts and "
            "percentage only (C3); None when the week has no planned sessions "
            "or the best-effort upsert degraded."
        ),
    )


class RpeRequest(BaseModel):
    """The coach's ``request_rpe`` tool payload (SSE ``rpe_request`` event).

    The coach opens the debrief flow for one session (MADR-0010); the UI
    renders the RPE stepper card from this payload. Strictly validated
    server-side — never trust agent-emitted values.
    """

    plan_session_key: str = Field(
        ...,
        description="Planned-session key (the session's ISO date, YYYY-MM-DD)",
    )
    session_title: str = Field(
        ...,
        min_length=1,
        max_length=MAX_SESSION_TITLE_LENGTH,
        description="Session title shown on the check-in card",
    )

    @field_validator("plan_session_key")
    @classmethod
    def _validate_plan_session_key(cls, value: str) -> str:
        """Validate the key as a real ISO calendar date (shared rule)."""
        return validate_iso_date(value) or value


class DebriefRow(Base):
    """ORM model for the ``debriefs`` table (MADR-008 C2 — encrypted notes & RPE).

    #243 (MADR-0008 classification-drift fix): the RPE column follows the
    exact ``notes_encrypted`` pattern — a nullable Text carrying the Fernet
    token of the string-form RPE, encrypted on write and decrypted on read
    with the same ``DATA_ENCRYPTION_KEY``. The former numeric range CHECK is
    gone (a ciphertext column cannot carry ``rpe BETWEEN 1 AND 10``); the
    1–10 bound is enforced at the Pydantic boundary
    (:class:`DebriefSaveRequest`).
    """

    __tablename__ = "debriefs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    athlete_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    session_external_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    plan_session_key: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    rpe: Mapped[str | None] = mapped_column(Text, nullable=True)
    notes_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)


class DebriefDismissalRow(Base):
    """ORM model for ``debrief_dismissal_flags`` (#477, MADR-0010).

    The persisted "do not nudge this session again" decision — METADATA
    ONLY (MADR-008 C3): athlete, planned-session key and the dismissal
    timestamp. No RPE, notes or wellness value has a column here; the C2
    health content stays in :class:`DebriefRow`. A dismissal is NOT a
    debrief — adherence and divergence keep consuming real ``debriefs``
    rows only. The UNIQUE (athlete_id, plan_session_key) pair makes the
    write idempotent; migration 0010 declares the same constraint (keep the
    two in sync).
    """

    __tablename__ = "debrief_dismissal_flags"

    __table_args__ = (
        UniqueConstraint(
            "athlete_id",
            "plan_session_key",
            name="uq_debrief_dismissal_athlete_session",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    athlete_id: Mapped[int] = mapped_column(Integer, nullable=False)
    plan_session_key: Mapped[str] = mapped_column(Text, nullable=False)
    dismissed_at: Mapped[str] = mapped_column(Text, nullable=False)


class WeekAdherenceRow(Base):
    """ORM model for the ``week_adherence`` table (#234, MADR-008 C3).

    One ISO week's plan-adherence metric per athlete — COUNTS AND
    PERCENTAGES ONLY: no RPE, no notes, no wellness values ever join this
    row (the C3 classification stays honest; health content remains in the
    C2 ``debriefs`` table).
    """

    __tablename__ = "week_adherence"
    # The percentage CHECK below is the ORM mirror of migration 0005's CHECK
    # (both hardcoded deliberately — migrations stay self-contained, never
    # importing application symbols); keep the two in sync.
    __table_args__ = (
        CheckConstraint("adherence_pct BETWEEN 0 AND 100", name="ck_week_adherence_pct_range"),
        UniqueConstraint("athlete_id", "week_key", name="uq_week_adherence_athlete_week"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    athlete_id: Mapped[int] = mapped_column(Integer, nullable=False)
    week_key: Mapped[str] = mapped_column(Text, nullable=False)
    planned_count: Mapped[int] = mapped_column(Integer, nullable=False)
    completed_count: Mapped[int] = mapped_column(Integer, nullable=False)
    adherence_pct: Mapped[float] = mapped_column(Float, nullable=False)
    computed_at: Mapped[str] = mapped_column(Text, nullable=False)


def athlete_id_from_email(email: str | None) -> int:
    """Resolve the request's athlete id from the session email (#189 AC4).

    Auth-disabled lanes (no session email) map to the single local athlete.
    Auth-enabled requests derive a stable positive id from the canonical
    email form — a pseudonymization that also keeps the email out of the
    database. Different emails map to different ids, so every debrief query
    scoped by ``athlete_id`` is isolated per athlete.
    """
    if not email:
        return DEFAULT_ATHLETE_ID
    digest = hashlib.sha256(normalize_email(email).encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big")


def resolve_data_encryption_key(settings: Settings) -> bytes:
    """Resolve the raw ``DATA_ENCRYPTION_KEY`` bytes — the single key path (#301 SEC-296-04).

    Both :func:`build_debrief_cipher` (C2 field encryption) and the
    maintenance backup/restore CLI read the key through this one resolver,
    so exactly one place touches the secret.

    Raises:
        EncryptionUnavailableError: when the key is missing (empty). The
            message names the env var, never its value (nLPD).
    """
    key = settings.DATA_ENCRYPTION_KEY.get_secret_value()
    if not key:
        raise EncryptionUnavailableError(
            EncryptionReason.KEY_UNAVAILABLE, "DATA_ENCRYPTION_KEY is not configured"
        )
    return key.encode("utf-8")


def build_debrief_cipher(settings: Settings) -> Fernet:
    """Build the Fernet cipher from ``DATA_ENCRYPTION_KEY`` (#189 AC2).

    Raises:
        EncryptionUnavailableError: when the key is missing (empty) or not a
            valid Fernet key. The technical message names the env var, never
            its value; the boundary maps the typed reason to the fixed 503
            vocabulary. There is no plaintext fallback.
    """
    key = resolve_data_encryption_key(settings)
    try:
        return Fernet(key)
    except ValueError as exc:
        raise EncryptionUnavailableError(
            EncryptionReason.KEY_UNAVAILABLE, "DATA_ENCRYPTION_KEY is not a valid Fernet key"
        ) from exc


def _utc_now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string (MADR-008 convention)."""
    return datetime.now(UTC).isoformat()


def encrypt_rpe(cipher: Fernet, rpe: int) -> str:
    """Encrypt the RPE to its Fernet token (#243, MADR-0008 C2).

    The exact ``notes_encrypted`` write pattern applied to the string form
    of the RPE: the plaintext integer never reaches the SQL layer, so no
    database file (main or WAL) can ever contain it. Fernet is
    non-deterministic — equal RPEs encrypt to different tokens.
    """
    return cipher.encrypt(str(rpe).encode("utf-8")).decode("ascii")


def decrypt_rpe(cipher: Fernet, token: str) -> int:
    """Decrypt a stored RPE token back to its integer value (#243).

    The read-side mirror of :func:`encrypt_rpe`: the API surface keeps
    consuming INTEGER RPE — decryption happens server-side, and neither the
    token nor the plaintext value is ever logged.
    """
    return int(cipher.decrypt(token.encode("ascii")).decode("utf-8"))


async def save_debrief(
    session: AsyncSession,
    *,
    athlete_id: int,
    payload: DebriefSaveRequest,
    cipher: Fernet,
    preserve_notes: bool = False,
) -> DebriefRow:
    """Persist one debrief (upsert per athlete + session key) and commit.

    The notes AND the RPE are encrypted HERE (#243) — the plaintext never
    reaches the SQL layer, so no database file (main or WAL) can ever
    contain it (AC1). A re-submission for the same athlete + session key
    updates the stored RPE and notes (idempotent retries; one debrief per
    session per athlete).

    ``preserve_notes`` is the quick-rate call site's guard (#478 review): the
    chip path carries NO notes field, so re-rating an already-checked-in
    session (stale bar, second tab, direct call) must not NULL the athlete's
    encrypted note. With ``preserve_notes=True`` an update keeps the existing
    ``notes_encrypted`` ciphertext byte-identical whenever the payload
    carries no notes; an explicit note still overwrites (the full check-in
    contract is unchanged).
    """
    result = await session.execute(
        select(DebriefRow).where(
            DebriefRow.athlete_id == athlete_id,
            DebriefRow.plan_session_key == payload.plan_session_key,
        )
    )
    row = result.scalar_one_or_none()
    notes_ciphertext = (
        cipher.encrypt(payload.notes.encode("utf-8")).decode("ascii")
        if payload.notes is not None
        else None
    )
    rpe_token = encrypt_rpe(cipher, payload.rpe)
    now = _utc_now_iso()
    if row is None:
        row = DebriefRow(
            athlete_id=athlete_id,
            session_external_id=None,
            plan_session_key=payload.plan_session_key,
            rpe=rpe_token,
            notes_encrypted=notes_ciphertext,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
    else:
        row.rpe = rpe_token
        if not (preserve_notes and payload.notes is None):
            row.notes_encrypted = notes_ciphertext
        row.updated_at = now
    await session.commit()
    return row


def _parse_load_cell(cell: str) -> float | None:
    """Parse the day row's TSS cell, degrading to ``None`` when not numeric.

    The cell is rendered by :func:`coach_web.microcycle.build_week_markdown`
    as the planned TSS; a non-numeric placeholder must not fabricate a value
    — such a session simply ranks last on its own day (#476 AC3 rubric).
    """
    try:
        return float(cell.strip())
    except ValueError:
        return None


_ENDURANCE_KEYWORDS = ("endurance", "easy", "recovery", "aerobic", "base")
"""Prose focus words that prescribe an endurance (Z1/Z2) session (#478 AC4).

The day row's Focus/Zones cell is free prose ("Endurance Z2", "Recovery ride").
An explicit zone token always wins; when there is none, one of these words
still expresses an easy prescription, so the anomaly rubric keeps working for
plans that describe intensity in words. No keyword and no token ⇒ no
prescription — the rubric then never invents a divergence.
"""

_ZONE_TOKEN_PATTERN = re.compile(r"\bz\s*([1-6])\b", re.IGNORECASE)
"""Zone token (Z1–Z6) inside the day row's Focus/Zones cell."""

ENDURANCE_ZONE_MAX = 2
"""Highest zone still counted as endurance-prescribed (#478 AC4 rubric)."""


def parse_prescribed_zone(focus_cell: str) -> int | None:
    """Derive the prescribed zone number from a day row's Focus/Zones cell (#478).

    The FINAL anomaly rubric, documented here as the single source of truth
    (AC4):

    1. Every explicit ``Z1``–``Z6`` token in the cell counts; the HIGHEST one
       wins (a "Z2–Z4" block prescribes Z4 work).
    2. Without a zone token, an endurance keyword (:data:`_ENDURANCE_KEYWORDS`
       — "endurance", "easy", "recovery", …) maps to Z2: the prescription is
       easy even when the planner wrote no zone numbers.
    3. Neither signal ⇒ ``None`` (no prescription). The rubric never invents
       one, so a bare "Skills session" can never raise a false alarm.
    """
    zones = [int(match.group(1)) for match in _ZONE_TOKEN_PATTERN.finditer(focus_cell)]
    if zones:
        return max(zones)
    lowered = focus_cell.lower()
    if any(keyword in lowered for keyword in _ENDURANCE_KEYWORDS):
        return ENDURANCE_ZONE_MAX
    return None


def parse_plan_day_rows(content: str) -> list[PendingDebrief]:
    """Extract the non-rest day slots from an approved draft's markdown (#189 AC3).

    The parser understands exactly the day-table shape
    :func:`coach_web.microcycle.build_week_markdown` renders; any other line
    (prose, foreign tables, malformed rows) fails safe to no session. Rest
    days carry no session to rate and never become pending. The plan-session
    key IS the day's ISO date — the local, stable identity of a planned
    session (``session_external_id`` stays reserved for the deferred ICU
    workout-link story: Story 3.2's mirror deliberately drops the resolved
    activity id — #194 AC1).
    """
    sessions: list[PendingDebrief] = []
    for line in content.splitlines():
        match = _DAY_ROW_PATTERN.match(line.strip())
        if match is None:
            continue
        if match.group("load") == _REST_DAY_LOAD:
            continue
        day_date = match.group("date")
        try:
            date.fromisoformat(day_date)
        except ValueError:
            continue
        sessions.append(
            PendingDebrief(
                plan_session_key=day_date,
                session_title=match.group("title"),
                planned_tss=_parse_load_cell(match.group("load")),
                prescribed_zone=parse_prescribed_zone(match.group("focus")),
            )
        )
    return sessions


async def list_pending_debriefs(
    session: AsyncSession,
    *,
    athlete_id: int,
    today: date,
) -> list[PendingDebrief]:
    """Derive the athlete's pending debriefs (#189 AC3, MADR-0010, #477).

    Pending = day slots of APPROVED plan drafts strictly before ``today``
    (the local proxy for "completed" — the ICU completion marking arrives
    with Story 3.2) that have no debrief row for THIS athlete AND no
    persisted dismissal flag for THIS athlete (#477 AC2) — a dismissed
    session never resurfaces as a nudge, on any later reload or login.
    Ordered oldest first; ``today`` is injected so callers own the clock
    boundary.
    """
    result = await session.execute(
        select(PlanDraftRow).where(PlanDraftRow.status == "approved").order_by(PlanDraftRow.id)
    )
    candidates: dict[str, PendingDebrief] = {}
    for row in result.scalars().all():
        for candidate in parse_plan_day_rows(row.content):
            candidates[candidate.plan_session_key] = candidate
    completed = [
        candidate for key, candidate in candidates.items() if date.fromisoformat(key) < today
    ]
    if not completed:
        return []
    debriefed = await session.execute(
        select(DebriefRow.plan_session_key).where(DebriefRow.athlete_id == athlete_id)
    )
    done_keys = {key for (key,) in debriefed.all()}
    dismissed = await session.execute(
        select(DebriefDismissalRow.plan_session_key).where(
            DebriefDismissalRow.athlete_id == athlete_id
        )
    )
    dismissed_keys = {key for (key,) in dismissed.all()}
    pending = [
        candidate
        for candidate in completed
        if candidate.plan_session_key not in done_keys
        and candidate.plan_session_key not in dismissed_keys
    ]
    pending.sort(key=lambda item: item.plan_session_key)
    return pending


async def dismiss_debrief_nudges(
    session: AsyncSession,
    *,
    athlete_id: int,
    plan_session_keys: Sequence[str],
) -> int:
    """Persist dismissal flags for the given session keys (#477 AC1/AC3).

    One statement, one row per (athlete, session): a single atomic
    conflict-tolerant insert (SQLite ``ON CONFLICT DO NOTHING`` on the
    UNIQUE ``(athlete_id, plan_session_key)`` pair). A repeated dismissal —
    or the loser of a concurrent double-click race — is an idempotent no-op
    rather than an ``IntegrityError`` (no spurious 503), and ``RETURNING``
    reports exactly the NEWLY written keys. Returns that count (0 when every
    key was already dismissed, or the set is empty). The write is metadata
    only: no cipher is involved and no ``debriefs`` row is ever created — a
    dismissed session stays unrated.

    Callers own the key set: ``POST /api/debrief/nudge/dismiss`` passes the
    one visible ``plan_session_key``; ``.../dismiss-all`` passes the whole
    pending backlog (derived server-side — never client-supplied, since the
    bounded payload only exposes the primary nudge).
    """
    keys = sorted(set(plan_session_keys))
    if not keys:
        return 0
    now = _utc_now_iso()
    statement = (
        sqlite_insert(DebriefDismissalRow)
        .values(
            [
                {
                    "athlete_id": athlete_id,
                    "plan_session_key": key,
                    "dismissed_at": now,
                }
                for key in keys
            ]
        )
        .on_conflict_do_nothing(index_elements=["athlete_id", "plan_session_key"])
        .returning(DebriefDismissalRow.plan_session_key)
    )
    result = await session.execute(statement)
    written = list(result.scalars().all())
    await session.commit()
    return len(written)


# ---------------------------------------------------------------------------
# Inline composer nudge policy (#476, epic #474 S1) — budget, TTL, ordering
# ---------------------------------------------------------------------------

NUDGE_BUDGET = 1
"""Inline composer nudge budget (#476 AC1) — at most one nudge per payload."""


def _session_age_hours(plan_session_key: str, today: date) -> float:
    """Age of a planned session in hours, anchored at its own midnight (#476 AC2).

    Plan-session keys are calendar dates, so the freshness window's
    granularity is a whole day: a session dated ``D`` is
    ``(today - D).days * 24`` hours old at *today's* midnight. No wall-clock
    time is ever invented for a date-only key (a D-3 session can therefore be
    up to ~95h old in real time and still be eligible at the 72h default).
    """
    return (today - date.fromisoformat(plan_session_key)).days * 24.0


def filter_fresh_pending(
    pending: Sequence[PendingDebrief],
    *,
    today: date,
    freshness_hours: float,
) -> list[PendingDebrief]:
    """Keep the candidates inside the freshness window (#476 AC2, #478).

    A PURE function shared by BOTH consumers of the pending derivation since
    #478 — the inline nudge selection and the coach-prompt digest. Sharing one
    filter closes the S1-routed deferral: the digest used the unfiltered list,
    so a months-old unrated session could still open the request_rpe flow
    from the chat prompt while the inline bar (correctly) stayed silent. Input
    order is preserved and the caller's sequence is never mutated.
    """
    return [
        item
        for item in pending
        if _session_age_hours(item.plan_session_key, today) <= freshness_hours
    ]


def select_debrief_nudge_payload(
    pending: Sequence[PendingDebrief],
    *,
    today: date,
    freshness_hours: float,
) -> PendingDebriefResponse:
    """Select the single inline debrief nudge from the pending candidates (#476).

    A PURE function of (candidates, today, the freshness window): no LLM
    invocation, no I/O and no clock read (AC5) — the endpoint owns those.
    It never mutates ``pending``.

    Policy — the ordering rubric (AC1–AC4):

    1. **Freshness (AC2).** Age is measured from the session date's midnight
       to *today's* midnight (whole days, so a date-only key is never given an
       invented wall-clock time). A candidate is eligible while
       ``age <= freshness_hours``; at the 72h default the strictly-past
       pending set therefore keeps yesterday, D-2 and D-3 and excludes D-4
       and older. The window is injected from
       ``Settings.DEBRIEF_NUDGE_FRESHNESS_HOURS``.
    2. **Newest first (AC3).** Eligible sessions rank by session date
       descending — the most recent memory is the most reliable one.
    3. **Same-day tie-break (AC3).** Two slots on the same date rank by
       planned load (``planned_tss``) descending: a key/intense session
       outranks a routine endurance one. A slot whose load cell is not
       numeric ranks last on its day (a genuine numeric ``0`` still outranks
       an unknown load). NOTE: the endpoint's pending derivation keys
       candidates by date, so at most one slot per date reaches this selector
       today — the tie-break is a documented, unit-tested rule of the policy,
       not a live end-to-end path (S2/S3: do not assume one).
    4. **Budget (AC1/AC4).** Only the top-ranked candidate becomes
       ``primary_nudge`` (or ``None``); every other eligible session
       collapses into ``remaining_count`` — the payload never carries an
       unbounded banner array.
    """
    eligible = filter_fresh_pending(pending, today=today, freshness_hours=freshness_hours)
    eligible.sort(
        key=lambda item: (
            item.plan_session_key,
            item.planned_tss is not None,
            item.planned_tss or 0.0,
        ),
        reverse=True,
    )
    selected = eligible[:NUDGE_BUDGET]
    return PendingDebriefResponse(
        primary_nudge=selected[0] if selected else None,
        remaining_count=len(eligible) - len(selected),
    )


# ---------------------------------------------------------------------------
# Quick-rate rubric (#478, epic #474 S3) — chip → RPE, anomaly verdict
# ---------------------------------------------------------------------------

QUICK_RATE_RPE: dict[str, int] = {
    "easy": 2,
    "on_target": 5,
    "tough": 8,
    "wrecked": 10,
}
"""The documented chip → RPE rubric (#478 AC2/AC3).

The four chips are coarse buckets on the 1–10 RPE scale: Easy = 2 (very light
— "I could talk the whole way"), On target = 5 (moderate — the prescribed
effort), Tough = 8 (strong — voice breaking, sustainable only briefly),
Wrecked = 10 (maximal — could not repeat it). The mapping is applied
SERVER-SIDE and the value is persisted through the same encrypted write as
the full check-in, so the numeric RPE never exists in plaintext at rest.
"""

ANOMALY_MIN_RPE = 8
"""Lowest RPE that counts as a significant divergence (#478 AC4 rubric).

Tough (8) and Wrecked (10) are the two chips above this floor — the exact
example of the AC ("Zone 2 endurance rated Tough/Wrecked"). Easy (2) and
On target (5) can never trip it.
"""


def is_significant_divergence(*, prescribed_zone: int | None, rpe: int) -> bool:
    """Whether a quick rating diverges significantly from the prescription (#478 AC4).

    The FINAL rubric (single source of truth; the constants above are its
    parameters):

    1. The prescribed intensity comes from the day row's Focus/Zones cell via
       :func:`parse_prescribed_zone` (highest explicit zone token, endurance
       keyword fallback to Z2).
    2. **Endurance-prescribed** sessions (zone ≤ :data:`ENDURANCE_ZONE_MAX`,
       i.e. Z1/Z2) rated at or above :data:`ANOMALY_MIN_RPE` (Tough/Wrecked)
       are the anomaly class: an easy ride that felt that hard is a signal
       worth discussing (fatigue, illness, life stress — a coaching question,
       not an error).
    3. **No prescription** (``None``) is never an anomaly: the rubric never
       invents a baseline, so a bare "Skills session" stays silent.
    4. **Hard prescriptions** (zone ≥ Z3) rated hard are EXPECTED — a
       threshold/VO2 session rated Tough is not a divergence.

    The verdict drives only a NON-BLOCKING single-click "discuss with coach"
    affordance in the bar (#478 AC4): a normal rating never starts a chat turn.
    """
    if prescribed_zone is None:
        return False
    if prescribed_zone > ENDURANCE_ZONE_MAX:
        return False
    return rpe >= ANOMALY_MIN_RPE


async def find_prescribed_zone(
    session: AsyncSession,
    *,
    plan_session_key: str,
) -> int | None:
    """Resolve a session's prescribed zone from the approved drafts (#478 AC4).

    The quick-rate endpoint needs the planned intensity for the anomaly
    rubric; the bounded nudge payload deliberately carries no prescription,
    and the rating may arrive for a session that is no longer pending (a
    later correction), so the day rows of the approved drafts are scanned
    directly. A session absent from every approved draft yields ``None`` —
    the rubric's documented fail-safe.

    The LATEST approved draft wins (``id`` descending, returning on the first
    match): the pending derivation and the stream digest key candidates by
    date with later rows overwriting earlier ones, so a mid-week re-approval
    must not leave the bar showing the new title while the verdict still
    reflects the superseded prescription (#478 review).
    """
    result = await session.execute(
        select(PlanDraftRow)
        .where(PlanDraftRow.status == "approved")
        .order_by(PlanDraftRow.id.desc())
    )
    for row in result.scalars().all():
        for item in parse_plan_day_rows(row.content):
            if item.plan_session_key == plan_session_key:
                return item.prescribed_zone
    return None


async def upsert_week_adherence(
    session: AsyncSession,
    *,
    athlete_id: int,
    plan_session_key: str,
) -> WeekAdherenceMetric | None:
    """Recompute and persist the debriefed session's ISO-week adherence (#234).

    Event-driven on the debrief-save path (no background jobs, no new
    endpoints): the ISO week of ``plan_session_key`` is recomputed from the
    source rows — planned sessions from APPROVED plan drafts' day rows,
    completed sessions from THIS athlete's debrief rows — and upserted into
    ``week_adherence`` (counts/percentages only, C3). Idempotent per
    (athlete, week): a re-save updates the row, never duplicates it. A week
    with zero planned sessions writes no row (0/0 noise avoided) and the
    metric stays unclaimed.
    """
    week_key = iso_week_key(date.fromisoformat(plan_session_key))
    monday, sunday = week_bounds(week_key)
    drafts = await session.execute(select(PlanDraftRow).where(PlanDraftRow.status == "approved"))
    planned = {
        item.plan_session_key
        for draft in drafts.scalars().all()
        for item in parse_plan_day_rows(draft.content)
        if monday <= item.plan_session_key <= sunday
    }
    debriefed = await session.execute(
        select(DebriefRow.plan_session_key).where(DebriefRow.athlete_id == athlete_id)
    )
    metric = compute_week_adherence(week_key, planned, (key for (key,) in debriefed.all()))
    if metric is None:
        return None
    row = (
        await session.execute(
            select(WeekAdherenceRow).where(
                WeekAdherenceRow.athlete_id == athlete_id,
                WeekAdherenceRow.week_key == week_key,
            )
        )
    ).scalar_one_or_none()
    now = _utc_now_iso()
    if row is None:
        session.add(
            WeekAdherenceRow(
                athlete_id=athlete_id,
                week_key=metric.week_key,
                planned_count=metric.planned_count,
                completed_count=metric.completed_count,
                adherence_pct=metric.adherence_pct,
                computed_at=now,
            )
        )
    else:
        row.planned_count = metric.planned_count
        row.completed_count = metric.completed_count
        row.adherence_pct = metric.adherence_pct
        row.computed_at = now
    await session.commit()
    return metric


def pending_debrief_digest(pending: Sequence[PendingDebrief]) -> str | None:
    """Build the token-budgeted pending-debrief digest for the coach prompt.

    Metadata only — session keys and titles, never notes or RPE (nLPD; the
    notes are not even decrypted on this path). ``None`` when nothing is
    pending (graceful empty state: no digest section at all).
    """
    if not pending:
        return None
    lines = [f"- {item.plan_session_key}: {item.session_title}" for item in pending]
    return "\n".join([PENDING_DEBRIEF_DIGEST_HEADER, *lines])


def apply_pending_debrief_digest(
    system_prompt: str,
    pending: Sequence[PendingDebrief],
) -> str:
    """Append the pending-debrief digest to a base system prompt (MADR-0010).

    A no-op when nothing is pending — the prompt stays byte-identical, so
    the greeting hook can never degrade an unrelated turn.
    """
    digest = pending_debrief_digest(pending)
    if digest is None:
        return system_prompt
    return f"{system_prompt}\n\n{digest}"


# ---------------------------------------------------------------------------
# Divergence digest (#236, epic #213 S2) — plan-vs-reality context
# ---------------------------------------------------------------------------


DIVERGENCE_DIGEST_MAX_CHARS = 600
"""Hard character budget for the divergence digest (~150 tokens, C5)."""

DIVERGENCE_DIGEST_HEADER = (
    "Divergence digest for the approved week (plan vs executed — read-only "
    "facts; ground any mid-week adjustment the athlete requests in these):"
)
"""System-prompt header for the divergence digest (#236 AC1).

The digest is READ-ONLY context (MADR-0010 pull model, ADR-0010): it
proposes nothing itself — the coach uses the facts when the athlete asks
for a mid-week adjustment.
"""

SeverityBand = Literal["low", "moderate", "high"]
"""The fixed-vocabulary severity-chip labels (C-S2-3): a closed enum, never
free text. Mapped server-side from the stored RPE — the numeric value never
leaves the database (C-S2-1)."""


def rpe_severity_band(rpe: int) -> SeverityBand:
    """Map a stored RPE to its fixed-vocabulary severity band (C-S2-1).

    The mapping is total over the RPE domain (the ``debriefs`` CHECK bounds
    it to 1-10) and runs SERVER-SIDE: only the band label is ever emitted —
    the numeric RPE value stays in the database. Bands: 1-3 low, 4-6
    moderate, 7-10 high (7+ is the classic flagged-exertion range).
    """
    if rpe <= 3:
        return "low"
    if rpe <= 6:
        return "moderate"
    return "high"


class FlaggedExertionFact(BaseModel):
    """One flagged-exertion divergence fact (#236 AC1/AC4).

    Metadata + severity chip only: the session's ISO date, the planned
    title (collapsed to one safe line at build time, C-S2-7) and the
    server-mapped RPE severity band label. The numeric RPE value has no
    slot in the fact (C-S2-1) and no note text can ever reach it (C-S2-2).
    """

    plan_session_key: str = Field(..., description="The session's ISO date (YYYY-MM-DD).")
    session_title: str = Field(
        ...,
        description="Planned session title (single-line collapsed at build time).",
    )
    severity: SeverityBand = Field(
        ...,
        description="Server-mapped RPE severity band label (the severity chip).",
    )


class DivergenceDigest(BaseModel):
    """Plan-vs-reality divergence digest for the approved week (#236 AC1).

    A pure function of DB rows (the approved draft's day slots + this
    athlete's debrief rows) and the request-scoped ``today`` — the agent
    cannot influence the facts. Counts and severity chips only: no numeric
    RPE, no note text, no wellness values (C-S2-1/C-S2-2).
    """

    missed_count: int = Field(
        ...,
        ge=0,
        strict=True,
        description=(
            "Planned sessions so far (strictly before today) without a "
            "debrief row for this athlete."
        ),
    )
    flagged_count: int = Field(
        ...,
        ge=0,
        strict=True,
        description="Debriefed sessions whose RPE maps to the high severity band.",
    )
    flagged_sessions: list[FlaggedExertionFact] = Field(
        default_factory=list,
        description="Per-day flagged-exertion facts, chronological.",
    )

    @model_validator(mode="after")
    def _check_digest_invariants(self) -> "DivergenceDigest":
        """Counts are server-verified, never trusted (#165 posture).

        ``flagged_count`` must equal the fact list's length, and a digest
        with zero divergence is never constructed — the builder returns
        ``None`` for that case (no noise section in the prompt).
        """
        if self.flagged_count != len(self.flagged_sessions):
            raise ValueError("flagged_count must equal the number of flagged sessions")
        if self.missed_count == 0 and self.flagged_count == 0:
            raise ValueError("a divergence digest requires at least one divergence fact")
        return self


async def list_debrief_rpes(
    session: AsyncSession,
    *,
    athlete_id: int,
    cipher: Fernet,
) -> dict[str, int]:
    """Map this athlete's debrief session keys to their stored RPE (#236, #243).

    The projection selects ONLY ``plan_session_key`` and ``rpe`` — the
    ``notes_encrypted`` ciphertext column is never selected and never
    decrypted on this path (C-S2-2), so no note text can reach the digest.
    Since #243 the ``rpe`` column stores the Fernet token: each token is
    decrypted SERVER-SIDE here, so the digest keeps consuming INTEGER RPE.
    An unreadable row fails safe (#259 R5) — a NULL rpe OR a tampered
    non-NULL token (``InvalidToken``) yields no entry (the session drops
    out of the divergence facts and counts as missed) instead of crashing
    the turn; the skip is logged server-side, never the token itself.
    """
    result = await session.execute(
        select(DebriefRow.plan_session_key, DebriefRow.rpe).where(
            DebriefRow.athlete_id == athlete_id
        )
    )
    rpes: dict[str, int] = {}
    for key, token in result.all():
        if token is None:
            continue
        try:
            rpes[key] = decrypt_rpe(cipher, token)
        except InvalidToken:
            logger.warning(
                "Debrief RPE token for session key %s is undecryptable — skipping the row",
                key,
            )
    return rpes


def build_divergence_digest(
    *,
    planned: Sequence[PendingDebrief],
    debrief_rpes: Mapping[str, int],
    today: date,
) -> DivergenceDigest | None:
    """Derive the approved week's plan-vs-reality divergence digest (#236 AC1).

    ``planned`` carries the approved week's non-rest day slots (date + title
    — the :func:`parse_plan_day_rows` output for the approved draft's
    content); ``debrief_rpes`` maps this athlete's debrief session keys to
    their stored RPE. The diff is DATE-KEYED (C-S2-8, the
    ``adjusted_future_days``-style row-diff primitive — never title
    identity): a planned slot strictly before ``today`` without a debrief
    row is missed; a debriefed slot whose RPE maps to the ``high`` severity
    band is flagged. Debrief keys outside the planned slots never count
    (intersection semantics — a debrief for a session the plan no longer
    contains is not this week's divergence). ``today`` is ALWAYS injected by
    the caller — the request scope owns the clock boundary (N3).

    Returns ``None`` when the week shows no divergence (graceful empty
    state: no digest section at all).
    """
    today_iso = today.isoformat()
    past = [slot for slot in planned if slot.plan_session_key < today_iso]
    missed_count = sum(1 for slot in past if slot.plan_session_key not in debrief_rpes)
    flagged_sessions = [
        FlaggedExertionFact(
            plan_session_key=slot.plan_session_key,
            session_title=_digest_single_line(slot.session_title),
            severity=rpe_severity_band(debrief_rpes[slot.plan_session_key]),
        )
        for slot in past
        if slot.plan_session_key in debrief_rpes
        and rpe_severity_band(debrief_rpes[slot.plan_session_key]) == "high"
    ]
    if not missed_count and not flagged_sessions:
        return None
    return DivergenceDigest(
        missed_count=missed_count,
        flagged_count=len(flagged_sessions),
        flagged_sessions=flagged_sessions,
    )


def divergence_digest_text(digest: DivergenceDigest) -> str:
    """Render the token-budgeted divergence digest text for the coach prompt.

    Fact strings are assembled SERVER-SIDE from counts + enum labels only
    (C-S2-3): the counts line mirrors AC1's shape ("N sessions missed · M
    sessions flagged <band> exertion", the band label joined from the
    facts' severity chips) and each flagged session renders one line with
    its own chip. The per-day lines are appended while the whole digest
    stays within :data:`DIVERGENCE_DIGEST_MAX_CHARS` (DoS bound).
    """
    counts: list[str] = []
    if digest.missed_count:
        counts.append(
            f"{digest.missed_count} session{'s' if digest.missed_count != 1 else ''} missed"
        )
    if digest.flagged_count:
        bands = " and ".join(sorted({fact.severity for fact in digest.flagged_sessions}))
        counts.append(
            f"{digest.flagged_count} session{'s' if digest.flagged_count != 1 else ''} "
            f"flagged {bands} exertion"
        )
    lines = ["- " + " · ".join(counts)]
    for fact in digest.flagged_sessions:
        candidate = (
            f"- {fact.plan_session_key}: {fact.session_title} — flagged {fact.severity} exertion"
        )
        candidate_digest = "\n".join([DIVERGENCE_DIGEST_HEADER, *lines, candidate])
        if len(candidate_digest) > DIVERGENCE_DIGEST_MAX_CHARS:
            break
        lines.append(candidate)
    return "\n".join([DIVERGENCE_DIGEST_HEADER, *lines])


def apply_divergence_digest(system_prompt: str, digest: DivergenceDigest | None) -> str:
    """Append the divergence digest to a base system prompt (#236 AC5).

    A no-op when the week shows no divergence — the prompt stays
    byte-identical, so the digest can never degrade an unrelated turn.
    """
    if digest is None:
        return system_prompt
    return f"{system_prompt}\n\n{divergence_digest_text(digest)}"
