"""Alembic migration contract for the persistence layer (#166/#167, MADR-008).

Migration 0001 creates ONLY the ``athlete_objectives`` table (KIS scoping:
the remaining MADR-008 tables arrive with their own stories as incremental
migrations). Migration 0002 (#167) adds ``periodization_phases`` — the
macrocycle phase plan per objective, FK-cascaded onto its parent row. The
contract pins the exact column set, the CHECK constraints, the foreign key
and the downgrade path, so the schema the ORM models against can never drift
silently. Migrations are also exercised through the packaged ``alembic.ini``
(script_location resolved via ``%(here)s``) with the database URL derived
from ``COACH_DB_PATH`` — the same wiring the container entrypoint uses at
startup (MADR-008: a failed migration aborts startup).
"""

import os
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from cryptography.fernet import Fernet

from tests.conftest import alembic_config

EXPECTED_COLUMNS = (
    "id",
    "objective_type",
    "title",
    "description",
    "target_metric",
    "target_value",
    "target_date",
    "availability_notes",
    "status",
    "created_at",
    "updated_at",
)

OBJECTIVE_TYPE_CHECK = "objective_type IN ('outcome', 'process', 'milestone')"
STATUS_CHECK = "status IN ('active', 'achieved', 'abandoned')"

EXPECTED_PHASE_COLUMNS = (
    "id",
    "objective_id",
    "phase_type",
    "name",
    "start_date",
    "end_date",
    "focus",
    "weekly_hours_target",
    "notes",
    "created_at",
    "updated_at",
)

PHASE_TYPE_CHECK = "phase_type IN ('base', 'build', 'peak', 'taper', 'recovery', 'competition')"
PHASE_DATE_ORDER_CHECK = "start_date <= end_date"

EXPECTED_PLAN_DRAFT_COLUMNS = (
    "id",
    "week_start_date",
    "week_end_date",
    "content",
    "status",
    "approved_at",
    "github_issue_ref",
    "created_at",
    "updated_at",
)

PLAN_DRAFT_STATUS_CHECK = "status IN ('draft', 'submitted', 'approved', 'rejected', 'superseded')"
PLAN_DRAFT_WEEK_RANGE_CHECK = "week_start_date <= week_end_date"

EXPECTED_DEBRIEF_COLUMNS = (
    "id",
    "athlete_id",
    "session_external_id",
    "plan_session_key",
    "rpe",
    "notes_encrypted",
    "created_at",
    "updated_at",
)

DEBRIEF_RPE_RANGE_CHECK = "rpe BETWEEN 1 AND 10"

EXPECTED_WEEK_ADHERENCE_COLUMNS = (
    "id",
    "athlete_id",
    "week_key",
    "planned_count",
    "completed_count",
    "adherence_pct",
    "computed_at",
)

WEEK_ADHERENCE_PCT_RANGE_CHECK = "adherence_pct BETWEEN 0 AND 100"


def _connect(db_path: Path) -> sqlite3.Connection:
    """Open the per-test database file with the stdlib driver."""
    return sqlite3.connect(db_path)


def _table_names(db_path: Path) -> set[str]:
    """Return every table name in the database."""
    with _connect(db_path) as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {row[0] for row in rows}


def _column_flags(db_path: Path) -> dict[str, tuple[bool, bool]]:
    """Return ``(notnull, is_pk)`` flags per column of athlete_objectives."""
    with _connect(db_path) as conn:
        rows = conn.execute("PRAGMA table_info(athlete_objectives)").fetchall()
    return {row[1]: (bool(row[3]), bool(row[5])) for row in rows}


def _table_sql(db_path: Path) -> str:
    """Return the CREATE TABLE statement text of athlete_objectives."""
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='athlete_objectives'"
        ).fetchone()
    assert row is not None, "athlete_objectives table is missing"
    return str(row[0])


def _phase_table_sql(db_path: Path) -> str:
    """Return the CREATE TABLE statement text of periodization_phases."""
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='periodization_phases'"
        ).fetchone()
    assert row is not None, "periodization_phases table is missing"
    return str(row[0])


def _phase_column_flags(db_path: Path) -> dict[str, tuple[bool, bool]]:
    """Return ``(notnull, is_pk)`` flags per column of periodization_phases."""
    with _connect(db_path) as conn:
        rows = conn.execute("PRAGMA table_info(periodization_phases)").fetchall()
    return {row[1]: (bool(row[3]), bool(row[5])) for row in rows}


def _phase_indexed_columns(db_path: Path) -> set[str]:
    """Return every column covered by an index on periodization_phases."""
    with _connect(db_path) as conn:
        indexes = conn.execute("PRAGMA index_list(periodization_phases)").fetchall()
        columns: set[str] = set()
        for index in indexes:
            columns.update(
                row[2] for row in conn.execute(f"PRAGMA index_info({index[1]})").fetchall()
            )
    return columns


class TestInitialMigration:
    """Migration 0001 creates exactly the MADR-008 athlete_objectives table."""

    def test_upgrade_0001_creates_only_athlete_objectives(self, db_path: Path) -> None:
        """After upgrade 0001, athlete_objectives is the only domain table."""
        command.upgrade(alembic_config(), "0001")

        domain_tables = _table_names(db_path) - {"alembic_version", "sqlite_sequence"}
        assert domain_tables == {"athlete_objectives"}

    def test_table_columns_match_the_madr008_schema(self, db_path: Path) -> None:
        """The column set matches the MADR-008 schema sketch exactly, in order."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            columns = [
                row[1] for row in conn.execute("PRAGMA table_info(athlete_objectives)").fetchall()
            ]

        assert tuple(columns) == EXPECTED_COLUMNS

    def test_required_columns_are_not_null(self, db_path: Path) -> None:
        """id/objective_type/title/status/created_at/updated_at are NOT NULL."""
        command.upgrade(alembic_config(), "head")

        flags = _column_flags(db_path)
        for column in ("objective_type", "title", "status", "created_at", "updated_at"):
            assert flags[column][0] is True, column

    def test_optional_columns_are_nullable(self, db_path: Path) -> None:
        """description/target_metric/target_value/target_date/availability_notes allow NULL."""
        command.upgrade(alembic_config(), "head")

        flags = _column_flags(db_path)
        for column in (
            "description",
            "target_metric",
            "target_value",
            "target_date",
            "availability_notes",
        ):
            assert flags[column][0] is False, column

    def test_id_is_the_primary_key(self, db_path: Path) -> None:
        """id is the single INTEGER primary key (AUTOINCREMENT rowid alias)."""
        command.upgrade(alembic_config(), "head")

        flags = _column_flags(db_path)
        assert flags["id"][1] is True
        assert [name for name, (_, pk) in flags.items() if pk] == ["id"]

    def test_check_constraints_are_declared(self, db_path: Path) -> None:
        """objective_type and status carry their MADR-008 CHECK constraints."""
        command.upgrade(alembic_config(), "head")

        sql = _table_sql(db_path)
        assert OBJECTIVE_TYPE_CHECK in sql
        assert STATUS_CHECK in sql

    def test_objective_type_check_rejects_unknown_values(self, db_path: Path) -> None:
        """Inserting an objective_type outside the enum fails the CHECK."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            with pytest.raises(sqlite3.IntegrityError, match="objective_type"):
                conn.execute(
                    "INSERT INTO athlete_objectives "
                    "(objective_type, title, status, created_at, updated_at) "
                    "VALUES ('fantasy', 't', 'active', 'c', 'u')"
                )

    def test_status_check_rejects_unknown_values(self, db_path: Path) -> None:
        """Inserting a status outside the enum fails the CHECK."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            with pytest.raises(sqlite3.IntegrityError, match="status"):
                conn.execute(
                    "INSERT INTO athlete_objectives "
                    "(objective_type, title, status, created_at, updated_at) "
                    "VALUES ('outcome', 't', 'retired', 'c', 'u')"
                )

    def test_status_defaults_to_active(self, db_path: Path) -> None:
        """A row inserted without an explicit status lands as 'active'."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            conn.execute(
                "INSERT INTO athlete_objectives "
                "(objective_type, title, created_at, updated_at) "
                "VALUES ('outcome', 't', 'c', 'u')"
            )
            status = conn.execute(
                "SELECT status FROM athlete_objectives WHERE title = 't'"
            ).fetchone()[0]

        assert status == "active"

    def test_downgrade_base_drops_the_table(self, db_path: Path) -> None:
        """Downgrade to base removes athlete_objectives (authored, per ADR)."""
        command.upgrade(alembic_config(), "head")
        command.downgrade(alembic_config(), "base")

        assert "athlete_objectives" not in _table_names(db_path)


class TestPeriodizationMigration:
    """Migration 0002 adds the MADR-008 periodization_phases table (#167)."""

    def test_upgrade_head_creates_both_domain_tables(self, db_path: Path) -> None:
        """After upgrade head, the MADR-008 domain tables exist (#167).

        Superseded for #168: migration 0003 adds the C3 ``plan_drafts``
        table. Superseded for #189: migration 0004 adds the C2 ``debriefs``
        table. Superseded for #234: migration 0005 adds the C3
        ``week_adherence`` metric table, so head now carries five domain
        tables. Superseded for #477: migration 0010 adds the C3
        ``debrief_dismissal_flags`` table.
        """
        command.upgrade(alembic_config(), "head")

        domain_tables = _table_names(db_path) - {"alembic_version", "sqlite_sequence"}
        assert domain_tables == {
            "athlete_objectives",
            "periodization_phases",
            "plan_drafts",
            "debriefs",
            "week_adherence",
            "agent_settings",
            "conversation_threads",
            "conversation_messages",
            "debrief_dismissal_flags",
        }

    def test_phase_table_columns_match_the_madr008_schema(self, db_path: Path) -> None:
        """The column set matches the MADR-008 schema sketch exactly, in order."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            columns = [
                row[1] for row in conn.execute("PRAGMA table_info(periodization_phases)").fetchall()
            ]

        assert tuple(columns) == EXPECTED_PHASE_COLUMNS

    def test_phase_required_columns_are_not_null(self, db_path: Path) -> None:
        """objective_id/phase_type/name/dates/timestamps are NOT NULL."""
        command.upgrade(alembic_config(), "head")

        flags = _phase_column_flags(db_path)
        for column in (
            "objective_id",
            "phase_type",
            "name",
            "start_date",
            "end_date",
            "created_at",
            "updated_at",
        ):
            assert flags[column][0] is True, column

    def test_phase_optional_columns_are_nullable(self, db_path: Path) -> None:
        """focus/weekly_hours_target/notes allow NULL."""
        command.upgrade(alembic_config(), "head")

        flags = _phase_column_flags(db_path)
        for column in ("focus", "weekly_hours_target", "notes"):
            assert flags[column][0] is False, column

    def test_phase_id_is_the_primary_key(self, db_path: Path) -> None:
        """id is the single INTEGER primary key (AUTOINCREMENT rowid alias)."""
        command.upgrade(alembic_config(), "head")

        flags = _phase_column_flags(db_path)
        assert flags["id"][1] is True
        assert [name for name, (_, pk) in flags.items() if pk] == ["id"]

    def test_phase_check_constraints_are_declared(self, db_path: Path) -> None:
        """phase_type and the date order carry their MADR-008 CHECK constraints."""
        command.upgrade(alembic_config(), "head")

        sql = _phase_table_sql(db_path)
        assert PHASE_TYPE_CHECK in sql
        assert PHASE_DATE_ORDER_CHECK in sql

    def test_phase_type_check_rejects_unknown_values(self, db_path: Path) -> None:
        """Inserting a phase_type outside the enum fails the CHECK."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                "INSERT INTO athlete_objectives "
                "(objective_type, title, created_at, updated_at) "
                "VALUES ('outcome', 't', 'c', 'u')"
            )
            objective_id = conn.execute(
                "SELECT id FROM athlete_objectives WHERE title = 't'"
            ).fetchone()[0]
            with pytest.raises(sqlite3.IntegrityError, match="phase_type"):
                conn.execute(
                    "INSERT INTO periodization_phases "
                    "(objective_id, phase_type, name, start_date, end_date, "
                    "created_at, updated_at) "
                    "VALUES (?, 'fantasy', 'n', '2026-01-01', '2026-02-01', 'c', 'u')",
                    (objective_id,),
                )

    def test_date_order_check_rejects_inverted_ranges(self, db_path: Path) -> None:
        """Inserting a phase with start_date after end_date fails the CHECK."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                "INSERT INTO athlete_objectives "
                "(objective_type, title, created_at, updated_at) "
                "VALUES ('outcome', 't', 'c', 'u')"
            )
            objective_id = conn.execute(
                "SELECT id FROM athlete_objectives WHERE title = 't'"
            ).fetchone()[0]
            with pytest.raises(sqlite3.IntegrityError, match="date_order"):
                conn.execute(
                    "INSERT INTO periodization_phases "
                    "(objective_id, phase_type, name, start_date, end_date, "
                    "created_at, updated_at) "
                    "VALUES (?, 'base', 'n', '2026-02-01', '2026-01-01', 'c', 'u')",
                    (objective_id,),
                )

    def test_objective_id_foreign_key_rejects_unknown_parent(self, db_path: Path) -> None:
        """Inserting a phase for a nonexistent objective fails the FK."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO periodization_phases "
                    "(objective_id, phase_type, name, start_date, end_date, "
                    "created_at, updated_at) "
                    "VALUES (99999, 'base', 'n', '2026-01-01', '2026-02-01', 'c', 'u')"
                )

    def test_objective_id_foreign_key_cascades_deletes(self, db_path: Path) -> None:
        """Deleting the parent objective removes its phases (MADR-008 CASCADE)."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                "INSERT INTO athlete_objectives "
                "(objective_type, title, created_at, updated_at) "
                "VALUES ('outcome', 't', 'c', 'u')"
            )
            objective_id = conn.execute(
                "SELECT id FROM athlete_objectives WHERE title = 't'"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO periodization_phases "
                "(objective_id, phase_type, name, start_date, end_date, "
                "created_at, updated_at) "
                "VALUES (?, 'base', 'n', '2026-01-01', '2026-02-01', 'c', 'u')",
                (objective_id,),
            )
            conn.execute("DELETE FROM athlete_objectives WHERE id = ?", (objective_id,))
            remaining = conn.execute("SELECT COUNT(*) FROM periodization_phases").fetchone()[0]

        assert remaining == 0

    def test_objective_id_is_indexed(self, db_path: Path) -> None:
        """objective_id carries the MADR-008 index (per-objective lookups)."""
        command.upgrade(alembic_config(), "head")

        assert "objective_id" in _phase_indexed_columns(db_path)

    def test_upgrade_head_is_idempotent(self, db_path: Path) -> None:
        """Re-running upgrade head is a no-op and the version stays at 0010.

        Superseded for #168: migration 0003 (plan_drafts) extends the chain.
        Superseded for #189: migration 0004 (debriefs) extends the chain.
        Superseded for #234: migration 0005 (week_adherence) extends the chain.
        Superseded for #243: migration 0006 (encrypted debrief RPE) extends
        the chain. Superseded for #361: migration 0007 (agent_settings)
        extends the chain. Superseded for #348: migration 0008 (conversation
        memory) extends the chain. Superseded for #419: migration 0009
        (standing preferences) extends the chain. Superseded for #477:
        migration 0010 (debrief nudge dismissal flags) extends the chain.
        """
        command.upgrade(alembic_config(), "head")
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert version == "0010"

    def test_downgrade_to_0001_drops_the_phase_table(self, db_path: Path) -> None:
        """Downgrade to 0001 removes periodization_phases (authored, per ADR)."""
        command.upgrade(alembic_config(), "head")
        command.downgrade(alembic_config(), "0001")

        tables = _table_names(db_path)
        assert "periodization_phases" not in tables
        assert "athlete_objectives" in tables


def _plan_draft_table_sql(db_path: Path) -> str:
    """Return the CREATE TABLE statement text of plan_drafts."""
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='plan_drafts'"
        ).fetchone()
    assert row is not None, "plan_drafts table is missing"
    return str(row[0])


def _plan_draft_column_flags(db_path: Path) -> dict[str, tuple[bool, bool]]:
    """Return ``(notnull, is_pk)`` flags per column of plan_drafts."""
    with _connect(db_path) as conn:
        rows = conn.execute("PRAGMA table_info(plan_drafts)").fetchall()
    return {row[1]: (bool(row[3]), bool(row[5])) for row in rows}


def _plan_draft_indexed_columns(db_path: Path) -> set[str]:
    """Return every column covered by an index on plan_drafts."""
    with _connect(db_path) as conn:
        indexes = conn.execute("PRAGMA index_list(plan_drafts)").fetchall()
        columns: set[str] = set()
        for index in indexes:
            columns.update(
                row[2] for row in conn.execute(f"PRAGMA index_info({index[1]})").fetchall()
            )
    return columns


class TestPlanDraftMigration:
    """Migration 0003 adds the MADR-008 plan_drafts table (#168, C3)."""

    def test_plan_draft_table_columns_match_the_madr008_schema(self, db_path: Path) -> None:
        """The column set matches the MADR-008 schema sketch exactly, in order."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(plan_drafts)").fetchall()]

        assert tuple(columns) == EXPECTED_PLAN_DRAFT_COLUMNS

    def test_plan_draft_required_columns_are_not_null(self, db_path: Path) -> None:
        """week bounds, content, status and timestamps are NOT NULL."""
        command.upgrade(alembic_config(), "head")

        flags = _plan_draft_column_flags(db_path)
        for column in (
            "week_start_date",
            "week_end_date",
            "content",
            "status",
            "created_at",
            "updated_at",
        ):
            assert flags[column][0] is True, column

    def test_plan_draft_optional_columns_are_nullable(self, db_path: Path) -> None:
        """approved_at and github_issue_ref allow NULL."""
        command.upgrade(alembic_config(), "head")

        flags = _plan_draft_column_flags(db_path)
        for column in ("approved_at", "github_issue_ref"):
            assert flags[column][0] is False, column

    def test_plan_draft_id_is_the_primary_key(self, db_path: Path) -> None:
        """id is the single INTEGER primary key (AUTOINCREMENT rowid alias)."""
        command.upgrade(alembic_config(), "head")

        flags = _plan_draft_column_flags(db_path)
        assert flags["id"][1] is True
        assert [name for name, (_, pk) in flags.items() if pk] == ["id"]

    def test_plan_draft_check_constraints_are_declared(self, db_path: Path) -> None:
        """status enum and week-range carry their MADR-008 CHECK constraints."""
        command.upgrade(alembic_config(), "head")

        sql = _plan_draft_table_sql(db_path)
        assert PLAN_DRAFT_STATUS_CHECK in sql
        assert PLAN_DRAFT_WEEK_RANGE_CHECK in sql

    def test_plan_draft_status_check_rejects_unknown_values(self, db_path: Path) -> None:
        """Inserting a status outside the enum fails the CHECK."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            with pytest.raises(sqlite3.IntegrityError, match="status"):
                conn.execute(
                    "INSERT INTO plan_drafts "
                    "(week_start_date, week_end_date, content, status, created_at, "
                    "updated_at) VALUES ('2026-10-05', '2026-10-11', 'c', 'lost', "
                    "'t1', 't2')"
                )

    def test_plan_draft_week_range_check_rejects_inverted_ranges(self, db_path: Path) -> None:
        """Inserting a draft with an inverted week range fails the CHECK."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            with pytest.raises(sqlite3.IntegrityError, match="week_range"):
                conn.execute(
                    "INSERT INTO plan_drafts "
                    "(week_start_date, week_end_date, content, status, created_at, "
                    "updated_at) VALUES ('2026-10-11', '2026-10-05', 'c', 'draft', "
                    "'t1', 't2')"
                )

    def test_plan_draft_status_defaults_to_draft(self, db_path: Path) -> None:
        """A row inserted without an explicit status lands as 'draft'."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            conn.execute(
                "INSERT INTO plan_drafts "
                "(week_start_date, week_end_date, content, created_at, updated_at) "
                "VALUES ('2026-10-05', '2026-10-11', 'c', 't1', 't2')"
            )
            status = conn.execute("SELECT status FROM plan_drafts").fetchone()[0]

        assert status == "draft"

    def test_week_start_date_is_indexed(self, db_path: Path) -> None:
        """week_start_date carries the MADR-008 index (per-week lookups)."""
        command.upgrade(alembic_config(), "head")

        assert "week_start_date" in _plan_draft_indexed_columns(db_path)

    def test_downgrade_to_0002_drops_the_plan_draft_table(self, db_path: Path) -> None:
        """Downgrade to 0002 removes plan_drafts (authored, per ADR)."""
        command.upgrade(alembic_config(), "head")
        command.downgrade(alembic_config(), "0002")

        tables = _table_names(db_path)
        assert "plan_drafts" not in tables
        assert "periodization_phases" in tables


def _debrief_column_flags(db_path: Path) -> dict[str, tuple[bool, bool]]:
    """Return ``(notnull, is_pk)`` flags per column of debriefs."""
    with _connect(db_path) as conn:
        rows = conn.execute("PRAGMA table_info(debriefs)").fetchall()
    return {row[1]: (bool(row[3]), bool(row[5])) for row in rows}


def _debrief_table_sql(db_path: Path) -> str:
    """Return the CREATE TABLE statement text of debriefs."""
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='debriefs'"
        ).fetchone()
    assert row is not None, "debriefs table is missing"
    return str(row[0])


def _debrief_indexed_columns(db_path: Path) -> set[str]:
    """Return every column covered by an index on debriefs."""
    with _connect(db_path) as conn:
        indexes = conn.execute("PRAGMA index_list(debriefs)").fetchall()
        columns: set[str] = set()
        for index in indexes:
            columns.update(
                row[2] for row in conn.execute(f"PRAGMA index_info({index[1]})").fetchall()
            )
    return columns


class TestDebriefMigration:
    """Migration 0004 adds the debriefs table (MADR-008 C2, #189).

    The debrief is health data (nLPD Art. 5(c)): the notes column is
    Fernet ciphertext by contract (``notes_encrypted``), and — since the
    #243 classification-drift fix (migration 0006) — the RPE column is a
    nullable Text carrying the Fernet token too (the plaintext-integer
    CHECK was dropped: a ciphertext column cannot carry a numeric range
    CHECK; the 1–10 bound is enforced at the Pydantic boundary). The
    athlete dimension plus the plan-session key are indexed for the
    per-athlete pending derivation. The contract pins the exact column
    set, the nullable flags, the indexes and the downgrade path.
    """

    def test_debrief_table_columns_match_the_story_schema(self, db_path: Path) -> None:
        """The column set matches the #189 schema exactly, in order."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(debriefs)").fetchall()]

        assert tuple(columns) == EXPECTED_DEBRIEF_COLUMNS

    def test_debrief_required_columns_are_not_null(self, db_path: Path) -> None:
        """athlete_id, plan_session_key and timestamps are NOT NULL.

        #243: ``rpe`` left the NOT NULL set — the column now stores the
        Fernet token under the ``notes_encrypted`` typing/nullable pattern.
        """
        command.upgrade(alembic_config(), "head")

        flags = _debrief_column_flags(db_path)
        for column in (
            "athlete_id",
            "plan_session_key",
            "created_at",
            "updated_at",
        ):
            assert flags[column][0] is True, column

    def test_debrief_optional_columns_are_nullable(self, db_path: Path) -> None:
        """session_external_id (ICU link, 3.2), notes and rpe allow NULL.

        #243: ``rpe`` is nullable like ``notes_encrypted`` — the Fernet
        token pattern's typing (a tampered/absent value stays NULL instead
        of failing the row write).
        """
        command.upgrade(alembic_config(), "head")

        flags = _debrief_column_flags(db_path)
        for column in ("session_external_id", "notes_encrypted", "rpe"):
            assert flags[column][0] is False, column

    def test_debrief_id_is_the_primary_key(self, db_path: Path) -> None:
        """id is the single INTEGER primary key (AUTOINCREMENT rowid alias)."""
        command.upgrade(alembic_config(), "head")

        flags = _debrief_column_flags(db_path)
        assert flags["id"][1] is True
        assert [name for name, (_, pk) in flags.items() if pk] == ["id"]

    def test_debrief_rpe_check_constraint_is_absent(self, db_path: Path) -> None:
        """#243: the numeric RPE range CHECK is gone from the schema.

        A Fernet token cannot satisfy ``rpe BETWEEN 1 AND 10`` — the CHECK
        was dropped with the plaintext column (the 1–10 bound lives at the
        Pydantic boundary, pinned in ``tests/test_debrief.py``).
        """
        command.upgrade(alembic_config(), "head")

        sql = _debrief_table_sql(db_path)
        assert DEBRIEF_RPE_RANGE_CHECK not in sql

    def test_debrief_rpe_column_accepts_fernet_tokens(self, db_path: Path) -> None:
        """#243: a Fernet token inserts cleanly (no numeric CHECK rejects it)."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            conn.execute(
                "INSERT INTO debriefs "
                "(athlete_id, plan_session_key, rpe, created_at, updated_at) "
                "VALUES (1, '2026-10-10', 'gAAAAABmXk3test-token-shape', 't1', 't2')"
            )
            stored = conn.execute("SELECT rpe FROM debriefs").fetchone()[0]

        assert stored == "gAAAAABmXk3test-token-shape"

    def test_debrief_athlete_and_session_key_are_indexed(self, db_path: Path) -> None:
        """athlete_id and plan_session_key carry indexes (pending derivation)."""
        command.upgrade(alembic_config(), "head")

        indexed = _debrief_indexed_columns(db_path)
        assert "athlete_id" in indexed
        assert "plan_session_key" in indexed

    def test_downgrade_to_0003_drops_the_debrief_table(self, db_path: Path) -> None:
        """Downgrade to 0003 removes debriefs (data-destructive; documented)."""
        command.upgrade(alembic_config(), "head")
        command.downgrade(alembic_config(), "0003")

        tables = _table_names(db_path)
        assert "debriefs" not in tables
        assert "plan_drafts" in tables


def _week_adherence_column_flags(db_path: Path) -> dict[str, tuple[bool, bool]]:
    """Return ``(notnull, is_pk)`` flags per column of week_adherence."""
    with _connect(db_path) as conn:
        rows = conn.execute("PRAGMA table_info(week_adherence)").fetchall()
    return {row[1]: (bool(row[3]), bool(row[5])) for row in rows}


def _week_adherence_table_sql(db_path: Path) -> str:
    """Return the CREATE TABLE statement text of week_adherence."""
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='week_adherence'"
        ).fetchone()
    assert row is not None, "week_adherence table is missing"
    return str(row[0])


class TestWeekAdherenceMigration:
    """Migration 0005 adds the week_adherence table (#234, C3).

    The metric row carries COUNTS AND PERCENTAGES ONLY (AC2): the exact
    column set is pinned so no health content (RPE, notes, wellness values)
    can ever join the C3 metric row. The (athlete_id, week_key) pair is
    UNIQUE — the debrief-save upsert is idempotent per athlete and week —
    and the percentage is CHECK-bounded to 0..100.
    """

    def test_week_adherence_table_columns_match_the_story_schema(self, db_path: Path) -> None:
        """The column set is exactly the metric columns, in order (C3 pin)."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            columns = [
                row[1] for row in conn.execute("PRAGMA table_info(week_adherence)").fetchall()
            ]

        assert tuple(columns) == EXPECTED_WEEK_ADHERENCE_COLUMNS

    def test_week_adherence_required_columns_are_not_null(self, db_path: Path) -> None:
        """athlete_id, week_key, both counts, the percentage and computed_at are NOT NULL."""
        command.upgrade(alembic_config(), "head")

        flags = _week_adherence_column_flags(db_path)
        for column in (
            "athlete_id",
            "week_key",
            "planned_count",
            "completed_count",
            "adherence_pct",
            "computed_at",
        ):
            assert flags[column][0] is True, column

    def test_week_adherence_id_is_the_primary_key(self, db_path: Path) -> None:
        """id is the single INTEGER primary key (AUTOINCREMENT rowid alias)."""
        command.upgrade(alembic_config(), "head")

        flags = _week_adherence_column_flags(db_path)
        assert flags["id"][1] is True
        assert [name for name, (_, pk) in flags.items() if pk] == ["id"]

    def test_week_adherence_pct_check_is_declared(self, db_path: Path) -> None:
        """The percentage range CHECK is declared on the table."""
        command.upgrade(alembic_config(), "head")

        sql = _week_adherence_table_sql(db_path)
        assert WEEK_ADHERENCE_PCT_RANGE_CHECK in sql

    def test_week_adherence_pct_check_rejects_out_of_range_values(self, db_path: Path) -> None:
        """Inserting a percentage below 0 or above 100 fails the CHECK."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            for sql in (
                "INSERT INTO week_adherence "
                "(athlete_id, week_key, planned_count, completed_count, adherence_pct, "
                "computed_at) VALUES (1, '2026-W41', 2, 1, -0.5, 't1')",
                "INSERT INTO week_adherence "
                "(athlete_id, week_key, planned_count, completed_count, adherence_pct, "
                "computed_at) VALUES (1, '2026-W41', 2, 1, 100.5, 't1')",
            ):
                with pytest.raises(sqlite3.IntegrityError, match="pct_range"):
                    conn.execute(sql)

    def test_week_adherence_athlete_week_pair_is_unique(self, db_path: Path) -> None:
        """A second metric row for the same (athlete, week) fails the UNIQUE."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            conn.execute(
                "INSERT INTO week_adherence "
                "(athlete_id, week_key, planned_count, completed_count, adherence_pct, "
                "computed_at) VALUES (1, '2026-W41', 2, 1, 50.0, 't1')"
            )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO week_adherence "
                    "(athlete_id, week_key, planned_count, completed_count, adherence_pct, "
                    "computed_at) VALUES (1, '2026-W41', 2, 2, 100.0, 't2')"
                )

    def test_downgrade_to_0004_drops_the_week_adherence_table(self, db_path: Path) -> None:
        """Downgrade to 0004 removes week_adherence (data-destructive; documented)."""
        command.upgrade(alembic_config(), "head")
        command.downgrade(alembic_config(), "0004")

        tables = _table_names(db_path)
        assert "week_adherence" not in tables
        assert "debriefs" in tables


def _seed_plaintext_debrief(db_path: Path, *, rpe: int) -> int:
    """Insert one plaintext-RPE debrief row at 0005 (the pre-0006 state).

    Returns the row id. (NULL RPEs cannot exist at 0005 — the column is NOT
    NULL there — so the migration's NULL filter is defensive only; the
    nullable-column NULL behavior is pinned at the service level in
    ``tests/test_debrief.py``.)
    """
    with _connect(db_path) as conn:
        cursor = conn.execute(
            "INSERT INTO debriefs "
            "(athlete_id, plan_session_key, rpe, notes_encrypted, created_at, updated_at) "
            "VALUES (1, '2026-10-06', ?, NULL, 't1', 't2')",
            (rpe,),
        )
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)


class TestDebriefRpeEncryptionMigration:
    """Migration 0006 encrypts the debrief RPE in place (#243, MADR-0008 C2).

    The #236 security review found the RPE column drifting from its
    MADR-0008 C2 classification (plaintext Integer while the notes were
    Fernet-encrypted). Migration 0006 closes the drift: upgrade encrypts
    every existing plaintext RPE in place (NULL stays NULL) and drops the
    numeric range CHECK; downgrade decrypts back to the plaintext integer
    and restores the CHECK (dev rollback symmetry).
    """

    def test_upgrade_encrypts_existing_plaintext_rpes(self, db_path: Path) -> None:
        """Upgrade 0005→head turns the seeded plaintext RPE into a token."""
        command.upgrade(alembic_config(), "0005")
        row_id = _seed_plaintext_debrief(db_path, rpe=7)

        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            stored = conn.execute("SELECT rpe FROM debriefs WHERE id = ?", (row_id,)).fetchone()[0]
        assert stored != 7
        assert stored != "7"
        assert str(stored).startswith("gAAAA")

    def test_upgrade_stored_token_decrypts_to_the_plaintext_value(self, db_path: Path) -> None:
        """The migrated token decrypts to the original RPE with the lane key."""
        command.upgrade(alembic_config(), "0005")
        row_id = _seed_plaintext_debrief(db_path, rpe=7)

        command.upgrade(alembic_config(), "head")

        key = os.environ["DATA_ENCRYPTION_KEY"]
        with _connect(db_path) as conn:
            stored = conn.execute("SELECT rpe FROM debriefs WHERE id = ?", (row_id,)).fetchone()[0]
        plaintext = Fernet(key.encode("ascii")).decrypt(str(stored).encode("ascii"))
        assert plaintext.decode("utf-8") == "7"

    def test_upgrade_without_key_fails_before_any_ddl(
        self, db_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Missing key → RuntimeError before any DDL; no tmp-table leftover (#306).

        The cipher must be resolved/validated BEFORE the batch alter runs:
        when the key is absent, the migration fails cleanly with the
        debriefs table untouched and no ``_alembic_tmp_debriefs`` residue —
        the lane stays recoverable (a plain re-run with the key present
        completes the upgrade).
        """
        command.upgrade(alembic_config(), "0005")
        row_id = _seed_plaintext_debrief(db_path, rpe=7)

        monkeypatch.delenv("DATA_ENCRYPTION_KEY", raising=False)
        with pytest.raises(RuntimeError, match="DATA_ENCRYPTION_KEY is not configured"):
            command.upgrade(alembic_config(), "head")

        tables = _table_names(db_path)
        assert "_alembic_tmp_debriefs" not in tables
        with _connect(db_path) as conn:
            stored = conn.execute("SELECT rpe FROM debriefs WHERE id = ?", (row_id,)).fetchone()[0]
        assert stored == 7

    def test_upgrade_recovers_from_leftover_tmp_table(self, db_path: Path) -> None:
        """A leftover _alembic_tmp_debriefs no longer blocks the upgrade (#306).

        The batch alter's ``CREATE TABLE _alembic_tmp_debriefs`` persisted
        after a previously interrupted (non-atomic) run, bricking every
        subsequent start with ``table already exists``. The migration now
        drops the transient leftover before the batch alter, so recovery is
        automatic.
        """
        command.upgrade(alembic_config(), "0005")
        row_id = _seed_plaintext_debrief(db_path, rpe=7)

        # Simulate the interrupted-run residue: the batch alter's tmp table.
        with _connect(db_path) as conn:
            conn.execute("CREATE TABLE _alembic_tmp_debriefs (id INTEGER PRIMARY KEY)")

        command.upgrade(alembic_config(), "head")

        tables = _table_names(db_path)
        assert "_alembic_tmp_debriefs" not in tables
        with _connect(db_path) as conn:
            stored = conn.execute("SELECT rpe FROM debriefs WHERE id = ?", (row_id,)).fetchone()[0]
        assert str(stored).startswith("gAAAA")

    def test_downgrade_restores_plaintext_integers_and_the_check(self, db_path: Path) -> None:
        """Downgrade head→0005 decrypts back to the plaintext int + CHECK."""
        command.upgrade(alembic_config(), "0005")
        row_id = _seed_plaintext_debrief(db_path, rpe=7)
        command.upgrade(alembic_config(), "head")

        command.downgrade(alembic_config(), "0005")

        with _connect(db_path) as conn:
            stored = conn.execute("SELECT rpe FROM debriefs WHERE id = ?", (row_id,)).fetchone()[0]
            sql_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='debriefs'"
            ).fetchone()
        assert stored == 7
        assert isinstance(stored, int)
        assert DEBRIEF_RPE_RANGE_CHECK in str(sql_row[0])

    def test_upgrade_leaves_no_ascii_plaintext_rpe_residue_in_db_or_wal(
        self, db_path: Path
    ) -> None:
        """The migration path gets the DB+WAL residue scan (#259 AC3).

        The engine connections checkpoint and REMOVE the ``-wal`` side file
        when they close, so the migration's transient WAL would never
        survive to scan time and the residue claim would pass vacuously.
        Holding a second WAL-mode connection open across the upgrade keeps
        the migration's page images materialized — the scan below is
        unconditional (the WAL genuinely materialized in this path; there
        is no skip branch).

        Scan scope, documented: the seeded plaintext is the INTEGER 7 — its
        SQLite record encoding is a binary varint with no distinctive byte
        pattern, so the byte scan targets the ASCII leak forms (the JSON
        API shape the encrypted-at-rest tests pin). Residue of the binary
        form in SQLite free space is residual risk R4, owned by the
        encrypted-backup story (MADR-0008) — deliberately out of scope here.
        """
        command.upgrade(alembic_config(), "0005")
        row_id = _seed_plaintext_debrief(db_path, rpe=7)

        holder = _connect(db_path)
        try:
            holder.execute("PRAGMA journal_mode=WAL").fetchone()
            holder.execute("SELECT count(*) FROM debriefs").fetchone()

            command.upgrade(alembic_config(), "head")

            with _connect(db_path) as conn:
                stored = conn.execute(
                    "SELECT rpe FROM debriefs WHERE id = ?", (row_id,)
                ).fetchone()[0]
            assert str(stored).startswith("gAAAA")
            db_raw = db_path.read_bytes()
            assert b'"rpe": 7' not in db_raw
            wal_path = Path(str(db_path) + "-wal")
            assert wal_path.exists()
            wal_raw = wal_path.read_bytes()
            # Positive control: the migration's own write product is inside
            # the scanned window — the residue scan can never pass vacuously.
            assert str(stored).encode("ascii") in wal_raw
            assert b'"rpe": 7' not in wal_raw
        finally:
            holder.close()


# ---------------------------------------------------------------------------
# Migration 0007 — agent_settings (MADR-0026, #361)
# ---------------------------------------------------------------------------

EXPECTED_AGENT_SETTINGS_COLUMNS = (
    "id",
    "athlete_id",
    "orientation",
    "verbosity",
    "tone",
    "updated_at",
    "environment_preference",
    "standing_preferences",
)

AGENT_SETTINGS_ORIENTATION_LENGTH_CHECK = "length(orientation) <= 1500"
AGENT_SETTINGS_VERBOSITY_CHECK = "verbosity IN ('concise', 'standard', 'detailed')"
AGENT_SETTINGS_TONE_CHECK = "tone IN ('strict', 'balanced', 'supportive')"
AGENT_SETTINGS_ENVIRONMENT_CHECK = (
    "environment_preference IS NULL OR environment_preference IN "
    "('indoor_first', 'outdoor_first', 'mixed')"
)
AGENT_SETTINGS_STANDING_LENGTH_CHECK = (
    "standing_preferences IS NULL OR length(standing_preferences) <= 1000"
)


def _agent_settings_table_sql(db_path: Path) -> str:
    """Return the CREATE TABLE statement text of agent_settings."""
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='agent_settings'"
        ).fetchone()
    assert row is not None, "agent_settings table is missing"
    return str(row[0])


def _agent_settings_column_flags(db_path: Path) -> dict[str, tuple[bool, bool]]:
    """Return ``(notnull, is_pk)`` flags per column of agent_settings."""
    with _connect(db_path) as conn:
        rows = conn.execute("PRAGMA table_info(agent_settings)").fetchall()
    return {row[1]: (bool(row[3]), bool(row[5])) for row in rows}


class TestAgentSettingsMigration:
    """Migration 0007 adds the MADR-0026 agent_settings table (#361)."""

    def test_upgrade_head_creates_agent_settings(self, db_path: Path) -> None:
        """After upgrade head, agent_settings joins the domain tables (#361).

        Superseded for #348: migration 0008 (conversation memory) extends
        the domain table set. Superseded for #477: migration 0010 (nudge
        dismissal flags) extends the domain table set.
        """
        command.upgrade(alembic_config(), "head")

        domain_tables = _table_names(db_path) - {"alembic_version", "sqlite_sequence"}
        assert domain_tables == {
            "athlete_objectives",
            "periodization_phases",
            "plan_drafts",
            "debriefs",
            "week_adherence",
            "agent_settings",
            "conversation_threads",
            "conversation_messages",
            "debrief_dismissal_flags",
        }

    def test_columns_match_the_madr0026_schema(self, db_path: Path) -> None:
        """The column set matches the MADR-0026 schema sketch exactly, in order."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            columns = [
                row[1] for row in conn.execute("PRAGMA table_info(agent_settings)").fetchall()
            ]

        assert tuple(columns) == EXPECTED_AGENT_SETTINGS_COLUMNS

    def test_required_columns_are_not_null(self, db_path: Path) -> None:
        """athlete_id and updated_at are NOT NULL (orientation/enums nullable)."""
        command.upgrade(alembic_config(), "head")

        flags = _agent_settings_column_flags(db_path)
        for column in ("athlete_id", "updated_at"):
            assert flags[column][0] is True, column

    def test_optional_columns_are_nullable(self, db_path: Path) -> None:
        """orientation/verbosity/tone allow NULL (unset preferences)."""
        command.upgrade(alembic_config(), "head")

        flags = _agent_settings_column_flags(db_path)
        for column in ("orientation", "verbosity", "tone"):
            assert flags[column][0] is False, column

    def test_check_constraints_are_declared(self, db_path: Path) -> None:
        """The MADR-0026 CHECK constraints and the athlete_id UNIQUE are declared."""
        command.upgrade(alembic_config(), "head")

        sql = _agent_settings_table_sql(db_path)
        assert AGENT_SETTINGS_ORIENTATION_LENGTH_CHECK in sql
        assert AGENT_SETTINGS_VERBOSITY_CHECK in sql
        assert AGENT_SETTINGS_TONE_CHECK in sql
        assert "uq_agent_settings_athlete_id" in sql

    def test_verbosity_check_rejects_unknown_values(self, db_path: Path) -> None:
        """Inserting a verbosity outside the enum fails the CHECK."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            with pytest.raises(sqlite3.IntegrityError, match="verbosity"):
                conn.execute(
                    "INSERT INTO agent_settings (athlete_id, verbosity, updated_at) "
                    "VALUES (1, 'shouty', 'u')"
                )

    def test_tone_check_rejects_unknown_values(self, db_path: Path) -> None:
        """Inserting a tone outside the enum fails the CHECK."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            with pytest.raises(sqlite3.IntegrityError, match="tone"):
                conn.execute(
                    "INSERT INTO agent_settings (athlete_id, tone, updated_at) "
                    "VALUES (1, 'passive', 'u')"
                )

    def test_orientation_length_check_rejects_oversize(self, db_path: Path) -> None:
        """Inserting orientation past 1500 characters fails the CHECK."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            with pytest.raises(sqlite3.IntegrityError, match="orientation"):
                conn.execute(
                    "INSERT INTO agent_settings (athlete_id, orientation, updated_at) "
                    "VALUES (1, ?, 'u')",
                    ("x" * 1501,),
                )

    def test_orientation_at_the_cap_is_accepted(self, db_path: Path) -> None:
        """Exactly 1500 characters of orientation persist (the cap is inclusive)."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            conn.execute(
                "INSERT INTO agent_settings (athlete_id, orientation, updated_at) "
                "VALUES (1, ?, 'u')",
                ("x" * 1500,),
            )
            length = conn.execute(
                "SELECT length(orientation) FROM agent_settings WHERE athlete_id = 1"
            ).fetchone()[0]

        assert length == 1500

    def test_athlete_id_is_unique(self, db_path: Path) -> None:
        """A second row for the same athlete fails the UNIQUE constraint."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            conn.execute("INSERT INTO agent_settings (athlete_id, updated_at) VALUES (1, 'u')")
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO agent_settings (athlete_id, updated_at) VALUES (1, 'u2')")

    def test_downgrade_to_0006_drops_the_table(self, db_path: Path) -> None:
        """Downgrade 0007 → 0006 removes agent_settings (reversible, AC1)."""
        command.upgrade(alembic_config(), "head")
        command.downgrade(alembic_config(), "0006")

        assert "agent_settings" not in _table_names(db_path)

    def test_downgrade_to_base_drops_the_table(self, db_path: Path) -> None:
        """Downgrade to base removes agent_settings (data-destructive by design)."""
        command.upgrade(alembic_config(), "head")
        command.downgrade(alembic_config(), "base")

        assert "agent_settings" not in _table_names(db_path)


# ---------------------------------------------------------------------------
# Migration 0009 — standing athlete preferences (MADR-0032 §3, #419)
# ---------------------------------------------------------------------------


class TestStandingPreferencesMigration:
    """Migration 0009 extends ``agent_settings`` with the #419 preference set.

    Two nullable columns added in batch mode (the SQLite recreate path):

    - ``environment_preference`` — CHECK enum ``indoor_first|outdoor_first|mixed``
      (server-side fixed directive mapping), nullable = unset.
    - ``standing_preferences`` — C1 plaintext free text capped at 1000
      characters by CHECK, nullable = unset.

    The upgrade/downgrade round trip MUST preserve the pre-existing
    orientation/verbosity/tone settings (and their CHECK constraints) — the
    batch recreate is a table rebuild, not a data migration.
    """

    def test_upgrade_head_adds_the_two_columns(self, db_path: Path) -> None:
        """After upgrade head both preference columns exist on agent_settings."""
        command.upgrade(alembic_config(), "head")

        flags = _agent_settings_column_flags(db_path)
        assert "environment_preference" in flags
        assert "standing_preferences" in flags

    def test_new_columns_are_nullable(self, db_path: Path) -> None:
        """Unset preferences allow NULL (the nullable enum/text contract)."""
        command.upgrade(alembic_config(), "head")

        flags = _agent_settings_column_flags(db_path)
        assert flags["environment_preference"][0] is False
        assert flags["standing_preferences"][0] is False

    def test_new_check_constraints_are_declared(self, db_path: Path) -> None:
        """The enum CHECK and the 1000-character cap are declared in SQL."""
        command.upgrade(alembic_config(), "head")

        sql = _agent_settings_table_sql(db_path)
        assert AGENT_SETTINGS_ENVIRONMENT_CHECK in sql
        assert AGENT_SETTINGS_STANDING_LENGTH_CHECK in sql
        assert "ck_agent_settings_environment_preference" in sql
        assert "ck_agent_settings_standing_preferences_len" in sql

    def test_prior_check_constraints_survive_the_batch_recreate(self, db_path: Path) -> None:
        """The 0007 CHECKs are preserved by the 0009 table rebuild."""
        command.upgrade(alembic_config(), "head")

        sql = _agent_settings_table_sql(db_path)
        assert AGENT_SETTINGS_ORIENTATION_LENGTH_CHECK in sql
        assert AGENT_SETTINGS_VERBOSITY_CHECK in sql
        assert AGENT_SETTINGS_TONE_CHECK in sql
        assert "uq_agent_settings_athlete_id" in sql

    def test_environment_check_rejects_unknown_values(self, db_path: Path) -> None:
        """Inserting an environment preference outside the enum fails the CHECK."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            with pytest.raises(sqlite3.IntegrityError, match="environment_preference"):
                conn.execute(
                    "INSERT INTO agent_settings (athlete_id, environment_preference, updated_at) "
                    "VALUES (1, 'sometimes', 'u')"
                )

    @pytest.mark.parametrize("preference", ["indoor_first", "outdoor_first", "mixed"])
    def test_environment_check_accepts_every_enum_value(
        self, db_path: Path, preference: str
    ) -> None:
        """Each documented enum value persists."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            conn.execute(
                "INSERT INTO agent_settings (athlete_id, environment_preference, updated_at) "
                "VALUES (1, ?, 'u')",
                (preference,),
            )
            stored = conn.execute(
                "SELECT environment_preference FROM agent_settings WHERE athlete_id = 1"
            ).fetchone()[0]

        assert stored == preference

    def test_standing_preferences_over_the_cap_are_rejected(self, db_path: Path) -> None:
        """A 1001-character standing preference fails the CHECK."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            with pytest.raises(sqlite3.IntegrityError, match="standing_preferences"):
                conn.execute(
                    "INSERT INTO agent_settings (athlete_id, standing_preferences, updated_at) "
                    "VALUES (1, ?, 'u')",
                    ("x" * 1001,),
                )

    def test_standing_preferences_at_the_cap_are_accepted(self, db_path: Path) -> None:
        """Exactly 1000 characters persist (the cap is inclusive)."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            conn.execute(
                "INSERT INTO agent_settings (athlete_id, standing_preferences, updated_at) "
                "VALUES (1, ?, 'u')",
                ("x" * 1000,),
            )
            length = conn.execute(
                "SELECT length(standing_preferences) FROM agent_settings WHERE athlete_id = 1"
            ).fetchone()[0]

        assert length == 1000

    def test_round_trip_0008_0009_0008_head_preserves_existing_settings(
        self, db_path: Path
    ) -> None:
        """0008 → 0009 → 0008 → head keeps orientation/verbosity/tone intact."""
        command.upgrade(alembic_config(), "0008")
        with _connect(db_path) as conn:
            conn.execute(
                "INSERT INTO agent_settings "
                "(athlete_id, orientation, verbosity, tone, updated_at) "
                "VALUES (1, 'Focus on power-to-weight.', 'concise', 'strict', 'stamp')"
            )
            conn.commit()

        command.upgrade(alembic_config(), "head")
        with _connect(db_path) as conn:
            conn.execute(
                "UPDATE agent_settings SET environment_preference = 'indoor_first', "
                "standing_preferences = 'Trainer on weekdays.' WHERE athlete_id = 1"
            )
            conn.commit()

        command.downgrade(alembic_config(), "0008")
        flags = _agent_settings_column_flags(db_path)
        assert "environment_preference" not in flags
        assert "standing_preferences" not in flags
        with _connect(db_path) as conn:
            preserved = conn.execute(
                "SELECT orientation, verbosity, tone, updated_at FROM agent_settings "
                "WHERE athlete_id = 1"
            ).fetchone()
        assert tuple(preserved) == (
            "Focus on power-to-weight.",
            "concise",
            "strict",
            "stamp",
        )

        command.upgrade(alembic_config(), "head")
        with _connect(db_path) as conn:
            re_upgraded = conn.execute(
                "SELECT orientation, verbosity, tone, updated_at, environment_preference, "
                "standing_preferences FROM agent_settings WHERE athlete_id = 1"
            ).fetchone()
        assert tuple(re_upgraded) == (
            "Focus on power-to-weight.",
            "concise",
            "strict",
            "stamp",
            None,
            None,
        )

    def test_downgrade_to_0008_keeps_the_table_without_the_new_columns(self, db_path: Path) -> None:
        """Downgrade 0009 → 0008 is reversible and non-destructive for 0007 data."""
        command.upgrade(alembic_config(), "head")
        command.downgrade(alembic_config(), "0008")

        assert "agent_settings" in _table_names(db_path)
        flags = _agent_settings_column_flags(db_path)
        assert tuple(flags) == (
            "id",
            "athlete_id",
            "orientation",
            "verbosity",
            "tone",
            "updated_at",
        )


# ---------------------------------------------------------------------------
# Migration 0008 — conversation memory (MADR-0025, #348)
# ---------------------------------------------------------------------------

EXPECTED_CONVERSATION_THREADS_COLUMNS = (
    "id",
    "athlete_id",
    "status",
    "started_at",
    "last_active_at",
    "summary_encrypted",
    "summary_updated_at",
)

EXPECTED_CONVERSATION_MESSAGES_COLUMNS = (
    "id",
    "thread_id",
    "athlete_id",
    "role",
    "content_encrypted",
    "seq",
    "created_at",
)

THREAD_STATUS_CHECK = "status IN ('active', 'archived')"
MESSAGE_ROLE_CHECK = "role IN ('user', 'assistant')"


def _conversation_threads_table_sql(db_path: Path) -> str:
    """Return the CREATE TABLE statement text of conversation_threads."""
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='conversation_threads'"
        ).fetchone()
    assert row is not None, "conversation_threads table is missing"
    return str(row[0])


def _conversation_threads_column_flags(db_path: Path) -> dict[str, tuple[bool, bool]]:
    """Return ``(notnull, is_pk)`` flags per column of conversation_threads."""
    with _connect(db_path) as conn:
        rows = conn.execute("PRAGMA table_info(conversation_threads)").fetchall()
    return {row[1]: (bool(row[3]), bool(row[5])) for row in rows}


def _conversation_threads_indexed_columns(db_path: Path) -> set[str]:
    """Return every column covered by an index on conversation_threads."""
    with _connect(db_path) as conn:
        indexes = conn.execute("PRAGMA index_list(conversation_threads)").fetchall()
        columns: set[str] = set()
        for index in indexes:
            columns.update(
                row[2] for row in conn.execute(f"PRAGMA index_info({index[1]})").fetchall()
            )
    return columns


def _conversation_messages_table_sql(db_path: Path) -> str:
    """Return the CREATE TABLE statement text of conversation_messages."""
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='conversation_messages'"
        ).fetchone()
    assert row is not None, "conversation_messages table is missing"
    return str(row[0])


def _conversation_messages_column_flags(db_path: Path) -> dict[str, tuple[bool, bool]]:
    """Return ``(notnull, is_pk)`` flags per column of conversation_messages."""
    with _connect(db_path) as conn:
        rows = conn.execute("PRAGMA table_info(conversation_messages)").fetchall()
    return {row[1]: (bool(row[3]), bool(row[5])) for row in rows}


def _conversation_messages_indexed_columns(db_path: Path) -> set[str]:
    """Return every column covered by an index on conversation_messages."""
    with _connect(db_path) as conn:
        indexes = conn.execute("PRAGMA index_list(conversation_messages)").fetchall()
        columns: set[str] = set()
        for index in indexes:
            columns.update(
                row[2] for row in conn.execute(f"PRAGMA index_info({index[1]})").fetchall()
            )
    return columns


def _seed_thread(db_path: Path, *, athlete_id: int = 1, status: str = "active") -> int:
    """Insert one conversation_threads row; return its id."""
    with _connect(db_path) as conn:
        cursor = conn.execute(
            "INSERT INTO conversation_threads (athlete_id, status, started_at, last_active_at) "
            "VALUES (?, ?, '2026-10-25T10:00:00+00:00', '2026-10-25T10:00:00+00:00')",
            (athlete_id, status),
        )
        conn.commit()
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)


def _seed_message(
    db_path: Path,
    *,
    thread_id: int,
    seq: int,
    content_encrypted: str = "gAAAA-test-token",
    role: str = "user",
    athlete_id: int = 1,
) -> int:
    """Insert one conversation_messages row; return its id."""
    with _connect(db_path) as conn:
        cursor = conn.execute(
            "INSERT INTO conversation_messages "
            "(thread_id, athlete_id, role, content_encrypted, seq, created_at) "
            "VALUES (?, ?, ?, ?, ?, '2026-10-25T10:00:00+00:00')",
            (thread_id, athlete_id, role, content_encrypted, seq),
        )
        conn.commit()
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)


class TestConversationMemoryMigration:
    """Migration 0008 adds the conversation memory tables (MADR-0025, #348).

    Two tables, one incremental migration on head 0007:

    - ``conversation_threads`` — one row per server-owned thread; ``status``
      is CHECK-bounded to the fixed active|archived enum; the rolling
      summary rides along as Fernet ciphertext (``summary_encrypted``, C1)
      with its update timestamp, both nullable (unset until #350 generates
      one). Indexed on ``(athlete_id, status, last_active_at)`` for the
      active-thread lookup and the retention sweep.
    - ``conversation_messages`` — the raw turns; ``thread_id`` FK-cascades
      onto its parent (deleting a thread deletes its messages); ``role`` is
      CHECK-bounded to the server-assigned user|assistant enum; content is
      Fernet ciphertext (``content_encrypted``, C1 — there is NO plaintext
      content column); ``seq`` is the per-thread monotonic order key,
      UNIQUE per thread via the ``(thread_id, seq)`` index. Metadata
      (ids, role, seq, timestamps) stays plaintext (residual R3).

    The contract pins the exact column sets, the nullable flags, both
    CHECKs, the FK CASCADE, both indexes and the downgrade path — the
    schema the ORM models mirror (MADR-0026/0007 precedent).
    """

    def test_upgrade_head_creates_both_conversation_tables(self, db_path: Path) -> None:
        """After upgrade head, the two conversation tables exist (#348)."""
        command.upgrade(alembic_config(), "head")

        tables = _table_names(db_path)
        assert "conversation_threads" in tables
        assert "conversation_messages" in tables

    def test_conversation_threads_columns_match_the_madr0025_schema(self, db_path: Path) -> None:
        """The column set matches the MADR-0025 schema sketch exactly, in order."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            columns = [
                row[1] for row in conn.execute("PRAGMA table_info(conversation_threads)").fetchall()
            ]

        assert tuple(columns) == EXPECTED_CONVERSATION_THREADS_COLUMNS

    def test_conversation_messages_columns_match_the_madr0025_schema(self, db_path: Path) -> None:
        """The column set matches the MADR-0025 schema sketch exactly, in order."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            columns = [
                row[1]
                for row in conn.execute("PRAGMA table_info(conversation_messages)").fetchall()
            ]

        assert tuple(columns) == EXPECTED_CONVERSATION_MESSAGES_COLUMNS

    def test_conversation_threads_required_columns_are_not_null(self, db_path: Path) -> None:
        """athlete_id, status and both timestamps are NOT NULL."""
        command.upgrade(alembic_config(), "head")

        flags = _conversation_threads_column_flags(db_path)
        for column in ("athlete_id", "status", "started_at", "last_active_at"):
            assert flags[column][0] is True, column

    def test_conversation_threads_optional_columns_are_nullable(self, db_path: Path) -> None:
        """summary_encrypted and summary_updated_at allow NULL (unset summary)."""
        command.upgrade(alembic_config(), "head")

        flags = _conversation_threads_column_flags(db_path)
        for column in ("summary_encrypted", "summary_updated_at"):
            assert flags[column][0] is False, column

    def test_conversation_messages_required_columns_are_not_null(self, db_path: Path) -> None:
        """thread_id, athlete_id, role, content, seq and created_at are NOT NULL.

        ``content_encrypted`` NOT NULL is the C1 no-plaintext-fallback pin:
        a message row cannot exist without its ciphertext.
        """
        command.upgrade(alembic_config(), "head")

        flags = _conversation_messages_column_flags(db_path)
        for column in (
            "thread_id",
            "athlete_id",
            "role",
            "content_encrypted",
            "seq",
            "created_at",
        ):
            assert flags[column][0] is True, column

    def test_conversation_threads_id_is_the_primary_key(self, db_path: Path) -> None:
        """id is the single INTEGER primary key (AUTOINCREMENT rowid alias)."""
        command.upgrade(alembic_config(), "head")

        flags = _conversation_threads_column_flags(db_path)
        assert flags["id"][1] is True
        assert [name for name, (_, pk) in flags.items() if pk] == ["id"]

    def test_conversation_messages_id_is_the_primary_key(self, db_path: Path) -> None:
        """id is the single INTEGER primary key (AUTOINCREMENT rowid alias)."""
        command.upgrade(alembic_config(), "head")

        flags = _conversation_messages_column_flags(db_path)
        assert flags["id"][1] is True
        assert [name for name, (_, pk) in flags.items() if pk] == ["id"]

    def test_conversation_threads_check_constraints_are_declared(self, db_path: Path) -> None:
        """The status enum CHECK is declared on conversation_threads."""
        command.upgrade(alembic_config(), "head")

        sql = _conversation_threads_table_sql(db_path)
        assert THREAD_STATUS_CHECK in sql

    def test_conversation_messages_check_constraints_are_declared(self, db_path: Path) -> None:
        """The role enum CHECK and the FK CASCADE are declared on conversation_messages."""
        command.upgrade(alembic_config(), "head")

        sql = _conversation_messages_table_sql(db_path)
        assert MESSAGE_ROLE_CHECK in sql
        assert "REFERENCES conversation_threads" in sql
        assert "ON DELETE CASCADE" in sql

    def test_thread_status_check_rejects_unknown_values(self, db_path: Path) -> None:
        """Inserting a status outside the enum fails the CHECK."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            with pytest.raises(sqlite3.IntegrityError, match="status"):
                conn.execute(
                    "INSERT INTO conversation_threads "
                    "(athlete_id, status, started_at, last_active_at) "
                    "VALUES (1, 'lost', 's', 'l')"
                )

    def test_message_role_check_rejects_unknown_values(self, db_path: Path) -> None:
        """Inserting a role outside the server-assigned enum fails the CHECK."""
        command.upgrade(alembic_config(), "head")

        thread_id = _seed_thread(db_path)
        with _connect(db_path) as conn:
            with pytest.raises(sqlite3.IntegrityError, match="role"):
                conn.execute(
                    "INSERT INTO conversation_messages "
                    "(thread_id, athlete_id, role, content_encrypted, seq, created_at) "
                    "VALUES (?, 1, 'system', 'c', 1, 't')",
                    (thread_id,),
                )

    def test_thread_id_foreign_key_rejects_unknown_parent(self, db_path: Path) -> None:
        """Inserting a message for a nonexistent thread fails the FK."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO conversation_messages "
                    "(thread_id, athlete_id, role, content_encrypted, seq, created_at) "
                    "VALUES (99999, 1, 'user', 'c', 1, 't')"
                )

    def test_thread_id_foreign_key_cascades_deletes(self, db_path: Path) -> None:
        """Deleting the parent thread removes its messages (MADR-0025 CASCADE)."""
        command.upgrade(alembic_config(), "head")

        thread_id = _seed_thread(db_path)
        _seed_message(db_path, thread_id=thread_id, seq=1)
        _seed_message(db_path, thread_id=thread_id, seq=2)
        with _connect(db_path) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("DELETE FROM conversation_threads WHERE id = ?", (thread_id,))
            remaining = conn.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0]

        assert remaining == 0

    def test_thread_seq_pair_is_unique(self, db_path: Path) -> None:
        """A second message with the same (thread_id, seq) fails the unique index."""
        command.upgrade(alembic_config(), "head")

        thread_id = _seed_thread(db_path)
        _seed_message(db_path, thread_id=thread_id, seq=1)
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
            _seed_message(db_path, thread_id=thread_id, seq=1)

    def test_required_indexes_are_declared(self, db_path: Path) -> None:
        """(athlete_id, status, last_active_at) and (thread_id, seq) are indexed.

        The exact index coverages of the MADR-0025 schema: the threads index
        serves the active-thread lookup and the retention sweep; the
        messages index doubles as the per-thread seq UNIQUE (one object,
        KIS — the unique index IS the mandated (thread_id, seq) index).
        """
        command.upgrade(alembic_config(), "head")

        assert _conversation_threads_indexed_columns(db_path) == {
            "athlete_id",
            "status",
            "last_active_at",
        }
        assert _conversation_messages_indexed_columns(db_path) == {"thread_id", "seq"}

    def test_message_content_column_has_no_plaintext_sibling(self, db_path: Path) -> None:
        """The C1 pin: no plaintext content column exists in either table."""
        command.upgrade(alembic_config(), "head")

        assert "content" not in EXPECTED_CONVERSATION_MESSAGES_COLUMNS
        assert "summary" not in EXPECTED_CONVERSATION_THREADS_COLUMNS

    def test_downgrade_to_0007_drops_both_tables(self, db_path: Path) -> None:
        """Downgrade 0008 → 0007 removes both tables (reversible, AC1)."""
        command.upgrade(alembic_config(), "head")
        command.downgrade(alembic_config(), "0007")

        tables = _table_names(db_path)
        assert "conversation_threads" not in tables
        assert "conversation_messages" not in tables
        assert "agent_settings" in tables

    def test_downgrade_to_base_drops_both_tables(self, db_path: Path) -> None:
        """Downgrade to base removes the conversation tables (data-destructive)."""
        command.upgrade(alembic_config(), "head")
        command.downgrade(alembic_config(), "base")

        tables = _table_names(db_path)
        assert "conversation_threads" not in tables
        assert "conversation_messages" not in tables


# ---------------------------------------------------------------------------
# Migration 0010 — debrief nudge dismissal flags (MADR-0010, #477)
# ---------------------------------------------------------------------------

EXPECTED_DEBRIEF_DISMISSAL_COLUMNS = (
    "id",
    "athlete_id",
    "plan_session_key",
    "dismissed_at",
)

DEBRIEF_DISMISSAL_UNIQUE = "uq_debrief_dismissal_athlete_session"


def _dismissal_table_sql(db_path: Path) -> str:
    """Return the CREATE TABLE statement text of debrief_dismissal_flags."""
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT sql FROM sqlite_master " "WHERE type='table' AND name='debrief_dismissal_flags'"
        ).fetchone()
    assert row is not None, "debrief_dismissal_flags table is missing"
    return str(row[0])


def _dismissal_column_flags(db_path: Path) -> dict[str, tuple[bool, bool]]:
    """Return ``(notnull, is_pk)`` flags per column of the dismissal table."""
    with _connect(db_path) as conn:
        rows = conn.execute("PRAGMA table_info(debrief_dismissal_flags)").fetchall()
    return {row[1]: (bool(row[3]), bool(row[5])) for row in rows}


def _debriefs_rows(db_path: Path) -> list[tuple[object, ...]]:
    """Return every debriefs row as a full-column tuple (byte-level pins).

    Used by the 0010 round-trip test to prove the C2 debrief rows — RPE and
    notes ciphertext included — survive a downgrade/re-upgrade unchanged.
    """
    with _connect(db_path) as conn:
        return [
            tuple(row)
            for row in conn.execute(
                "SELECT id, athlete_id, session_external_id, plan_session_key, rpe, "
                "notes_encrypted, created_at, updated_at FROM debriefs ORDER BY id"
            ).fetchall()
        ]


class TestDebriefDismissalMigration:
    """Migration 0010 creates the metadata-only dismissal flag store (#477).

    The table is the MADR-0010 dismissal sink referenced by the proactivity
    record: one row per (athlete, dismissed planned session) with the
    dismissal timestamp. It is C3 metadata ONLY — the C2 health content
    (RPE, notes) has no column here, and the migration never touches the
    encrypted ``debriefs`` table. The downgrade drops the table cleanly.
    """

    def test_upgrade_head_creates_the_dismissal_table(self, db_path: Path) -> None:
        """Upgrade to head adds debrief_dismissal_flags next to the 0004 tables."""
        command.upgrade(alembic_config(), "head")

        tables = _table_names(db_path)
        assert "debrief_dismissal_flags" in tables
        assert "debriefs" in tables
        assert "week_adherence" in tables

    def test_columns_match_the_metadata_only_schema(self, db_path: Path) -> None:
        """The exact column set: athlete, session key and dismissal timestamp."""
        command.upgrade(alembic_config(), "head")

        assert tuple(_dismissal_column_flags(db_path)) == EXPECTED_DEBRIEF_DISMISSAL_COLUMNS

    def test_required_columns_are_not_null(self, db_path: Path) -> None:
        """athlete_id, plan_session_key and dismissed_at are required."""
        command.upgrade(alembic_config(), "head")

        flags = _dismissal_column_flags(db_path)
        for column in ("athlete_id", "plan_session_key", "dismissed_at"):
            assert flags[column][0] is True, column
        assert flags["id"][1] is True
        assert [name for name, (_, pk) in flags.items() if pk] == ["id"]

    def test_no_health_data_columns_exist(self, db_path: Path) -> None:
        """The C3 pin: no RPE, notes or wellness column on the dismissal table."""
        command.upgrade(alembic_config(), "head")

        columns = set(_dismissal_column_flags(db_path))
        assert columns == set(EXPECTED_DEBRIEF_DISMISSAL_COLUMNS)
        assert not columns & {"rpe", "notes_encrypted", "wellness"}

    def test_athlete_session_pair_is_unique(self, db_path: Path) -> None:
        """A duplicate dismissal for the same athlete + session fails the UNIQUE."""
        command.upgrade(alembic_config(), "head")

        with _connect(db_path) as conn:
            conn.execute(
                "INSERT INTO debrief_dismissal_flags "
                "(athlete_id, plan_session_key, dismissed_at) VALUES (1, '2026-12-10', 't')"
            )
            with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
                conn.execute(
                    "INSERT INTO debrief_dismissal_flags "
                    "(athlete_id, plan_session_key, dismissed_at) VALUES (1, '2026-12-10', 't2')"
                )

    def test_unique_constraint_is_declared(self, db_path: Path) -> None:
        """The UNIQUE (athlete_id, plan_session_key) constraint is in the DDL."""
        command.upgrade(alembic_config(), "head")

        assert DEBRIEF_DISMISSAL_UNIQUE in _dismissal_table_sql(db_path)

    def test_downgrade_to_0009_drops_the_table_data_destructively(self, db_path: Path) -> None:
        """Downgrade 0010 → 0009 drops the metadata table, flag rows included.

        Data-destructive by design (documented in migration 0010): losing a
        dismissal flag merely re-enables the nudge, and the C2 ``debriefs``
        rows are never touched by this migration.
        """
        command.upgrade(alembic_config(), "head")
        with _connect(db_path) as conn:
            conn.execute(
                "INSERT INTO debrief_dismissal_flags "
                "(athlete_id, plan_session_key, dismissed_at) VALUES (1, '2026-12-10', 't')"
            )
            seeded = conn.execute("SELECT COUNT(*) FROM debrief_dismissal_flags").fetchone()[0]
        assert seeded == 1

        command.downgrade(alembic_config(), "0009")

        tables = _table_names(db_path)
        assert "debrief_dismissal_flags" not in tables
        assert "debriefs" in tables
        assert "agent_settings" in tables

        command.upgrade(alembic_config(), "head")
        with _connect(db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM debrief_dismissal_flags").fetchone()[0]
        assert count == 0

    def test_round_trip_0009_0010_0009_head_keeps_debriefs_byte_identical(
        self, db_path: Path
    ) -> None:
        """0009 → 0010 → 0009 → head replays cleanly (AC4 round trip).

        Non-vacuous data pin: one dismissal flag AND one encrypted debrief
        row exist before the downgrade. The downgrade drops the flag table
        (its row is gone — data-destructive by design) while the C2
        ``debriefs`` row survives byte-identically; the re-upgrade recreates
        an EMPTY flag table (no backfill) and leaves the debrief row intact.
        """
        command.upgrade(alembic_config(), "0009")
        assert "debrief_dismissal_flags" not in _table_names(db_path)

        command.upgrade(alembic_config(), "head")
        assert tuple(_dismissal_column_flags(db_path)) == EXPECTED_DEBRIEF_DISMISSAL_COLUMNS
        with _connect(db_path) as conn:
            conn.execute(
                "INSERT INTO debrief_dismissal_flags "
                "(athlete_id, plan_session_key, dismissed_at) VALUES (1, '2026-12-10', 'flag')"
            )
            conn.execute(
                "INSERT INTO debriefs "
                "(athlete_id, plan_session_key, rpe, notes_encrypted, created_at, updated_at) "
                "VALUES (1, '2026-12-10', 'gAAAAABmXk3test-token-shape', "
                "'gAAAAABmXk3test-notes-token', 't1', 't2')"
            )
        debriefs_before = _debriefs_rows(db_path)
        assert len(debriefs_before) == 1
        with _connect(db_path) as conn:
            flag_before = conn.execute("SELECT COUNT(*) FROM debrief_dismissal_flags").fetchone()[0]
        assert flag_before == 1

        command.downgrade(alembic_config(), "0009")
        assert "debrief_dismissal_flags" not in _table_names(db_path)
        assert _debriefs_rows(db_path) == debriefs_before

        command.upgrade(alembic_config(), "head")
        with _connect(db_path) as conn:
            flag_count = conn.execute("SELECT COUNT(*) FROM debrief_dismissal_flags").fetchone()[0]
        assert flag_count == 0
        assert _debriefs_rows(db_path) == debriefs_before
