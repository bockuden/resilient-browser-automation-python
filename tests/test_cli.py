"""Tests for the installed command-line entry point."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

import resilient_browser_automation.cli as cli
from resilient_browser_automation.catalog import CatalogSelectors
from resilient_browser_automation.cli import _write_output, main
from resilient_browser_automation.config import JobSpec, TargetConfig
from resilient_browser_automation.errors import BrowserInfrastructureError, ErrorCode
from resilient_browser_automation.storage import JobState, SQLiteStore


def test_module_help_is_available() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "resilient_browser_automation", "--help"],
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 0
    assert "usage: resilient-browser-automation" in result.stdout
    assert "--version" in result.stdout
    assert result.stderr == ""


def test_module_reports_package_version() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "resilient_browser_automation", "--version"],
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "resilient-browser-automation 0.1.0"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Target page, context or browser has been closed", True),
        ("Browser has been closed", True),
        ("net::ERR_CONNECTION_REFUSED", False),
    ],
)
def test_playwright_error_classifier_separates_browser_loss_from_target_failure(
    message: str, expected: bool
) -> None:
    from playwright.async_api import Error as PlaywrightError

    assert cli._is_browser_loss_error(PlaywrightError(message)) is expected


def test_browser_restart_budget_is_nonnegative_and_defaults_to_two() -> None:
    defaults = cli.build_parser().parse_args(["run", "--url", "https://catalog.example/items"])
    disabled = cli.build_parser().parse_args(
        [
            "run",
            "--url",
            "https://catalog.example/items",
            "--browser-restart-max-attempts",
            "0",
        ]
    )
    assert defaults.browser_restart_max_attempts == 2
    assert disabled.browser_restart_max_attempts == 0


def test_exhausted_browser_restart_budget_has_a_clear_failure_category(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class LostBrowserManager:
        async def __aenter__(self) -> LostBrowserManager:
            raise BrowserInfrastructureError("injected browser process loss")

        async def __aexit__(self, *exc_info: object) -> None:
            return None

    monkeypatch.setattr(cli, "BrowserManager", LostBrowserManager)
    database = tmp_path / "browser-restart-budget.sqlite3"
    exit_code = main(
        [
            "run",
            "--url",
            "https://catalog.example/items",
            "--job-id",
            "browser-restart-budget",
            "--database",
            str(database),
            "--browser-restart-max-attempts",
            "1",
            "--output-format",
            "json",
        ]
    )

    output = capsys.readouterr()
    summary = json.loads(output.out)
    assert exit_code == 1
    assert summary["outcome"] == "failed"
    assert summary["error_code"] == ErrorCode.BROWSER_INFRASTRUCTURE.value
    assert summary["browser_restarts"] == 1
    assert "restart budget exhausted after 1 restart(s)" in summary["error"]
    assert "injected browser process loss" in summary["error"]


def test_cli_event_log_correlates_a_run_without_query_or_credential_values(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailedBrowserManager:
        async def __aenter__(self) -> FailedBrowserManager:
            raise RuntimeError(
                "navigation failed at https://user:pass@catalog.example/items?token=query-secret "
                "password=environment-password-secret; Cookie: session=cookie-secret"
            )

        async def __aexit__(self, *exc_info: object) -> None:
            return None

    monkeypatch.setattr(cli, "BrowserManager", FailedBrowserManager)
    monkeypatch.setenv("RBA_TARGET_USERNAME", "environment-user-secret")
    monkeypatch.setenv("RBA_TARGET_PASSWORD", "environment-password-secret")
    event_path = tmp_path / "execution.jsonl"
    exit_code = main(
        [
            "run",
            "--url",
            "https://catalog.example/items?token=query-secret&password=url-secret",
            "--job-id",
            "event-job",
            "--database",
            str(tmp_path / "event.sqlite3"),
            "--events-jsonl",
            str(event_path),
            "--output-format",
            "json",
        ]
    )

    output = capsys.readouterr()
    summary = json.loads(output.out)
    events = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
    encoded_events = event_path.read_text(encoding="utf-8")
    all_output = output.out + output.err + encoded_events
    assert exit_code == 1
    assert summary["completed"] is False
    assert summary["run_id"]
    assert summary["job_id"] == "event-job"
    assert summary["unique_records_saved"] == 0
    assert summary["raw_records_extracted"] == 0
    assert summary["failure_artifact_manifest"]
    manifest_path = Path(summary["failure_artifact_manifest"])
    manifest = json.loads(
        (tmp_path / "failure-artifacts" / manifest_path).read_text(encoding="utf-8")
    )
    assert manifest["error"] == summary["error"]
    assert {event["event"] for event in events} >= {
        "job_started",
        "attempt_started",
        "job_failed",
    }
    assert all(event["job_id"] == summary["job_id"] for event in events)
    assert all(event["run_id"] == summary["run_id"] for event in events)
    for secret in (
        "query-secret",
        "url-secret",
        "environment-user-secret",
        "environment-password-secret",
        "user:pass",
        "cookie-secret",
    ):
        assert secret not in encoded_events
        assert secret not in all_output


def test_cli_can_disable_failure_artifacts(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailedBrowserManager:
        async def __aenter__(self) -> FailedBrowserManager:
            raise RuntimeError("controlled failure")

        async def __aexit__(self, *exc_info: object) -> None:
            return None

    monkeypatch.setattr(cli, "BrowserManager", FailedBrowserManager)
    database = tmp_path / "without-artifacts.sqlite3"
    exit_code = main(
        [
            "run",
            "--url",
            "https://catalog.example/items",
            "--job-id",
            "opt-out-job",
            "--database",
            str(database),
            "--no-failure-artifacts",
            "--output-format",
            "json",
        ]
    )

    summary = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert summary["failure_artifact_manifest"] is None
    assert not (tmp_path / "failure-artifacts").exists()


def test_event_logging_failure_does_not_replace_original_execution_failure(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailedBrowserManager:
        async def __aenter__(self) -> FailedBrowserManager:
            raise RuntimeError("original execution failure")

        async def __aexit__(self, *exc_info: object) -> None:
            return None

    monkeypatch.setattr(cli, "BrowserManager", FailedBrowserManager)
    event_path = tmp_path / "events-directory"
    event_path.mkdir()
    exit_code = main(
        [
            "run",
            "--url",
            "https://catalog.example/items",
            "--job-id",
            "event-failure-job",
            "--database",
            str(tmp_path / "event-failure.sqlite3"),
            "--events-jsonl",
            str(event_path),
            "--output-format",
            "json",
        ]
    )

    output = capsys.readouterr()
    summary = json.loads(output.out)
    assert exit_code == 1
    assert summary["outcome"] == "failed"
    assert summary["error"] == "original execution failure"
    assert summary["observability_errors"] == 1


def test_invalid_command_input_has_a_distinct_exit_code(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["run", "--url", "not-a-url"]) == 64

    output = capsys.readouterr()
    assert output.out == ""
    assert "--url must be an absolute HTTP or HTTPS URL" in output.err

    assert main(["run", "--url", "https://catalog.example", "--catalog-testid", " "]) == 64
    assert "catalog selector values must not be empty" in capsys.readouterr().err

    assert (
        main(
            [
                "run",
                "--url",
                "https://catalog.example",
                "--item-id-attribute",
                "data-[invalid]",
            ]
        )
        == 64
    )
    assert "valid HTML attribute name" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("cancel", "expected_code", "expected_outcome", "expected_state"),
    [
        (False, 1, "failed", JobState.FAILED),
        (True, 130, "cancelled", JobState.CANCELLED),
    ],
)
def test_execution_failure_and_cancellation_have_distinct_exit_codes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    cancel: bool,
    expected_code: int,
    expected_outcome: str,
    expected_state: JobState,
) -> None:
    class FakePage:
        def on(self, event: str, callback: object) -> None:
            del event, callback

        async def goto(self, url: str) -> None:
            if cancel:
                raise asyncio.CancelledError
            raise RuntimeError("browser unavailable")

    class FakeBrowserJobContext:
        async def __aenter__(self) -> FakeBrowserJobContext:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        page = FakePage()

    class FakeBrowserManager:
        async def __aenter__(self) -> FakeBrowserManager:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        def open_job(self) -> FakeBrowserJobContext:
            return FakeBrowserJobContext()

    monkeypatch.setattr(cli, "BrowserManager", FakeBrowserManager)
    database = tmp_path / "failed-job.sqlite3"
    exit_code = main(
        [
            "run",
            "--url",
            "https://catalog.example/items",
            "--job-id",
            "failed-job",
            "--database",
            str(database),
            "--output-format",
            "json",
        ]
    )

    output = capsys.readouterr()
    summary = json.loads(output.out)
    assert exit_code == expected_code
    assert summary["outcome"] == expected_outcome
    assert summary["checkpoint_page"] == 0
    assert output.err.startswith("error:")

    async def read_state() -> None:
        job = await SQLiteStore(database).get_job("failed-job")
        assert job is not None and job.state is expected_state

    asyncio.run(read_state())


def test_completed_compatible_redelivery_returns_without_opening_browser(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "completed.sqlite3"
    url = "https://catalog.example/items?category=books"

    async def create_completed_job() -> None:
        store = SQLiteStore(database)
        await store.initialize()
        job = JobSpec(
            job_id="completed-job",
            target=TargetConfig(name="catalog", base_url="https://catalog.example"),
            target_url=url,
            page_limit=5,
        )
        await store.create_job(job, selector_identity=cli._selector_identity(CatalogSelectors()))
        await store.set_job_state("completed-job", JobState.COMPLETED)

    asyncio.run(create_completed_job())

    def browser_must_not_open() -> None:
        pytest.fail("completed compatible redelivery opened a browser")

    monkeypatch.setattr(cli, "BrowserManager", browser_must_not_open)
    exit_code = main(
        [
            "run",
            "--url",
            url,
            "--job-id",
            "completed-job",
            "--database",
            str(database),
            "--page-limit",
            "10",
            "--retry-max-attempts",
            "1",
            "--job-timeout-seconds",
            "120",
            "--operation-timeout-seconds",
            "30",
            "--output-format",
            "json",
        ]
    )
    output = capsys.readouterr()
    summary = json.loads(output.out)
    assert exit_code == 0
    assert summary["outcome"] == "completed"
    assert summary["end_reason"] == "already_completed"
    assert output.err == ""


@pytest.mark.parametrize(
    ("url", "selector", "expected_error"),
    [
        (
            "https://catalog.example/items?category=music",
            None,
            "belongs to a different target",
        ),
        (
            "https://catalog.example/items?category=books",
            "other-catalog",
            "different catalog selectors",
        ),
    ],
)
def test_incompatible_job_id_reuse_is_rejected_actionably(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    selector: str | None,
    expected_error: str,
) -> None:
    database = tmp_path / "incompatible.sqlite3"
    original_url = "https://catalog.example/items?category=books"

    async def create_job() -> None:
        store = SQLiteStore(database)
        await store.initialize()
        job = JobSpec(
            job_id="fixed-job-id",
            target=TargetConfig(name="catalog", base_url="https://catalog.example"),
            target_url=original_url,
            page_limit=5,
        )
        await store.create_job(job, selector_identity=cli._selector_identity(CatalogSelectors()))

    asyncio.run(create_job())
    monkeypatch.setattr(cli, "BrowserManager", lambda: pytest.fail("browser must not open"))
    arguments = [
        "run",
        "--url",
        url,
        "--job-id",
        "fixed-job-id",
        "--database",
        str(database),
        "--output-format",
        "json",
    ]
    if selector:
        arguments.extend(["--catalog-testid", selector])

    assert main(arguments) == 1
    output = capsys.readouterr()
    assert expected_error in output.err


def test_concurrent_active_delivery_of_one_job_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered_browser = asyncio.Event()
    release_browser = asyncio.Event()

    class PausedBrowserManager:
        async def __aenter__(self) -> PausedBrowserManager:
            entered_browser.set()
            await release_browser.wait()
            raise RuntimeError("test worker stopped")

        async def __aexit__(self, *exc_info: object) -> None:
            return None

    monkeypatch.setattr(cli, "BrowserManager", PausedBrowserManager)
    arguments = [
        "run",
        "--url",
        "https://catalog.example/items",
        "--job-id",
        "active-job",
        "--database",
        str(tmp_path / "active.sqlite3"),
        "--output-format",
        "json",
    ]
    options = cli._options_from_args(cli.build_parser().parse_args(arguments))

    async def run() -> None:
        first_delivery = asyncio.create_task(cli._execute(options))
        await asyncio.wait_for(entered_browser.wait(), timeout=5)
        second_delivery = await cli._execute(options)
        assert second_delivery[0] == 1
        assert second_delivery[2] is not None
        assert "already active in this process" in second_delivery[2]
        release_browser.set()
        first_result = await first_delivery
        assert first_result[0] == 1

    asyncio.run(run())


def test_human_diagnostics_are_separate_from_machine_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    summary = {
        "job_id": "job-001",
        "target": "catalog",
        "outcome": "failed",
        "checkpoint_page": 2,
        "pages_committed": 2,
        "item_count": 7,
        "end_reason": None,
        "database": "data.sqlite3",
        "error": "target unavailable",
        "selector_fallbacks": ["next_page:role=button[name='Next page']"],
    }

    _write_output("json", summary, "target unavailable")
    machine_output = capsys.readouterr()
    assert json.loads(machine_output.out) == summary
    assert machine_output.err == "error: target unavailable\n"

    _write_output("human", summary, "target unavailable")
    human_output = capsys.readouterr()
    assert "Outcome: failed" in human_output.out
    assert "Committed pages: 2" in human_output.out
    assert "Selector fallbacks: next_page:role=button[name='Next page']" in human_output.out
    assert not human_output.out.startswith("{")
    assert human_output.err == "error: target unavailable\n"
