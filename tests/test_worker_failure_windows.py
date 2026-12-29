"""Worker-level failure paths with real durable state and controlled browser boundaries."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Awaitable, Callable
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import resilient_browser_automation.cli as cli
from resilient_browser_automation.authentication import BrowserAuthenticator
from resilient_browser_automation.catalog import CatalogEndReason, CatalogRecord, CatalogResult
from resilient_browser_automation.errors import TransientTargetError
from resilient_browser_automation.events import ExecutionEventLog
from resilient_browser_automation.failure_artifacts import FailureArtifactCapture
from resilient_browser_automation.storage import JobState, SQLiteStore


def _record(number: int) -> CatalogRecord:
    return CatalogRecord(
        item_id=f"item-{number}",
        name=f"Item {number}",
        price=Decimal("1.25"),
        source_url="https://catalog.example/items",
    )


def _options(database: Path) -> cli._RunOptions:
    args = cli.build_parser().parse_args(
        [
            "run",
            "--url",
            "https://catalog.example/items",
            "--job-id",
            "worker-window",
            "--database",
            str(database),
            "--job-timeout-seconds",
            "10",
            "--operation-timeout-seconds",
            "2",
        ]
    )
    return cli._options_from_args(args)


def test_worker_finalization_failure_keeps_committed_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "finalize.sqlite3"
    options = _options(database)

    class Browser:
        async def __aenter__(self) -> Browser:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def open_job(self) -> Browser:
            return self

        @property
        def page(self) -> Any:
            return self

        @property
        def context(self) -> Any:
            return self

        async def goto(self, url: str) -> Any:
            del url
            return SimpleNamespace(status=200)

    async def authenticate(self: Any, page: Any) -> None:
        del self, page

    class Adapter:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def extract(
            self,
            *,
            on_page: Callable[[int, tuple[CatalogRecord, ...]], Awaitable[None]],
            **kwargs: Any,
        ) -> CatalogResult:
            await on_page(1, (_record(1),))
            return CatalogResult((_record(1),), 1, CatalogEndReason.NATURAL_END)

    monkeypatch.setattr(cli, "BrowserManager", Browser)
    monkeypatch.setattr(cli, "CatalogAdapter", Adapter)
    monkeypatch.setattr(BrowserAuthenticator, "authenticate_if_required", authenticate)

    async def run() -> None:
        store = SQLiteStore(database)
        await store.initialize()
        with sqlite3.connect(database) as connection:
            connection.execute(
                """CREATE TRIGGER fail_completion BEFORE UPDATE OF state ON jobs
                   WHEN NEW.state = 'completed'
                   BEGIN SELECT RAISE(ABORT, 'completion failed'); END"""
            )
        code, summary, diagnostic = await cli._execute(options)
        assert code == 1 and summary["outcome"] == "failed"
        assert diagnostic and "could not update job" in diagnostic
        job = await store.get_job("worker-window")
        assert job is not None and job.state is JobState.FAILED and job.checkpoint_page == 1
        assert await store.get_records("worker-window") == (_record(1),)

    asyncio.run(run())


def test_cancel_during_retry_preserves_cancellation_when_cleanup_and_state_write_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "cancel.sqlite3"
    options = _options(database)
    waiting = asyncio.Event()

    class UnavailableBrowser:
        async def __aenter__(self) -> UnavailableBrowser:
            raise TransientTargetError("target unavailable", retry_after="5")

        async def __aexit__(self, *exc: object) -> None:
            return None

    async def failed_discard(self: FailureArtifactCapture) -> None:
        del self
        raise OSError("cleanup failed")

    class RetryLog(ExecutionEventLog):
        def emit(self, event: str, **kwargs: Any) -> None:
            super().emit(event, **kwargs)
            if event == "retry_scheduled":
                waiting.set()

    monkeypatch.setattr(cli, "BrowserManager", UnavailableBrowser)
    monkeypatch.setattr(FailureArtifactCapture, "discard", failed_discard)

    async def run() -> None:
        store = SQLiteStore(database)
        await store.initialize()
        with sqlite3.connect(database) as connection:
            connection.execute(
                """CREATE TRIGGER fail_cancel BEFORE UPDATE OF state ON jobs
                   WHEN NEW.state = 'cancelled'
                   BEGIN SELECT RAISE(ABORT, 'cancel write failed'); END"""
            )
        task = asyncio.create_task(
            cli._execute(options, propagate_cancellation=True, event_log=RetryLog(None))
        )
        await asyncio.wait_for(waiting.wait(), timeout=3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as raised:
            await asyncio.wait_for(task, timeout=3)
        assert any("Artifact cleanup" in note for note in raised.value.__notes__)
        assert any("Cancellation state" in note for note in raised.value.__notes__)
        job = await store.get_job("worker-window")
        # The failed state write leaves the last durable state intact.
        assert job is not None and job.state is JobState.RUNNING and job.checkpoint_page == 0
        assert await store.get_records("worker-window") == ()
        await store.claim_active_job("worker-window")
        await store.release_active_job("worker-window")

    asyncio.run(run())


def test_deadline_bounds_a_stalled_retry_wait() -> None:
    from resilient_browser_automation.config import RetrySettings
    from resilient_browser_automation.errors import JobDeadlineExceeded
    from resilient_browser_automation.retry import RetryPolicy

    async def run() -> None:
        attempts = 0
        waiting = asyncio.Event()
        stopped = asyncio.Event()

        async def operation() -> None:
            nonlocal attempts
            attempts += 1
            raise TransientTargetError("temporary failure")

        async def stalled_sleep(delay: float) -> None:
            del delay
            waiting.set()
            try:
                await asyncio.Future[None]()
            finally:
                stopped.set()

        policy = RetryPolicy(
            RetrySettings(initial_delay_seconds=0.001),
            job_timeout_seconds=0.1,
            sleep=stalled_sleep,
            random_value=lambda: 1,
        )
        with pytest.raises(JobDeadlineExceeded, match="while waiting to retry"):
            await asyncio.wait_for(policy.run(operation), timeout=2)
        assert waiting.is_set() and stopped.is_set()
        assert attempts == 1

    asyncio.run(run())


def test_diagnostic_failure_does_not_replace_worker_root_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from resilient_browser_automation.errors import PermanentTargetError

    class FailedBrowser:
        async def __aenter__(self) -> FailedBrowser:
            raise PermanentTargetError("target rejected request")

        async def __aexit__(self, *exc: object) -> None:
            return None

    async def failed_publish(self: FailureArtifactCapture, **kwargs: Any) -> str | None:
        del self, kwargs
        raise OSError("diagnostic disk unavailable")

    monkeypatch.setattr(cli, "BrowserManager", FailedBrowser)
    monkeypatch.setattr(FailureArtifactCapture, "publish", failed_publish)
    database = tmp_path / "diagnostic.sqlite3"

    async def run() -> None:
        code, summary, diagnostic = await cli._execute(_options(database))
        assert code == 1 and summary["outcome"] == "failed"
        assert diagnostic == "target rejected request"
        assert "original error was preserved" in summary["artifact_warning"]
        job = await SQLiteStore(database).get_job("worker-window")
        assert job is not None and job.state is JobState.FAILED and job.checkpoint_page == 0

    asyncio.run(run())
