"""Tests for bounded JSON Lines job batches."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Awaitable, Callable
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TextIO

import pytest

from resilient_browser_automation import cli
from resilient_browser_automation.catalog import CatalogEndReason, CatalogRecord
from resilient_browser_automation.results import JobOutcome
from resilient_browser_automation.storage import JobState, SQLiteStore


def _write_batch(path: Path, records: list[object]) -> None:
    path.write_text("".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8")


def test_batch_limits_active_jobs_and_reads_input_incrementally(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    batch_path = tmp_path / "jobs.jsonl"
    _write_batch(
        batch_path,
        [
            {"job_id": f"job-{index}", "url": f"https://catalog.example/{index}"}
            for index in range(40)
        ],
    )

    original_open = Path.open
    read_count = 0
    read_guard = threading.Lock()

    class CountingReader:
        def __init__(self, wrapped: TextIO) -> None:
            self.wrapped = wrapped

        def __enter__(self) -> CountingReader:
            return self

        def __exit__(self, *exc_info: object) -> None:
            self.wrapped.close()

        def readline(self) -> str:
            nonlocal read_count
            line = self.wrapped.readline()
            with read_guard:
                if line:
                    read_count += 1
            return line

    def count_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        opened = original_open(path, *args, **kwargs)
        if path == batch_path:
            return CountingReader(opened)
        return opened

    monkeypatch.setattr(Path, "open", count_open)
    active = 0
    max_active = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_execute(
        options: cli._RunOptions,
        *,
        propagate_cancellation: bool = False,
        event_log: Any = None,
        run_id: str | None = None,
    ) -> tuple[int, dict[str, Any], None]:
        del propagate_cancellation, event_log, run_id
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        if active == 2:
            started.set()
        await release.wait()
        active -= 1
        summary = cli._summary(options.job, options.database, outcome=JobOutcome.COMPLETED)
        return 0, summary, None

    monkeypatch.setattr(cli, "_execute", fake_execute)
    args = cli.build_parser().parse_args(
        [
            "run-batch",
            "--input",
            str(batch_path),
            "--max-concurrency",
            "2",
            "--max-queued",
            "3",
            "--database",
            str(tmp_path / "jobs.sqlite3"),
            "--output-format",
            "json",
        ]
    )

    async def run() -> int:
        task = asyncio.create_task(cli._execute_batch(args))
        await asyncio.wait_for(started.wait(), timeout=5)
        await asyncio.sleep(0.05)
        assert read_count <= args.max_concurrency + args.max_queued + 1
        release.set()
        return await task

    assert asyncio.run(run()) == 0
    assert max_active == 2
    assert read_count == 40
    assert len(capsys.readouterr().out.splitlines()) == 40


def test_invalid_record_and_job_failure_do_not_cancel_unrelated_jobs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    batch_path = tmp_path / "jobs.jsonl"
    batch_path.write_text(
        '{"job_id":"good-1","url":"https://catalog.example/1"}\n'
        "{not json}\n"
        '{"job_id":"bad-job","url":"https://catalog.example/fail"}\n'
        '{"job_id":"good-2","url":"https://catalog.example/2"}\n',
        encoding="utf-8",
    )
    finished: list[str] = []

    async def fake_execute(
        options: cli._RunOptions,
        *,
        propagate_cancellation: bool = False,
        event_log: Any = None,
        run_id: str | None = None,
    ) -> tuple[int, dict[str, Any], str | None]:
        del propagate_cancellation, event_log, run_id
        await asyncio.sleep(0.01)
        job_id = options.job.job_id
        finished.append(job_id)
        summary = cli._summary(
            options.job,
            options.database,
            outcome=JobOutcome.FAILED if job_id == "bad-job" else JobOutcome.COMPLETED,
            error="target failed" if job_id == "bad-job" else None,
        )
        return (1 if job_id == "bad-job" else 0), summary, summary["error"]

    monkeypatch.setattr(cli, "_execute", fake_execute)
    exit_code = cli.main(
        [
            "run-batch",
            "--input",
            str(batch_path),
            "--max-concurrency",
            "2",
            "--max-queued",
            "1",
            "--database",
            str(tmp_path / "jobs.sqlite3"),
            "--output-format",
            "json",
        ]
    )

    output = capsys.readouterr()
    lines = [json.loads(line) for line in output.out.splitlines()]
    assert exit_code == 1
    assert set(finished) == {"good-1", "bad-job", "good-2"}
    assert [line["outcome"] for line in lines].count("invalid_input") == 1
    assert [line["outcome"] for line in lines].count("completed") == 2
    assert [line["outcome"] for line in lines].count("failed") == 1
    assert "error: target failed" in output.err


def test_batch_shutdown_stops_intake_and_cancels_jobs_waiting_on_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch_path = tmp_path / "jobs.jsonl"
    _write_batch(
        batch_path,
        [
            {"job_id": f"job-{index}", "url": f"https://catalog.example/{index}"}
            for index in range(20)
        ],
    )
    active = asyncio.Event()
    cleaned = asyncio.Event()
    calls = 0

    async def fake_execute(
        options: cli._RunOptions,
        *,
        propagate_cancellation: bool = False,
        event_log: Any = None,
        run_id: str | None = None,
    ) -> tuple[int, dict[str, Any], str | None]:
        del options, event_log, run_id
        assert propagate_cancellation
        nonlocal calls
        calls += 1
        active.set()
        try:
            await asyncio.Future[None]()
        finally:
            cleaned.set()
        raise AssertionError("the active job unexpectedly completed")

    monkeypatch.setattr(cli, "_execute", fake_execute)
    args = cli.build_parser().parse_args(
        [
            "run-batch",
            "--input",
            str(batch_path),
            "--max-concurrency",
            "1",
            "--max-queued",
            "1",
            "--database",
            str(tmp_path / "jobs.sqlite3"),
            "--output-format",
            "json",
        ]
    )
    shutdown_requested = asyncio.Event()

    async def run() -> None:
        batch = asyncio.create_task(cli._execute_batch(args, shutdown_requested=shutdown_requested))
        await asyncio.wait_for(active.wait(), timeout=2)
        await asyncio.sleep(0.02)
        shutdown_requested.set()
        await asyncio.sleep(0.02)
        batch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await batch

    asyncio.run(run())
    assert calls == 1
    assert cleaned.is_set()


def test_concurrent_jobs_use_separate_browser_scopes_and_persist_independently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    batch_path = tmp_path / "jobs.jsonl"
    _write_batch(
        batch_path,
        [
            {"job_id": "job-a", "url": "https://catalog.example/a"},
            {"job_id": "job-b", "url": "https://catalog.example/b"},
        ],
    )
    context_ids: set[int] = set()
    context_guard = threading.Lock()
    next_context_id = 0
    two_pages_opened = asyncio.Event()
    pages_opened = 0

    class FakeResponse:
        status = 200

        async def header_value(self, name: str) -> None:
            return None

    class FakePage:
        def __init__(self, context_id: int) -> None:
            self.context_id = context_id
            self.url = "https://catalog.example/"

        async def goto(self, url: str) -> FakeResponse:
            nonlocal pages_opened
            self.url = url
            pages_opened += 1
            if pages_opened == 2:
                two_pages_opened.set()
            await two_pages_opened.wait()
            return FakeResponse()

    class FakeJobContext:
        def __init__(self, context_id: int) -> None:
            self.page = FakePage(context_id)

        async def __aenter__(self) -> FakeJobContext:
            with context_guard:
                context_ids.add(self.page.context_id)
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

    class FakeBrowserManager:
        async def __aenter__(self) -> FakeBrowserManager:
            nonlocal next_context_id
            next_context_id += 1
            self.context_id = next_context_id
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        def open_job(self) -> FakeJobContext:
            return FakeJobContext(self.context_id)

    class FakeAuthenticator:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def authenticate_if_required(self, page: FakePage) -> None:
            return None

    class FakeCatalogAdapter:
        def __init__(self, page: FakePage, **kwargs: Any) -> None:
            self.page = page

        async def extract(
            self,
            *,
            page_limit: int,
            start_page: int,
            initial_page: int,
            on_page: Callable[[int, tuple[CatalogRecord, ...]], Awaitable[None]],
            on_reprocessed_page: Callable[[int], None] | None = None,
        ) -> SimpleNamespace:
            del on_reprocessed_page
            record = CatalogRecord(
                item_id=f"item-{self.page.context_id}",
                name=self.page.url.rsplit("/", 1)[-1],
                price=Decimal("1.00"),
                source_url=self.page.url,
            )
            await on_page(1, (record,))
            return SimpleNamespace(
                end_reason=CatalogEndReason.NATURAL_END,
                fallbacks_used=(),
            )

    monkeypatch.setattr(cli, "BrowserManager", FakeBrowserManager)
    monkeypatch.setattr(cli, "BrowserAuthenticator", FakeAuthenticator)
    monkeypatch.setattr(cli, "CatalogAdapter", FakeCatalogAdapter)
    database = tmp_path / "concurrent.sqlite3"
    exit_code = cli.main(
        [
            "run-batch",
            "--input",
            str(batch_path),
            "--max-concurrency",
            "2",
            "--max-queued",
            "1",
            "--database",
            str(database),
            "--output-format",
            "json",
        ]
    )
    output = capsys.readouterr()

    assert exit_code == 0, output.err
    assert len(context_ids) == 2

    async def read_storage() -> None:
        store = SQLiteStore(database)
        for job_id in ("job-a", "job-b"):
            job = await store.get_job(job_id)
            assert job is not None and job.state is JobState.COMPLETED
            assert await store.get_checkpoint(job_id) == 1
            records = await store.get_records(job_id)
            assert len(records) == 1
            assert records[0].name == job_id[-1]
            assert records[0].item_id.startswith("item-")

    asyncio.run(read_storage())
