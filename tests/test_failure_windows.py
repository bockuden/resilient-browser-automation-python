"""Failure injection against real SQLite transactions and worker lifecycle."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from decimal import Decimal
from pathlib import Path

import pytest

from resilient_browser_automation import CatalogRecord, JobSpec, StorageError, TargetConfig
from resilient_browser_automation.storage import JobState, SQLiteStore


def _record(number: int) -> CatalogRecord:
    return CatalogRecord(
        item_id=f"item-{number}",
        name=f"Item {number}",
        price=Decimal("1.25"),
        source_url="https://catalog.example/items",
    )


async def _running_store(path: Path, *, timeout: float = 1) -> SQLiteStore:
    store = SQLiteStore(path, timeout_seconds=timeout)
    await store.initialize()
    await store.create_job(
        JobSpec(
            job_id="failure-window",
            target=TargetConfig(name="catalog", base_url="https://catalog.example"),
            target_url="https://catalog.example/items",
            page_limit=3,
        )
    )
    await store.set_job_state("failure-window", JobState.RUNNING)
    await store.save_page("failure-window", 1, (_record(1),))
    return store


async def _assert_state(
    store: SQLiteStore, state: JobState, checkpoint: int, numbers: tuple[int, ...]
) -> None:
    job = await store.get_job("failure-window")
    assert job is not None
    assert job.state is state
    assert job.checkpoint_page == checkpoint
    assert await store.get_records("failure-window") == tuple(_record(n) for n in numbers)


@pytest.mark.parametrize("window", ["before_checkpoint", "during_records"])
def test_page_failure_rolls_back_checkpoint_and_all_records(tmp_path: Path, window: str) -> None:
    async def run() -> None:
        database = tmp_path / "rollback.sqlite3"
        store = await _running_store(database)
        with sqlite3.connect(database) as connection:
            if window == "before_checkpoint":
                connection.execute(
                    """CREATE TRIGGER fail_page BEFORE UPDATE OF checkpoint_page ON jobs
                       WHEN NEW.checkpoint_page = 2
                       BEGIN SELECT RAISE(ABORT, 'checkpoint failure'); END"""
                )
            else:
                connection.execute(
                    """CREATE TRIGGER fail_page BEFORE INSERT ON catalog_records
                       WHEN NEW.item_id = 'item-3'
                       BEGIN SELECT RAISE(ABORT, 'record write failure'); END"""
                )
        with pytest.raises(StorageError, match="could not commit page 2") as raised:
            await store.save_page("failure-window", 2, (_record(2), _record(3)))
        assert isinstance(raised.value.__cause__, sqlite3.IntegrityError)
        await _assert_state(SQLiteStore(database), JobState.RUNNING, 1, (1,))

    asyncio.run(run())


def test_committed_page_survives_failure_before_finalization(tmp_path: Path) -> None:
    async def run() -> None:
        database = tmp_path / "finalization.sqlite3"
        store = await _running_store(database)
        await store.save_page("failure-window", 2, (_record(2),))
        with sqlite3.connect(database) as connection:
            connection.execute(
                """CREATE TRIGGER fail_finalization BEFORE UPDATE OF state ON jobs
                   WHEN NEW.state = 'completed'
                   BEGIN SELECT RAISE(ABORT, 'finalization failure'); END"""
            )
        with pytest.raises(StorageError, match="could not update job"):
            await store.set_job_state("failure-window", JobState.COMPLETED)
        await _assert_state(SQLiteStore(database), JobState.RUNNING, 2, (1, 2))
        await store.set_job_state("failure-window", JobState.FAILED)
        await _assert_state(store, JobState.FAILED, 2, (1, 2))

    asyncio.run(run())


def test_cancellation_inside_transaction_waits_for_atomic_commit(tmp_path: Path) -> None:
    entered = threading.Event()
    release = threading.Event()

    class GatedStore(SQLiteStore):
        def _connect(self) -> sqlite3.Connection:
            connection = super()._connect()

            def gate() -> int:
                entered.set()
                if not release.wait(timeout=3):
                    raise TimeoutError("transaction gate was not released")
                return 0

            connection.create_function("transaction_gate", 0, gate)
            return connection

    async def run() -> None:
        database = tmp_path / "cancel-commit.sqlite3"
        await _running_store(database)
        store = GatedStore(database)
        with sqlite3.connect(database) as connection:
            connection.execute(
                """CREATE TRIGGER pause_insert BEFORE INSERT ON catalog_records
                   WHEN NEW.item_id = 'item-2'
                   BEGIN SELECT transaction_gate(); END"""
            )
        task = asyncio.create_task(store.save_page("failure-window", 2, (_record(2),)))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
            await asyncio.sleep(0.02)
            assert not task.done()
            # A separate reader sees only the previous committed transaction.
            await _assert_state(SQLiteStore(database), JobState.RUNNING, 1, (1,))
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3)
        await _assert_state(SQLiteStore(database), JobState.RUNNING, 2, (1, 2))

    asyncio.run(run())


def test_lock_contention_fails_within_sqlite_timeout_without_advancing(tmp_path: Path) -> None:
    async def run() -> None:
        database = tmp_path / "locked.sqlite3"
        store = await _running_store(database, timeout=0.1)
        connection = sqlite3.connect(database)
        try:
            connection.execute("BEGIN IMMEDIATE")
            with pytest.raises(StorageError, match="could not commit page 2") as raised:
                await asyncio.wait_for(
                    store.save_page("failure-window", 2, (_record(2),)), timeout=2
                )
            assert isinstance(raised.value.__cause__, sqlite3.OperationalError)
            assert "locked" in str(raised.value.__cause__).lower()
            await _assert_state(store, JobState.RUNNING, 1, (1,))
        finally:
            connection.rollback()
            connection.close()
        await store.save_page("failure-window", 2, (_record(2),))
        await _assert_state(store, JobState.RUNNING, 2, (1, 2))

    asyncio.run(run())
