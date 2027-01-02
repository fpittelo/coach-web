"""Persistence hygiene maintenance commands (#274, parent epic #161).

After migration 0006's in-place RPE encryption, plaintext residue persists in
SQLite free space (deleted pages remain until VACUUM). This module provides
the standalone maintenance commands closing that gap:

- ``vacuum``  — run ``VACUUM`` on the coach database so deleted plaintext
  pages are reclaimed (AC1). VACUUM sidesteps free-space scanning entirely:
  it rebuilds the database file from its live pages, so the residue is gone
  rather than merely hidden.
- ``backup``  — produce an encrypted-at-rest backup artifact of the coach
  database (AC2). The artifact is a Fernet-encrypted envelope around the
  SQLite file bytes; the key comes from ``DATA_ENCRYPTION_KEY`` (the same
  key the app and migration 0006 use — no second key, per KIS), never
  hardcoded, never committed.
- ``restore`` — decrypt a backup artifact into a fresh database file
  (tested round-trip path for AC2).

Design (KIS/YAGNI): Fernet over SQLCipher — ``cryptography`` is already a
direct dependency (MADR-0008 C6, #189) and SQLCipher would swap the whole
database engine. The backup artifact is C2-derived and stays encrypted at
rest (MADR-0008); the plaintext database bytes exist only inside this
process's memory while the envelope is built or opened.

Run via ``python -m coach_web.maintenance <vacuum|backup|restore|
purge-conversations> …`` — see ``docs/admin_guide.md`` for the runbook.
"""

import argparse
import asyncio
import contextlib
import logging
import os
import sqlite3
import sys
import tempfile
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.exc import SQLAlchemyError

from coach_web.config import Settings, get_settings
from coach_web.conversation import PurgeCounts, purge_expired
from coach_web.db import build_db_engine, build_session_factory
from coach_web.debrief import resolve_data_encryption_key
from coach_web.errors import EncryptionUnavailableError
from coach_web.snapshot import (
    SnapshotCoordinator,
    SnapshotError,
    SnapshotStore,
    publish_snapshot_once,
)

logger = logging.getLogger(__name__)

_BACKUP_SUFFIX = ".backup"
"""Suffix appended to the default backup artifact path."""

PURGE_INTERVAL_SECONDS = 24 * 60 * 60
"""In-app conversation retention sweep interval (#548): awaited at startup, then daily."""

STARTUP_DURABILITY_ERROR_MESSAGE = "Service startup aborted: durable retention startup failed"
"""Pinned static message for :class:`StartupDurabilityError` (#571 AC2)."""


class StartupDurabilityError(RuntimeError):
    """Fixed, sanitized initial-startup failure (#571 AC2).

    Raised when snapshot-coordinator startup, the initial retention sweep, or
    a publication required by that sweep fails. The message is the pinned
    static :data:`STARTUP_DURABILITY_ERROR_MESSAGE`; the error carries no raw
    exception text, SQL, path, user data, key, or ciphertext, and is raised
    outside the originating ``except`` block so ``__cause__`` and
    ``__context__`` stay ``None``.
    """

    def __init__(self) -> None:
        super().__init__(STARTUP_DURABILITY_ERROR_MESSAGE)


def _backup_key() -> bytes:
    """Resolve the backup key via the shared key resolver (#301 SEC-296-04).

    Delegates to :func:`coach_web.debrief.resolve_data_encryption_key` — the
    same single key-handling path ``build_debrief_cipher`` uses — so exactly
    one place reads ``DATA_ENCRYPTION_KEY``. A missing key raises
    :class:`~coach_web.errors.EncryptionUnavailableError` naming the env var,
    never its value.
    """
    return resolve_data_encryption_key(get_settings())


def vacuum_database(db_path: str) -> None:
    """Run ``VACUUM`` on the SQLite database at *db_path* (#274 AC1).

    VACUUM rebuilds the database file from its live pages, reclaiming the
    free pages that deleted plaintext rows (e.g. migration 0006's in-place
    rewrite residue) leave behind. Requires a brief exclusive lock — run it
    while the lane is stopped or idle.

    Raises:
        FileNotFoundError: when *db_path* does not exist — a missing database
            is refused, never silently created empty (#301 F-01, same N1
            class AC1 closes for backup/restore).
    """
    if not Path(db_path).is_file():
        raise FileNotFoundError(f"database not found: {db_path} — nothing to vacuum")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("VACUUM")
        conn.commit()
    finally:
        conn.close()


def backup_database(db_path: str, output_path: str, key: bytes) -> None:
    """Write a Fernet-encrypted backup of the database at *db_path* (#274 AC2).

    The SQLite file bytes (WAL folded in by a status-checked
    ``PRAGMA wal_checkpoint(TRUNCATE)``, #301 SEC-296-04) are sealed into a
    single Fernet token written to *output_path* with owner-only ``0600``
    permissions, independent of the process umask (#301 SEC-296-05). The
    plaintext bytes exist only in this process's memory; the artifact is
    encrypted at rest (MADR-0008 — C2-derived material never lands on disk
    in the clear).

    Raises:
        FileNotFoundError: when *db_path* does not exist — a missing database
            is refused, never silently replaced by an empty one (#301 N1).
        sqlite3.Error: when the checkpoint reports busy/failed (a partial
            artifact would silently miss WAL pages) or the file is not a
            database.
    """
    if not key:
        raise ValueError("backup key is empty — refusing to write a plaintext backup")
    db_file = Path(db_path)
    if not db_file.is_file():
        raise FileNotFoundError(f"database not found: {db_path} — nothing to back up")
    # Ensure any WAL content is folded into the main file before reading it,
    # and refuse a busy/failed checkpoint — a silently incomplete artifact
    # would look exactly like a good backup (#301 SEC-296-04).
    conn = sqlite3.connect(db_path)
    try:
        busy, _log, _checkpointed = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy != 0:
            raise sqlite3.OperationalError(
                f"wal_checkpoint(TRUNCATE) did not complete (busy={busy}) — backup would "
                "miss WAL pages; retry while the lane is stopped or idle"
            )
    finally:
        conn.close()
    plaintext = db_file.read_bytes()
    token = Fernet(key).encrypt(plaintext)
    # Create-with-0600 then fchmod: the artifact is owner-only even under a
    # loose umask, with no window at wider permissions (#301 SEC-296-05).
    fd = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(token)


def restore_database(backup_path: str, output_path: str, key: bytes) -> None:
    """Restore a Fernet-encrypted backup artifact into a fresh database file.

    The token is verified+decrypted first (wrong key → ``InvalidToken``),
    then the plaintext bytes are written via a temp file that is renamed
    into place only on success — a failed restore never leaves a
    half-written database behind (fail-closed, mirroring migration 0006).

    Raises:
        FileNotFoundError: when *backup_path* does not exist (#301 N1).
    """
    backup_file = Path(backup_path)
    if not backup_file.is_file():
        raise FileNotFoundError(f"backup artifact not found: {backup_path}")
    token = backup_file.read_bytes()
    plaintext = Fernet(key).decrypt(token)  # raises InvalidToken on a wrong key
    tmp_fd, tmp_name = tempfile.mkstemp(dir=str(Path(output_path).parent), suffix=_BACKUP_SUFFIX)
    try:
        with os.fdopen(tmp_fd, "wb") as handle:
            handle.write(plaintext)
        os.replace(tmp_name, output_path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


async def sweep_expired_conversations(
    db_path: str,
    *,
    settings: Settings | None = None,
    store: SnapshotStore | None = None,
    publish_snapshot: Callable[[], Awaitable[object]] | None = None,
) -> PurgeCounts:
    """Shared MADR-0025 C6 conversation retention sweep (#348, #548).

    The ONE purge core consumed by both the maintenance CLI wrapper
    (:func:`purge_conversations`) and the lifespan retention task
    (:class:`ConversationRetentionCoordinator`). Deletes raw messages past
    the message window and inactive threads past the thread window (both
    windows from Settings, defaults 90 d / 365 d) and returns the deleted
    counts — COUNTS ONLY, never content (C3: the sweep is a pure DELETE, it
    never reads ``content_encrypted`` or ``summary_encrypted``, so no key is
    needed and no plaintext path exists). The sweep is idempotent.

    **Durable store (MADR-0032 C5, #417):** when the snapshot bucket is
    configured AND the sweep deleted rows, the compacted encrypted snapshot
    is republished immediately (``VACUUM INTO`` reclaims the free pages the
    deletes left behind), so purged content cannot survive in the live GCS
    object. A publication failure propagates — the sweep fails closed rather
    than reporting a purge that is not durable. ``publish_snapshot`` lets the
    in-app task route the republish through the live
    :class:`~coach_web.snapshot.SnapshotCoordinator` (preserving its tracked
    generation); absent, :func:`publish_snapshot_once` is used (CLI path).

    **Live-DB only (C6):** previously-taken encrypted backups retain the
    ciphertext of purged/expired content until they age out of backup
    rotation (MADR-0008 B11 boundary) — stated in the subcommand ``--help``
    and in the printed line.

    Raises:
        FileNotFoundError: when *db_path* does not exist — a missing
            database is refused, never silently created empty (#301 F-01).
    """
    if not Path(db_path).is_file():
        raise FileNotFoundError(f"database not found: {db_path} — nothing to purge")
    resolved = settings or get_settings()
    engine = build_db_engine(db_path)
    try:
        factory = build_session_factory(engine)
        async with factory() as session:
            counts = await purge_expired(
                session,
                now=datetime.now(UTC),
                message_retention_days=resolved.CONVERSATION_MESSAGE_RETENTION_DAYS,
                thread_retention_days=resolved.CONVERSATION_THREAD_RETENTION_DAYS,
            )
    finally:
        await engine.dispose()
    if (counts.messages_deleted or counts.threads_deleted) and resolved.COACH_SNAPSHOT_BUCKET:
        # C5: opportunistically republish the compacted snapshot right away —
        # the deletes must not outlive the sweep in the live durable object.
        if publish_snapshot is not None:
            await publish_snapshot()
        else:
            await publish_snapshot_once(resolved, store=store)
    return counts


def purge_conversations(
    db_path: str,
    *,
    settings: Settings | None = None,
    store: SnapshotStore | None = None,
) -> PurgeCounts:
    """CLI wrapper around :func:`sweep_expired_conversations` (#348, #548)."""
    return asyncio.run(sweep_expired_conversations(db_path, settings=settings, store=store))


class ConversationRetentionCoordinator:
    """In-app daily conversation retention sweep (MADR-0025 C6, #548).

    Started by the app lifespan: the initial
    :func:`sweep_expired_conversations` attempt is awaited **strictly** before
    readiness and before the periodic task is created (#571 AC1/AC2). Any
    initial sweep/republish failure is logged as the exception class name only
    and aborts startup with the fixed sanitized :class:`StartupDurabilityError`
    — no periodic task is created and no dirty/background retry is registered.
    After a successful initial attempt the task runs every
    :data:`PURGE_INTERVAL_SECONDS` (24 h); periodic failures stay
    class-name-only and nonfatal so the next interval still runs. ``stop()``
    cancels and awaits the task cleanly on shutdown.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        store: SnapshotStore | None = None,
        snapshot_coordinator: SnapshotCoordinator | None = None,
        interval_seconds: float = PURGE_INTERVAL_SECONDS,
    ) -> None:
        self._settings = settings
        self._store = store
        self._snapshot_coordinator = snapshot_coordinator
        self._interval_seconds = interval_seconds
        self._task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        """Whether the background retention task is currently scheduled."""
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        """Run the strict initial sweep, then start the periodic loop once."""
        if self._task is not None and not self._task.done():
            return
        counts = await self._run_initial_sweep()
        self._log_sweep_counts(counts)
        self._task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        """Cancel the background task and await its termination."""
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self._interval_seconds)
            await self._run_sweep()

    async def _sweep_once(self, *, periodic: bool = False) -> PurgeCounts:
        """Run one retention sweep (including any required republication).

        Only the post-startup periodic path registers coordinator dirty state
        before the immediate publication attempt (#572); the strict initial
        path (#571) never schedules background retry.
        """
        publisher: Callable[[], Awaitable[object]] | None = None
        if self._snapshot_coordinator is not None:
            publisher = self._publish_periodic if periodic else self._publish_initial
        return await sweep_expired_conversations(
            self._settings.COACH_DB_PATH,
            settings=self._settings,
            store=self._store,
            publish_snapshot=publisher,
        )

    async def _run_initial_sweep(self) -> PurgeCounts:
        """Run the strict initial sweep; any failure becomes the fixed error (#571)."""
        try:
            return await self._sweep_once()
        except Exception as exc:  # noqa: BLE001 - strict startup boundary
            failure_name = type(exc).__name__
        # Raised OUTSIDE the except block so __context__ stays None (#571 AC2).
        logger.error("event=retention_startup_failed error=%s", failure_name)
        raise StartupDurabilityError()

    def _log_sweep_counts(self, counts: PurgeCounts) -> None:
        """Log the counts-only purge line when the sweep deleted rows."""
        if counts.messages_deleted or counts.threads_deleted:
            logger.info(
                "Conversation retention sweep purged %d message(s) and %d thread(s)",
                counts.messages_deleted,
                counts.threads_deleted,
            )

    async def _run_sweep(self) -> None:
        """Periodic sweep: class-name-only failure, never fatal (#571 AC4)."""
        try:
            counts = await self._sweep_once(periodic=True)
        except Exception as exc:  # noqa: BLE001 - fail-safe boundary, never crash the app
            # #371: exception CLASS NAME only — never message, SQL or content.
            logger.warning("Conversation retention sweep failed (%s)", type(exc).__name__)
            return
        self._log_sweep_counts(counts)

    async def _publish_initial(self) -> None:
        """Publish a required initial sweep republish without dirty registration."""
        await self._publish_via_coordinator(register_dirty=False)

    async def _publish_periodic(self) -> None:
        """Register pending publication before the periodic immediate attempt (#572)."""
        await self._publish_via_coordinator(register_dirty=True)

    async def _publish_via_coordinator(self, *, register_dirty: bool) -> None:
        coordinator = self._snapshot_coordinator
        if coordinator is None:
            await publish_snapshot_once(self._settings, store=self._store)
            return
        if register_dirty:
            coordinator.mark_dirty()
        if not await coordinator.publish_now():
            raise SnapshotError("snapshot publication failed")


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: ``python -m coach_web.maintenance <verb> …``."""
    parser = argparse.ArgumentParser(
        prog="python -m coach_web.maintenance",
        description=(
            "Coach Web persistence hygiene (#274): vacuum, encrypted backup, "
            "restore, conversation retention purge (#348)."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("vacuum", help="Reclaim free pages (deleted plaintext residue) via VACUUM.")

    backup = sub.add_parser("backup", help="Write a Fernet-encrypted backup artifact.")
    backup.add_argument(
        "--output",
        default="",
        help="Backup artifact path (default: <COACH_DB_PATH>.backup).",
    )

    restore = sub.add_parser("restore", help="Restore a backup artifact into a fresh database.")
    restore.add_argument("backup", help="Path to the encrypted backup artifact.")
    restore.add_argument(
        "--output",
        default="",
        help="Restored database path (default: <COACH_DB_PATH>.restored).",
    )

    sub.add_parser(
        "purge-conversations",
        help=(
            "Purge expired conversation memory (MADR-0025 C6, #348) — "
            "live-DB only; prints counts, never content."
        ),
        description=(
            "Purge expired conversation memory (MADR-0025 C6, #348): raw messages "
            "past the message retention window and inactive threads (archived or "
            "active-stale) past the thread retention window — windows come from "
            "Settings, defaults 90 d / 365 d. Idempotent; prints counts, never "
            "content (C3). LIVE-DB ONLY: previously-taken encrypted backups retain "
            "the ciphertext of purged content until they age out of backup "
            "rotation (MADR-0008 B11 boundary)."
        ),
    )

    args = parser.parse_args(argv)
    db_path = get_settings().COACH_DB_PATH
    try:
        if args.command == "vacuum":
            vacuum_database(db_path)
        elif args.command == "backup":
            output = args.output or f"{db_path}{_BACKUP_SUFFIX}"
            backup_database(db_path, output, _backup_key())
            print(f"Encrypted backup written to {output}")
        elif args.command == "restore":
            output = args.output or f"{db_path}.restored"
            restore_database(args.backup, output, _backup_key())
            print(f"Database restored to {output}")
        elif args.command == "purge-conversations":
            counts = purge_conversations(db_path)
            print(
                f"Purged {counts.messages_deleted} message(s) and "
                f"{counts.threads_deleted} thread(s) — live-DB only; encrypted "
                "backups retain purged ciphertext until backup rotation (MADR-0025 C6)."
            )
    except (
        ValueError,
        InvalidToken,
        OSError,
        sqlite3.Error,
        EncryptionUnavailableError,
        SnapshotError,
    ) as exc:
        # Clean single-line failure — no traceback, no key material (nLPD;
        # redaction pinned by tests/test_maintenance.py, #301 SEC-296-06).
        print(f"maintenance failed: {exc}", file=sys.stderr)
        return 1
    except SQLAlchemyError as exc:
        # The purge sweep is the first main() path through SQLAlchemy (#376):
        # an unmigrated/foreign DB raises OperationalError. Statement errors
        # render multi-line ("[SQL: …]" / "[parameters: …]" detail) — flatten
        # to the pinned single-line failure shape (test:
        # TestCliSqlAlchemyErrorHandling). No content/key can appear: the only
        # bind params on this path are the cutoff timestamps.
        print(f"maintenance failed: {' '.join(str(exc).splitlines())}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
