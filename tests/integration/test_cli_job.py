"""End-to-end CLI checks against the pinned browser Test Stand."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from decimal import Decimal
from typing import Any
from urllib.request import urlopen

import pytest

import resilient_browser_automation.cli as cli
from resilient_browser_automation import BrowserJob, BrowserManager, CatalogRecord
from resilient_browser_automation.storage import JobState, SQLiteStore
from resilient_browser_automation.test_runs import TestRun as RunContext

pytestmark = pytest.mark.integration

_CLI_TIMEOUT_SECONDS = 60


def _run_cli(
    arguments: list[str],
    *,
    environment: dict[str, str] | None = None,
    timeout_seconds: int = _CLI_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-m", "resilient_browser_automation", *arguments]
    process_environment = os.environ.copy()
    if environment is not None:
        process_environment.update(environment)
    try:
        return subprocess.run(
            command,
            capture_output=True,
            check=False,
            env=process_environment,
            text=True,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as error:
        pytest.fail(
            f"CLI exceeded {timeout_seconds}s timeout.\n"
            f"Command: {command!r}\n"
            f"stdout: {_output_text(error.stdout)}\n"
            f"stderr: {_output_text(error.stderr)}"
        )


def _output_text(output: str | bytes | None) -> str:
    if output is None:
        return "<empty>"
    if isinstance(output, bytes):
        return output.decode(errors="replace")
    return output or "<empty>"


def _failure_details(command: list[str], result: subprocess.CompletedProcess[str]) -> str:
    return (
        f"Command: {command!r}\n"
        f"Exit status: {result.returncode}\n"
        f"stdout:\n{result.stdout or '<empty>'}\n"
        f"stderr:\n{result.stderr or '<empty>'}"
    )


def test_cli_runs_catalog_and_persists_records(test_run: RunContext) -> None:
    database = test_run.storage_dir / "cli.sqlite3"
    job_id = "cli-success"
    scenario_url = test_run.scenario_url("success", total_pages=2)
    arguments = [
        "run",
        "--url",
        scenario_url,
        "--job-id",
        job_id,
        "--target-name",
        "test-catalog",
        "--database",
        str(database),
        "--page-limit",
        "3",
        "--output-format",
        "json",
    ]

    result = _run_cli(arguments)
    command = [sys.executable, "-m", "resilient_browser_automation", *arguments]
    details = _failure_details(command, result)
    assert result.returncode == 0, details
    assert result.stderr == "", details
    try:
        summary = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        pytest.fail(f"CLI did not produce valid JSON.\n{details}\n{error}")

    assert summary["job_id"] == job_id, details
    assert summary["outcome"] == "completed", details
    assert summary["checkpoint_page"] == 2, details
    assert summary["pages_committed"] == 2, details
    assert summary["item_count"] == 10, details
    assert summary["end_reason"] == "natural_end", details

    async def assert_persisted_results() -> None:
        store = SQLiteStore(database)
        persisted_job = await store.get_job(job_id)
        records = await store.get_records(job_id)
        assert persisted_job is not None
        assert persisted_job.state is JobState.COMPLETED
        assert persisted_job.checkpoint_page == 2
        assert tuple(record.item_id for record in records) == tuple(
            f"item-{number:03}" for number in range(1, 11)
        )
        assert records == tuple(
            CatalogRecord(
                item_id=f"item-{number:03}",
                name=f"Catalog item {number}",
                price=Decimal(f"{number}.99"),
                source_url=scenario_url,
            )
            for number in range(1, 11)
        )

    asyncio.run(assert_persisted_results())


def test_cli_recovers_from_controlled_context_loss_without_duplicate_records(
    test_run: RunContext, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    database = test_run.storage_dir / "context-loss-recovery.sqlite3"
    job_id = "context-loss-recovery"
    target_url = test_run.scenario_url("success", total_pages=3)
    jobs: list[BrowserJob] = []
    original_open_job = BrowserManager.open_job
    original_save_page = SQLiteStore.save_page
    context_terminated = False

    def track_job(manager: BrowserManager) -> BrowserJob:
        job = original_open_job(manager)
        jobs.append(job)
        return job

    async def terminate_context_after_first_commit(
        store: SQLiteStore,
        current_job_id: str,
        page_number: int,
        records: tuple[CatalogRecord, ...],
    ) -> None:
        nonlocal context_terminated
        await original_save_page(store, current_job_id, page_number, records)
        if current_job_id == job_id and page_number == 1 and not context_terminated:
            context_terminated = True
            await jobs[-1].context.close()

    monkeypatch.setattr(BrowserManager, "open_job", track_job)
    monkeypatch.setattr(SQLiteStore, "save_page", terminate_context_after_first_commit)

    exit_code = cli.main(
        [
            "run",
            "--url",
            target_url,
            "--job-id",
            job_id,
            "--database",
            str(database),
            "--page-limit",
            "3",
            "--output-format",
            "json",
        ]
    )
    output = capsys.readouterr()
    assert exit_code == 0, output.err
    summary = json.loads(output.out)
    assert context_terminated
    assert summary["outcome"] == "completed"
    assert summary["browser_restarts"] == 1
    assert summary["checkpoint_page"] == 3
    assert summary["item_count"] == 15

    async def assert_exact_dataset() -> None:
        store = SQLiteStore(database)
        job = await store.get_job(job_id)
        records = await store.get_records(job_id)
        assert job is not None and job.state is JobState.COMPLETED
        assert job.checkpoint_page == 3
        assert len(records) == 15
        assert len({record.item_id for record in records}) == 15

    asyncio.run(assert_exact_dataset())


def test_cli_publishes_partial_artifacts_after_terminal_context_loss(
    test_run: RunContext, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    database = test_run.storage_dir / "context-loss-artifacts.sqlite3"
    artifact_root = test_run.storage_dir / "controlled-artifacts"
    job_id = "context-loss-artifacts"
    target_url = test_run.scenario_url("success", total_pages=3)
    jobs: list[BrowserJob] = []
    original_open_job = BrowserManager.open_job
    original_save_page = SQLiteStore.save_page

    def track_job(manager: BrowserManager) -> BrowserJob:
        job = original_open_job(manager)
        jobs.append(job)
        return job

    async def terminate_context_after_commit(
        store: SQLiteStore,
        current_job_id: str,
        page_number: int,
        records: tuple[CatalogRecord, ...],
    ) -> None:
        await original_save_page(store, current_job_id, page_number, records)
        if current_job_id == job_id and page_number == 1:
            await jobs[-1].context.close()

    monkeypatch.setattr(BrowserManager, "open_job", track_job)
    monkeypatch.setattr(SQLiteStore, "save_page", terminate_context_after_commit)

    exit_code = cli.main(
        [
            "run",
            "--url",
            target_url,
            "--job-id",
            job_id,
            "--database",
            str(database),
            "--browser-restart-max-attempts",
            "0",
            "--failure-artifacts-dir",
            str(artifact_root),
            "--output-format",
            "json",
        ]
    )
    output = capsys.readouterr()
    summary = json.loads(output.out)
    assert exit_code == 1, output.err
    assert summary["outcome"] == "failed"
    assert summary["error_code"] == "browser_infrastructure"
    assert "restart budget exhausted" in summary["error"]
    manifest_path = artifact_root / summary["failure_artifact_manifest"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["error"] == summary["error"]
    assert manifest["checkpoint_page"] == 1
    assert manifest["partial_artifacts"]
    assert any(details["status"] == "unavailable" for details in manifest["artifacts"].values())


def test_batch_browser_loss_restarts_only_the_affected_job(
    test_run: RunContext, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    database = test_run.storage_dir / "concurrent-context-loss.sqlite3"
    batch_input = test_run.storage_dir / "concurrent-context-loss.jsonl"
    batch_input.write_text(
        "\n".join(
            json.dumps(record)
            for record in (
                {
                    "job_id": "recovering-job",
                    "url": test_run.scenario_url("success", total_pages=3),
                    "page_limit": 3,
                },
                {
                    "job_id": "steady-job",
                    "url": test_run.scenario_url("success", total_pages=2),
                    "page_limit": 2,
                },
            )
        )
        + "\n",
        encoding="utf-8",
    )
    jobs_by_task: dict[asyncio.Task[Any], list[BrowserJob]] = {}
    original_open_job = BrowserManager.open_job
    original_save_page = SQLiteStore.save_page
    context_terminated = False

    def track_job(manager: BrowserManager) -> BrowserJob:
        task = asyncio.current_task()
        assert task is not None
        job = original_open_job(manager)
        jobs_by_task.setdefault(task, []).append(job)
        return job

    async def terminate_recovering_context(
        store: SQLiteStore,
        current_job_id: str,
        page_number: int,
        records: tuple[CatalogRecord, ...],
    ) -> None:
        nonlocal context_terminated
        await original_save_page(store, current_job_id, page_number, records)
        if current_job_id == "recovering-job" and page_number == 1 and not context_terminated:
            task = asyncio.current_task()
            assert task is not None
            context_terminated = True
            await jobs_by_task[task][-1].context.close()

    monkeypatch.setattr(BrowserManager, "open_job", track_job)
    monkeypatch.setattr(SQLiteStore, "save_page", terminate_recovering_context)
    exit_code = cli.main(
        [
            "run-batch",
            "--input",
            str(batch_input),
            "--max-concurrency",
            "2",
            "--max-queued",
            "2",
            "--database",
            str(database),
            "--output-format",
            "json",
        ]
    )
    output = capsys.readouterr()
    summaries = {summary["job_id"]: summary for summary in map(json.loads, output.out.splitlines())}

    assert exit_code == 0, output.err
    assert context_terminated
    assert summaries["recovering-job"]["outcome"] == "completed"
    assert summaries["recovering-job"]["browser_restarts"] == 1
    assert summaries["recovering-job"]["item_count"] == 15
    assert summaries["steady-job"]["outcome"] == "completed"
    assert summaries["steady-job"]["browser_restarts"] == 0
    assert summaries["steady-job"]["item_count"] == 10
    assert sorted(len(jobs) for jobs in jobs_by_task.values()) == [1, 2]

    async def assert_jobs_are_complete() -> None:
        store = SQLiteStore(database)
        for job_id, expected_records in (("recovering-job", 15), ("steady-job", 10)):
            job = await store.get_job(job_id)
            records = await store.get_records(job_id)
            assert job is not None and job.state is JobState.COMPLETED
            assert job.checkpoint_page == expected_records // 5
            assert len(records) == expected_records
            assert len({record.item_id for record in records}) == expected_records

    asyncio.run(assert_jobs_are_complete())


def test_cli_persists_cross_page_duplicates_by_stable_id(test_run: RunContext) -> None:
    database = test_run.storage_dir / "duplicates.sqlite3"
    scenario_url = test_run.scenario_url("duplicates", total_pages=3)
    arguments = [
        "run",
        "--url",
        scenario_url,
        "--job-id",
        "cross-page-duplicates",
        "--database",
        str(database),
        "--page-limit",
        "3",
        "--output-format",
        "json",
    ]
    result = _run_cli(arguments)
    command = [sys.executable, "-m", "resilient_browser_automation", *arguments]
    details = _failure_details(command, result)

    assert result.returncode == 0, details
    summary = json.loads(result.stdout)
    assert summary["checkpoint_page"] == 3, details
    assert summary["item_count"] == 13, details

    async def assert_persisted_records() -> None:
        records = await SQLiteStore(database).get_records("cross-page-duplicates")
        expected_numbers = (*range(1, 6), *range(7, 11), *range(12, 16))
        assert records == tuple(
            CatalogRecord(
                item_id=f"item-{number:03d}",
                name=f"Catalog item {number}",
                price=Decimal(f"{number}.99"),
                source_url=scenario_url,
            )
            for number in expected_numbers
        )

    asyncio.run(assert_persisted_records())


def test_cli_summary_records_selector_fallbacks(test_run: RunContext) -> None:
    arguments = [
        "run",
        "--url",
        test_run.scenario_url(
            "selector-failure",
            total_pages=2,
            selector_failure_target="next_page",
            selector_failure_mode="changed",
            selector_failure_page=1,
        ),
        "--job-id",
        "selector-fallback",
        "--database",
        str(test_run.storage_dir / "selector-fallback.sqlite3"),
        "--page-limit",
        "2",
        "--output-format",
        "json",
    ]
    result = _run_cli(arguments)
    command = [sys.executable, "-m", "resilient_browser_automation", *arguments]
    details = _failure_details(command, result)

    assert result.returncode == 0, details
    summary = json.loads(result.stdout)
    assert summary["outcome"] == "completed", details
    assert summary["item_count"] == 10, details
    assert summary["selector_fallbacks"] == ["next_page:role=button[name='Next page']"], details


def test_cli_rejects_invalid_page_limit() -> None:
    arguments = ["run", "--url", "http://127.0.0.1:1/catalog", "--page-limit", "0"]
    result = _run_cli(arguments)
    command = [sys.executable, "-m", "resilient_browser_automation", *arguments]
    details = _failure_details(command, result)

    assert result.returncode == 64, details
    assert result.stdout == "", details
    assert "page-limit" in result.stderr, details
    assert "positive integer" in result.stderr, details


def test_cli_authenticates_before_collecting_protected_catalog(test_run: RunContext) -> None:
    database = test_run.storage_dir / "protected.sqlite3"
    job_id = "protected-success"
    arguments = [
        "run",
        "--url",
        test_run.scenario_url("success", total_pages=3, protected=True),
        "--job-id",
        job_id,
        "--database",
        str(database),
        "--page-limit",
        "3",
        "--job-timeout-seconds",
        "180",
        "--operation-timeout-seconds",
        "120",
        "--output-format",
        "json",
    ]
    result = _run_cli(
        arguments,
        environment={"RBA_TARGET_USERNAME": "demo", "RBA_TARGET_PASSWORD": "automation"},
        timeout_seconds=120,
    )
    command = [sys.executable, "-m", "resilient_browser_automation", *arguments]
    details = _failure_details(command, result)

    assert result.returncode == 0, details
    summary = json.loads(result.stdout)
    assert summary["outcome"] == "completed", details
    assert summary["checkpoint_page"] == 3, details
    assert summary["item_count"] == 15, details

    async def assert_records() -> None:
        records = await SQLiteStore(database).get_records(job_id)
        assert len(records) == 15
        assert records[0].name == "Catalog item 1"
        assert records[0].price == Decimal("1.99")

    asyncio.run(assert_records())


def test_cli_reports_invalid_credentials_without_exposing_them(test_run: RunContext) -> None:
    username = "private-test-user"
    password = "private-test-password"
    arguments = [
        "run",
        "--url",
        test_run.scenario_url("success", total_pages=1, protected=True),
        "--job-id",
        "invalid-auth",
        "--database",
        str(test_run.storage_dir / "invalid-auth.sqlite3"),
        "--page-limit",
        "1",
        "--login-max-attempts",
        "1",
        "--output-format",
        "json",
    ]
    result = _run_cli(
        arguments,
        environment={"RBA_TARGET_USERNAME": username, "RBA_TARGET_PASSWORD": password},
        timeout_seconds=60,
    )
    command = [sys.executable, "-m", "resilient_browser_automation", *arguments]
    details = _failure_details(command, result)
    output = result.stdout + result.stderr

    assert result.returncode == 1, details
    assert "invalid username or password" in output, details
    assert username not in output, details
    assert password not in output, details
    summary = json.loads(result.stdout)
    assert summary["outcome"] == "failed", details
    assert summary["checkpoint_page"] == 0, details


def test_cli_reauthenticates_and_resumes_expired_catalog_session(test_run: RunContext) -> None:
    database = test_run.storage_dir / "session-expiry.sqlite3"
    job_id = "session-expiry"
    arguments = [
        "run",
        "--url",
        test_run.scenario_url(
            "success", total_pages=3, protected=True, expire_session_after_page=1
        ),
        "--job-id",
        job_id,
        "--database",
        str(database),
        "--page-limit",
        "3",
        "--job-timeout-seconds",
        "40",
        "--operation-timeout-seconds",
        "30",
        "--login-max-attempts",
        "2",
        "--output-format",
        "json",
    ]
    result = _run_cli(
        arguments,
        environment={"RBA_TARGET_USERNAME": "demo", "RBA_TARGET_PASSWORD": "automation"},
        timeout_seconds=35,
    )
    command = [sys.executable, "-m", "resilient_browser_automation", *arguments]
    details = _failure_details(command, result)

    assert result.returncode == 0, details
    summary = json.loads(result.stdout)
    assert summary["outcome"] == "completed", details
    assert summary["checkpoint_page"] == 3, details
    assert summary["item_count"] == 15, details

    async def assert_resumed_records() -> None:
        records = await SQLiteStore(database).get_records(job_id)
        assert tuple(record.item_id for record in records) == tuple(
            f"item-{number:03}" for number in range(1, 16)
        )
        assert records[-1].name == "Catalog item 15"

    asyncio.run(assert_resumed_records())


def test_cli_resumes_failed_page_without_refetching_committed_pages(
    test_run: RunContext,
) -> None:
    database = test_run.storage_dir / "checkpoint-resume.sqlite3"
    job_id = "checkpoint-resume"
    target_url = test_run.scenario_url("resume", fail_page=3, total_pages=4)
    common = [
        "run",
        "--url",
        target_url,
        "--job-id",
        job_id,
        "--database",
        str(database),
        "--page-limit",
        "4",
        "--retry-max-attempts",
        "1",
        "--output-format",
        "json",
    ]

    first = _run_cli(common)
    first_details = _failure_details(
        [sys.executable, "-m", "resilient_browser_automation", *common], first
    )
    assert first.returncode == 1, first_details
    first_summary = json.loads(first.stdout)
    assert first_summary["checkpoint_page"] == 2, first_details
    assert first_summary["item_count"] == 10, first_details

    async def read_committed_records() -> tuple[CatalogRecord, ...]:
        store = SQLiteStore(database)
        job = await store.get_job(job_id)
        records = await store.get_records(job_id)
        assert job is not None and job.state is JobState.FAILED
        assert job.checkpoint_page == 2
        return records

    original_records = asyncio.run(read_committed_records())
    resumed_arguments = [
        *common[:2],
        test_run.scenario_url("success", total_pages=4),
        *common[3:],
        "--resume",
        "--resume-page-parameter",
        "resume_page",
        "--resume-drop-query-parameter",
        "fail_page",
        "--resume-allow-query-change",
        "scenario",
    ]
    resumed = _run_cli(resumed_arguments)
    resumed_details = _failure_details(
        [sys.executable, "-m", "resilient_browser_automation", *resumed_arguments], resumed
    )
    assert resumed.returncode == 0, resumed_details
    summary = json.loads(resumed.stdout)
    assert summary["outcome"] == "completed", resumed_details
    assert summary["checkpoint_page"] == 4, resumed_details
    assert summary["item_count"] == 20, resumed_details

    async def assert_complete_dataset() -> None:
        store = SQLiteStore(database)
        job = await store.get_job(job_id)
        records = await store.get_records(job_id)
        assert job is not None and job.state is JobState.COMPLETED
        assert job.checkpoint_page == 4
        assert len(records) == 20
        assert tuple(record.item_id for record in records) == tuple(
            f"item-{number:03}" for number in range(1, 21)
        )
        assert records[:10] == original_records
        assert records[10:] == tuple(
            CatalogRecord(
                item_id=f"item-{number:03}",
                name=f"Catalog item {number}",
                price=Decimal(f"{number}.99"),
                source_url=records[number - 1].source_url,
            )
            for number in range(11, 21)
        )

    asyncio.run(assert_complete_dataset())

    # These inspection calls return attempt 1 only when resume did not load pages 1 or 2.
    for page_number in (1, 2):
        api_url = test_run.scenario_api_url("success", page=page_number, total_pages=4)
        with urlopen(api_url, timeout=5) as response:
            page = json.loads(response.read())
        assert page["attempt"] == 1


def test_cli_recovers_when_final_page_was_committed_before_job_status(
    test_run: RunContext,
) -> None:
    database = test_run.storage_dir / "finalization-recovery.sqlite3"
    job_id = "finalization-recovery"
    arguments = [
        "run",
        "--url",
        test_run.scenario_url("success", total_pages=3),
        "--job-id",
        job_id,
        "--database",
        str(database),
        "--page-limit",
        "3",
        "--output-format",
        "json",
    ]
    first = _run_cli(arguments)
    details = _failure_details(
        [sys.executable, "-m", "resilient_browser_automation", *arguments], first
    )
    assert first.returncode == 0, details

    async def simulate_interrupted_finalization() -> None:
        store = SQLiteStore(database)
        await store.set_job_state(job_id, JobState.RUNNING)
        job = await store.get_job(job_id)
        records = await store.get_records(job_id)
        assert job is not None and job.checkpoint_page == 3
        assert len(records) == 15

    asyncio.run(simulate_interrupted_finalization())
    resumed_arguments = [
        *arguments,
        "--resume",
        "--resume-page-parameter",
        "resume_page",
    ]
    resumed = _run_cli(resumed_arguments)
    resumed_details = _failure_details(
        [sys.executable, "-m", "resilient_browser_automation", *resumed_arguments], resumed
    )
    assert resumed.returncode == 0, resumed_details
    summary = json.loads(resumed.stdout)
    assert summary["outcome"] == "completed", resumed_details
    assert summary["checkpoint_page"] == 3, resumed_details
    assert summary["item_count"] == 15, resumed_details

    api_url = test_run.scenario_api_url("success", page=1, total_pages=3)
    with urlopen(api_url, timeout=5) as response:
        page = json.loads(response.read())
    assert page["attempt"] == 2


@pytest.mark.parametrize(
    ("scenario", "parameters"),
    [
        ("transient", {"fail_for": 2}),
        ("rate-limit", {"rate_limit_for": 2, "retry_after_seconds": 1}),
    ],
)
def test_cli_recovers_from_classified_503_and_429_responses(
    test_run: RunContext,
    scenario: str,
    parameters: dict[str, int],
) -> None:
    database = test_run.storage_dir / f"{scenario}.sqlite3"
    event_path = test_run.storage_dir / f"{scenario}-events.jsonl"
    job_id = f"retry-{scenario}"
    scenario_url = test_run.scenario_url(scenario, total_pages=1, **parameters)
    arguments = [
        "run",
        "--url",
        scenario_url,
        "--job-id",
        job_id,
        "--database",
        str(database),
        "--page-limit",
        "1",
        "--job-timeout-seconds",
        "30",
        "--operation-timeout-seconds",
        "20",
        "--retry-max-attempts",
        "3",
        "--retry-initial-delay-seconds",
        "0.01",
        "--retry-max-delay-seconds",
        "0.1",
        "--events-jsonl",
        str(event_path),
        "--output-format",
        "json",
    ]
    command = [sys.executable, "-m", "resilient_browser_automation", *arguments]
    result = _run_cli(arguments, timeout_seconds=90)
    details = _failure_details(command, result)

    assert result.returncode == 0, details
    summary = json.loads(result.stdout)
    assert summary["outcome"] == "completed", details
    assert summary["checkpoint_page"] == 1, details
    assert summary["item_count"] == 5, details
    assert summary["completed"] is True
    assert summary["unique_records_saved"] == 5
    assert summary["raw_records_extracted"] == 5
    assert summary["retry_count"] >= 1
    events = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
    retry_events = [event for event in events if event["event"] == "retry_scheduled"]
    assert retry_events
    assert all(event["run_id"] == summary["run_id"] for event in events)
    assert all(event["job_id"] == job_id for event in events)
    assert all(event["failure_category"] == "transient_target" for event in retry_events)

    api_parameters = {
        **parameters,
        "page": 1,
        "total_pages": 1,
    }
    api_url = test_run.scenario_api_url(scenario, **api_parameters)
    with urlopen(api_url, timeout=5) as response:
        last_attempt = json.loads(response.read())
    assert last_attempt["attempt"] == 4


def test_batch_jobs_share_rate_limit_cooldown_for_the_same_origin(
    test_run: RunContext,
) -> None:
    database = test_run.database_path
    input_path = test_run.storage_dir / "paced-jobs.jsonl"
    jobs = [
        {
            "job_id": "rate-limited",
            "url": test_run.scenario_url(
                "rate-limit",
                total_pages=1,
                rate_limit_for=1,
                retry_after_seconds=1,
            ),
        },
        {
            "job_id": "same-origin-job",
            "url": test_run.scenario_url("success", total_pages=1),
        },
    ]
    input_path.write_text("".join(json.dumps(job) + "\n" for job in jobs), encoding="utf-8")
    arguments = [
        "run-batch",
        "--input",
        str(input_path),
        "--database",
        str(database),
        "--max-concurrency",
        "2",
        "--max-queued",
        "1",
        "--target-min-interval-seconds",
        "0.1",
        "--retry-max-attempts",
        "3",
        "--retry-initial-delay-seconds",
        "0.01",
        "--retry-max-delay-seconds",
        "0.1",
        "--output-format",
        "json",
    ]
    started = time.monotonic()
    result = _run_cli(arguments)
    elapsed = time.monotonic() - started
    command = [sys.executable, "-m", "resilient_browser_automation", *arguments]
    details = _failure_details(command, result)

    assert result.returncode == 0, details
    assert elapsed >= 0.9, f"the server Retry-After cooldown was not observed: {elapsed:.3f}s"
    summaries = [json.loads(line) for line in result.stdout.splitlines()]
    assert {summary["job_id"] for summary in summaries} == {
        "rate-limited",
        "same-origin-job",
    }
    assert all(summary["outcome"] == "completed" for summary in summaries), details

    async def verify_storage() -> None:
        store = SQLiteStore(database)
        for job_id in ("rate-limited", "same-origin-job"):
            job = await store.get_job(job_id)
            assert job is not None and job.state is JobState.COMPLETED, details
            assert await store.get_checkpoint(job_id) == 1, details
            assert len(await store.get_records(job_id)) == 5, details

    asyncio.run(verify_storage())
