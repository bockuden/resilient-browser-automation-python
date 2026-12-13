"""Persistence tests against real temporary SQLite databases."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from decimal import Decimal
from pathlib import Path

import pytest

from resilient_browser_automation import (
    CatalogRecord,
    JobSpec,
    StorageError,
    TargetConfig,
)
from resilient_browser_automation.storage import JobState, SQLiteStore, StoredJob


def _job() -> JobSpec:
    return JobSpec(
        job_id="job-001",
        target=TargetConfig(name="catalog", base_url="https://catalog.example"),
        target_url="https://catalog.example/items?category=books",
        page_limit=5,
    )


def _record(item_id: str, name: str | None = None) -> CatalogRecord:
    return CatalogRecord(
        item_id=item_id,
        name=name or f"Name for {item_id}",
        price=Decimal("19.95"),
        source_url="https://catalog.example/items?category=books",
    )


async def _store(path: Path) -> SQLiteStore:
    store = SQLiteStore(path)
    await store.initialize()
    await store.create_job(_job())
    return store


def test_failed_page_transaction_commits_neither_rows_nor_checkpoint(tmp_path: Path) -> None:
    async def run() -> None:
        database = tmp_path / "worker.sqlite3"
        store = await _store(database)
        with sqlite3.connect(database) as connection:
            connection.execute(
                """CREATE TRIGGER reject_test_record BEFORE INSERT ON catalog_records
                   WHEN NEW.item_id = 'item-002'
                   BEGIN SELECT RAISE(ABORT, 'injected write failure'); END"""
            )

        with pytest.raises(StorageError, match="could not commit page"):
            await store.save_page("job-001", 1, (_record("item-001"), _record("item-002")))

        assert await store.get_records("job-001") == ()
        assert await store.get_checkpoint("job-001") == 0
        job = await store.get_job("job-001")
        assert job is not None and job.state is JobState.PENDING

    asyncio.run(run())


def test_cancelled_page_save_waits_for_atomic_commit_before_propagating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        store = await _store(tmp_path / "cancelled-save.sqlite3")
        entered = threading.Event()
        release = threading.Event()
        save_page = store._save_page

        def delayed_save(job_id: str, page_number: int, records: tuple[CatalogRecord, ...]) -> None:
            entered.set()
            if not release.wait(timeout=2):
                raise TimeoutError("test did not release the storage operation")
            save_page(job_id, page_number, records)

        monkeypatch.setattr(store, "_save_page", delayed_save)
        save = asyncio.create_task(store.save_page("job-001", 1, (_record("item-001"),)))
        assert await asyncio.to_thread(entered.wait, 2)
        save.cancel()
        await asyncio.sleep(0.02)
        assert not save.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await save

        assert await store.get_checkpoint("job-001") == 1
        assert await store.get_records("job-001") == (_record("item-001"),)

    asyncio.run(run())


def test_cancelled_job_remains_resumable_from_its_last_committed_page(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        store = await _store(tmp_path / "resume-cancelled.sqlite3")
        await store.save_page("job-001", 1, (_record("item-001"),))
        await store.set_job_state("job-001", JobState.CANCELLED)

        await store.update_page_limit("job-001", 6)
        await store.set_job_state("job-001", JobState.RUNNING)

        job = await store.get_job("job-001")
        assert job is not None and job.state is JobState.RUNNING
        assert job.checkpoint_page == 1
        assert await store.get_records("job-001") == (_record("item-001"),)

    asyncio.run(run())


def test_replaying_a_page_does_not_duplicate_persisted_items(tmp_path: Path) -> None:
    async def run() -> None:
        store = await _store(tmp_path / "worker.sqlite3")
        records = (_record("item-001"), _record("item-002"))

        await store.save_page("job-001", 1, records)
        await store.save_page("job-001", 1, records)

        stored_records = await store.get_records("job-001")
        assert stored_records == records
        assert await store.get_checkpoint("job-001") == 1

    asyncio.run(run())


def test_conflicting_item_values_use_last_successful_write(tmp_path: Path) -> None:
    async def run() -> None:
        store = await _store(tmp_path / "worker.sqlite3")
        original = _record("item-001", "Original name")
        revised = CatalogRecord(
            item_id="item-001",
            name="Revised name",
            price=Decimal("21.40"),
            source_url="https://catalog.example/items?page=2",
        )

        await store.save_page("job-001", 1, (original,))
        await store.save_page("job-001", 2, (revised,))

        assert await store.get_records("job-001") == (revised,)
        assert await store.get_checkpoint("job-001") == 2

    asyncio.run(run())


def test_real_database_persists_job_metadata_and_schema_version(tmp_path: Path) -> None:
    async def run() -> None:
        database = tmp_path / "worker.sqlite3"
        store = await _store(database)
        await store.set_job_state("job-001", JobState.RUNNING)
        await store.save_page("job-001", 3, (_record("item-003"),))

        assert await store.get_job("job-001") == StoredJob(
            job_id="job-001",
            target_name="catalog",
            target_url="https://catalog.example/items?category=books",
            page_limit=5,
            state=JobState.RUNNING,
            checkpoint_page=3,
        )
        assert await store.get_records("job-001") == (_record("item-003"),)

        with sqlite3.connect(database) as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
            assert connection.execute(
                "SELECT price, source_url FROM catalog_records WHERE job_id = ? AND item_id = ?",
                ("job-001", "item-003"),
            ).fetchone() == (
                "19.95",
                "https://catalog.example/items?category=books",
            )

    asyncio.run(run())


def test_schema_v1_migration_marks_selector_identity_as_unknown(tmp_path: Path) -> None:
    database = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(
            """
            CREATE TABLE jobs (
                job_id TEXT PRIMARY KEY,
                target_name TEXT NOT NULL,
                target_url TEXT NOT NULL,
                page_limit INTEGER NOT NULL,
                state TEXT NOT NULL,
                checkpoint_page INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE catalog_records (
                job_id TEXT NOT NULL REFERENCES jobs(job_id),
                item_id TEXT NOT NULL,
                name TEXT NOT NULL,
                price TEXT NOT NULL,
                source_url TEXT NOT NULL,
                PRIMARY KEY (job_id, item_id)
            );
            INSERT INTO jobs VALUES (
                'legacy-job', 'catalog', 'https://catalog.example/items', 5,
                'failed', 1, 'created', 'updated'
            );
            PRAGMA user_version = 1;
            """
        )

    async def run() -> None:
        store = SQLiteStore(database)
        await store.initialize()
        job = await store.get_job("legacy-job")
        assert job is not None
        assert job.selector_identity == ""
        with sqlite3.connect(database) as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 2

    asyncio.run(run())


def test_duplicate_active_job_claim_is_rejected_and_can_be_released(tmp_path: Path) -> None:
    async def run() -> None:
        database = tmp_path / "worker.sqlite3"
        first = SQLiteStore(database)
        second = SQLiteStore(database)

        await first.claim_active_job("same-job")
        with pytest.raises(StorageError, match="already active in this process"):
            await second.claim_active_job("same-job")

        await first.release_active_job("same-job")
        await second.claim_active_job("same-job")
        await second.release_active_job("same-job")

    asyncio.run(run())


def test_database_ownership_is_released_after_last_same_process_lease(tmp_path: Path) -> None:
    async def run() -> None:
        database = tmp_path / "worker.sqlite3"
        first = SQLiteStore(database)
        second = SQLiteStore(database)
        await first.acquire_database_ownership()
        await second.acquire_database_ownership()

        await first.release_database_ownership()
        await second.acquire_database_ownership()
        await second.release_database_ownership()
        await second.release_database_ownership()

    asyncio.run(run())


def test_waiting_for_sqlite_lock_does_not_block_the_event_loop(tmp_path: Path) -> None:
    async def run() -> None:
        database = tmp_path / "worker.sqlite3"
        store = await _store(database)
        lock_acquired = threading.Event()
        release_lock = threading.Event()

        def hold_write_lock() -> None:
            with sqlite3.connect(database) as connection:
                connection.execute("BEGIN EXCLUSIVE")
                lock_acquired.set()
                release_lock.wait(timeout=2)
                connection.rollback()

        lock_thread = threading.Thread(target=hold_write_lock)
        lock_thread.start()
        try:
            assert lock_acquired.wait(timeout=1)
            pending_write = asyncio.create_task(
                store.save_page("job-001", 1, (_record("item-001"),))
            )
            await asyncio.wait_for(asyncio.sleep(0.05), timeout=0.5)
            assert not pending_write.done()
        finally:
            release_lock.set()
            lock_thread.join(timeout=1)

        await pending_write
        assert await store.get_checkpoint("job-001") == 1

    asyncio.run(run())
