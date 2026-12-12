"""Debrief nudge dismissal flags: persisted dismissal metadata (#477, MADR-0010).

Creates ``debrief_dismissal_flags`` — the local MADR-008 store sink for the
athlete's explicit "do not nudge this session again" decision (the inline
composer nudge's ``×`` and the bounded payload's **Skip all**). Each row is
one dismissed planned session for one athlete: ``athlete_id``,
``plan_session_key`` (the session's ISO date — the same key the pending
derivation uses) and ``dismissed_at``. The UNIQUE ``(athlete_id,
plan_session_key)`` constraint makes the write idempotent (a repeated
dismissal never duplicates a row).

Classification (MADR-008 C3): dismissal METADATA only — no RPE, no notes,
no wellness value has a column here. The C2 health content stays in the
existing ``debriefs`` table, which this migration never touches (existing
encrypted debrief/RPE handling is unchanged).

No backfill: dismissal persistence is new; previously nudged sessions were
never stored.

Down-migration drops the table — data-destructive by design (documented per
MADR-008; the table only carries dismissal metadata, and losing it merely
re-enables the nudge).

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-12
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the metadata-only dismissal flag table (#477 AC4).

    The UNIQUE constraint name is hardcoded deliberately (migrations stay
    self-contained, never importing application symbols); the ORM mirror
    lives in ``coach_web.debrief.DebriefDismissalRow.__table_args__`` — keep
    the two in sync when the schema changes.
    """
    op.create_table(
        "debrief_dismissal_flags",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("athlete_id", sa.Integer(), nullable=False),
        sa.Column("plan_session_key", sa.Text(), nullable=False),
        sa.Column("dismissed_at", sa.Text(), nullable=False),
        sa.UniqueConstraint(
            "athlete_id",
            "plan_session_key",
            name="uq_debrief_dismissal_athlete_session",
        ),
    )


def downgrade() -> None:
    """Drop the dismissal flag table (data-destructive; documented per MADR-008)."""
    op.drop_table("debrief_dismissal_flags")
