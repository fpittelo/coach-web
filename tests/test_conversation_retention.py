"""Conversation memory retention — the MADR-0025 C6 purge sweep (#348).

Pins the retention half of the persistence slice:

- AC4: the sweep deletes messages past the message window (default 90 d)
  and inactive threads (archived or active-stale) past the thread window
  (default 365 d); the windows are configurable via settings; the sweep is
  IDEMPOTENT; the CLI reports COUNTS ONLY — never content (C3);
- boundary semantics: "older than N days" is strict — a row at exactly N
  days is KEPT (tested at 89/90/91 d and 364/365/366 d);
- C6 boundary honesty: ``purge-conversations --help`` states the live-DB
  only limit — previously-taken encrypted backups retain the ciphertext of
  purged content until they age out of backup rotation;
- the sweep never reads ``content_encrypted``/``summary_encrypted`` (no
  key needed, no plaintext path exists).
"""

import asyncio
import logging
import sqlite3
import traceback
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import text

from coach_web import maintenance as maintenance_module
from coach_web.app import create_app, lifespan
from coach_web.config import Settings, get_settings
from coach_web.conversation import PurgeCounts, purge_expired
from coach_web.maintenance import (
    STARTUP_DURABILITY_ERROR_MESSAGE,
    ConversationRetentionCoordinator,
    StartupDurabilityError,
    main,
    sweep_expired_conversations,
)
from coach_web.snapshot import (
    BootState,
    SnapshotCoordinator,
    SnapshotUnavailable,
    read_boot_state,
    write_boot_state,
)
from tests.conftest import alembic_config  # noqa: I001
from tests.test_snapshot import BlockingStore, FakeStore

NOW = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)
"""Injected clock for every boundary test (N3 — the caller owns the clock)."""

CONTENT_MARKER = "SECRET-OLD-CONFESSION-TEXT"
SUMMARY_MARKER = "SECRET-OLD-SUMMARY-TEXT"


def _iso(delta_days: int) -> str:
    """Return NOW shifted by *delta_days* as an ISO-8601 UTC string."""
    return (NOW - timedelta(days=delta_days)).isoformat()


def _connect(db_path: Path) -> sqlite3.Connection:
    """Open a plain sync connection (mirrors tests/test_migrations.py)."""
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _seed_thread(
    db_path: Path,
    *,
    athlete_id: int = 1,
    status: str = "active",
    last_active_days_ago: int,
) -> int:
    """Insert one conversation_threads row backdated by *last_active_days_ago*."""
    with _connect(db_path) as conn:
        cursor = conn.execute(
            "INSERT INTO conversation_threads (athlete_id, status, started_at, last_active_at) "
            "VALUES (?, ?, ?, ?)",
            (athlete_id, status, _iso(last_active_days_ago), _iso(last_active_days_ago)),
        )
        conn.commit()
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)


def _seed_message(
    db_path: Path,
    *,
    thread_id: int,
    created_days_ago: int,
    content: str = CONTENT_MARKER,
    seq: int = 1,
    athlete_id: int = 1,
    created_at: str | None = None,
) -> int:
    """Insert one backdated message row (plaintext marker — purge never decrypts)."""
    timestamp = created_at if created_at is not None else _iso(created_days_ago)
    with _connect(db_path) as conn:
        cursor = conn.execute(
            "INSERT INTO conversation_messages "
            "(thread_id, athlete_id, role, content_encrypted, seq, created_at) "
            "VALUES (?, ?, 'user', ?, ?, ?)",
            (thread_id, athlete_id, content, seq, timestamp),
        )
        conn.commit()
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)


def _relative_iso(delta_days: int) -> str:
    """Return the wall clock shifted by *delta_days* (shared-core wall-clock tests)."""
    return (datetime.now(UTC) - timedelta(days=delta_days)).isoformat()


def _message_ids(db_path: Path) -> list[int]:
    """Return the remaining conversation_messages ids in ascending order."""
    with _connect(db_path) as conn:
        rows = conn.execute("SELECT id FROM conversation_messages ORDER BY id").fetchall()
    return [int(row[0]) for row in rows]


def _copy_db(source: Path, destination: Path) -> None:
    """Copy a SQLite database (safe across WAL) to *destination*."""
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(destination)) as dst:
        src.backup(dst)


def _seed_summary(db_path: Path, *, thread_id: int) -> None:
    """Attach a plaintext-marker summary to a thread (purge never decrypts)."""
    with _connect(db_path) as conn:
        conn.execute(
            "UPDATE conversation_threads SET summary_encrypted = ?, "
            "summary_updated_at = '2026-01-01T00:00:00+00:00' WHERE id = ?",
            (SUMMARY_MARKER, thread_id),
        )
        conn.commit()


def _row_counts(db_path: Path) -> tuple[int, int]:
    """Return (thread_count, message_count) straight from SQLite."""
    with _connect(db_path) as conn:
        threads = conn.execute("SELECT COUNT(*) FROM conversation_threads").fetchone()[0]
        messages = conn.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0]
    return int(threads), int(messages)


async def _sweep(
    db_session_factory,
    *,
    message_days: int = 90,
    thread_days: int = 365,
) -> PurgeCounts:
    """Run the retention sweep once with the injected NOW."""
    async with db_session_factory() as session:
        return await purge_expired(
            session,
            now=NOW,
            message_retention_days=message_days,
            thread_retention_days=thread_days,
        )


class TestMessageRetentionBoundary:
    """Raw messages older than the message window are purged (AC4)."""

    async def test_messages_within_the_window_are_kept(self, db_session_factory, db_path) -> None:
        thread_id = _seed_thread(db_path, last_active_days_ago=0)
        _seed_message(db_path, thread_id=thread_id, created_days_ago=0)
        _seed_message(db_path, thread_id=thread_id, created_days_ago=89, seq=2)
        _seed_message(db_path, thread_id=thread_id, created_days_ago=90, seq=3)

        report = await _sweep(db_session_factory)

        assert report.messages_deleted == 0
        assert _row_counts(db_path) == (1, 3)

    async def test_messages_past_the_window_are_purged(self, db_session_factory, db_path) -> None:
        thread_id = _seed_thread(db_path, last_active_days_ago=0)
        _seed_message(db_path, thread_id=thread_id, created_days_ago=0)
        _seed_message(db_path, thread_id=thread_id, created_days_ago=91, seq=2)

        report = await _sweep(db_session_factory)

        assert report.messages_deleted == 1
        assert _row_counts(db_path) == (1, 1)

    async def test_messages_age_out_of_the_active_thread_too(
        self, db_session_factory, db_path
    ) -> None:
        """Raw turns age out even in the open thread — the summary survives."""
        thread_id = _seed_thread(db_path, last_active_days_ago=0)
        _seed_message(db_path, thread_id=thread_id, created_days_ago=120, seq=1)
        _seed_summary(db_path, thread_id=thread_id)

        report = await _sweep(db_session_factory)

        assert report.messages_deleted == 1
        assert _row_counts(db_path) == (1, 0)
        with _connect(db_path) as conn:
            summary = conn.execute(
                "SELECT summary_encrypted FROM conversation_threads WHERE id = ?", (thread_id,)
            ).fetchone()[0]
        assert summary == SUMMARY_MARKER


class TestThreadRetentionBoundary:
    """Inactive (archived or active-stale) threads past the window are purged."""

    async def test_threads_within_the_window_are_kept(self, db_session_factory, db_path) -> None:
        _seed_thread(db_path, last_active_days_ago=0)
        _seed_thread(db_path, last_active_days_ago=364, athlete_id=2)
        _seed_thread(db_path, last_active_days_ago=365, athlete_id=3)

        report = await _sweep(db_session_factory)

        assert report.threads_deleted == 0
        assert _row_counts(db_path) == (3, 0)

    async def test_stale_threads_are_purged(self, db_session_factory, db_path) -> None:
        """Both inactive shapes go: active-stale AND archived-old."""
        _seed_thread(db_path, last_active_days_ago=366)
        _seed_thread(db_path, last_active_days_ago=366, status="archived", athlete_id=2)

        report = await _sweep(db_session_factory)

        assert report.threads_deleted == 2
        assert _row_counts(db_path) == (0, 0)

    async def test_recently_archived_thread_is_kept(self, db_session_factory, db_path) -> None:
        """Archive recency is last_active recency — a fresh archive stays."""
        _seed_thread(db_path, last_active_days_ago=10, status="archived")

        report = await _sweep(db_session_factory)

        assert report.threads_deleted == 0
        assert _row_counts(db_path) == (1, 0)

    async def test_thread_purge_cascades_messages(self, db_session_factory, db_path) -> None:
        """The stale thread's remaining messages die with it (FK CASCADE)."""
        thread_id = _seed_thread(db_path, last_active_days_ago=400)
        _seed_message(db_path, thread_id=thread_id, created_days_ago=10, seq=1)
        _seed_message(db_path, thread_id=thread_id, created_days_ago=10, seq=2)

        report = await _sweep(db_session_factory)

        assert report == PurgeCounts(messages_deleted=0, threads_deleted=1)
        assert _row_counts(db_path) == (0, 0)


class TestPurgeIdempotencyAndConfig:
    """The sweep is idempotent and its windows are caller-injectable (AC4)."""

    async def test_purge_is_idempotent(self, db_session_factory, db_path) -> None:
        thread_id = _seed_thread(db_path, last_active_days_ago=400)
        _seed_message(db_path, thread_id=thread_id, created_days_ago=120, seq=1)

        first = await _sweep(db_session_factory)
        second = await _sweep(db_session_factory)

        assert first.messages_deleted == 1
        assert first.threads_deleted == 1
        assert second == PurgeCounts(messages_deleted=0, threads_deleted=0)
        assert _row_counts(db_path) == (0, 0)

    async def test_windows_are_configurable(self, db_session_factory, db_path) -> None:
        thread_id = _seed_thread(db_path, last_active_days_ago=45)
        _seed_message(db_path, thread_id=thread_id, created_days_ago=45)
        old_thread = _seed_thread(db_path, last_active_days_ago=120, athlete_id=2)
        _seed_message(db_path, thread_id=old_thread, created_days_ago=10, seq=1, athlete_id=2)

        report = await _sweep(db_session_factory, message_days=30, thread_days=100)

        # The 45d thread stays (45 < 100 window) but its 45d message goes;
        # the 120d thread goes, cascading its fresh 10d message.
        assert report == PurgeCounts(messages_deleted=1, threads_deleted=1)
        assert _row_counts(db_path) == (1, 0)

    async def test_purge_reports_counts_only(self, db_session_factory, db_path) -> None:
        """The sweep outcome is two integers — counts only, never content (C3)."""
        thread_id = _seed_thread(db_path, last_active_days_ago=120)
        _seed_message(db_path, thread_id=thread_id, created_days_ago=120)
        _seed_summary(db_path, thread_id=thread_id)

        report = await _sweep(db_session_factory)

        # The 120d thread is well inside the 365d window — kept.
        assert isinstance(report, PurgeCounts)
        assert report.model_dump() == {"messages_deleted": 1, "threads_deleted": 0}


class TestPurgeCli:
    """``maintenance purge-conversations`` — counts only, C6 boundary in --help."""

    def test_cli_purges_and_prints_counts_only(
        self, db_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        command.upgrade(alembic_config(), "head")
        monkeypatch.setenv("COACH_DB_PATH", str(db_path))
        thread_id = _seed_thread(db_path, last_active_days_ago=120)
        _seed_message(db_path, thread_id=thread_id, created_days_ago=120)
        _seed_message(db_path, thread_id=thread_id, created_days_ago=10, seq=2)

        assert main(["purge-conversations"]) == 0

        captured = capsys.readouterr()
        assert "Purged 1 message(s) and 0 thread(s)" in captured.out
        # C3: the content markers never appear in any CLI output.
        assert CONTENT_MARKER not in captured.out
        assert CONTENT_MARKER not in captured.err

    def test_cli_purge_is_idempotent(
        self, db_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        command.upgrade(alembic_config(), "head")
        monkeypatch.setenv("COACH_DB_PATH", str(db_path))
        thread_id = _seed_thread(db_path, last_active_days_ago=400)
        _seed_message(db_path, thread_id=thread_id, created_days_ago=120)

        assert main(["purge-conversations"]) == 0
        assert main(["purge-conversations"]) == 0

        captured = capsys.readouterr()
        assert "Purged 1 message(s) and 1 thread(s)" in captured.out
        assert "Purged 0 message(s) and 0 thread(s)" in captured.out

    def test_cli_help_reports_the_live_db_only_boundary(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """C6 honesty: --help states the encrypted-backup retention lag."""
        with pytest.raises(SystemExit) as excinfo:
            main(["purge-conversations", "--help"])

        assert excinfo.value.code == 0
        captured = capsys.readouterr()
        assert "live-db only" in captured.out.lower()
        assert "backup rotation" in captured.out.lower()

    def test_cli_refuses_missing_db(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A missing database is refused — never silently created empty (N1)."""
        missing = tmp_path / "nope.db"
        monkeypatch.setenv("COACH_DB_PATH", str(missing))

        assert main(["purge-conversations"]) == 1

        captured = capsys.readouterr()
        assert "maintenance failed" in captured.err
        assert "Traceback" not in captured.err
        assert "Traceback" not in captured.out
        assert not missing.exists()

    def test_cli_windows_follow_settings(
        self, db_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The retention windows come from Settings (env-overridable)."""
        command.upgrade(alembic_config(), "head")
        monkeypatch.setenv("COACH_DB_PATH", str(db_path))
        thread_id = _seed_thread(db_path, last_active_days_ago=45)
        _seed_message(db_path, thread_id=thread_id, created_days_ago=45)
        monkeypatch.setenv("CONVERSATION_MESSAGE_RETENTION_DAYS", "30")
        get_settings.cache_clear()

        assert main(["purge-conversations"]) == 0

        captured = capsys.readouterr()
        assert "Purged 1 message(s) and 0 thread(s)" in captured.out


class TestRetentionSettings:
    """The two retention windows are Settings fields (configurable, AC4)."""

    def test_default_windows(self) -> None:
        get_settings.cache_clear()
        settings = get_settings()
        assert settings.CONVERSATION_MESSAGE_RETENTION_DAYS == 90
        assert settings.CONVERSATION_THREAD_RETENTION_DAYS == 365

    def test_windows_are_env_overridable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CONVERSATION_MESSAGE_RETENTION_DAYS", "30")
        monkeypatch.setenv("CONVERSATION_THREAD_RETENTION_DAYS", "100")
        get_settings.cache_clear()
        settings = get_settings()
        assert settings.CONVERSATION_MESSAGE_RETENTION_DAYS == 30
        assert settings.CONVERSATION_THREAD_RETENTION_DAYS == 100

    @pytest.mark.parametrize(
        "field", ["CONVERSATION_MESSAGE_RETENTION_DAYS", "CONVERSATION_THREAD_RETENTION_DAYS"]
    )
    @pytest.mark.parametrize("value", [0, -1])
    def test_windows_must_be_positive(
        self, field: str, value: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC2 (#548): zero/negative retention windows are rejected at load."""
        monkeypatch.setenv(field, str(value))

        with pytest.raises(ValidationError):
            Settings()


class TestSharedPurgeCore:
    """The CLI wrapper and the lifespan task share ONE purge core (#548 AC1/AC4)."""

    async def test_shared_core_keeps_day_89_and_purges_day_91(self, migrated_db: Path) -> None:
        """AC4(a): strict cutoff — 89 d kept, 91 d purged."""
        thread_id = _seed_thread(migrated_db, last_active_days_ago=0)
        kept_id = _seed_message(
            migrated_db,
            thread_id=thread_id,
            created_days_ago=0,
            seq=1,
            created_at=_relative_iso(89),
        )
        purged_id = _seed_message(
            migrated_db,
            thread_id=thread_id,
            created_days_ago=0,
            seq=2,
            created_at=_relative_iso(91),
        )
        settings = Settings(
            COACH_DB_PATH=str(migrated_db),
            COACH_SNAPSHOT_BUCKET="",
            TRUSTED_HOSTS=["testserver"],
        )

        counts = await sweep_expired_conversations(str(migrated_db), settings=settings)

        assert counts == PurgeCounts(messages_deleted=1, threads_deleted=0)
        assert _message_ids(migrated_db) == [kept_id]
        assert purged_id not in _message_ids(migrated_db)

    def test_cli_and_task_paths_purge_identically(
        self,
        migrated_db: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """AC4(c): same counts and same deleted rows through CLI and task."""
        task_db = tmp_path / "task.db"
        cli_db = tmp_path / "cli.db"
        _copy_db(migrated_db, task_db)
        _copy_db(migrated_db, cli_db)
        for db_file in (task_db, cli_db):
            thread_id = _seed_thread(db_file, last_active_days_ago=0)
            _seed_message(
                db_file,
                thread_id=thread_id,
                created_days_ago=0,
                seq=1,
                created_at=_relative_iso(89),
            )
            _seed_message(
                db_file,
                thread_id=thread_id,
                created_days_ago=0,
                seq=2,
                created_at=_relative_iso(91),
            )

        monkeypatch.setenv("COACH_DB_PATH", str(cli_db))
        get_settings.cache_clear()
        assert main(["purge-conversations"]) == 0
        assert "Purged 1 message(s) and 0 thread(s)" in capsys.readouterr().out

        settings = Settings(
            COACH_DB_PATH=str(task_db),
            COACH_SNAPSHOT_BUCKET="",
            TRUSTED_HOSTS=["testserver"],
        )
        coordinator = ConversationRetentionCoordinator(settings, interval_seconds=60.0)
        asyncio.run(coordinator._run_sweep())

        assert _row_counts(task_db) == _row_counts(cli_db)
        assert _message_ids(task_db) == _message_ids(cli_db)


class TestRetentionLifespanTask:
    """Lifespan wiring, failure redaction and clean cancellation (#548 AC3/AC4(b))."""

    def test_lifespan_starts_and_stops_the_task(self, migrated_db: Path) -> None:
        """AC4(b): the lifespan starts the task and cancels it cleanly on exit."""
        settings = Settings(
            COACH_DB_PATH=str(migrated_db),
            COACH_SNAPSHOT_BUCKET="",
            TRUSTED_HOSTS=["testserver"],
        )
        app = create_app(settings)

        with TestClient(app) as client:
            coordinator = app.state.retention_coordinator
            assert isinstance(coordinator, ConversationRetentionCoordinator)
            assert coordinator.running is True
            assert client.get("/health").status_code == 200

        assert coordinator.running is False

    async def test_failure_logs_class_name_only_and_next_interval_runs(
        self,
        migrated_db: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC4 (#571): after a successful startup, periodic failure stays nonfatal.

        The initial sweep succeeds (strict startup completes); the first
        periodic interval fails class-only, the loop survives and the next
        interval still runs.
        """
        starts = 0
        third_started = asyncio.Event()

        async def failing_sweep(*args: object, **kwargs: object) -> PurgeCounts:
            nonlocal starts
            starts += 1
            if starts == 1:
                return PurgeCounts(messages_deleted=0, threads_deleted=0)
            if starts == 2:
                raise RuntimeError(f"BOOM {CONTENT_MARKER}")
            third_started.set()
            return PurgeCounts(messages_deleted=0, threads_deleted=0)

        monkeypatch.setattr(maintenance_module, "sweep_expired_conversations", failing_sweep)
        settings = Settings(
            COACH_DB_PATH=str(migrated_db),
            COACH_SNAPSHOT_BUCKET="",
            TRUSTED_HOSTS=["testserver"],
        )
        coordinator = ConversationRetentionCoordinator(settings, interval_seconds=0.01)

        with caplog.at_level(logging.WARNING, logger="coach_web.maintenance"):
            await coordinator.start()
            await asyncio.wait_for(third_started.wait(), timeout=1.0)
            await coordinator.stop()

        blob = "\n".join(record.getMessage() for record in caplog.records)
        assert starts >= 3
        assert "RuntimeError" in blob
        assert CONTENT_MARKER not in blob
        assert coordinator.running is False

    async def test_start_awaits_initial_sweep_before_yielding(
        self, migrated_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#568-A: readiness waits for the initial sweep attempt (controlled ordering).

        Blocks the initial sweep/republish on events and proves the lifespan
        does not yield before release; after release the first real DB
        connection/query succeeds. This is a deterministic ordering regression
        only — not proof of real lock-failure or republish durability.
        """
        sweep_started = asyncio.Event()
        release_sweep = asyncio.Event()

        async def blocked_sweep(*args: object, **kwargs: object) -> PurgeCounts:
            sweep_started.set()
            await release_sweep.wait()
            return PurgeCounts(messages_deleted=0, threads_deleted=0)

        monkeypatch.setattr(maintenance_module, "sweep_expired_conversations", blocked_sweep)
        settings = Settings(
            COACH_DB_PATH=str(migrated_db),
            COACH_SNAPSHOT_BUCKET="",
            TRUSTED_HOSTS=["testserver"],
        )
        app = create_app(settings)
        lifespan_cm = lifespan(app)
        startup_task = asyncio.create_task(lifespan_cm.__aenter__())
        try:
            await asyncio.wait_for(sweep_started.wait(), timeout=1.0)
            # Fixed code awaits the initial sweep attempt: startup has not
            # yielded yet. Unfixed code returns early here and this fails.
            assert not startup_task.done()
            release_sweep.set()
            await asyncio.wait_for(startup_task, timeout=1.0)
            # First real connection/query after the blocked sweep is released.
            async with app.state.db_session_factory() as session:
                result = await session.execute(text("SELECT 1"))
                assert result.scalar_one() == 1
        finally:
            release_sweep.set()
            if not startup_task.done():
                startup_task.cancel()
                try:
                    await startup_task
                except asyncio.CancelledError:
                    pass
            elif not startup_task.cancelled() and startup_task.exception() is None:
                await lifespan_cm.__aexit__(None, None, None)


class TestStrictInitialStartup:
    """Fail-closed initial retention startup and redaction (#571 AC1–AC4)."""

    SENSITIVE_MARKER = "SENSITIVE-MARKER-571-SQL-path-key-ciphertext"

    async def test_initial_failure_raises_fixed_error_and_creates_no_task(
        self,
        migrated_db: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC1/AC2: an initial sweep failure is fatal, sanitized and task-free."""

        async def failing_sweep(*args: object, **kwargs: object) -> PurgeCounts:
            raise RuntimeError(f"BOOM {self.SENSITIVE_MARKER}")

        monkeypatch.setattr(maintenance_module, "sweep_expired_conversations", failing_sweep)
        settings = Settings(
            COACH_DB_PATH=str(migrated_db),
            COACH_SNAPSHOT_BUCKET="",
            TRUSTED_HOSTS=["testserver"],
        )
        coordinator = ConversationRetentionCoordinator(settings, interval_seconds=0.01)

        with caplog.at_level(logging.DEBUG):
            with pytest.raises(StartupDurabilityError) as excinfo:
                await coordinator.start()

        error = excinfo.value
        assert str(error) == STARTUP_DURABILITY_ERROR_MESSAGE
        assert "RuntimeError" not in str(error)
        assert self.SENSITIVE_MARKER not in str(error)
        assert self.SENSITIVE_MARKER not in repr(error)
        formatted = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        assert self.SENSITIVE_MARKER not in formatted
        assert error.__cause__ is None
        assert error.__context__ is None
        assert coordinator.running is False
        assert coordinator._task is None
        blob = caplog.text
        assert "RuntimeError" in blob
        assert "retention_startup_failed" in blob
        assert self.SENSITIVE_MARKER not in blob

    def test_lifespan_initial_sweep_failure_refuses_readiness_with_fixed_error(
        self,
        migrated_db: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC1/AC2: the real lifespan aborts before readiness, no periodic task."""

        async def failing_sweep(*args: object, **kwargs: object) -> PurgeCounts:
            raise RuntimeError(f"BOOM {self.SENSITIVE_MARKER}")

        monkeypatch.setattr(maintenance_module, "sweep_expired_conversations", failing_sweep)
        settings = Settings(
            COACH_DB_PATH=str(migrated_db),
            COACH_SNAPSHOT_BUCKET="",
            TRUSTED_HOSTS=["testserver"],
        )
        app = create_app(settings)

        with caplog.at_level(logging.DEBUG):
            with pytest.raises(StartupDurabilityError) as excinfo:
                with TestClient(app):
                    pass  # pragma: no cover - startup aborts before the body

        error = excinfo.value
        assert str(error) == STARTUP_DURABILITY_ERROR_MESSAGE
        assert error.__cause__ is None
        assert error.__context__ is None
        assert self.SENSITIVE_MARKER not in str(error)
        assert self.SENSITIVE_MARKER not in repr(error)
        formatted = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        assert self.SENSITIVE_MARKER not in formatted
        coordinator = app.state.retention_coordinator
        assert coordinator.running is False
        assert coordinator._task is None
        blob = caplog.text
        assert "RuntimeError" in blob
        assert "retention_startup_failed" in blob
        assert self.SENSITIVE_MARKER not in blob

    def test_real_sweep_blocked_by_external_exclusive_lock_refuses_readiness(
        self,
        migrated_db: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC4: an unmodified real sweep against a real SQLite lock fails closed."""
        settings = Settings(
            COACH_DB_PATH=str(migrated_db),
            COACH_SNAPSHOT_BUCKET="",
            TRUSTED_HOSTS=["testserver"],
        )
        app = create_app(settings)
        lock_conn = sqlite3.connect(migrated_db, isolation_level=None)
        try:
            lock_conn.execute("PRAGMA journal_mode=DELETE")
            lock_conn.execute("BEGIN EXCLUSIVE")
            with caplog.at_level(logging.DEBUG):
                with pytest.raises(StartupDurabilityError):
                    with TestClient(app):
                        pass  # pragma: no cover - startup aborts before the body
        finally:
            lock_conn.execute("ROLLBACK")
            lock_conn.close()

        assert app.state.retention_coordinator.running is False
        assert "OperationalError" in caplog.text


class TestPeriodicRepublishDirtyRetry:
    """Post-startup retention publication reuses coordinator dirty/debounce (#572)."""

    SENSITIVE_MARKER = "PLAINTEXT-C2-SQL-path-key-ciphertext-SECRET-572"

    @staticmethod
    def _bucket_settings(db_path: Path, *, debounce: float = 30.0) -> Settings:
        return Settings(
            COACH_DB_PATH=str(db_path),
            COACH_SNAPSHOT_BUCKET="coach-web-test-snapshots",
            COACH_SNAPSHOT_OBJECT="snapshots/coach.db.fernet",
            COACH_SNAPSHOT_DEBOUNCE_SECONDS=debounce,
            TRUSTED_HOSTS=["testserver"],
        )

    async def test_committed_deletion_failure_then_zero_deletion_sweep_retries_via_debounce(
        self,
        migrated_db: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC1/AC2: periodic failure stays dirty; later zero-deletion sweep recovers."""
        settings = self._bucket_settings(migrated_db, debounce=0.3)
        write_boot_state(migrated_db, BootState(generation=0, publish_enabled=True))
        store = FakeStore(generation=0)
        coordinator = SnapshotCoordinator(settings, store=store)
        retention = ConversationRetentionCoordinator(
            settings, snapshot_coordinator=coordinator, interval_seconds=60.0
        )
        await coordinator.start()
        await retention.start()
        # Strict initial sweep on a clean database uploads nothing and stays clean.
        assert store.calls == []
        assert coordinator.dirty is False

        thread_id = _seed_thread(migrated_db, last_active_days_ago=0)
        _seed_message(
            migrated_db,
            thread_id=thread_id,
            created_days_ago=91,
            seq=1,
        )
        store.failure = SnapshotUnavailable(f"HTTP 503 {self.SENSITIVE_MARKER}")
        with caplog.at_level(logging.DEBUG):
            await retention._run_sweep()

        assert _row_counts(migrated_db) == (1, 0)
        assert store.calls == ["upload:0"]
        assert store.uploads == []
        assert coordinator.dirty is True
        assert coordinator.publish_enabled is True
        assert coordinator.generation == 0
        assert read_boot_state(migrated_db) == BootState(generation=0, publish_enabled=True)

        store.failure = None
        with caplog.at_level(logging.DEBUG):
            await retention._run_sweep()
        # Zero-deletion sweep neither clears pending nor drives publication.
        assert _row_counts(migrated_db) == (1, 0)
        assert coordinator.dirty is True

        loop = asyncio.get_running_loop()
        deadline = loop.time() + 3.0
        while len(store.uploads) < 1 and loop.time() < deadline:
            await asyncio.sleep(0.02)

        assert len(store.uploads) == 1
        assert store.uploads[0][1] == 0
        assert coordinator.generation == 1
        assert coordinator.dirty is False
        assert read_boot_state(migrated_db) == BootState(generation=1, publish_enabled=True)
        await retention.stop()
        await coordinator.stop()
        assert len(store.uploads) == 1
        assert self.SENSITIVE_MARKER not in caplog.text
        assert "purged" not in caplog.text.lower()

    async def test_strict_initial_failure_never_registers_dirty_or_background_retry(
        self,
        migrated_db: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC2/AC4: background retry cannot rescue failed initial readiness."""
        settings = self._bucket_settings(migrated_db, debounce=0.01)
        write_boot_state(migrated_db, BootState(generation=0, publish_enabled=True))
        thread_id = _seed_thread(migrated_db, last_active_days_ago=0)
        _seed_message(migrated_db, thread_id=thread_id, created_days_ago=91, seq=1)
        store = FakeStore(generation=0)
        store.failure = SnapshotUnavailable(f"HTTP 503 {self.SENSITIVE_MARKER}")
        coordinator = SnapshotCoordinator(settings, store=store)
        retention = ConversationRetentionCoordinator(
            settings, snapshot_coordinator=coordinator, interval_seconds=0.01
        )
        await coordinator.start()

        with caplog.at_level(logging.DEBUG):
            with pytest.raises(StartupDurabilityError):
                await retention.start()

        assert store.calls == ["upload:0"]
        assert store.uploads == []
        assert coordinator.dirty is False
        assert coordinator._timer is None
        assert coordinator.publish_enabled is True
        assert coordinator.generation == 0
        assert read_boot_state(migrated_db) == BootState(generation=0, publish_enabled=True)
        assert retention.running is False

        store.failure = None
        await asyncio.sleep(0.05)
        assert store.calls == ["upload:0"]
        assert store.uploads == []
        assert coordinator.dirty is False
        assert self.SENSITIVE_MARKER not in caplog.text
        assert "purged" not in caplog.text.lower()

        await coordinator.stop()
        assert store.uploads == []

    async def test_concurrent_write_during_upload_stays_dirty_and_shutdown_flushes(
        self, migrated_db: Path
    ) -> None:
        """AC2/AC4: a concurrent mutation stays dirty; shutdown flushes once."""
        settings = self._bucket_settings(migrated_db, debounce=30.0)
        write_boot_state(migrated_db, BootState(generation=0, publish_enabled=True))
        store = BlockingStore(generation=0)
        coordinator = SnapshotCoordinator(settings, store=store)
        retention = ConversationRetentionCoordinator(
            settings, snapshot_coordinator=coordinator, interval_seconds=60.0
        )
        await coordinator.start()
        thread_id = _seed_thread(migrated_db, last_active_days_ago=0)
        _seed_message(migrated_db, thread_id=thread_id, created_days_ago=91, seq=1)

        sweep_task = asyncio.create_task(retention._run_sweep())
        try:
            await asyncio.wait_for(store.blocked.wait(), timeout=2.0)
            coordinator.mark_dirty()
            store.release.set()
            await asyncio.wait_for(sweep_task, timeout=2.0)
        finally:
            if not sweep_task.done():
                sweep_task.cancel()
                try:
                    await sweep_task
                except asyncio.CancelledError:
                    pass

        assert len(store.uploads) == 1
        assert store.uploads[0][1] == 0
        assert coordinator.generation == 1
        assert coordinator.dirty is True
        assert read_boot_state(migrated_db) == BootState(generation=1, publish_enabled=True)

        await coordinator.stop()
        await retention.stop()
        assert len(store.uploads) == 2
        assert store.uploads[1][1] == 1
        assert coordinator.generation == 2
        assert coordinator.dirty is False

    async def test_repeated_failure_repeats_existing_debounce_and_redacts(
        self,
        migrated_db: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC2/AC4: repeated failure keeps dirty and repeats debounce class-only."""
        settings = self._bucket_settings(migrated_db, debounce=0.02)
        write_boot_state(migrated_db, BootState(generation=2, publish_enabled=True))
        thread_id = _seed_thread(migrated_db, last_active_days_ago=0)
        _seed_message(migrated_db, thread_id=thread_id, created_days_ago=91, seq=1)
        store = FakeStore(generation=2)
        store.failure = SnapshotUnavailable(f"HTTP 503 {self.SENSITIVE_MARKER}")
        coordinator = SnapshotCoordinator(settings, store=store)
        retention = ConversationRetentionCoordinator(
            settings, snapshot_coordinator=coordinator, interval_seconds=60.0
        )
        await coordinator.start()

        with caplog.at_level(logging.DEBUG):
            await retention._run_sweep()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 1.5
            while len(store.calls) < 4 and loop.time() < deadline:
                await asyncio.sleep(0.01)

            assert len(store.calls) >= 4
            assert coordinator.dirty is True
            assert coordinator.publish_enabled is True
            assert coordinator.generation == 2
            assert store.uploads == []
            assert read_boot_state(migrated_db) == BootState(generation=2, publish_enabled=True)

            store.failure = None
            deadline = loop.time() + 1.5
            while len(store.uploads) < 1 and loop.time() < deadline:
                await asyncio.sleep(0.01)

        assert len(store.uploads) == 1
        assert store.uploads[0][1] == 2
        assert coordinator.generation == 3
        assert coordinator.dirty is False
        assert read_boot_state(migrated_db) == BootState(generation=3, publish_enabled=True)
        await retention.stop()
        await coordinator.stop()
        assert len(store.uploads) == 1
        blob = caplog.text
        assert "SnapshotUnavailable" in blob
        assert "SnapshotError" in blob
        assert self.SENSITIVE_MARKER not in blob
        assert "purged" not in blob.lower()

    async def test_shutdown_best_effort_flush_failure_is_class_only(
        self,
        migrated_db: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC2/AC4: shutdown makes one best-effort flush attempt, then stops."""
        settings = self._bucket_settings(migrated_db, debounce=30.0)
        write_boot_state(migrated_db, BootState(generation=1, publish_enabled=True))
        thread_id = _seed_thread(migrated_db, last_active_days_ago=0)
        _seed_message(migrated_db, thread_id=thread_id, created_days_ago=91, seq=1)
        store = FakeStore(generation=1)
        store.failure = SnapshotUnavailable(f"HTTP 503 {self.SENSITIVE_MARKER}")
        coordinator = SnapshotCoordinator(settings, store=store)
        retention = ConversationRetentionCoordinator(
            settings, snapshot_coordinator=coordinator, interval_seconds=60.0
        )
        await coordinator.start()

        with caplog.at_level(logging.DEBUG):
            await retention._run_sweep()
            assert store.calls == ["upload:1"]
            assert coordinator.dirty is True
            await coordinator.stop()

        assert store.calls == ["upload:1", "upload:1"]
        assert store.uploads == []
        assert coordinator.dirty is True
        assert coordinator.publish_enabled is True
        assert coordinator.generation == 1
        assert read_boot_state(migrated_db) == BootState(generation=1, publish_enabled=True)
        assert self.SENSITIVE_MARKER not in caplog.text
        assert "SnapshotUnavailable" in caplog.text
        await retention.stop()

    async def test_412_on_periodic_publication_hard_disables_and_clears_pending(
        self, migrated_db: Path
    ) -> None:
        """AC2/AC4: 412 hard-disables, clears pending state and never uploads again."""
        settings = self._bucket_settings(migrated_db, debounce=0.01)
        write_boot_state(migrated_db, BootState(generation=5, publish_enabled=True))
        thread_id = _seed_thread(migrated_db, last_active_days_ago=0)
        _seed_message(migrated_db, thread_id=thread_id, created_days_ago=91, seq=1)
        store = FakeStore(generation=5)
        store.conflict = True
        coordinator = SnapshotCoordinator(settings, store=store)
        retention = ConversationRetentionCoordinator(
            settings, snapshot_coordinator=coordinator, interval_seconds=60.0
        )
        await coordinator.start()

        await retention._run_sweep()

        assert store.calls == ["upload:5"]
        assert store.uploads == []
        assert coordinator.publish_enabled is False
        assert coordinator.dirty is False
        assert coordinator.generation == 5
        assert read_boot_state(migrated_db) == BootState(generation=5, publish_enabled=True)

        await retention._run_sweep()
        await coordinator.stop()
        await retention.stop()
        assert store.calls == ["upload:5"]
        assert store.uploads == []

    async def test_zero_deletion_sweep_neither_clears_pending_nor_marks_dirty(
        self, migrated_db: Path
    ) -> None:
        """AC2/AC4: a zero-deletion sweep leaves pending publication untouched."""
        settings = self._bucket_settings(migrated_db, debounce=30.0)
        write_boot_state(migrated_db, BootState(generation=0, publish_enabled=True))
        store = FakeStore(generation=0)
        coordinator = SnapshotCoordinator(settings, store=store)
        retention = ConversationRetentionCoordinator(
            settings, snapshot_coordinator=coordinator, interval_seconds=60.0
        )
        await coordinator.start()
        coordinator.mark_dirty()
        dirty_seq = coordinator._dirty_seq

        await retention._run_sweep()

        assert _row_counts(migrated_db) == (0, 0)
        assert coordinator.dirty is True
        assert coordinator._dirty_seq == dirty_seq
        assert store.calls == []
        await coordinator.stop()
        await retention.stop()
        assert len(store.uploads) == 1
