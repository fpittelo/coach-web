"""Debrief service contract — C2-encrypted capture & pending derivation (#189).

Story 3.1 completes the capture half of the debrief loop (epic #161): the
athlete rates a completed planned session (RPE 1–10) with optional free-text
notes, and the debrief persists in the ``debriefs`` table with the notes AND
the RPE as Fernet ciphertext — NEVER plaintext at rest (MADR-008 C2, Swiss
nLPD Art. 5(c) health data; the RPE column's encryption was restored by
#243 after a classification drift).

The contract pinned here:

- the cipher is built from ``DATA_ENCRYPTION_KEY`` (SecretStr) and a
  missing/invalid key raises :class:`EncryptionUnavailableError` — the
  boundary maps it to the fixed 503 vocabulary; there is no plaintext
  fallback code path;
- saves are per-athlete (``athlete_id`` scoping on every query — athlete B
  cannot read or write athlete A's debriefs) and idempotent per session key
  (a re-submission upserts, never duplicates);
- the RPE is encrypted on write and decrypted on read (#243): a raw DB read
  of the column never yields the plaintext value, and equal RPEs encrypt to
  different tokens (Fernet non-determinism, AC3);
- the pending derivation is a pure function of (approved plan drafts,
  today, the athlete's debrief rows): completed (strictly past) non-rest
  day slots of approved drafts without a debrief row for THIS athlete;
- the coach digest renders the pending list as prompt lines (metadata only
  — title and date, never notes or RPE).
"""

import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from coach_web.config import get_settings
from coach_web.debrief import (
    DEFAULT_ATHLETE_ID,
    MAX_DEBRIEF_NOTES_LENGTH,
    QUICK_RATE_RPE,
    DebriefRow,
    DebriefSaveRequest,
    PendingDebrief,
    RpeRequest,
    apply_pending_debrief_digest,
    athlete_id_from_email,
    build_debrief_cipher,
    decrypt_rpe,
    dismiss_debrief_nudges,
    filter_fresh_pending,
    is_significant_divergence,
    list_debrief_rpes,
    list_pending_debriefs,
    parse_plan_day_rows,
    pending_debrief_digest,
    save_debrief,
    select_debrief_nudge_payload,
)
from coach_web.errors import EncryptionReason, EncryptionUnavailableError
from coach_web.microcycle import (
    DaySlot,
    PlanDraftRow,
    WeeklyPlanDraft,
    build_week_markdown,
    week_bounds,
)

TEST_ENCRYPTION_KEY = Fernet.generate_key()
"""Per-module Fernet key — generated, never a committed literal (gitleaks)."""

TEST_CIPHER = Fernet(TEST_ENCRYPTION_KEY)


@pytest.fixture
def cipher_settings(monkeypatch: pytest.MonkeyPatch):
    """Settings carrying the module's generated test key (env-injected shape)."""
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", TEST_ENCRYPTION_KEY.decode("ascii"))
    get_settings.cache_clear()
    return get_settings()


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
            _day(
                day_of_week="wed",
                date="2026-10-07",
                session_title="Rest day",
                planned_tss=0,
                duration_minutes=0,
                rest_day=True,
            ),
        ],
        "total_tss": 140,
        "hard_days": 1,
        "easy_days": 1,
    }
    payload.update(overrides)
    return WeeklyPlanDraft.model_validate(payload)


async def _seed_approved_draft(session, draft: WeeklyPlanDraft) -> None:
    """Persist one approved plan_drafts row (the pending derivation's source)."""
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


def _save_payload(**overrides: object) -> DebriefSaveRequest:
    """Return a valid debrief save payload with optional overrides."""
    base: dict[str, object] = {
        "plan_session_key": "2026-10-06",
        "rpe": 7,
        "notes": "Legs felt heavy on the third interval.",
    }
    base.update(overrides)
    return DebriefSaveRequest.model_validate(base)


class TestAthleteIdResolution:
    """The request → athlete-id mapping (#189 AC4)."""

    def test_missing_email_maps_to_the_default_athlete(self) -> None:
        """Auth-disabled lanes (no session email) use the single local athlete."""
        assert athlete_id_from_email(None) == DEFAULT_ATHLETE_ID
        assert athlete_id_from_email("") == DEFAULT_ATHLETE_ID

    def test_email_maps_to_a_stable_positive_id(self) -> None:
        """The derivation is deterministic and positive for any email."""
        first = athlete_id_from_email("frederic.pitteloud@gmail.com")
        second = athlete_id_from_email("frederic.pitteloud@gmail.com")

        assert first == second
        assert first > 0

    def test_case_and_whitespace_insensitive(self) -> None:
        """The canonical email form (whitelist normalization) feeds the digest."""
        assert athlete_id_from_email("  Athlete@Example.COM ") == athlete_id_from_email(
            "athlete@example.com"
        )

    def test_different_emails_map_to_different_athletes(self) -> None:
        """Athlete B's email never collides with athlete A's id (isolation basis)."""
        assert athlete_id_from_email("owner@example.com") != athlete_id_from_email(
            "other@example.com"
        )

    def test_derived_id_never_equals_the_default(self) -> None:
        """A real email never maps onto the auth-disabled default athlete."""
        for email in ("owner@example.com", "other@example.com", "frederic.pitteloud@gmail.com"):
            assert athlete_id_from_email(email) != DEFAULT_ATHLETE_ID


class TestBuildDebriefCipher:
    """The DATA_ENCRYPTION_KEY → Fernet boundary (#189 AC2)."""

    def test_valid_key_builds_a_working_cipher(self, cipher_settings) -> None:
        """A valid key yields a Fernet that round-trips."""
        cipher = build_debrief_cipher(cipher_settings)

        token = cipher.encrypt(b"round-trip")
        assert cipher.decrypt(token) == b"round-trip"

    def test_missing_key_raises_the_typed_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An empty key is a service condition — the typed error carries its reason."""
        monkeypatch.delenv("DATA_ENCRYPTION_KEY", raising=False)
        get_settings.cache_clear()

        with pytest.raises(EncryptionUnavailableError) as excinfo:
            build_debrief_cipher(get_settings())

        assert excinfo.value.reason is EncryptionReason.KEY_UNAVAILABLE

    def test_invalid_key_raises_the_typed_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A non-Fernet key (wrong length/encoding) fails closed — never a fallback."""
        monkeypatch.setenv("DATA_ENCRYPTION_KEY", "not-a-valid-fernet-key")
        get_settings.cache_clear()

        with pytest.raises(EncryptionUnavailableError) as excinfo:
            build_debrief_cipher(get_settings())

        assert excinfo.value.reason is EncryptionReason.KEY_UNAVAILABLE

    def test_error_text_never_carries_the_key_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The technical message names the env var, never its value (nLPD)."""
        secret_value = "not-a-valid-fernet-key"  # noqa: S105 - invalid-key fixture value
        monkeypatch.setenv("DATA_ENCRYPTION_KEY", secret_value)
        get_settings.cache_clear()

        with pytest.raises(EncryptionUnavailableError) as excinfo:
            build_debrief_cipher(get_settings())

        assert secret_value not in str(excinfo.value)


class TestDebriefSaveRequest:
    """Boundary validation of the POST /api/debrief payload (#189 AC1)."""

    def test_valid_payload_passes(self) -> None:
        request = _save_payload()

        assert request.plan_session_key == "2026-10-06"
        assert request.rpe == 7
        assert request.notes == "Legs felt heavy on the third interval."

    def test_rpe_bounds_are_enforced(self) -> None:
        """RPE is an integer 1–10 — 0 and 11 are rejected."""
        with pytest.raises(ValidationError):
            _save_payload(rpe=0)
        with pytest.raises(ValidationError):
            _save_payload(rpe=11)

    def test_rpe_must_be_an_integer(self) -> None:
        """A float or string RPE is rejected (strict type)."""
        with pytest.raises(ValidationError):
            _save_payload(rpe="7")
        with pytest.raises(ValidationError):
            _save_payload(rpe=7.5)

    def test_plan_session_key_must_be_a_real_iso_date(self) -> None:
        """The key is validated as a calendar date (shared rule)."""
        with pytest.raises(ValidationError):
            _save_payload(plan_session_key="not-a-date")
        with pytest.raises(ValidationError):
            _save_payload(plan_session_key="2026-13-40")

    def test_notes_are_capped(self) -> None:
        """Notes are length-capped (prompt-injection surface bound)."""
        with pytest.raises(ValidationError):
            _save_payload(notes="x" * (MAX_DEBRIEF_NOTES_LENGTH + 1))

    def test_notes_are_optional(self) -> None:
        """A debrief without notes is valid (notes=None)."""
        request = _save_payload(notes=None)

        assert request.notes is None

    def test_mirror_to_icu_defaults_to_false(self) -> None:
        """The mirror is strictly opt-in — the default save never touches ICU."""
        request = _save_payload()

        assert request.mirror_to_icu is False

    def test_mirror_to_icu_accepts_true(self) -> None:
        """The athlete's explicit mirror consent rides the validated payload."""
        request = _save_payload(mirror_to_icu=True)

        assert request.mirror_to_icu is True


class TestSaveDebrief:
    """The encrypted persistence path (#189 AC1/AC2/AC4, #243 AC1/AC3)."""

    async def test_save_persists_an_encrypted_row(self, db_session_factory, db_path: Path) -> None:
        """The debrief row lands with Fernet ciphertext — notes AND RPE (#243).

        MADR-0008 classifies the RPE as C2 health data: like the notes, it is
        stored as a Fernet token, never as the plaintext integer (AC1/AC3).
        """
        payload = _save_payload(notes="SECRET-NOTE-CONTENT-XYZ")

        # AC3 (#259): the WAL scan is unconditional. The engine's NullPool
        # connections checkpoint and REMOVE the -wal side file when their
        # commit closes them, so a post-save scan would pass vacuously — the
        # side file never survives to scan time. Holding a second WAL-mode
        # connection open across the save keeps the save's page images
        # materialized in the side file (the verifier's "forcing a WAL-mode
        # write"), so the plaintext-in-WAL claim is exercised for real; a
        # genuinely absent WAL fails the assert loud, never a silent skip.
        holder = sqlite3.connect(db_path)
        try:
            holder.execute("PRAGMA journal_mode=WAL").fetchone()
            holder.execute("SELECT count(*) FROM debriefs").fetchone()

            async with db_session_factory() as session:
                row = await save_debrief(session, athlete_id=1, payload=payload, cipher=TEST_CIPHER)

            assert row.id is not None
            assert row.athlete_id == 1
            assert row.plan_session_key == "2026-10-06"
            # The ORM attribute carries the Fernet token, not the plaintext RPE.
            assert isinstance(row.rpe, str)
            assert row.rpe.startswith("gAAAA")
            assert row.rpe != "7"
            assert row.notes_encrypted is not None
            assert row.notes_encrypted.startswith("gAAAA")
            # The stored token decrypts back to the submitted RPE with the same key.
            assert decrypt_rpe(TEST_CIPHER, row.rpe) == 7
            # AC1/AC3: NO plaintext health-data bytes exist anywhere in the
            # database files — the main file and the WAL side file alike
            # (the plaintext never enters SQL). The raw column read yields
            # the token, never 7.
            db_raw = db_path.read_bytes()
            assert b"SECRET-NOTE-CONTENT-XYZ" not in db_raw
            assert b'"rpe": 7' not in db_raw
            wal_path = Path(str(db_path) + "-wal")
            assert wal_path.exists()
            wal_raw = wal_path.read_bytes()
            # Positive control: the save's own write product is inside the
            # scanned window — the WAL scan can never pass vacuously.
            assert row.rpe.encode("ascii") in wal_raw
            assert b"SECRET-NOTE-CONTENT-XYZ" not in wal_raw
            assert b'"rpe": 7' not in wal_raw
            with sqlite3.connect(db_path) as conn:
                stored_rpe = conn.execute("SELECT rpe FROM debriefs").fetchone()[0]
            assert stored_rpe != 7
            assert stored_rpe != "7"
            assert str(stored_rpe).startswith("gAAAA")
        finally:
            holder.close()

    async def test_rpe_ciphertext_differs_per_save(self, db_session_factory) -> None:
        """AC3: Fernet is non-deterministic — equal RPEs encrypt differently."""
        first = _save_payload(rpe=7, notes=None)
        second = _save_payload(rpe=7, notes=None)

        async with db_session_factory() as session:
            row_one = await save_debrief(session, athlete_id=1, payload=first, cipher=TEST_CIPHER)
            row_two = await save_debrief(session, athlete_id=2, payload=second, cipher=TEST_CIPHER)

        assert row_one.rpe is not None
        assert row_two.rpe is not None
        assert row_one.rpe != row_two.rpe
        assert decrypt_rpe(TEST_CIPHER, row_one.rpe) == decrypt_rpe(TEST_CIPHER, row_two.rpe) == 7

    async def test_saved_notes_decrypt_round_trip(self, db_session_factory, db_path: Path) -> None:
        """The stored ciphertext decrypts to the original notes with the same key."""
        payload = _save_payload(notes="Round-trip note content")

        async with db_session_factory() as session:
            await save_debrief(session, athlete_id=1, payload=payload, cipher=TEST_CIPHER)

        with sqlite3.connect(db_path) as conn:
            stored = conn.execute("SELECT notes_encrypted FROM debriefs").fetchone()[0]
        assert TEST_CIPHER.decrypt(stored.encode("ascii")).decode("utf-8") == (
            "Round-trip note content"
        )

    async def test_save_without_notes_stores_null(self, db_session_factory) -> None:
        """An optional-notes debrief persists a NULL notes column."""
        payload = _save_payload(notes=None)

        async with db_session_factory() as session:
            row = await save_debrief(session, athlete_id=1, payload=payload, cipher=TEST_CIPHER)

        assert row.notes_encrypted is None

    async def test_resave_upserts_instead_of_duplicating(self, db_session_factory) -> None:
        """A second submission for the same athlete+session updates the row."""
        first = _save_payload(rpe=7, notes="First impression")
        second = _save_payload(rpe=8, notes="Re-rated after reflection")

        async with db_session_factory() as session:
            await save_debrief(session, athlete_id=1, payload=first, cipher=TEST_CIPHER)
            row = await save_debrief(session, athlete_id=1, payload=second, cipher=TEST_CIPHER)

        assert row.rpe is not None
        assert decrypt_rpe(TEST_CIPHER, row.rpe) == 8
        assert row.notes_encrypted is not None
        assert TEST_CIPHER.decrypt(row.notes_encrypted.encode("ascii")).decode("utf-8") == (
            "Re-rated after reflection"
        )

    async def test_same_session_key_for_another_athlete_is_a_separate_row(
        self, db_session_factory
    ) -> None:
        """Athlete B's debrief for the same session never touches athlete A's row."""
        payload = _save_payload(rpe=7, notes="Athlete A private note")

        async with db_session_factory() as session:
            row_a = await save_debrief(session, athlete_id=1, payload=payload, cipher=TEST_CIPHER)
            row_b = await save_debrief(
                session,
                athlete_id=athlete_id_from_email("other@example.com"),
                payload=_save_payload(rpe=3, notes="Athlete B private note"),
                cipher=TEST_CIPHER,
            )

        assert row_a.id != row_b.id
        assert row_b.athlete_id == athlete_id_from_email("other@example.com")
        # Athlete A's row is untouched by B's save.
        assert row_a.notes_encrypted is not None
        assert TEST_CIPHER.decrypt(row_a.notes_encrypted.encode("ascii")).decode("utf-8") == (
            "Athlete A private note"
        )


class TestParsePlanDayRows:
    """The approved-draft markdown day-table parser (#189 AC3)."""

    def test_parses_the_canonical_week_markdown(self) -> None:
        """Day rows of build_week_markdown output parse to session candidates."""
        content = build_week_markdown(_week_draft())

        sessions = parse_plan_day_rows(content)

        assert [(s.plan_session_key, s.session_title) for s in sessions] == [
            ("2026-10-05", "Easy spin"),
            ("2026-10-06", "Threshold 3x12"),
        ]

    def test_rest_days_are_skipped(self) -> None:
        """A rest day carries no session to rate — it never becomes pending."""
        content = build_week_markdown(_week_draft())

        keys = [s.plan_session_key for s in parse_plan_day_rows(content)]

        assert "2026-10-07" not in keys  # the Wednesday rest day

    def test_malformed_lines_are_skipped(self) -> None:
        """Junk lines (prose, tables of other shapes) fail safe to no session."""
        content = "# Title\n\nSome prose\n\n| broken | row |\n"

        assert parse_plan_day_rows(content) == []

    def test_impossible_dates_are_skipped(self) -> None:
        """A well-shaped row with an impossible calendar date is dropped."""
        line = "| mon | 2026-13-40 | Ghost session | 60 | 45 | 60m |"

        assert parse_plan_day_rows(line) == []

    def test_titles_with_pipes_are_not_split(self) -> None:
        """The title column is matched minimally — later pipes stay in later cells."""
        line = "| tue | 2026-10-06 | Intervals | Z4–Z5 | 95 | 80m |"

        sessions = parse_plan_day_rows(line)

        assert sessions[0].session_title == "Intervals"


class TestListPendingDebriefs:
    """Pending derivation: completed plan sessions without a debrief row (#189 AC3)."""

    async def _pending(self, db_session_factory, *, athlete_id: int, today: date):
        async with db_session_factory() as session:
            return await list_pending_debriefs(session, athlete_id=athlete_id, today=today)

    async def test_completed_undebriefed_sessions_are_pending(self, db_session_factory) -> None:
        """Approved-draft day slots strictly before today with no debrief are pending."""
        async with db_session_factory() as session:
            await _seed_approved_draft(session, _week_draft())

        pending = await self._pending(
            db_session_factory, athlete_id=DEFAULT_ATHLETE_ID, today=date(2026, 10, 8)
        )

        assert [(p.plan_session_key, p.session_title) for p in pending] == [
            ("2026-10-05", "Easy spin"),
            ("2026-10-06", "Threshold 3x12"),
        ]

    async def test_today_and_future_sessions_are_not_pending(self, db_session_factory) -> None:
        """Only strictly-past sessions count as completed (local proxy, no ICU)."""
        async with db_session_factory() as session:
            await _seed_approved_draft(session, _week_draft())

        pending = await self._pending(
            db_session_factory, athlete_id=DEFAULT_ATHLETE_ID, today=date(2026, 10, 6)
        )

        assert [p.plan_session_key for p in pending] == ["2026-10-05"]

    async def test_debriefed_sessions_are_excluded_for_that_athlete(
        self, db_session_factory
    ) -> None:
        """A session with a debrief row for THIS athlete is no longer pending."""
        async with db_session_factory() as session:
            await _seed_approved_draft(session, _week_draft())
            await save_debrief(
                session,
                athlete_id=DEFAULT_ATHLETE_ID,
                payload=_save_payload(plan_session_key="2026-10-05"),
                cipher=TEST_CIPHER,
            )

        pending = await self._pending(
            db_session_factory, athlete_id=DEFAULT_ATHLETE_ID, today=date(2026, 10, 8)
        )

        assert [p.plan_session_key for p in pending] == ["2026-10-06"]

    async def test_another_athletes_debrief_does_not_clear_the_pending_state(
        self, db_session_factory
    ) -> None:
        """Athlete B's debrief rows never mask athlete A's pending sessions (AC4)."""
        async with db_session_factory() as session:
            await _seed_approved_draft(session, _week_draft())
            await save_debrief(
                session,
                athlete_id=athlete_id_from_email("other@example.com"),
                payload=_save_payload(plan_session_key="2026-10-05"),
                cipher=TEST_CIPHER,
            )

        pending = await self._pending(
            db_session_factory, athlete_id=DEFAULT_ATHLETE_ID, today=date(2026, 10, 8)
        )

        assert [p.plan_session_key for p in pending] == ["2026-10-05", "2026-10-06"]

    async def test_non_approved_drafts_never_become_pending(self, db_session_factory) -> None:
        """draft/submitted/superseded/rejected drafts carry no pending sessions."""
        week_start, week_end = week_bounds("2026-W41")
        async with db_session_factory() as session:
            now = datetime.now(UTC).isoformat()
            for status in ("draft", "submitted", "superseded", "rejected"):
                session.add(
                    PlanDraftRow(
                        week_start_date=week_start,
                        week_end_date=week_end,
                        content=build_week_markdown(_week_draft()),
                        status=status,
                        created_at=now,
                        updated_at=now,
                    )
                )
            await session.commit()

        pending = await self._pending(
            db_session_factory, athlete_id=DEFAULT_ATHLETE_ID, today=date(2026, 10, 8)
        )

        assert pending == []

    async def test_pending_is_ordered_by_session_key(self, db_session_factory) -> None:
        """Multiple pending sessions render in chronological order."""
        draft = _week_draft(
            days=[
                _day(day_of_week="tue", date="2026-10-06", session_title="Later"),
                _day(day_of_week="mon", date="2026-10-05", session_title="Earlier"),
            ],
            total_tss=90,
            hard_days=2,
            easy_days=0,
        )
        async with db_session_factory() as session:
            await _seed_approved_draft(session, draft)

        pending = await self._pending(
            db_session_factory, athlete_id=DEFAULT_ATHLETE_ID, today=date(2026, 10, 8)
        )

        assert [p.plan_session_key for p in pending] == ["2026-10-05", "2026-10-06"]

    async def test_empty_database_yields_no_pending(self, db_session_factory) -> None:
        """No drafts → no pending (graceful empty state)."""
        pending = await self._pending(
            db_session_factory, athlete_id=DEFAULT_ATHLETE_ID, today=date(2026, 10, 8)
        )

        assert pending == []


class TestDismissDebriefNudges:
    """Persisted nudge dismissal — metadata rows & pending filtering (#477).

    A dismissal is the athlete's explicit "do not nudge this session again"
    decision. It persists as metadata only (athlete + session key +
    timestamp — MADR-008 C3: no RPE, no notes, no wellness value), is
    idempotent per (athlete, session) and is NOT a debrief: adherence and
    the divergence digest keep counting only real ``debriefs`` rows.
    """

    async def test_dismissal_persists_metadata_only_rows(
        self, db_session_factory, db_path: Path
    ) -> None:
        """One row per dismissed session key; no health content columns."""
        async with db_session_factory() as session:
            written = await dismiss_debrief_nudges(
                session,
                athlete_id=DEFAULT_ATHLETE_ID,
                plan_session_keys=["2026-10-05", "2026-10-06"],
            )

        assert written == 2
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute(
                "SELECT athlete_id, plan_session_key FROM debrief_dismissal_flags "
                "ORDER BY plan_session_key"
            ).fetchall()
            columns = [row[1] for row in conn.execute("PRAGMA table_info(debrief_dismissal_flags)")]
        assert [tuple(row) for row in rows] == [
            (DEFAULT_ATHLETE_ID, "2026-10-05"),
            (DEFAULT_ATHLETE_ID, "2026-10-06"),
        ]
        assert "rpe" not in columns
        assert "notes_encrypted" not in columns

    async def test_dismissal_is_idempotent(self, db_session_factory) -> None:
        """Re-dismissing an already dismissed session writes no second row."""
        async with db_session_factory() as session:
            first = await dismiss_debrief_nudges(
                session,
                athlete_id=DEFAULT_ATHLETE_ID,
                plan_session_keys=["2026-10-05", "2026-10-05"],
            )
            second = await dismiss_debrief_nudges(
                session, athlete_id=DEFAULT_ATHLETE_ID, plan_session_keys=["2026-10-05"]
            )

        assert (first, second) == (1, 0)

    async def test_an_already_written_flag_is_a_conflict_tolerant_noop(
        self, db_session_factory, db_path: Path
    ) -> None:
        """The concurrent double-× loser no longer raises (ON CONFLICT DO NOTHING).

        The flag exists before the call (the race winner's commit): the
        atomic conflict-tolerant insert reports zero new rows instead of an
        ``IntegrityError`` that the endpoint would map to a spurious 503.
        """
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO debrief_dismissal_flags "
                "(athlete_id, plan_session_key, dismissed_at) "
                "VALUES (?, '2026-10-05', 'winner')",
                (DEFAULT_ATHLETE_ID,),
            )

        async with db_session_factory() as session:
            written = await dismiss_debrief_nudges(
                session, athlete_id=DEFAULT_ATHLETE_ID, plan_session_keys=["2026-10-05"]
            )

        assert written == 0
        with sqlite3.connect(db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM debrief_dismissal_flags").fetchone()[0]
        assert count == 1

    async def test_empty_keys_write_nothing(self, db_session_factory, db_path: Path) -> None:
        """An empty write set commits nothing (the Skip-all empty state)."""
        async with db_session_factory() as session:
            written = await dismiss_debrief_nudges(
                session, athlete_id=DEFAULT_ATHLETE_ID, plan_session_keys=[]
            )

        assert written == 0
        with sqlite3.connect(db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM debrief_dismissal_flags").fetchone()[0]
        assert count == 0

    async def test_dismissed_sessions_are_excluded_from_pending(self, db_session_factory) -> None:
        """A dismissed session never resurfaces in the pending derivation (AC2)."""
        async with db_session_factory() as session:
            await _seed_approved_draft(session, _week_draft())
            await dismiss_debrief_nudges(
                session, athlete_id=DEFAULT_ATHLETE_ID, plan_session_keys=["2026-10-05"]
            )

        async with db_session_factory() as session:
            pending = await list_pending_debriefs(
                session, athlete_id=DEFAULT_ATHLETE_ID, today=date(2026, 10, 8)
            )

        assert [item.plan_session_key for item in pending] == ["2026-10-06"]

    async def test_dismissal_is_per_athlete(self, db_session_factory) -> None:
        """Athlete B's dismissal never hides athlete A's pending sessions (AC4)."""
        other_athlete = athlete_id_from_email("other@example.com")
        async with db_session_factory() as session:
            await _seed_approved_draft(session, _week_draft())
            await dismiss_debrief_nudges(
                session, athlete_id=other_athlete, plan_session_keys=["2026-10-05"]
            )

        async with db_session_factory() as session:
            pending = await list_pending_debriefs(
                session, athlete_id=DEFAULT_ATHLETE_ID, today=date(2026, 10, 8)
            )

        assert [item.plan_session_key for item in pending] == ["2026-10-05", "2026-10-06"]


class TestPendingDebriefDigest:
    """The coach prompt digest for pending debriefs (MADR-0010 greeting hook)."""

    def test_empty_pending_yields_no_digest(self) -> None:
        """No pending sessions → no digest section (graceful empty state)."""
        assert pending_debrief_digest([]) is None

    def test_digest_lists_metadata_only(self) -> None:
        """The digest carries date + title — never notes or RPE (nLPD)."""
        pending = [
            PendingDebrief(plan_session_key="2026-10-05", session_title="Easy spin"),
            PendingDebrief(plan_session_key="2026-10-06", session_title="Threshold 3x12"),
        ]

        digest = pending_debrief_digest(pending)

        assert digest is not None
        assert "2026-10-05: Easy spin" in digest
        assert "2026-10-06: Threshold 3x12" in digest
        assert "request_rpe" in digest

    def test_apply_appends_the_digest_to_the_prompt(self) -> None:
        """apply_pending_debrief_digest appends only when sessions are pending."""
        base = "BASE PROMPT"
        assert apply_pending_debrief_digest(base, []) == base
        extended = apply_pending_debrief_digest(
            base, [PendingDebrief(plan_session_key="2026-10-05", session_title="Easy spin")]
        )
        assert extended.startswith(base)
        assert "2026-10-05: Easy spin" in extended


class TestRpeRequestModel:
    """The coach's request_rpe tool payload (SSE rpe_request event, #189 AC3)."""

    def test_valid_request_passes(self) -> None:
        request = RpeRequest.model_validate(
            {"plan_session_key": "2026-10-06", "session_title": "Threshold 3x12"}
        )

        assert request.plan_session_key == "2026-10-06"
        assert request.session_title == "Threshold 3x12"

    def test_plan_session_key_must_be_a_real_iso_date(self) -> None:
        with pytest.raises(ValidationError):
            RpeRequest.model_validate({"plan_session_key": "junk", "session_title": "X"})

    def test_session_title_is_required_and_capped(self) -> None:
        with pytest.raises(ValidationError):
            RpeRequest.model_validate({"plan_session_key": "2026-10-06", "session_title": ""})
        with pytest.raises(ValidationError):
            RpeRequest.model_validate(
                {"plan_session_key": "2026-10-06", "session_title": "x" * 201}
            )


class TestListDebriefRpes:
    """The divergence digest's executed side — decrypt-on-read (#236, #243 AC2)."""

    async def _save_rpe(self, session, *, key: str, rpe: int) -> None:
        """Persist one debrief through the save path (encrypted on write)."""
        await save_debrief(
            session,
            athlete_id=DEFAULT_ATHLETE_ID,
            payload=_save_payload(plan_session_key=key, rpe=rpe, notes=None),
            cipher=TEST_CIPHER,
        )

    async def test_rpes_decrypt_to_integers(self, db_session_factory) -> None:
        """The projection returns key → INTEGER rpe, decrypted server-side."""
        async with db_session_factory() as session:
            await self._save_rpe(session, key="2026-10-05", rpe=3)
            await self._save_rpe(session, key="2026-10-06", rpe=9)

            rpes = await list_debrief_rpes(
                session, athlete_id=DEFAULT_ATHLETE_ID, cipher=TEST_CIPHER
            )

        assert rpes == {"2026-10-05": 3, "2026-10-06": 9}

    async def test_rpes_are_scoped_per_athlete(self, db_session_factory) -> None:
        """Athlete B's rows never appear in athlete A's projection (#189 AC4)."""
        other = athlete_id_from_email("other@example.com")
        async with db_session_factory() as session:
            await self._save_rpe(session, key="2026-10-05", rpe=3)
            await save_debrief(
                session,
                athlete_id=other,
                payload=_save_payload(plan_session_key="2026-10-06", rpe=9, notes=None),
                cipher=TEST_CIPHER,
            )

            rpes = await list_debrief_rpes(
                session, athlete_id=DEFAULT_ATHLETE_ID, cipher=TEST_CIPHER
            )

        assert rpes == {"2026-10-05": 3}

    async def test_a_null_rpe_row_is_skipped_not_crashed(self, db_session_factory) -> None:
        """A tampered NULL-rpe row fails safe: no entry, never a crash/leak."""
        async with db_session_factory() as session:
            await self._save_rpe(session, key="2026-10-05", rpe=3)
            session.add(
                DebriefRow(
                    athlete_id=DEFAULT_ATHLETE_ID,
                    session_external_id=None,
                    plan_session_key="2026-10-06",
                    rpe=None,
                    notes_encrypted=None,
                    created_at="2026-10-06T10:00:00+00:00",
                    updated_at="2026-10-06T10:00:00+00:00",
                )
            )
            await session.commit()

            rpes = await list_debrief_rpes(
                session, athlete_id=DEFAULT_ATHLETE_ID, cipher=TEST_CIPHER
            )

        assert rpes == {"2026-10-05": 3}

    async def test_a_tampered_rpe_token_is_skipped_not_crashed(self, db_session_factory) -> None:
        """A tampered non-NULL token fails safe like the NULL case (#259 R5).

        A token encrypted under a different key is undecryptable for the
        lane cipher — the row yields no entry (the session drops out of the
        divergence facts and counts as missed) instead of crashing the read
        with ``InvalidToken``.
        """
        tampered = Fernet(Fernet.generate_key()).encrypt(b"9").decode("ascii")
        async with db_session_factory() as session:
            await self._save_rpe(session, key="2026-10-05", rpe=3)
            session.add(
                DebriefRow(
                    athlete_id=DEFAULT_ATHLETE_ID,
                    session_external_id=None,
                    plan_session_key="2026-10-06",
                    rpe=tampered,
                    notes_encrypted=None,
                    created_at="2026-10-06T10:00:00+00:00",
                    updated_at="2026-10-06T10:00:00+00:00",
                )
            )
            await session.commit()

            rpes = await list_debrief_rpes(
                session, athlete_id=DEFAULT_ATHLETE_ID, cipher=TEST_CIPHER
            )

        assert rpes == {"2026-10-05": 3}


class TestSelectDebriefNudgePayload:
    """Inline nudge selection policy — budget, freshness TTL, ordering (#476).

    The policy is a PURE function of (pending candidates, today, the configured
    freshness window): no LLM invocation, no I/O, no clock read (AC5). The
    budget is at most one nudge (AC1), sessions older than the window are
    excluded (AC2), and the primary is chosen newest-first with same-day
    higher-load sessions winning (AC3). The returned payload is bounded —
    ``primary_nudge`` + ``remaining_count``, never an unbounded banner array
    (AC4).
    """

    TODAY = date(2026, 12, 12)

    def _nudge(self, key: str, title: str, tss: float | None = None) -> PendingDebrief:
        """Return one pending candidate with an optional planned load."""
        return PendingDebrief(plan_session_key=key, session_title=title, planned_tss=tss)

    def test_empty_pending_yields_an_empty_payload(self) -> None:
        """No candidates → no primary nudge and a zero remainder."""
        payload = select_debrief_nudge_payload([], today=self.TODAY, freshness_hours=72)

        assert payload.primary_nudge is None
        assert payload.remaining_count == 0

    def test_budget_is_at_most_one_nudge(self) -> None:
        """AC1: four fresh candidates still yield exactly one inline nudge."""
        pending = [
            self._nudge(f"2026-12-{day:02d}", "Endurance ride", 40) for day in (9, 10, 11, 12)
        ]

        payload = select_debrief_nudge_payload(pending, today=self.TODAY, freshness_hours=72)

        assert payload.primary_nudge is not None
        assert payload.primary_nudge.plan_session_key == "2026-12-12"
        # The remainder is a count, never a second nudge object (AC4).
        assert payload.remaining_count == 3

    def test_sessions_older_than_the_freshness_window_are_excluded(self) -> None:
        """AC2: a session older than 72h never claims the inline nudge."""
        pending = [
            self._nudge("2026-12-08", "Stale endurance", 40),  # 96h old
            self._nudge("2026-12-11", "Fresh threshold", 95),
        ]

        payload = select_debrief_nudge_payload(pending, today=self.TODAY, freshness_hours=72)

        assert payload.primary_nudge is not None
        assert payload.primary_nudge.plan_session_key == "2026-12-11"
        assert payload.remaining_count == 0

    def test_a_session_exactly_at_the_window_boundary_stays_fresh(self) -> None:
        """AC2 boundary: exactly 72h old is NOT 'older than' the window."""
        pending = [self._nudge("2026-12-09", "Boundary ride", 60)]

        payload = select_debrief_nudge_payload(pending, today=self.TODAY, freshness_hours=72)

        assert payload.primary_nudge is not None
        assert payload.primary_nudge.plan_session_key == "2026-12-09"

    def test_only_stale_sessions_yield_an_empty_payload(self) -> None:
        """AC2: when everything is stale, silence is the answer (no nudge)."""
        pending = [self._nudge("2026-12-07", "Old ride", 40)]

        payload = select_debrief_nudge_payload(pending, today=self.TODAY, freshness_hours=72)

        assert payload.primary_nudge is None
        assert payload.remaining_count == 0

    def test_the_freshness_window_is_configurable(self) -> None:
        """AC2: the window is injected — 48h old passes a 72h TTL, fails 24h."""
        pending = [self._nudge("2026-12-10", "Two-day-old ride", 55)]

        narrowed = select_debrief_nudge_payload(pending, today=self.TODAY, freshness_hours=24)
        widened = select_debrief_nudge_payload(pending, today=self.TODAY, freshness_hours=48)

        assert narrowed.primary_nudge is None
        assert widened.primary_nudge is not None

    def test_the_primary_is_the_newest_fresh_session(self) -> None:
        """AC3: newest-first — input order never decides the primary."""
        pending = [
            self._nudge("2026-12-09", "Oldest fresh", 120),
            self._nudge("2026-12-11", "Newest fresh", 30),
            self._nudge("2026-12-10", "Middle fresh", 80),
        ]

        payload = select_debrief_nudge_payload(pending, today=self.TODAY, freshness_hours=72)

        assert payload.primary_nudge is not None
        assert payload.primary_nudge.plan_session_key == "2026-12-11"
        assert payload.primary_nudge.session_title == "Newest fresh"

    def test_same_day_tie_break_prefers_the_higher_load_session(self) -> None:
        """AC3: on the same day, key/intense sessions outrank routine ones."""
        pending = [
            self._nudge("2026-12-11", "Routine endurance", 40),
            self._nudge("2026-12-11", "Threshold 3x12", 110),
        ]

        payload = select_debrief_nudge_payload(pending, today=self.TODAY, freshness_hours=72)

        assert payload.primary_nudge is not None
        assert payload.primary_nudge.session_title == "Threshold 3x12"
        assert payload.remaining_count == 1

    def test_same_day_without_a_known_load_yields_to_a_quantified_session(self) -> None:
        """AC3: an unquantified session ranks last on its own day."""
        pending = [
            self._nudge("2026-12-11", "Unscheduled skills", None),
            self._nudge("2026-12-11", "VO2 intervals", 90),
        ]

        payload = select_debrief_nudge_payload(pending, today=self.TODAY, freshness_hours=72)

        assert payload.primary_nudge is not None
        assert payload.primary_nudge.session_title == "VO2 intervals"

    def test_same_day_numeric_zero_load_outranks_an_unknown_load(self) -> None:
        """AC3: the rubric is total — a genuine 0 still beats a non-numeric cell.

        ``None`` maps to no rank, never to a numeric ``0``: the sort key makes
        "unknown load ranks last" literal, independent of input order.
        """
        pending = [
            self._nudge("2026-12-11", "Unscheduled skills", None),
            self._nudge("2026-12-11", "Recovery spin", 0),
        ]

        payload = select_debrief_nudge_payload(pending, today=self.TODAY, freshness_hours=72)

        assert payload.primary_nudge is not None
        assert payload.primary_nudge.session_title == "Recovery spin"

    def test_selection_does_not_mutate_the_candidate_list(self) -> None:
        """AC5: the policy is pure — the caller's list keeps its order."""
        pending = [
            self._nudge("2026-12-09", "Oldest fresh", 120),
            self._nudge("2026-12-11", "Newest fresh", 30),
        ]
        original = list(pending)

        select_debrief_nudge_payload(pending, today=self.TODAY, freshness_hours=72)

        assert pending == original


class TestPlannedLoadParsing:
    """The day-row load cell feeds the same-day priority rubric (#476 AC3)."""

    def test_planned_tss_is_parsed_from_the_day_row(self) -> None:
        line = "| sat | 2026-12-12 | Threshold 3x12 | Z4 | 95 | 80m |"

        sessions = parse_plan_day_rows(line)

        assert sessions[0].planned_tss == 95.0

    def test_a_non_numeric_load_cell_degrades_to_none(self) -> None:
        line = "| sat | 2026-12-12 | Skills session | — | n/a | 30m |"

        sessions = parse_plan_day_rows(line)

        assert sessions[0].planned_tss is None


class TestQuickRateRubric:
    """Quick-rate chips, the prescribed-intensity rubric & the freshness filter.

    #478 (epic #474 S3) adds the one-click rating path: four chips map to a
    fixed RPE (documented rubric, pinned here), the anomaly affordance is a
    PURE function of (prescribed zone, reported RPE), and the freshness
    window is shared with the coach-prompt digest so a stale session can
    never trigger an RPE flow anywhere.
    """

    TODAY = date(2026, 12, 12)

    def test_the_chip_to_rpe_mapping_is_the_documented_rubric(self) -> None:
        """AC3: Easy/On target/Tough/Wrecked map to 2/5/8/10."""
        assert QUICK_RATE_RPE == {"easy": 2, "on_target": 5, "tough": 8, "wrecked": 10}

    def test_the_prescribed_zone_is_parsed_from_the_focus_cell(self) -> None:
        """ "Endurance Z2" prescribes zone 2; a range cell takes the top zone."""
        endurance = parse_plan_day_rows("| sat | 2026-12-12 | Long ride | Endurance Z2 | 90 | 2h |")
        threshold = parse_plan_day_rows("| tue | 2026-12-08 | Threshold 3x12 | Z4–Z5 | 95 | 80m |")

        assert endurance[0].prescribed_zone == 2
        assert threshold[0].prescribed_zone == 5

    def test_an_endurance_keyword_without_a_zone_maps_to_zone_2(self) -> None:
        """A prose focus ("Recovery spin") still expresses an easy prescription."""
        sessions = parse_plan_day_rows("| mon | 2026-12-07 | Spin | Recovery ride | 30 | 40m |")

        assert sessions[0].prescribed_zone == 2

    def test_a_cell_without_a_prescription_yields_none(self) -> None:
        """No zone token and no endurance keyword → no prescribed intensity."""
        sessions = parse_plan_day_rows("| sun | 2026-12-06 | Skills | — | 20 | 30m |")

        assert sessions[0].prescribed_zone is None

    def test_endurance_rated_tough_or_wrecked_is_a_divergence(self) -> None:
        """AC4 rubric: Z2 prescribed + Tough (8) / Wrecked (10) diverges."""
        assert is_significant_divergence(prescribed_zone=2, rpe=8) is True
        assert is_significant_divergence(prescribed_zone=2, rpe=10) is True
        assert is_significant_divergence(prescribed_zone=1, rpe=8) is True

    def test_normal_endurance_ratings_are_not_a_divergence(self) -> None:
        """AC4: Easy (2) / On target (5) never triggers the discuss affordance."""
        assert is_significant_divergence(prescribed_zone=2, rpe=2) is False
        assert is_significant_divergence(prescribed_zone=2, rpe=5) is False
        # 7 is the classic flagged-exertion floor but not yet a Z2 divergence.
        assert is_significant_divergence(prescribed_zone=2, rpe=7) is False

    def test_hard_prescriptions_rated_hard_are_not_a_divergence(self) -> None:
        """AC4: a threshold/VO2 session rated Tough is expected, not anomalous."""
        assert is_significant_divergence(prescribed_zone=4, rpe=8) is False
        assert is_significant_divergence(prescribed_zone=5, rpe=10) is False

    def test_missing_prescription_never_invents_a_divergence(self) -> None:
        """AC4 fail-safe: without a prescription there is nothing to diverge from."""
        assert is_significant_divergence(prescribed_zone=None, rpe=10) is False

    def test_filter_fresh_pending_shares_the_window_with_the_digest(self) -> None:
        """The digest filter is the nudge filter: stale sessions leave both."""
        pending = [
            PendingDebrief(plan_session_key="2026-12-07", session_title="Stale"),
            PendingDebrief(plan_session_key="2026-12-09", session_title="Boundary"),
            PendingDebrief(plan_session_key="2026-12-11", session_title="Fresh"),
        ]

        fresh = filter_fresh_pending(pending, today=self.TODAY, freshness_hours=72)

        assert [item.session_title for item in fresh] == ["Boundary", "Fresh"]
        # Pure: the caller's list is never mutated (input order preserved).
        assert [item.session_title for item in pending] == ["Stale", "Boundary", "Fresh"]
