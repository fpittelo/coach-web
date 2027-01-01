"""AC2 reachability pin for the CVE-2026-159452 acceptance (#566).

CVE-2026-159452 (SQLite before 3.55.0, heap buffer overflow in FTS5
``fts5PoslistFilterCallback()``) is accepted as unreachable in the
``python:3.12-slim`` base-image ``libsqlite3-0 3.46.1-7+deb13u2`` finding (see
``.trivyignore`` and ``docs/security.md`` §Accepted-Risk Register). The
decisive control for that acceptance is the absence of the triggering path: an
FTS5 virtual table (crafted/malformed index or a shadow-table write) plus a
column-filtered ``MATCH`` query.

This module pins that assumption against the fully migrated schema, so a future
migration that adds a table outside the explicit allowlist — or any FTS5 /
virtual / shadow-table DDL — fails the gate instead of silently inheriting the
acceptance.
"""

import re
import sqlite3
from pathlib import Path

# Complete user-table set of the migrated schema at alembic head (0010). A new
# migration MUST update this allowlist in the same change, which forces a fresh
# security review of the CVE-2026-159452 reachability argument.
ALLOWED_TABLES = frozenset(
    {
        "agent_settings",
        "alembic_version",
        "athlete_objectives",
        "conversation_messages",
        "conversation_threads",
        "debrief_dismissal_flags",
        "debriefs",
        "periodization_phases",
        "plan_drafts",
        "week_adherence",
    }
)

# Standalone SQL tokens only: "drafts" / "dismissal" must never match "fts".
VIRTUAL_TABLE_DDL = re.compile(r"\bcreate\s+virtual\s+table\b", re.IGNORECASE)
FTS_TOKEN = re.compile(r"\bfts[345]\b", re.IGNORECASE)

# FTS5 shadow tables share the virtual table's name plus a fixed suffix.
FTS_SHADOW_SUFFIXES = ("_data", "_idx", "_content", "_docsize", "_config")


class TestMigratedSchemaAllowlist:
    """The migrated schema carries no FTS5/virtual/shadow table (AC2)."""

    def test_migrated_schema_matches_allowlist_without_fts5(self, migrated_db: Path) -> None:
        """User tables equal the explicit allowlist and no FTS5 DDL exists."""
        conn = sqlite3.connect(migrated_db)
        try:
            rows = conn.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
            ).fetchall()
        finally:
            conn.close()

        tables = {name for obj_type, name, _ in rows if obj_type == "table"}
        assert tables == ALLOWED_TABLES, (
            "migrated schema drifted from the CVE-2026-159452 allowlist (#566): "
            f"unexpected={sorted(tables - ALLOWED_TABLES)} "
            f"missing={sorted(ALLOWED_TABLES - tables)}; re-triage the acceptance"
        )

        offenders = []
        for obj_type, name, ddl in rows:
            sql = ddl or ""
            if (
                VIRTUAL_TABLE_DDL.search(sql)
                or FTS_TOKEN.search(sql)
                or str(name).endswith(FTS_SHADOW_SUFFIXES)
            ):
                offenders.append(f"{obj_type} {name}")
        assert not offenders, (
            "FTS5 / virtual / shadow-table DDL found in the migrated schema (#566): "
            f"{offenders}; the CVE-2026-159452 acceptance no longer applies — "
            "remove the .trivyignore entry and restore the red trivy gate"
        )
