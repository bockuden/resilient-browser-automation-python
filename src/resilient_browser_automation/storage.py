"""Asynchronous SQLite persistence for jobs, catalog pages, and checkpoints."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, BinaryIO, Callable, TypeVar

from resilient_browser_automation.catalog import CatalogRecord
from resilient_browser_automation.config import JobSpec
from resilient_browser_automation.errors import StorageError

_SCHEMA_VERSION = 2
_ACTIVE_JOB_GUARD = threading.Lock()
_ACTIVE_JOBS: set[tuple[Path, str]] = set()
_SCHEMA_INITIALIZATION_GUARD = threading.Lock()
_DATABASE_OWNERSHIP_GUARD = threading.Lock()
_DATABASE_OWNERS: dict[Path, tuple[BinaryIO, int]] = {}
_T = TypeVar("_T")


async def _run_in_thread(
    function: Callable[..., _T],
    *args: Any,
    on_cancel_success: Callable[[], None] | None = None,
) -> _T:
    """Finish an atomic blocking operation before propagating cancellation."""

    operation = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(operation)
    except asyncio.CancelledError as cancellation:
        try:
            await asyncio.shield(operation)
        except Exception as error:
            cancellation.add_note(
                f"The interrupted storage operation also failed ({type(error).__name__})."
            )
        else:
            if on_cancel_success is not None:
                try:
                    on_cancel_success()
                except Exception as error:
                    cancellation.add_note(
                        f"Cancellation cleanup also failed ({type(error).__name__})."
                    )
        raise cancellation


class JobState(StrEnum):
    """Persisted state of a collection job."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    INCOMPLETE = "incomplete"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class StoredJob:
    """Job metadata and the last fully committed page."""

    job_id: str
    target_name: str
    target_url: str
    page_limit: int
    state: JobState
    checkpoint_page: int
    selector_identity: str = ""


class SQLiteStore:
    """Persist job progress using short SQLite transactions outside the event loop.

    A catalog item's stable key is ``(job_id, item_id)``. Replaying a page is
    idempotent; if a later successful write contains changed values, that write
    replaces the existing values (last successful write wins).
    """

    def __init__(self, path: str | Path, *, timeout_seconds: float = 5.0) -> None:
        if isinstance(timeout_seconds, bool) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._path = Path(path)
        self._ownership_key = self._path.resolve(strict=False)
        self._timeout_seconds = timeout_seconds

    async def initialize(self) -> None:
        """Create the versioned schema, without blocking browser event-loop work."""

        await _run_in_thread(self._initialize)

    async def create_job(self, job: JobSpec, *, selector_identity: str = "") -> None:
        """Insert an initial pending job with its extraction-selector identity."""

        await _run_in_thread(self._create_job, job, selector_identity)

    async def claim_active_job(self, job_id: str) -> None:
        """Reject a second active delivery of this job in this process."""

        # This only takes a short in-process lock, so keep cancellation atomic
        # with respect to the claim instead of detaching it to a thread.
        self._claim_active_job(job_id)

    async def release_active_job(self, job_id: str) -> None:
        """Release this process's active-delivery claim."""

        self._release_active_job(job_id)

    async def acquire_database_ownership(self) -> None:
        """Acquire an OS lock that excludes workers in other processes."""

        await _run_in_thread(
            self._acquire_database_ownership,
            on_cancel_success=self._release_database_ownership,
        )

    async def release_database_ownership(self) -> None:
        """Release this process's database ownership handle."""

        await _run_in_thread(self._release_database_ownership)

    async def set_job_state(self, job_id: str, state: JobState) -> None:
        """Update a job's observable lifecycle state."""

        await _run_in_thread(self._set_job_state, job_id, state)

    async def update_page_limit(self, job_id: str, page_limit: int) -> None:
        """Raise a job's page limit before continuing its checkpoint."""

        if isinstance(page_limit, bool) or not isinstance(page_limit, int) or page_limit <= 0:
            raise ValueError("page_limit must be a positive integer")
        await _run_in_thread(self._update_page_limit, job_id, page_limit)

    async def save_page(
        self, job_id: str, page_number: int, records: tuple[CatalogRecord, ...]
    ) -> None:
        """Commit page records and advance the checkpoint in one transaction."""

        if isinstance(page_number, bool) or not isinstance(page_number, int) or page_number <= 0:
            raise ValueError("page_number must be a positive integer")
        await _run_in_thread(self._save_page, job_id, page_number, records)

    async def get_checkpoint(self, job_id: str) -> int:
        """Return the last committed page, or zero for a job without progress."""

        return await _run_in_thread(self._get_checkpoint, job_id)

    async def get_job(self, job_id: str) -> StoredJob | None:
        """Return persisted job metadata, if it exists."""

        return await _run_in_thread(self._get_job, job_id)

    async def get_records(self, job_id: str) -> tuple[CatalogRecord, ...]:
        """Load all persisted catalog records in stable item-ID order."""

        return await _run_in_thread(self._get_records, job_id)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path, timeout=self._timeout_seconds)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _initialize(self) -> None:
        # Serialize schema inspection/migration across same-process workers.
        # Otherwise two first jobs can both observe version 0 before either
        # creates the tables, and the second then attempts duplicate DDL.
        with _SCHEMA_INITIALIZATION_GUARD:
            self._initialize_schema()

    def _initialize_schema(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as connection:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version > _SCHEMA_VERSION:
                    raise StorageError(
                        f"database schema version {version} is newer than supported version "
                        f"{_SCHEMA_VERSION}"
                    )
                if version == 0:
                    connection.executescript(
                        """
                        BEGIN IMMEDIATE;
                        CREATE TABLE jobs (
                            job_id TEXT PRIMARY KEY,
                            target_name TEXT NOT NULL,
                            target_url TEXT NOT NULL,
                            page_limit INTEGER NOT NULL CHECK (page_limit > 0),
                            state TEXT NOT NULL CHECK (state IN (
                                'pending', 'running', 'completed', 'failed',
                                'incomplete', 'cancelled'
                            )),
                            selector_identity TEXT NOT NULL DEFAULT '',
                            checkpoint_page INTEGER NOT NULL DEFAULT 0
                                CHECK (checkpoint_page >= 0),
                            created_at TEXT NOT NULL,
                            updated_at TEXT NOT NULL
                        );
                        CREATE TABLE catalog_records (
                            job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
                            item_id TEXT NOT NULL,
                            name TEXT NOT NULL,
                            price TEXT NOT NULL,
                            source_url TEXT NOT NULL,
                            PRIMARY KEY (job_id, item_id)
                        );
                        PRAGMA user_version = 2;
                        COMMIT;
                        """
                    )
                elif version == 1:
                    connection.execute("BEGIN IMMEDIATE")
                    connection.execute(
                        "ALTER TABLE jobs ADD COLUMN selector_identity TEXT NOT NULL DEFAULT ''"
                    )
                    connection.execute("PRAGMA user_version = 2")
                    connection.commit()
        except StorageError:
            raise
        except sqlite3.Error as error:
            raise StorageError("could not initialize SQLite schema") from error

    def _create_job(self, job: JobSpec, selector_identity: str) -> None:
        now = _utc_now()
        try:
            with self._connect() as connection:
                connection.execute(
                    """INSERT INTO jobs (
                        job_id, target_name, target_url, page_limit, state, selector_identity,
                        checkpoint_page, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)""",
                    (
                        job.job_id,
                        job.target.name,
                        job.target_url,
                        job.page_limit,
                        JobState.PENDING.value,
                        selector_identity,
                        now,
                        now,
                    ),
                )
        except sqlite3.Error as error:
            raise StorageError(f"could not create job {job.job_id!r}") from error

    def _set_job_state(self, job_id: str, state: JobState) -> None:
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    "UPDATE jobs SET state = ?, updated_at = ? WHERE job_id = ?",
                    (state.value, _utc_now(), job_id),
                )
                if cursor.rowcount != 1:
                    raise StorageError(f"job {job_id!r} does not exist")
        except sqlite3.Error as error:
            raise StorageError(f"could not update job {job_id!r}") from error

    def _claim_active_job(self, job_id: str) -> None:
        key = (self._ownership_key, job_id)
        with _ACTIVE_JOB_GUARD:
            if key in _ACTIVE_JOBS:
                raise StorageError(
                    f"job {job_id!r} is already active in this process; "
                    "wait for it to finish before redelivering it"
                )
            _ACTIVE_JOBS.add(key)

    def _release_active_job(self, job_id: str) -> None:
        key = (self._ownership_key, job_id)
        with _ACTIVE_JOB_GUARD:
            _ACTIVE_JOBS.discard(key)

    def _acquire_database_ownership(self) -> None:
        with _DATABASE_OWNERSHIP_GUARD:
            current = _DATABASE_OWNERS.get(self._ownership_key)
            if current is not None:
                _DATABASE_OWNERS[self._ownership_key] = (current[0], current[1] + 1)
                return

            lock_path = Path(f"{self._ownership_key}.owner.lock")
            handle: BinaryIO | None = None
            try:
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                handle = lock_path.open("a+b")
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    getattr(msvcrt, "locking")(handle.fileno(), getattr(msvcrt, "LK_NBLCK"), 1)
                else:
                    import fcntl

                    flock = getattr(fcntl, "flock")
                    lock_exclusive = getattr(fcntl, "LOCK_EX")
                    lock_nonblocking = getattr(fcntl, "LOCK_NB")
                    flock(handle.fileno(), lock_exclusive | lock_nonblocking)
            except OSError as error:
                if handle is not None:
                    handle.close()
                    message = (
                        f"database {self._path} is already owned by another worker process; "
                        "wait for that worker to exit before opening this database"
                    )
                else:
                    message = f"cannot create database ownership lock {lock_path}: {error}"
                raise StorageError(message) from error
            _DATABASE_OWNERS[self._ownership_key] = (handle, 1)

    def _release_database_ownership(self) -> None:
        with _DATABASE_OWNERSHIP_GUARD:
            current = _DATABASE_OWNERS.get(self._ownership_key)
            if current is None:
                return
            handle, references = current
            if references > 1:
                _DATABASE_OWNERS[self._ownership_key] = (handle, references - 1)
                return
            del _DATABASE_OWNERS[self._ownership_key]
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    getattr(msvcrt, "locking")(handle.fileno(), getattr(msvcrt, "LK_UNLCK"), 1)
                else:
                    import fcntl

                    getattr(fcntl, "flock")(handle.fileno(), getattr(fcntl, "LOCK_UN"))
            finally:
                handle.close()

    def _update_page_limit(self, job_id: str, page_limit: int) -> None:
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    "UPDATE jobs SET page_limit = ?, updated_at = ? "
                    "WHERE job_id = ? AND state != ? AND checkpoint_page <= ?",
                    (page_limit, _utc_now(), job_id, JobState.COMPLETED.value, page_limit),
                )
                if cursor.rowcount != 1:
                    raise StorageError(
                        f"cannot update page limit for job {job_id!r}; "
                        "job is missing, complete, or checkpoint exceeds the requested limit"
                    )
        except sqlite3.Error as error:
            raise StorageError(f"could not update page limit for job {job_id!r}") from error

    def _save_page(self, job_id: str, page_number: int, records: tuple[CatalogRecord, ...]) -> None:
        try:
            connection = self._connect()
        except sqlite3.Error as error:
            raise StorageError(f"could not open database for job {job_id!r}") from error
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "UPDATE jobs SET checkpoint_page = max(checkpoint_page, ?), updated_at = ? "
                "WHERE job_id = ?",
                (page_number, _utc_now(), job_id),
            )
            if cursor.rowcount != 1:
                raise StorageError(f"job {job_id!r} does not exist")
            for record in records:
                connection.execute(
                    """INSERT INTO catalog_records (
                        job_id, item_id, name, price, source_url
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT (job_id, item_id) DO UPDATE SET
                        name = excluded.name,
                        price = excluded.price,
                        source_url = excluded.source_url""",
                    (
                        job_id,
                        record.item_id,
                        record.name,
                        str(record.price),
                        record.source_url,
                    ),
                )
            connection.commit()
        except StorageError:
            connection.rollback()
            raise
        except sqlite3.Error as error:
            connection.rollback()
            raise StorageError(f"could not commit page {page_number} for job {job_id!r}") from error
        finally:
            connection.close()

    def _get_checkpoint(self, job_id: str) -> int:
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT checkpoint_page FROM jobs WHERE job_id = ?", (job_id,)
                ).fetchone()
                if row is None:
                    raise StorageError(f"job {job_id!r} does not exist")
                return int(row[0])
        except sqlite3.Error as error:
            raise StorageError(f"could not read checkpoint for job {job_id!r}") from error

    def _get_job(self, job_id: str) -> StoredJob | None:
        try:
            with self._connect() as connection:
                row = connection.execute(
                    """SELECT job_id, target_name, target_url, page_limit, state,
                              checkpoint_page, selector_identity
                       FROM jobs WHERE job_id = ?""",
                    (job_id,),
                ).fetchone()
                if row is None:
                    return None
                return StoredJob(
                    job_id=row["job_id"],
                    target_name=row["target_name"],
                    target_url=row["target_url"],
                    page_limit=row["page_limit"],
                    state=JobState(row["state"]),
                    checkpoint_page=row["checkpoint_page"],
                    selector_identity=row["selector_identity"],
                )
        except (sqlite3.Error, ValueError) as error:
            raise StorageError(f"could not read job {job_id!r}") from error

    def _get_records(self, job_id: str) -> tuple[CatalogRecord, ...]:
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    """SELECT item_id, name, price, source_url
                       FROM catalog_records WHERE job_id = ? ORDER BY item_id""",
                    (job_id,),
                ).fetchall()
                return tuple(
                    CatalogRecord(
                        item_id=row["item_id"],
                        name=row["name"],
                        price=_decimal_from_storage(row["price"]),
                        source_url=row["source_url"],
                    )
                    for row in rows
                )
        except sqlite3.Error as error:
            raise StorageError(f"could not read records for job {job_id!r}") from error


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _decimal_from_storage(value: str) -> Decimal:
    return Decimal(value)
