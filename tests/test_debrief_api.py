"""Debrief API contract: POST /api/debrief + GET /api/debrief/pending (#189).

Story 3.1 wires the encrypted capture path and the pending derivation into
the FastAPI boundary. The contract pinned here:

- ``POST /api/debrief`` answers 201 with metadata only (the notes are never
  echoed — nLPD) and persists the notes as Fernet ciphertext; NO plaintext
  notes bytes ever reach the database files (AC1);
- a missing or invalid ``DATA_ENCRYPTION_KEY`` answers 503 with the fixed
  ``{code, message}`` vocabulary (#189 AC2) — nothing is persisted and there
  is no plaintext fallback;
- malformed payloads keep the strict #142 generic 422 detail (the debrief
  path is NOT an owner-facing settings path — the reason vocabulary stays
  scoped to #181's endpoints and the encryption 503);
- auth middleware covers both routes (401 without a session, AC4) and the
  pending derivation is per-athlete (athlete B's view is computed from B's
  own debrief rows — athlete A's debriefs are invisible to B, AC4);
- the agent stream injects the pending-debrief digest into the system
  prompt when pending sessions exist (MADR-0010 greeting hook, AC3) and
  degrades to no digest on any persistence failure (graceful empty state).
"""

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from cryptography.fernet import Fernet, InvalidToken
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

import coach_web.app
from coach_web.agent import DEFAULT_SYSTEM_PROMPT, AgentEvent, apply_temporal_anchor
from coach_web.analysis import iso_week_key
from coach_web.app import _athlete_id_for_session, create_app
from coach_web.auth.middleware import SESSION_COOKIE
from coach_web.auth.tokens import create_session_token
from coach_web.config import get_settings
from coach_web.db import build_db_engine, build_session_factory
from coach_web.debrief import (
    DEFAULT_ATHLETE_ID,
    DebriefMirrorOutcome,
    athlete_id_from_email,
)
from coach_web.errors import MIRROR_REASON_MESSAGES, MirrorReason
from coach_web.microcycle import (
    DaySlot,
    PlanDraftRow,
    WeeklyPlanDraft,
    build_week_markdown,
    week_bounds,
)
from tests.conftest import AUTH_TEST_SESSION_SECRET

GENERIC_422_DETAIL = "Invalid request payload"

ENCRYPTION_503_BODY = {
    "code": "key_unavailable",
    "message": (
        "Encrypted storage is unavailable — the debrief was not saved. "
        "Check the DATA_ENCRYPTION_KEY configuration."
    ),
}

OWNER_EMAIL = "frederic.pitteloud@gmail.com"
OTHER_EMAIL = "other-athlete@example.com"

TEST_ENCRYPTION_KEY = Fernet.generate_key()
"""Per-module Fernet key — generated, never a committed literal (gitleaks)."""

TEST_CIPHER = Fernet(TEST_ENCRYPTION_KEY)


@pytest.fixture
def encryption_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inject a valid DATA_ENCRYPTION_KEY for the happy-path save tests."""
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", TEST_ENCRYPTION_KEY.decode("ascii"))


def _day(**overrides: object) -> DaySlot:
    """Return a valid day slot with optional overrides."""
    payload: dict[str, object] = {
        "day_of_week": "mon",
        "date": "2026-10-05",
        "session_title": "Easy spin",
        "focus": None,
        "zones": [],
        "planned_tss": 45,
        "duration_minutes": 60,
        "rest_day": False,
    }
    payload.update(overrides)
    return DaySlot.model_validate(payload)


def _week_draft(**overrides: object) -> WeeklyPlanDraft:
    """Return a valid weekly draft whose Monday is 2026-10-05 (ISO 2026-W41)."""
    payload: dict[str, object] = {
        "week_id": "2026-W41",
        "title": "Base week",
        "summary": "Endurance-focused base week.",
        "rationale": None,
        "days": [
            _day(day_of_week="mon", date="2026-10-05", session_title="Easy spin"),
            _day(
                day_of_week="tue",
                date="2026-10-06",
                session_title="Threshold 3x12",
                planned_tss=95,
                duration_minutes=80,
            ),
        ],
        "total_tss": 140,
        "hard_days": 1,
        "easy_days": 1,
    }
    payload.update(overrides)
    return WeeklyPlanDraft.model_validate(payload)


def _seed_approved_draft(db_path: Path, draft: WeeklyPlanDraft) -> None:
    """Persist one approved plan_drafts row through a dedicated engine."""

    async def _seed() -> None:
        engine = build_db_engine(str(db_path))
        factory = build_session_factory(engine)
        try:
            async with factory() as session:
                now = datetime.now(UTC).isoformat()
                week_start, week_end = week_bounds(draft.week_id)
                session.add(
                    PlanDraftRow(
                        week_start_date=week_start,
                        week_end_date=week_end,
                        content=build_week_markdown(draft),
                        status="approved",
                        created_at=now,
                        updated_at=now,
                    )
                )
                await session.commit()
        finally:
            await engine.dispose()

    asyncio.run(_seed())


_DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
"""ISO weekday labels for hand-dated slots (matches ``microcycle.DAY_NAMES``)."""


def _fresh_session_draft(
    *, days_ago: int, session_title: str, planned_tss: float, focus: str | None = None
) -> WeeklyPlanDraft:
    """A one-session approved draft dated ``days_ago`` before the real clock.

    The nudge freshness window is measured against the endpoint's real
    ``date.today()`` clock (#476 AC2), so the nudge-policy tests anchor
    their slots to the run date instead of the fixed 2026-10-05 fixture week.
    ``focus`` renders the day row's Focus/Zones cell — the prescribed
    intensity the quick-rate anomaly rubric reads (#478 AC4).
    """
    day_date = date.today() - timedelta(days=days_ago)
    return _week_draft(
        week_id=iso_week_key(day_date),
        days=[
            _day(
                day_of_week=_DAY_NAMES[day_date.weekday()],
                date=day_date.isoformat(),
                session_title=session_title,
                focus=focus,
                planned_tss=planned_tss,
            )
        ],
        total_tss=planned_tss,
        hard_days=1,
        easy_days=0,
    )


def _seed_fresh_session(
    db_path: Path,
    *,
    days_ago: int,
    session_title: str = "Threshold 3x12",
    planned_tss: float = 95,
    focus: str | None = None,
) -> str:
    """Seed one fresh one-session approved draft; returns its session key."""
    draft = _fresh_session_draft(
        days_ago=days_ago, session_title=session_title, planned_tss=planned_tss, focus=focus
    )
    _seed_approved_draft(db_path, draft)
    return draft.days[0].date


def _debrief_count(db_path: Path) -> int:
    """Count the debriefs rows straight from the database file."""
    with sqlite3.connect(db_path) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM debriefs").fetchone()[0])


def _debrief_rows(db_path: Path) -> list[tuple[int, str, str]]:
    """Return (athlete_id, plan_session_key, raw rpe column) for every row.

    #243: the raw column value is the stored Fernet token — the plaintext
    RPE never exists in the database (decrypt with the module cipher to
    compare values).
    """
    with sqlite3.connect(db_path) as conn:
        return [
            (int(row[0]), str(row[1]), str(row[2]))
            for row in conn.execute(
                "SELECT athlete_id, plan_session_key, rpe FROM debriefs ORDER BY id"
            ).fetchall()
        ]


def _debrief_notes_tokens(db_path: Path) -> list[tuple[str, str | None]]:
    """Return ``(plan_session_key, raw notes_encrypted)`` for every row.

    The notes column stores the Fernet token (#189/#243); Fernet is
    non-deterministic, so a byte-identical token across two writes is the
    strongest proof that a later write never touched the athlete's notes.
    """
    with sqlite3.connect(db_path) as conn:
        return [
            (str(row[0]), None if row[1] is None else str(row[1]))
            for row in conn.execute(
                "SELECT plan_session_key, notes_encrypted FROM debriefs ORDER BY id"
            ).fetchall()
        ]


def _stored_rpes(db_path: Path) -> list[int]:
    """Decrypt every stored RPE token with the module cipher (#243 AC2)."""
    return [
        int(TEST_CIPHER.decrypt(token.encode("ascii")).decode("utf-8"))
        for _, _, token in _debrief_rows(db_path)
    ]


def _dismissal_rows(db_path: Path) -> list[tuple[int, str]]:
    """Return ``(athlete_id, plan_session_key)`` for every dismissal row (#477)."""
    with sqlite3.connect(db_path) as conn:
        return [
            (int(row[0]), str(row[1]))
            for row in conn.execute(
                "SELECT athlete_id, plan_session_key FROM debrief_dismissal_flags "
                "ORDER BY plan_session_key"
            ).fetchall()
        ]


class _SystemPromptProbeAgent:
    """Stub agent echoing its system prompt back as token + done events."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.system_prompt = DEFAULT_SYSTEM_PROMPT

    async def __aenter__(self) -> "_SystemPromptProbeAgent":
        """Enter the agent context."""
        return self

    async def __aexit__(self, *args: Any) -> None:
        """Exit the agent context."""

    async def run(
        self,
        message: str,
        *,
        history: list[Any] | None = None,
        pre_emitted_outcomes: Sequence[str] = (),
    ) -> AsyncIterator[AgentEvent]:
        """Yield the system prompt so tests can assert on the injected digest."""
        yield AgentEvent(type="token", data={"text": self.system_prompt})
        yield AgentEvent(type="done", data={"message": self.system_prompt, "iterations": 1})


def _probe_client() -> TestClient:
    """Build a TestClient whose agent factory returns a fresh probe per request."""
    app = create_app()
    app.state.agent_factory = MagicMock(side_effect=lambda _settings: _SystemPromptProbeAgent())
    return TestClient(app)


def _extract_token_texts(body: str) -> str:
    """Extract token-event texts from an SSE body (single implementation)."""
    parts: list[str] = []
    for line in body.splitlines():
        if line.startswith("data:"):
            try:
                payload = json.loads(line[len("data:") :].strip())
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict) and payload.get("type") == "token":
                text = payload.get("data", {}).get("text")
                if isinstance(text, str):
                    parts.append(text)
    return "".join(parts)


def _extract_token_texts_tolerant(body: str) -> str:
    """_extract_token_texts over a body polluted with a malformed data line.

    The helper must skip junk frames (keep-alive comments, partial writes)
    without crashing — exercised here so the defensive branch stays covered.
    """
    return _extract_token_texts(body + "\ndata:not-json{{{\n")


class TestPostDebrief:
    """POST /api/debrief — the encrypted capture path (#189 AC1/AC2)."""

    def test_save_answers_201_with_metadata_only(self, migrated_db: Path, encryption_key) -> None:
        """The 201 body carries status/key/rpe — never the notes (nLPD)."""
        client = TestClient(create_app())

        response = client.post(
            "/api/debrief",
            json={"plan_session_key": "2026-10-06", "rpe": 7, "notes": "Felt strong."},
        )

        assert response.status_code == 201
        body = response.json()
        assert body == {"status": "saved", "plan_session_key": "2026-10-06", "rpe": 7}
        assert "Felt strong." not in response.text

    def test_save_persists_ciphertext_never_plaintext(
        self, migrated_db: Path, encryption_key
    ) -> None:
        """The notes AND the RPE land as Fernet ciphertext (#243 AC1/AC3)."""
        # AC3 (#259): the WAL scan is unconditional. The engine's NullPool
        # connections checkpoint and REMOVE the -wal side file on
        # commit-close, so a post-save scan would pass vacuously. Holding a
        # second WAL-mode connection open across the HTTP save keeps the
        # save's page images materialized in the side file, so the
        # plaintext-in-WAL claim is exercised for real; a genuinely absent
        # WAL fails the assert loud, never a silent skip.
        holder = sqlite3.connect(migrated_db)
        try:
            holder.execute("PRAGMA journal_mode=WAL").fetchone()
            holder.execute("SELECT count(*) FROM debriefs").fetchone()

            client = TestClient(create_app())

            response = client.post(
                "/api/debrief",
                json={"plan_session_key": "2026-10-06", "rpe": 7, "notes": "SECRET-NOTE-XYZ"},
            )

            assert response.status_code == 201
            assert _debrief_count(migrated_db) == 1
            db_raw = migrated_db.read_bytes()
            assert b"SECRET-NOTE-XYZ" not in db_raw
            assert b'"rpe": 7' not in db_raw
            wal_path = Path(str(migrated_db) + "-wal")
            assert wal_path.exists()
            wal_raw = wal_path.read_bytes()
            with sqlite3.connect(migrated_db) as conn:
                stored_notes = conn.execute("SELECT notes_encrypted FROM debriefs").fetchone()[0]
                stored_rpe = conn.execute("SELECT rpe FROM debriefs").fetchone()[0]
            assert str(stored_notes).startswith("gAAAA")
            # The RPE column carries the token too — never the plaintext value.
            assert stored_rpe != 7
            assert stored_rpe != "7"
            assert str(stored_rpe).startswith("gAAAA")
            # Positive control: the save's own write product is inside the
            # scanned window — the WAL scan can never pass vacuously.
            assert str(stored_rpe).encode("ascii") in wal_raw
            assert b"SECRET-NOTE-XYZ" not in wal_raw
            assert b'"rpe": 7' not in wal_raw
        finally:
            holder.close()

    def test_save_without_notes_persists_null(self, migrated_db: Path, encryption_key) -> None:
        """An optional-notes debrief persists a NULL notes column."""
        client = TestClient(create_app())

        response = client.post("/api/debrief", json={"plan_session_key": "2026-10-06", "rpe": 5})

        assert response.status_code == 201
        with sqlite3.connect(migrated_db) as conn:
            stored = conn.execute("SELECT notes_encrypted FROM debriefs").fetchone()[0]
        assert stored is None

    def test_resave_upserts_the_existing_row(self, migrated_db: Path, encryption_key) -> None:
        """A re-submission updates the row — never a duplicate (value decrypts)."""
        client = TestClient(create_app())
        client.post("/api/debrief", json={"plan_session_key": "2026-10-06", "rpe": 7})

        response = client.post("/api/debrief", json={"plan_session_key": "2026-10-06", "rpe": 9})

        assert response.status_code == 201
        rows = _debrief_rows(migrated_db)
        assert [(row[0], row[1]) for row in rows] == [(1, "2026-10-06")]
        assert _stored_rpes(migrated_db) == [9]

    def test_missing_key_answers_503_and_persists_nothing(
        self, migrated_db: Path, monkeypatch
    ) -> None:
        """AC2: missing DATA_ENCRYPTION_KEY → fixed 503 body, nothing persisted."""
        monkeypatch.delenv("DATA_ENCRYPTION_KEY", raising=False)
        client = TestClient(create_app())

        response = client.post(
            "/api/debrief",
            json={"plan_session_key": "2026-10-06", "rpe": 7, "notes": "Never stored."},
        )

        assert response.status_code == 503
        assert response.json() == ENCRYPTION_503_BODY
        assert _debrief_count(migrated_db) == 0
        assert "Never stored." not in response.text

    def test_invalid_key_answers_503_and_persists_nothing(
        self, migrated_db: Path, monkeypatch
    ) -> None:
        """AC2: a non-Fernet key fails closed — same fixed body, nothing persisted."""
        monkeypatch.setenv("DATA_ENCRYPTION_KEY", "not-a-valid-fernet-key")
        client = TestClient(create_app())

        response = client.post(
            "/api/debrief",
            json={"plan_session_key": "2026-10-06", "rpe": 7, "notes": "Never stored."},
        )

        assert response.status_code == 503
        assert response.json() == ENCRYPTION_503_BODY
        assert _debrief_count(migrated_db) == 0

    def test_503_body_never_carries_key_material(self, monkeypatch) -> None:
        """The 503 body is the fixed vocabulary — no key value can leak."""
        monkeypatch.setenv("DATA_ENCRYPTION_KEY", "not-a-valid-fernet-key")
        client = TestClient(create_app())

        response = client.post("/api/debrief", json={"plan_session_key": "2026-10-06", "rpe": 7})

        assert response.status_code == 503
        assert "not-a-valid-fernet-key" not in response.text

    def test_malformed_payload_keeps_the_generic_422(self) -> None:
        """The debrief path is not a settings path — 422 stays generic (#142)."""
        client = TestClient(create_app())

        response = client.post("/api/debrief", json={"plan_session_key": "2026-10-06", "rpe": 11})

        assert response.status_code == 422
        assert response.json() == {"detail": GENERIC_422_DETAIL}

    def test_malformed_session_key_keeps_the_generic_422(self) -> None:
        """A non-date plan_session_key is a generic 422 (no reason body)."""
        client = TestClient(create_app())

        response = client.post("/api/debrief", json={"plan_session_key": "junk-key", "rpe": 7})

        assert response.status_code == 422
        assert response.json() == {"detail": GENERIC_422_DETAIL}


class TestDebriefWeekAdherence:
    """POST /api/debrief — the weekly adherence metric on the save path (#234).

    The debrief save is the metric's event-driven write trigger (AC2): the
    ISO week of the debriefed session is recomputed from the existing DB
    compliance data (approved drafts' day rows vs the athlete's debriefs)
    and upserted — counts/percentages only (C3). The 201 body carries the
    metric when the week has planned sessions; a week without planned
    sessions keeps the pre-#234 body byte-identical (no metric field), and a
    failed best-effort upsert never breaks the saved debrief.
    """

    def test_save_answers_201_with_the_week_metric(self, migrated_db: Path, encryption_key) -> None:
        """AC1/AC3: the 201 body carries the ISO-week adherence when planned."""
        _seed_approved_draft(migrated_db, _week_draft())
        client = TestClient(create_app())

        response = client.post("/api/debrief", json={"plan_session_key": "2026-10-05", "rpe": 7})

        assert response.status_code == 201
        assert response.json()["week_adherence"] == {
            "week_key": "2026-W41",
            "planned_count": 2,
            "completed_count": 1,
            "adherence_pct": 50.0,
        }

    def test_resave_keeps_a_single_metric_row(self, migrated_db: Path, encryption_key) -> None:
        """AC2: the upsert is idempotent — a re-save never duplicates the row."""
        _seed_approved_draft(migrated_db, _week_draft())
        client = TestClient(create_app())
        client.post("/api/debrief", json={"plan_session_key": "2026-10-05", "rpe": 7})
        client.post("/api/debrief", json={"plan_session_key": "2026-10-05", "rpe": 9})

        with sqlite3.connect(migrated_db) as conn:
            rows = conn.execute(
                "SELECT athlete_id, week_key, planned_count, completed_count " "FROM week_adherence"
            ).fetchall()

        assert rows == [(DEFAULT_ATHLETE_ID, "2026-W41", 2, 1)]

    def test_upsert_failure_degrades_and_keeps_the_save(
        self, migrated_db: Path, encryption_key, monkeypatch
    ) -> None:
        """The metric is best-effort: a failed upsert keeps the 201 + the row."""

        async def _raising_upsert(*args: Any, **kwargs: Any) -> None:
            raise SQLAlchemyError("metric store exploded")

        monkeypatch.setattr("coach_web.app.upsert_week_adherence", _raising_upsert)
        _seed_approved_draft(migrated_db, _week_draft())
        client = TestClient(create_app())

        response = client.post("/api/debrief", json={"plan_session_key": "2026-10-05", "rpe": 7})

        assert response.status_code == 201
        assert "week_adherence" not in response.json()
        assert _debrief_count(migrated_db) == 1


class TestDebriefIcuMirror:
    """POST /api/debrief — the opt-in ICU session-comment mirror (#190 AC3).

    The mirror is strictly opt-in (``mirror_to_icu`` consent flag), runs
    AFTER the durable save (the debrief row is never touched by a mirror
    failure) and degrades to the fixed-vocabulary soft warning on every
    failure path — the 201 stands either way. The hook is injectable via
    ``app.state.debrief_mirror`` (mirrors the ``agent_factory`` pattern);
    tests fake it — ZERO network.
    """

    @staticmethod
    def _recording_hook(
        outcome: DebriefMirrorOutcome,
    ) -> tuple[Any, list[dict[str, Any]]]:
        """Build an async mirror hook recording its calls, plus the call log."""
        calls: list[dict[str, Any]] = []

        async def hook(
            settings: Any,
            *,
            plan_session_key: str,
            rpe: int,
            notes: str | None,
        ) -> DebriefMirrorOutcome:
            calls.append(
                {
                    "settings": settings,
                    "plan_session_key": plan_session_key,
                    "rpe": rpe,
                    "notes": notes,
                }
            )
            return outcome

        return hook, calls

    def test_mirror_consent_returns_the_mirrored_outcome(
        self, migrated_db: Path, encryption_key
    ) -> None:
        """AC3: consent rides the save; the 201 carries the mirror outcome."""
        outcome = DebriefMirrorOutcome(
            status="mirrored", code=None, message="Debrief mirrored to Intervals.icu."
        )
        hook, calls = self._recording_hook(outcome)
        app = create_app()
        app.state.debrief_mirror = hook
        client = TestClient(app)

        response = client.post(
            "/api/debrief",
            json={
                "plan_session_key": "2026-10-06",
                "rpe": 7,
                "notes": "Felt strong.",
                "mirror_to_icu": True,
            },
        )

        assert response.status_code == 201
        body = response.json()
        assert body["status"] == "saved"
        assert body["mirror"] == {
            "status": "mirrored",
            "message": "Debrief mirrored to Intervals.icu.",
        }
        assert len(calls) == 1
        assert calls[0]["plan_session_key"] == "2026-10-06"
        assert calls[0]["rpe"] == 7
        assert calls[0]["notes"] == "Felt strong."

    def test_mirror_failure_is_a_soft_warning_and_the_row_is_intact(
        self, migrated_db: Path, encryption_key
    ) -> None:
        """AC3: a failed mirror keeps the 201 and the fixed soft warning."""
        outcome = DebriefMirrorOutcome(
            status="failed",
            code=MirrorReason.SESSION_NOT_FOUND,
            message=MIRROR_REASON_MESSAGES[MirrorReason.SESSION_NOT_FOUND],
        )
        hook, _calls = self._recording_hook(outcome)
        app = create_app()
        app.state.debrief_mirror = hook
        client = TestClient(app)

        response = client.post(
            "/api/debrief",
            json={"plan_session_key": "2026-10-06", "rpe": 7, "mirror_to_icu": True},
        )

        assert response.status_code == 201
        body = response.json()
        assert body["status"] == "saved"
        assert body["mirror"] == {
            "status": "failed",
            "code": "session_not_found",
            "message": MIRROR_REASON_MESSAGES[MirrorReason.SESSION_NOT_FOUND],
        }
        assert _debrief_count(migrated_db) == 1

    def test_mirror_hook_exception_degrades_to_the_fixed_soft_warning(
        self, migrated_db: Path, encryption_key
    ) -> None:
        """AC3: even a raising hook can never break the saved debrief."""

        async def _raising_hook(
            settings: Any,
            *,
            plan_session_key: str,
            rpe: int,
            notes: str | None,
        ) -> DebriefMirrorOutcome:
            raise RuntimeError("hub exploded")

        app = create_app()
        app.state.debrief_mirror = _raising_hook
        client = TestClient(app)

        response = client.post(
            "/api/debrief",
            json={"plan_session_key": "2026-10-06", "rpe": 7, "mirror_to_icu": True},
        )

        assert response.status_code == 201
        body = response.json()
        assert body["status"] == "saved"
        assert body["mirror"] == {
            "status": "failed",
            "code": "post_failed",
            "message": MIRROR_REASON_MESSAGES[MirrorReason.POST_FAILED],
        }
        assert _debrief_count(migrated_db) == 1

    def test_no_consent_skips_the_hook_and_keeps_the_body_shape(
        self, migrated_db: Path, encryption_key
    ) -> None:
        """The plain save never touches ICU — body shape is byte-identical."""

        async def _forbidden_hook(
            settings: Any,
            *,
            plan_session_key: str,
            rpe: int,
            notes: str | None,
        ) -> DebriefMirrorOutcome:
            raise AssertionError("the mirror hook must not run without consent")

        app = create_app()
        app.state.debrief_mirror = _forbidden_hook
        client = TestClient(app)

        response = client.post("/api/debrief", json={"plan_session_key": "2026-10-06", "rpe": 7})

        assert response.status_code == 201
        assert response.json() == {
            "status": "saved",
            "plan_session_key": "2026-10-06",
            "rpe": 7,
        }
        assert "mirror" not in response.json()

    def test_default_hook_routes_through_the_mirror_service(
        self, migrated_db: Path, encryption_key, monkeypatch
    ) -> None:
        """Without an injected hook the save mirrors through the real service."""
        import coach_web.app as app_module

        captured: dict[str, Any] = {}

        async def _fake_mirror(
            hub_factory: Any,
            settings: Any,
            *,
            plan_session_key: str,
            rpe: int,
            notes: str | None,
        ) -> tuple[DebriefMirrorOutcome, str | None]:
            captured["hub_factory"] = hub_factory
            captured["plan_session_key"] = plan_session_key
            captured["rpe"] = rpe
            captured["notes"] = notes
            return (
                DebriefMirrorOutcome(
                    status="mirrored",
                    code=None,
                    message="Debrief mirrored to Intervals.icu.",
                ),
                "i42",
            )

        monkeypatch.setattr(app_module, "mirror_debrief_to_icu", _fake_mirror)
        client = TestClient(create_app())

        response = client.post(
            "/api/debrief",
            json={
                "plan_session_key": "2026-10-06",
                "rpe": 7,
                "notes": "Felt strong.",
                "mirror_to_icu": True,
            },
        )

        assert response.status_code == 201
        assert response.json()["mirror"]["status"] == "mirrored"
        from coach_web.mcp_hub import MCPClientHub

        # Classmethod attribute access binds a new method object per read —
        # bound-method equality compares the underlying function and target.
        assert captured["hub_factory"] == MCPClientHub.from_settings
        assert captured["plan_session_key"] == "2026-10-06"
        assert captured["rpe"] == 7
        assert captured["notes"] == "Felt strong."


class TestGetPendingDebriefs:
    """GET /api/debrief/pending — the bounded nudge derivation (#189 AC3, #476)."""

    def test_empty_store_answers_an_empty_payload(self) -> None:
        client = TestClient(create_app())

        response = client.get("/api/debrief/pending")

        assert response.status_code == 200
        assert response.json() == {"primary_nudge": None, "remaining_count": 0}

    def test_the_newest_fresh_session_is_the_single_nudge(self, migrated_db: Path) -> None:
        """AC1/AC3/AC4: two fresh candidates → one nudge (newest) + a count."""
        _seed_fresh_session(migrated_db, days_ago=2, session_title="Easy spin", planned_tss=40)
        newest = _seed_fresh_session(migrated_db, days_ago=1)

        response = TestClient(create_app()).get("/api/debrief/pending")

        assert response.status_code == 200
        body = response.json()
        assert body["primary_nudge"]["plan_session_key"] == newest
        assert body["primary_nudge"]["session_title"] == "Threshold 3x12"
        assert body["remaining_count"] == 1
        # Bounded structure: the unbounded banner array is gone (AC4).
        assert "pending" not in body

    def test_sessions_older_than_the_freshness_window_are_not_nudged(
        self, migrated_db: Path
    ) -> None:
        """AC2: a 4-day-old unrated session is outside the 72h window."""
        _seed_fresh_session(migrated_db, days_ago=4)

        response = TestClient(create_app()).get("/api/debrief/pending")

        assert response.status_code == 200
        assert response.json() == {"primary_nudge": None, "remaining_count": 0}

    def test_the_freshness_window_is_env_configurable(
        self, migrated_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC2: DEBRIEF_NUDGE_FRESHNESS_HOURS narrows the inline nudge window."""
        key = _seed_fresh_session(migrated_db, days_ago=2)

        monkeypatch.setenv("DEBRIEF_NUDGE_FRESHNESS_HOURS", "24")
        get_settings.cache_clear()
        narrowed = TestClient(create_app()).get("/api/debrief/pending")

        assert narrowed.json() == {"primary_nudge": None, "remaining_count": 0}

        monkeypatch.setenv("DEBRIEF_NUDGE_FRESHNESS_HOURS", "72")
        get_settings.cache_clear()
        widened = TestClient(create_app()).get("/api/debrief/pending")

        assert widened.json()["primary_nudge"]["plan_session_key"] == key
        assert widened.json()["remaining_count"] == 0

    def test_pending_payload_is_metadata_only(self, migrated_db: Path, encryption_key) -> None:
        """The nudge payload carries plan metadata only — never notes or RPE."""
        _seed_fresh_session(migrated_db, days_ago=2, session_title="Easy spin", planned_tss=40)
        _seed_fresh_session(migrated_db, days_ago=1)
        client = TestClient(create_app())
        # Debrief the older session with private notes: the newer one stays
        # pending, and the notes must not leak into the nudge payload.
        older = (date.today() - timedelta(days=2)).isoformat()
        client.post(
            "/api/debrief",
            json={"plan_session_key": older, "rpe": 7, "notes": "Private note."},
        )

        response = client.get("/api/debrief/pending")

        assert response.status_code == 200
        nudge = response.json()["primary_nudge"]
        # Wire shape (#478 AC2 supersedes the #476 minimal set): the key metric
        # of the memory anchor is the C3 planned load, so the nudge exposes
        # exactly (date, title, planned_tss) — never notes, never RPE.
        assert set(nudge) == {"plan_session_key", "session_title", "planned_tss"}
        assert "Private note." not in response.text

    def test_debriefed_sessions_leave_the_pending_list(
        self, migrated_db: Path, encryption_key
    ) -> None:
        """Saving a debrief clears that session's nudge state (same athlete)."""
        older = _seed_fresh_session(
            migrated_db, days_ago=2, session_title="Easy spin", planned_tss=40
        )
        newer = _seed_fresh_session(migrated_db, days_ago=1)
        client = TestClient(create_app())
        client.post("/api/debrief", json={"plan_session_key": newer, "rpe": 6})

        response = client.get("/api/debrief/pending")

        body = response.json()
        assert body["primary_nudge"]["plan_session_key"] == older
        assert body["remaining_count"] == 0

    def test_nudge_selection_invokes_no_llm(
        self, migrated_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC5: selection is a pure data read — the agent/hub is never touched."""

        def _explode(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("nudge selection must not invoke the LLM or the hub")

        _seed_fresh_session(migrated_db, days_ago=1)
        app = create_app()
        client = TestClient(app)
        # The app binds its factories onto app.state at construction and the
        # endpoints resolve them from there (#476 review): patch the STATE
        # seams the call paths really use, plus the module names for any
        # direct-call path. A regression that constructs the agent or the hub
        # inside the nudge endpoint therefore turns this test red.
        monkeypatch.setattr(app.state, "agent_factory", _explode)
        monkeypatch.setattr(app.state, "hub_factory", _explode)
        monkeypatch.setattr(coach_web.app, "MCPClientHub", _explode)
        monkeypatch.setattr(coach_web.app, "create_agent", _explode)

        response = client.get("/api/debrief/pending")

        assert response.status_code == 200
        assert response.json()["primary_nudge"] is not None


class TestQuickRateEndpoint:
    """POST /api/debrief/quick-rate — the one-click non-LLM rating path (#478).

    The quick-rate bar's chips save through a DEDICATED fast endpoint that
    bypasses the LLM entirely: no agent, no MCP hub, no Intervals.icu call.
    The RPE is encrypted by the SAME repository path as the full check-in
    (MADR-008 C2 — ciphertext at rest, never plaintext), the response carries
    the recomputed bounded nudge payload so the bar advances in one round
    trip, and the anomaly affordance is a server-computed boolean on the
    documented prescribed-intensity rubric.
    """

    def test_quick_rate_saves_the_rating_and_advances_the_bar(self, migrated_db: Path) -> None:
        """AC3: the chip saves, and the bar advances to the next eligible nudge."""
        older = _seed_fresh_session(migrated_db, days_ago=2, session_title="Easy spin")
        newest = _seed_fresh_session(migrated_db, days_ago=1, focus="Z4")
        client = TestClient(create_app())

        response = client.post(
            "/api/debrief/quick-rate",
            json={"plan_session_key": newest, "rating": "tough"},
        )

        assert response.status_code == 201
        body = response.json()
        assert body["status"] == "saved"
        assert body["plan_session_key"] == newest
        assert body["rpe"] == 8
        assert body["next_nudge"]["remaining_count"] == 0
        assert body["next_nudge"]["primary_nudge"]["plan_session_key"] == older

    def test_quick_rate_on_the_only_nudge_clears_the_bar(self, migrated_db: Path) -> None:
        """AC3: no eligible session remains → the next payload is empty."""
        key = _seed_fresh_session(migrated_db, days_ago=1, focus="Z4")
        client = TestClient(create_app())

        response = client.post(
            "/api/debrief/quick-rate", json={"plan_session_key": key, "rating": "on_target"}
        )

        assert response.status_code == 201
        assert response.json()["next_nudge"] == {"primary_nudge": None, "remaining_count": 0}

    def test_quick_rate_persists_the_rpe_as_ciphertext(
        self, migrated_db: Path, encryption_key
    ) -> None:
        """AC3/SEC: the stored column carries a Fernet token, never the plaintext."""
        key = _seed_fresh_session(migrated_db, days_ago=1, focus="Z4")
        client = TestClient(create_app())

        client.post("/api/debrief/quick-rate", json={"plan_session_key": key, "rating": "wrecked"})

        rows = _debrief_rows(migrated_db)
        assert [(row[0], row[1]) for row in rows] == [(DEFAULT_ATHLETE_ID, key)]
        stored_rpe = rows[0][2]
        assert stored_rpe != "10"
        assert stored_rpe.startswith("gAAAA")
        assert _stored_rpes(migrated_db) == [10]

    def test_quick_rate_maps_every_chip_to_its_documented_rpe(
        self, migrated_db: Path, encryption_key
    ) -> None:
        """AC2/AC3: Easy=2, On target=5, Tough=8, Wrecked=10 — pinned end to end."""
        expected = {"easy": 2, "on_target": 5, "tough": 8, "wrecked": 10}
        client = TestClient(create_app())

        for rating, rpe in expected.items():
            key = _seed_fresh_session(migrated_db, days_ago=1, focus="Z4")
            response = client.post(
                "/api/debrief/quick-rate", json={"plan_session_key": key, "rating": rating}
            )
            assert response.status_code == 201, rating
            assert response.json()["rpe"] == rpe, rating
            token = next(row[2] for row in _debrief_rows(migrated_db) if row[1] == key)
            assert TEST_CIPHER.decrypt(token.encode("ascii")) == str(rpe).encode("utf-8"), rating

    def test_quick_rate_invokes_no_llm(self, migrated_db: Path, monkeypatch) -> None:
        """AC3: the fast endpoint never constructs the agent or the MCP hub."""

        def _explode(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("quick rate must not invoke the LLM or the hub")

        key = _seed_fresh_session(migrated_db, days_ago=1, focus="Z4")
        app = create_app()
        client = TestClient(app)
        # The app binds its factories onto app.state at construction, so the
        # tests patch the STATE seams the endpoints actually resolve (the
        # #476/#477 review lesson) plus the module names for direct-call paths.
        monkeypatch.setattr(app.state, "agent_factory", _explode)
        monkeypatch.setattr(app.state, "hub_factory", _explode)
        monkeypatch.setattr(coach_web.app, "MCPClientHub", _explode)
        monkeypatch.setattr(coach_web.app, "create_agent", _explode)

        response = client.post(
            "/api/debrief/quick-rate", json={"plan_session_key": key, "rating": "easy"}
        )

        assert response.status_code == 201

    def test_quick_rate_offers_discuss_on_an_endurance_divergence(self, migrated_db: Path) -> None:
        """AC4: Z2 prescribed + Wrecked → the non-blocking discuss affordance."""
        key = _seed_fresh_session(migrated_db, days_ago=1, focus="Endurance Z2")
        client = TestClient(create_app())

        response = client.post(
            "/api/debrief/quick-rate", json={"plan_session_key": key, "rating": "wrecked"}
        )

        assert response.status_code == 201
        assert response.json()["discuss_with_coach"] is True

    def test_quick_rate_stays_silent_on_a_normal_rating(self, migrated_db: Path) -> None:
        """AC4: Easy on a Z2 session offers nothing — no auto chat turn, no prompt."""
        key = _seed_fresh_session(migrated_db, days_ago=1, focus="Endurance Z2")
        client = TestClient(create_app())

        response = client.post(
            "/api/debrief/quick-rate", json={"plan_session_key": key, "rating": "easy"}
        )

        assert response.status_code == 201
        assert response.json()["discuss_with_coach"] is False

    def test_quick_rate_does_not_flag_a_hard_session_rated_hard(self, migrated_db: Path) -> None:
        """AC4: a Threshold session rated Tough is expected, not an anomaly."""
        key = _seed_fresh_session(migrated_db, days_ago=1, focus="Z4–Z5")
        client = TestClient(create_app())

        response = client.post(
            "/api/debrief/quick-rate", json={"plan_session_key": key, "rating": "tough"}
        )

        assert response.status_code == 201
        assert response.json()["discuss_with_coach"] is False

    def test_quick_rate_never_invents_a_prescription(self, migrated_db: Path) -> None:
        """AC4 fail-safe: a session with no zone/focus signal offers nothing."""
        key = _seed_fresh_session(migrated_db, days_ago=1, focus=None)
        client = TestClient(create_app())

        response = client.post(
            "/api/debrief/quick-rate", json={"plan_session_key": key, "rating": "wrecked"}
        )

        assert response.status_code == 201
        assert response.json()["discuss_with_coach"] is False

    def test_quick_rate_rejects_an_unknown_rating_with_the_generic_422(self) -> None:
        """The rating is a closed enum — an unknown chip is a generic 422 (#142)."""
        client = TestClient(create_app())

        response = client.post(
            "/api/debrief/quick-rate",
            json={"plan_session_key": "2026-12-11", "rating": "brutal"},
        )

        assert response.status_code == 422
        assert response.json() == {"detail": GENERIC_422_DETAIL}

    def test_quick_rate_answers_503_without_the_key(self, migrated_db: Path, monkeypatch) -> None:
        """SEC: no DATA_ENCRYPTION_KEY → the fixed 503 body, nothing persisted."""
        monkeypatch.delenv("DATA_ENCRYPTION_KEY", raising=False)
        client = TestClient(create_app())

        response = client.post(
            "/api/debrief/quick-rate",
            json={"plan_session_key": "2026-12-11", "rating": "tough"},
        )

        assert response.status_code == 503
        assert response.json() == ENCRYPTION_503_BODY
        assert _debrief_count(migrated_db) == 0

    def test_quick_rate_of_an_unknown_session_offers_no_prescription(
        self, migrated_db: Path
    ) -> None:
        """AC4 fail-safe: a key absent from every draft resolves to no zone."""
        client = TestClient(create_app())

        response = client.post(
            "/api/debrief/quick-rate",
            json={"plan_session_key": "2026-12-10", "rating": "wrecked"},
        )

        assert response.status_code == 201
        assert response.json()["discuss_with_coach"] is False

    def test_quick_rate_answers_the_generic_503_on_database_failure(
        self, migrated_db: Path, monkeypatch
    ) -> None:
        """A broken store answers the static persistence detail — no internals."""
        app = create_app()

        def _broken_session_factory(*args: Any, **kwargs: Any) -> Any:
            raise SQLAlchemyError("db down")

        monkeypatch.setattr(app.state, "db_session_factory", _broken_session_factory)
        client = TestClient(app)

        response = client.post(
            "/api/debrief/quick-rate",
            json={"plan_session_key": "2026-12-10", "rating": "tough"},
        )

        assert response.status_code == 503
        assert response.json() == {"detail": "Service temporarily unavailable"}
        assert "db down" not in response.text

    def test_quick_rate_null_token_answers_the_fail_closed_503(
        self, migrated_db: Path, monkeypatch
    ) -> None:
        """Defense-in-depth: a NULL stored RPE never echoes a bogus value."""
        app = create_app()

        async def _null_rpe_save(*args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(plan_session_key="2026-12-10", rpe=None)

        monkeypatch.setattr(coach_web.app, "save_debrief", _null_rpe_save)
        client = TestClient(app)

        response = client.post(
            "/api/debrief/quick-rate",
            json={"plan_session_key": "2026-12-10", "rating": "tough"},
        )

        assert response.status_code == 503
        assert response.json() == {"detail": "Service temporarily unavailable"}

    def test_quick_rate_tampered_token_answers_the_fail_closed_503(
        self, migrated_db: Path, monkeypatch
    ) -> None:
        """Defense-in-depth (#243/#259 R5): an unreadable row never 500s."""
        app = create_app()

        def _raise_invalid_token(cipher: Any, token: str) -> int:
            raise InvalidToken("tampered")

        monkeypatch.setattr(coach_web.app, "decrypt_rpe", _raise_invalid_token)
        client = TestClient(app)

        response = client.post(
            "/api/debrief/quick-rate",
            json={"plan_session_key": "2026-12-10", "rating": "tough"},
        )

        assert response.status_code == 503
        assert response.json() == {"detail": "Service temporarily unavailable"}

    def test_quick_rate_adherence_failure_degrades_and_keeps_the_save(
        self, migrated_db: Path, monkeypatch
    ) -> None:
        """The metric is best-effort on this path too: the 201 stands."""

        async def _raising_upsert(*args: Any, **kwargs: Any) -> None:
            raise SQLAlchemyError("metric store exploded")

        monkeypatch.setattr("coach_web.app.upsert_week_adherence", _raising_upsert)
        key = _seed_fresh_session(migrated_db, days_ago=1, focus="Z4")
        client = TestClient(create_app())

        response = client.post(
            "/api/debrief/quick-rate", json={"plan_session_key": key, "rating": "tough"}
        )

        assert response.status_code == 201
        assert response.json()["week_adherence"] is None
        assert _debrief_count(migrated_db) == 1

    def test_quick_rate_updates_the_week_adherence(self, migrated_db: Path) -> None:
        """The quick rating is a debrief: the ISO-week metric recomputes (C3).

        The exact counts are asserted (the two seeded slots may straddle an
        ISO week boundary — the expectation is derived from the rated key's
        own week, so the pin is deterministic on every run date).
        """
        other = _seed_fresh_session(migrated_db, days_ago=1, focus="Z4")
        key = _seed_fresh_session(migrated_db, days_ago=2, session_title="Easy spin")
        client = TestClient(create_app())

        response = client.post(
            "/api/debrief/quick-rate", json={"plan_session_key": key, "rating": "easy"}
        )

        rated_week = iso_week_key(date.fromisoformat(key))
        planned = sum(
            1
            for session_key in (key, other)
            if iso_week_key(date.fromisoformat(session_key)) == rated_week
        )
        assert response.status_code == 201
        assert response.json()["week_adherence"] == {
            "week_key": rated_week,
            "planned_count": planned,
            "completed_count": 1,
            "adherence_pct": round(1 / planned * 100, 1),
        }

    def test_quick_rate_preserves_an_existing_check_ins_encrypted_notes(
        self, migrated_db: Path, encryption_key
    ) -> None:
        """Review #485: a quick rating must never destroy an existing note.

        The quick path carries no notes field, so re-rating a session that
        already has a FULL check-in (stale bar, second tab, direct call) must
        leave the stored ciphertext byte-identical while updating the RPE.
        """
        key = _seed_fresh_session(migrated_db, days_ago=1, focus="Z4")
        client = TestClient(create_app())
        saved = client.post(
            "/api/debrief",
            json={"plan_session_key": key, "rpe": 6, "notes": "Private note."},
        )
        assert saved.status_code == 201
        before = _debrief_notes_tokens(migrated_db)
        assert before[0][1] is not None
        assert TEST_CIPHER.decrypt(before[0][1].encode("ascii")) == b"Private note."

        response = client.post(
            "/api/debrief/quick-rate", json={"plan_session_key": key, "rating": "tough"}
        )

        assert response.status_code == 201
        assert response.json()["rpe"] == 8
        # The note survives untouched (identical Fernet token, not re-encrypted).
        assert _debrief_notes_tokens(migrated_db) == before
        assert _stored_rpes(migrated_db) == [8]

    def test_quick_rate_reads_the_latest_approved_draft_prescription(
        self, migrated_db: Path
    ) -> None:
        """Review #485: a re-approved draft supersedes the earlier prescription.

        The pending derivation and the coach digest key candidates on the
        LATEST approved draft (later rows overwrite earlier ones); the anomaly
        rubric must read the same row, otherwise the bar shows the new title
        while the verdict still reflects the superseded focus.
        """
        day_date = date.today() - timedelta(days=1)
        superseded = _week_draft(
            week_id=iso_week_key(day_date),
            days=[
                _day(
                    day_of_week=_DAY_NAMES[day_date.weekday()],
                    date=day_date.isoformat(),
                    session_title="Endurance ride",
                    focus="Endurance Z2",
                    planned_tss=40,
                )
            ],
            total_tss=40,
            hard_days=0,
            easy_days=1,
        )
        latest = _week_draft(
            week_id=iso_week_key(day_date),
            days=[
                _day(
                    day_of_week=_DAY_NAMES[day_date.weekday()],
                    date=day_date.isoformat(),
                    session_title="Threshold 3x12",
                    focus="Z4",
                    planned_tss=95,
                )
            ],
            total_tss=95,
            hard_days=1,
            easy_days=0,
        )
        _seed_approved_draft(migrated_db, superseded)
        _seed_approved_draft(migrated_db, latest)
        client = TestClient(create_app())

        response = client.post(
            "/api/debrief/quick-rate",
            json={"plan_session_key": day_date.isoformat(), "rating": "wrecked"},
        )

        assert response.status_code == 201
        # The latest draft prescribes Z4: a hard session rated hard is expected.
        assert response.json()["discuss_with_coach"] is False


class TestDebriefNudgeDismissal:
    """Persisted nudge dismissal & bulk clear (#477 AC1–AC3).

    The × (single dismiss) and Skip all (bulk clear) write metadata-only
    dismissal rows through the local MADR-008 store — no LLM, no Intervals.icu
    call, no cipher work. Once written, the pending derivation excludes the
    sessions on every later query (reload / new app instance = next login).
    """

    def test_dismiss_persists_server_side_and_suppresses_the_nudge(self, migrated_db: Path) -> None:
        """AC1/AC2: the × writes a flag row and the nudge is gone afterwards."""
        key = _seed_fresh_session(migrated_db, days_ago=1)
        client = TestClient(create_app())

        response = client.post("/api/debrief/nudge/dismiss", json={"plan_session_key": key})

        assert response.status_code == 200
        assert response.json() == {"status": "dismissed", "dismissed_count": 1}
        assert _dismissal_rows(migrated_db) == [(DEFAULT_ATHLETE_ID, key)]
        assert client.get("/api/debrief/pending").json() == {
            "primary_nudge": None,
            "remaining_count": 0,
        }

    def test_dismissal_survives_a_reload_on_a_fresh_app_instance(self, migrated_db: Path) -> None:
        """AC2: the next login (new app over the same DB) never re-nudges."""
        key = _seed_fresh_session(migrated_db, days_ago=1)
        TestClient(create_app()).post("/api/debrief/nudge/dismiss", json={"plan_session_key": key})

        body = TestClient(create_app()).get("/api/debrief/pending").json()

        assert body == {"primary_nudge": None, "remaining_count": 0}

    def test_dismiss_is_idempotent(self, migrated_db: Path) -> None:
        """A repeated × (double click / retry) writes one row, answers 200."""
        key = _seed_fresh_session(migrated_db, days_ago=1)
        client = TestClient(create_app())

        first = client.post("/api/debrief/nudge/dismiss", json={"plan_session_key": key})
        second = client.post("/api/debrief/nudge/dismiss", json={"plan_session_key": key})

        assert first.json()["dismissed_count"] == 1
        assert second.status_code == 200
        assert second.json() == {"status": "dismissed", "dismissed_count": 0}
        assert _dismissal_rows(migrated_db) == [(DEFAULT_ATHLETE_ID, key)]

    def test_a_single_dismissal_leaves_the_other_fresh_nudges_intact(
        self, migrated_db: Path
    ) -> None:
        """AC1: dismissing the primary promotes the next eligible session."""
        older = _seed_fresh_session(migrated_db, days_ago=2, session_title="Easy spin")
        newer = _seed_fresh_session(migrated_db, days_ago=1)
        client = TestClient(create_app())
        client.post("/api/debrief/nudge/dismiss", json={"plan_session_key": newer})

        body = client.get("/api/debrief/pending").json()

        assert body["primary_nudge"]["plan_session_key"] == older
        assert body["remaining_count"] == 0

    def test_skip_all_clears_every_pending_session_in_one_request(self, migrated_db: Path) -> None:
        """AC3: ONE dismiss-all call persists the whole fresh backlog."""
        keys = [
            _seed_fresh_session(migrated_db, days_ago=2, session_title="Easy spin"),
            _seed_fresh_session(migrated_db, days_ago=1),
            _seed_fresh_session(migrated_db, days_ago=3, session_title="Endurance 3h"),
        ]
        client = TestClient(create_app())

        response = client.post("/api/debrief/nudge/dismiss-all")

        assert response.status_code == 200
        assert response.json() == {"status": "dismissed", "dismissed_count": 3}
        assert [key for _, key in _dismissal_rows(migrated_db)] == sorted(keys)
        assert client.get("/api/debrief/pending").json() == {
            "primary_nudge": None,
            "remaining_count": 0,
        }

    def test_skip_all_with_nothing_pending_is_a_noop(self, migrated_db: Path) -> None:
        """AC3: no pending session → one 200 and zero rows (idempotent)."""
        response = TestClient(create_app()).post("/api/debrief/nudge/dismiss-all")

        assert response.status_code == 200
        assert response.json() == {"status": "dismissed", "dismissed_count": 0}
        assert _dismissal_rows(migrated_db) == []

    def test_skip_all_covers_the_backlog_beyond_the_freshness_window(
        self, migrated_db: Path
    ) -> None:
        """AC3: "all remaining pending items" is the backlog, not the TTL slice.

        A widening of ``DEBRIEF_NUDGE_FRESHNESS_HOURS`` later must never
        resurrect a session the athlete already skipped.
        """
        fresh = _seed_fresh_session(migrated_db, days_ago=1)
        stale = _seed_fresh_session(migrated_db, days_ago=6, session_title="Long ride")

        TestClient(create_app()).post("/api/debrief/nudge/dismiss-all")

        assert [key for _, key in _dismissal_rows(migrated_db)] == sorted([fresh, stale])

    def test_dismiss_endpoints_invoke_no_llm(
        self, migrated_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC1/AC3: dismissal is a pure local write — no agent, no hub call."""

        def _explode(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("nudge dismissal must not invoke the LLM or the hub")

        first = _seed_fresh_session(migrated_db, days_ago=2, session_title="Easy spin")
        _seed_fresh_session(migrated_db, days_ago=1)
        app = create_app()
        client = TestClient(app)
        # The S1 review lesson: the endpoints resolve their collaborators from
        # app.state at request time — patch those seams (plus the module names
        # for any direct-call regression), so a future implementation that
        # constructs the agent/hub on this path turns this test red.
        monkeypatch.setattr(app.state, "agent_factory", _explode)
        monkeypatch.setattr(app.state, "hub_factory", _explode)
        monkeypatch.setattr(coach_web.app, "MCPClientHub", _explode)
        monkeypatch.setattr(coach_web.app, "create_agent", _explode)

        dismissed = client.post("/api/debrief/nudge/dismiss", json={"plan_session_key": first})
        skipped = client.post("/api/debrief/nudge/dismiss-all")

        assert dismissed.status_code == 200
        assert skipped.status_code == 200

    @pytest.mark.parametrize(
        ("path", "payload"),
        [
            ("/api/debrief/nudge/dismiss", {"plan_session_key": "2026-10-01"}),
            ("/api/debrief/nudge/dismiss-all", None),
        ],
    )
    def test_a_persistence_failure_answers_503(
        self,
        migrated_db: Path,
        monkeypatch: pytest.MonkeyPatch,
        path: str,
        payload: dict[str, str] | None,
    ) -> None:
        """A failed dismissal commit is a 503 with the fixed value-free body."""

        def _explode(*args: Any, **kwargs: Any) -> Any:
            raise SQLAlchemyError("store unavailable")

        client = TestClient(create_app())
        monkeypatch.setattr(coach_web.app, "dismiss_debrief_nudges", _explode)

        response = client.post(path, json=payload)

        assert response.status_code == 503
        assert response.json() == {"detail": "Service temporarily unavailable"}

    def test_dismiss_rejects_a_malformed_session_key(self, migrated_db: Path) -> None:
        """The key is validated as a real ISO date at the boundary (#142)."""
        response = TestClient(create_app()).post(
            "/api/debrief/nudge/dismiss", json={"plan_session_key": "not-a-date"}
        )

        assert response.status_code == 422
        assert response.json() == {"detail": GENERIC_422_DETAIL}


class TestDebriefAuth:
    """Auth middleware coverage & per-athlete isolation (#189 AC4)."""

    def _auth_client(self, monkeypatch, emails: list[str]) -> TestClient:
        monkeypatch.setenv("AUTH_ENABLED", "true")
        monkeypatch.setenv("GOOGLE_OIDC_CLIENT_ID", "test-client-id")
        monkeypatch.setenv("GOOGLE_OIDC_CLIENT_SECRET", "test-client-secret")
        monkeypatch.setenv("AUTH_SESSION_SECRET", AUTH_TEST_SESSION_SECRET)
        monkeypatch.setenv("AUTH_WHITELIST_EMAILS", json.dumps(emails))
        get_settings.cache_clear()
        return TestClient(create_app(), base_url="https://testserver")

    def _session_cookie(self, email: str) -> str:
        return create_session_token(email, AUTH_TEST_SESSION_SECRET, ttl_seconds=3600)

    def test_unauthenticated_post_answers_401(self, monkeypatch) -> None:
        """AC4: the debrief save is behind the whitelist middleware."""
        client = self._auth_client(monkeypatch, [OWNER_EMAIL])

        response = client.post("/api/debrief", json={"plan_session_key": "2026-10-06", "rpe": 7})

        assert response.status_code == 401

    def test_unauthenticated_pending_answers_401(self, monkeypatch) -> None:
        """AC4: the pending derivation is behind the whitelist middleware."""
        client = self._auth_client(monkeypatch, [OWNER_EMAIL])

        response = client.get("/api/debrief/pending")

        assert response.status_code == 401

    @pytest.mark.parametrize(
        ("path", "payload"),
        [
            ("/api/debrief/nudge/dismiss", {"plan_session_key": "2026-10-06"}),
            ("/api/debrief/nudge/dismiss-all", None),
        ],
    )
    def test_unauthenticated_dismissal_answers_401(
        self, monkeypatch, path: str, payload: dict[str, str] | None
    ) -> None:
        """#477: both dismissal writes sit behind the whitelist middleware."""
        client = self._auth_client(monkeypatch, [OWNER_EMAIL])

        response = client.post(path, json=payload)

        assert response.status_code == 401

    def test_athlete_b_cannot_dismiss_athlete_a_pending_nudge(
        self, migrated_db: Path, monkeypatch
    ) -> None:
        """#477 AC4: the dismissal athlete is the cookie's, never the body's.

        The plan draft is shared (single-athlete plan store), so the session
        is legitimately pending for BOTH whitelisted athletes. B's dismissal
        must clear only B's nudge — A's remains, and the persisted flag is
        scoped to B's id.
        """
        key = _seed_fresh_session(migrated_db, days_ago=1)
        client = self._auth_client(monkeypatch, [OWNER_EMAIL, OTHER_EMAIL])

        client.cookies.set(SESSION_COOKIE, self._session_cookie(OTHER_EMAIL))
        dismissed = client.post("/api/debrief/nudge/dismiss", json={"plan_session_key": key})
        assert dismissed.status_code == 200

        client.cookies.set(SESSION_COOKIE, self._session_cookie(OWNER_EMAIL))
        pending = client.get("/api/debrief/pending")

        assert pending.status_code == 200
        assert pending.json()["primary_nudge"]["plan_session_key"] == key
        assert _dismissal_rows(migrated_db) == [(athlete_id_from_email(OTHER_EMAIL), key)]

    def test_athlete_b_cannot_read_athlete_a_debrief_state(
        self, migrated_db: Path, monkeypatch, encryption_key
    ) -> None:
        """AC4: B's pending view is computed from B's rows — A's debrief invisible."""
        client = self._auth_client(monkeypatch, [OWNER_EMAIL, OTHER_EMAIL])
        client.cookies.set(SESSION_COOKIE, self._session_cookie(OWNER_EMAIL))
        saved = client.post(
            "/api/debrief",
            json={"plan_session_key": "2099-01-01", "rpe": 7, "notes": "A private."},
        )
        assert saved.status_code == 201

        client.cookies.set(SESSION_COOKIE, self._session_cookie(OTHER_EMAIL))
        pending = client.get("/api/debrief/pending")

        assert pending.status_code == 200
        # Athlete B has no debrief rows: a future-dated session can never be
        # pending for anyone, and A's row must not leak into B's view either.
        assert pending.json() == {"primary_nudge": None, "remaining_count": 0}
        assert "A private." not in pending.text

    def test_athlete_b_save_creates_an_isolated_row(
        self, monkeypatch, migrated_db: Path, encryption_key
    ) -> None:
        """AC4: B's save for the same session key never touches A's row."""
        client = self._auth_client(monkeypatch, [OWNER_EMAIL, OTHER_EMAIL])
        client.cookies.set(SESSION_COOKIE, self._session_cookie(OWNER_EMAIL))
        client.post(
            "/api/debrief", json={"plan_session_key": "2026-10-06", "rpe": 7, "notes": "A."}
        )

        client.cookies.set(SESSION_COOKIE, self._session_cookie(OTHER_EMAIL))
        saved = client.post(
            "/api/debrief", json={"plan_session_key": "2026-10-06", "rpe": 3, "notes": "B."}
        )

        assert saved.status_code == 201
        rows = _debrief_rows(migrated_db)
        assert len(rows) == 2
        assert _stored_rpes(migrated_db) == [7, 3]  # A's RPE untouched, B's isolated
        assert rows[0][0] != rows[1][0]

    def test_non_whitelisted_email_answers_403(self, monkeypatch) -> None:
        """The whitelist stays the access-control boundary on the new routes."""
        client = self._auth_client(monkeypatch, [OWNER_EMAIL])
        client.cookies.set(SESSION_COOKIE, self._session_cookie("intruder@example.com"))

        response = client.post("/api/debrief", json={"plan_session_key": "2026-10-06", "rpe": 7})

        assert response.status_code == 403

    def test_quick_rate_is_behind_the_same_auth_boundary(self, monkeypatch) -> None:
        """#478: the fast rating route gets the middleware 401/403 for free."""
        anonymous = self._auth_client(monkeypatch, [OWNER_EMAIL])
        unauthenticated = anonymous.post(
            "/api/debrief/quick-rate",
            json={"plan_session_key": "2026-10-06", "rating": "tough"},
        )
        assert unauthenticated.status_code == 401

        monkeypatch.setenv("AUTH_ENABLED", "true")
        intruder = self._auth_client(monkeypatch, [OWNER_EMAIL])
        intruder.cookies.set(SESSION_COOKIE, self._session_cookie("intruder@example.com"))
        forbidden = intruder.post(
            "/api/debrief/quick-rate",
            json={"plan_session_key": "2026-10-06", "rating": "tough"},
        )
        assert forbidden.status_code == 403


class TestPendingDebriefDigestHook:
    """The agent-stream greeting hook (MADR-0010, #189 AC3; TTL #478).

    Since #478 the digest consumes the SAME freshness window as the inline
    nudge (the S1-routed deferral): a stale session can no longer trigger an
    RPE flow from the coach prompt either.
    """

    def test_pending_sessions_inject_the_digest_into_the_prompt(self, migrated_db: Path) -> None:
        """The coach system prompt gains the fresh pending list."""
        older = _seed_fresh_session(
            migrated_db, days_ago=2, session_title="Easy spin", planned_tss=40
        )
        newest = _seed_fresh_session(migrated_db, days_ago=1)
        client = _probe_client()

        response = client.post("/api/agent/stream", json={"message": "Hello coach", "history": []})

        assert response.status_code == 200
        prompt = _extract_token_texts(response.text)
        assert "Pending session debriefs" in prompt
        assert f"{older}: Easy spin" in prompt
        assert f"{newest}: Threshold 3x12" in prompt

    def test_stale_sessions_never_reach_the_coach_digest(self, migrated_db: Path) -> None:
        """The S1-routed deferral (#478): the digest honours the 72h TTL.

        Before #478 the digest used the unfiltered pending derivation, so a
        months-old unrated session could still open the request_rpe flow.
        Now the SAME freshness filter gates the digest and the inline nudge.
        (The cross-thread HISTORY brief may still recall the session as an
        open action — a documented continuity surface, not a nudge prompt.)
        """
        stale_key = _seed_fresh_session(migrated_db, days_ago=9, session_title="Stale ride")
        client = _probe_client()

        response = client.post("/api/agent/stream", json={"message": "Hello coach", "history": []})

        assert response.status_code == 200
        prompt = _extract_token_texts(response.text)
        assert "Pending session debriefs" not in prompt
        assert f"- {stale_key}: Stale ride" not in prompt

    def test_no_pending_sessions_leave_the_prompt_unchanged(self) -> None:
        """Without pending sessions the prompt stays at the anchored base (no hook).

        #220: the temporal anchor is part of the base prompt applied
        unconditionally, so the no-digest baseline is the anchored prompt.
        """
        client = _probe_client()

        response = client.post("/api/agent/stream", json={"message": "Hello coach", "history": []})

        assert response.status_code == 200
        # The tolerant extractor also exercises the malformed-frame branch.
        assert _extract_token_texts_tolerant(response.text) == apply_temporal_anchor(
            DEFAULT_SYSTEM_PROMPT, date.today()
        )

    def test_digest_hook_degrades_gracefully_on_persistence_failure(
        self, db_path: Path, monkeypatch
    ) -> None:
        """A broken persistence layer yields no digest — the chat never breaks.

        #220 AC2: the degradation keeps the temporal anchor — the date must
        survive the persistence failure even though the digest does not.
        """
        app = create_app()
        app.state.agent_factory = MagicMock(side_effect=lambda _settings: _SystemPromptProbeAgent())
        client = TestClient(app)

        def _broken_session_factory(*args: Any, **kwargs: Any) -> Any:
            raise OSError("db unavailable")

        monkeypatch.setattr(app.state, "db_session_factory", _broken_session_factory)

        response = client.post("/api/agent/stream", json={"message": "Hello coach", "history": []})

        assert response.status_code == 200
        assert _extract_token_texts(response.text) == apply_temporal_anchor(
            DEFAULT_SYSTEM_PROMPT, date.today()
        )


class TestAthleteIdResolutionBoundary:
    """The request-context → athlete-id helper (#189 AC4)."""

    def test_auth_disabled_maps_to_the_default_athlete(self) -> None:
        """Dev/qa lanes (AUTH_ENABLED=false) use the single local athlete."""
        settings = get_settings()

        assert _athlete_id_for_session(settings, None) == DEFAULT_ATHLETE_ID
        assert _athlete_id_for_session(settings, "any-cookie") == DEFAULT_ATHLETE_ID

    def test_auth_enabled_without_cookie_fails_safe_to_the_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A missing cookie degrades to the default (middleware rejects first)."""
        monkeypatch.setenv("AUTH_ENABLED", "true")
        monkeypatch.setenv("AUTH_SESSION_SECRET", AUTH_TEST_SESSION_SECRET)
        get_settings.cache_clear()

        assert _athlete_id_for_session(get_settings(), None) == DEFAULT_ATHLETE_ID

    def test_auth_enabled_with_unverifiable_cookie_fails_safe(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A garbage cookie degrades to the default instead of raising."""
        monkeypatch.setenv("AUTH_ENABLED", "true")
        monkeypatch.setenv("AUTH_SESSION_SECRET", AUTH_TEST_SESSION_SECRET)
        get_settings.cache_clear()

        assert _athlete_id_for_session(get_settings(), "garbage-token") == DEFAULT_ATHLETE_ID

    def test_auth_enabled_with_valid_session_derives_the_athlete(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A verified session maps to the email-derived athlete id."""
        monkeypatch.setenv("AUTH_ENABLED", "true")
        monkeypatch.setenv("AUTH_SESSION_SECRET", AUTH_TEST_SESSION_SECRET)
        get_settings.cache_clear()
        cookie = create_session_token(OWNER_EMAIL, AUTH_TEST_SESSION_SECRET, ttl_seconds=3600)

        athlete_id = _athlete_id_for_session(get_settings(), cookie)

        assert athlete_id == athlete_id_from_email(OWNER_EMAIL)
        assert athlete_id != DEFAULT_ATHLETE_ID


class TestDebriefPersistenceFailure:
    """The 503 persistence-outage posture on the debrief routes."""

    def test_save_answers_the_generic_503_on_database_failure(
        self, migrated_db: Path, monkeypatch: pytest.MonkeyPatch, encryption_key
    ) -> None:
        """A broken store answers the static persistence detail — no internals."""
        app = create_app()

        def _broken_session_factory(*args: Any, **kwargs: Any) -> Any:
            raise SQLAlchemyError("db down")

        monkeypatch.setattr(app.state, "db_session_factory", _broken_session_factory)
        client = TestClient(app)

        response = client.post(
            "/api/debrief",
            json={"plan_session_key": "2026-10-06", "rpe": 7, "notes": "Private."},
        )

        assert response.status_code == 503
        assert response.json() == {"detail": "Service temporarily unavailable"}
        assert "db down" not in response.text
        assert "Private." not in response.text

    def test_tampered_response_token_answers_the_fail_closed_503(
        self, migrated_db: Path, monkeypatch: pytest.MonkeyPatch, encryption_key
    ) -> None:
        """An undecryptable response token fails closed — 503, never a 500 (#259 R5).

        ``save_debrief`` always writes a fresh token, so the save-response
        decrypt cannot encounter tampered ciphertext through the API alone —
        the branch is defense-in-depth, pinned here at the wiring level: IF
        the stored token were ever undecryptable, the endpoint answers the
        same fail-closed 503 posture as the NULL-token case, never a 500 and
        never a bogus RPE echo.
        """
        app = create_app()

        def _raise_invalid_token(cipher: Any, token: str) -> int:
            raise InvalidToken("tampered")

        monkeypatch.setattr(coach_web.app, "decrypt_rpe", _raise_invalid_token)
        client = TestClient(app)

        response = client.post(
            "/api/debrief",
            json={"plan_session_key": "2026-10-06", "rpe": 7, "notes": "Private."},
        )

        assert response.status_code == 503
        assert response.json() == {"detail": "Service temporarily unavailable"}
        assert "Private." not in response.text

    def test_pending_degrades_to_an_empty_payload_on_database_failure(
        self, migrated_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The passive nudge derivation degrades to silence (MADR-0010)."""
        app = create_app()

        def _broken_session_factory(*args: Any, **kwargs: Any) -> Any:
            raise SQLAlchemyError("db down")

        monkeypatch.setattr(app.state, "db_session_factory", _broken_session_factory)
        client = TestClient(app)

        response = client.get("/api/debrief/pending")

        assert response.status_code == 200
        assert response.json() == {"primary_nudge": None, "remaining_count": 0}
