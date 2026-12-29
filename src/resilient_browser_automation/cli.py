"""Command-line entry point for bounded catalog job execution."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import signal
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Never, TypeVar, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, StorageState

from resilient_browser_automation import __version__
from resilient_browser_automation.authentication import BrowserAuthenticator
from resilient_browser_automation.browser import BrowserManager
from resilient_browser_automation.catalog import CatalogAdapter, CatalogRecord, CatalogSelectors
from resilient_browser_automation.config import (
    ConfigurationError,
    JobSpec,
    RetrySettings,
    TargetConfig,
    WorkerConfig,
)
from resilient_browser_automation.errors import (
    AutomationError,
    BrowserInfrastructureError,
    BrowserRestartBudgetExceeded,
    ErrorCode,
    PermanentTargetError,
    TransientTargetError,
)
from resilient_browser_automation.events import ExecutionEventLog, redact_sensitive_text
from resilient_browser_automation.failure_artifacts import FailureArtifactCapture
from resilient_browser_automation.gauntlet_evidence import GauntletEvidenceRecorder
from resilient_browser_automation.rate_limiting import limiter_for_target
from resilient_browser_automation.results import JobOutcome
from resilient_browser_automation.retry import RetryPolicy
from resilient_browser_automation.storage import JobState, SQLiteStore, StoredJob

_INVALID_INPUT = 64
_EXECUTION_FAILURE = 1
_INCOMPLETE = 2
_CANCELLED = 130
_CLEANUP_BOUND_SECONDS = 25.0
_T = TypeVar("_T")


class _InvalidInputError(Exception):
    pass


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.print_usage(sys.stderr)
        raise _InvalidInputError(message)


@dataclass(frozen=True, slots=True)
class _RunOptions:
    job: JobSpec
    database: Path
    selectors: CatalogSelectors
    output_format: str
    worker: WorkerConfig
    max_login_attempts: int
    resume: bool
    requested_page_limit: int | None
    resume_page_parameter: str | None
    resume_drop_query_parameters: tuple[str, ...]
    resume_allow_query_changes: tuple[str, ...]
    browser_restart_max_attempts: int = 2
    failure_artifacts_enabled: bool = True
    failure_artifacts_dir: Path | None = None
    failure_artifact_timeout_seconds: float = 3.0
    failure_artifact_max_bytes: int = 5 * 1024 * 1024
    failure_artifact_retention: int = 20
    gauntlet_evidence_path: Path | None = None
    gauntlet_level: int | None = None
    gauntlet_run_id: str | None = None


@dataclass(frozen=True, slots=True)
class _BatchEntry:
    line_number: int
    options: _RunOptions | None
    error: str | None = None
    job_id: str | None = None


def _positive_integer(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive integer") from error
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _nonnegative_integer(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a nonnegative integer") from error
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be a nonnegative integer")
    return parsed


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive finite number") from error
    if parsed <= 0 or not math.isfinite(parsed):
        raise argparse.ArgumentTypeError("must be a positive finite number")
    return parsed


def _nonnegative_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a nonnegative finite number") from error
    if parsed < 0 or not math.isfinite(parsed):
        raise argparse.ArgumentTypeError("must be a nonnegative finite number")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level command parser."""

    parser = _ArgumentParser(
        prog="resilient-browser-automation",
        description="Run a browser-based catalog collection job.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_ArgumentParser)
    run = commands.add_parser("run", help="collect one catalog into SQLite")
    run.add_argument("--url", required=True, help="absolute catalog URL")
    _add_execution_options(run)
    run.add_argument(
        "--gauntlet-evidence",
        type=Path,
        help="write schema v1 evidence from observed Test Stand browser activity",
    )
    run.add_argument("--gauntlet-level", type=int, choices=range(1, 11))

    batch = commands.add_parser("run-batch", help="collect jobs from a JSON Lines file")
    batch.add_argument("--input", required=True, type=Path, help="UTF-8 JSON Lines job input")
    batch.add_argument(
        "--max-concurrency",
        type=_positive_integer,
        default=4,
        help="maximum number of active jobs (default: 4)",
    )
    batch.add_argument(
        "--max-queued",
        type=_positive_integer,
        default=8,
        help="maximum number of waiting jobs (default: 8)",
    )
    _add_execution_options(batch)
    return parser


def _add_execution_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--job-id", help="stable job identity (generated when omitted)")
    parser.add_argument("--target-name", default="catalog", help="short target label")
    parser.add_argument("--database", type=Path, default=Path("automation.sqlite3"))
    parser.add_argument(
        "--events-jsonl",
        type=Path,
        help="append structured execution events to this JSON Lines file",
    )
    parser.add_argument("--page-limit", type=_positive_integer)
    parser.add_argument(
        "--resume", action="store_true", help="continue an existing job from its SQLite checkpoint"
    )
    parser.add_argument(
        "--resume-page-parameter",
        help="target query parameter that directly loads a page for retries or resume",
    )
    parser.add_argument(
        "--resume-drop-query-parameter",
        action="append",
        default=[],
        help="explicitly omit a target query parameter when resuming; repeat as needed",
    )
    parser.add_argument(
        "--resume-allow-query-change",
        action="append",
        default=[],
        help="allow the supplied URL to change this query parameter's value when resuming",
    )
    parser.add_argument("--job-timeout-seconds", type=_positive_float, default=300.0)
    parser.add_argument("--operation-timeout-seconds", type=_positive_float, default=30.0)
    parser.add_argument(
        "--shutdown-grace-seconds",
        type=_nonnegative_float,
        default=10.0,
        help="time to finish active work after a shutdown signal (default: 10)",
    )
    parser.add_argument(
        "--target-min-interval-seconds",
        type=_nonnegative_float,
        default=0.25,
        help="minimum delay between catalog operations to the same origin (default: 0.25)",
    )
    parser.add_argument("--retry-max-attempts", type=_positive_integer, default=3)
    parser.add_argument("--retry-initial-delay-seconds", type=_positive_float, default=0.5)
    parser.add_argument("--retry-max-delay-seconds", type=_positive_float, default=30.0)
    parser.add_argument("--retry-multiplier", type=_positive_float, default=2.0)
    parser.add_argument(
        "--browser-restart-max-attempts",
        type=_nonnegative_integer,
        default=2,
        help="maximum browser infrastructure restarts per job (default: 2)",
    )
    parser.add_argument(
        "--failure-artifacts-dir",
        type=Path,
        help="directory for terminal failure bundles (default: database sibling)",
    )
    parser.add_argument(
        "--no-failure-artifacts",
        action="store_true",
        help="disable terminal failure artifact capture",
    )
    parser.add_argument("--failure-artifact-timeout-seconds", type=_positive_float, default=3.0)
    parser.add_argument(
        "--failure-artifact-max-bytes", type=_positive_integer, default=5 * 1024 * 1024
    )
    parser.add_argument("--failure-artifact-retention", type=_positive_integer, default=20)
    parser.add_argument("--login-max-attempts", type=_positive_integer, default=2)
    parser.add_argument("--output-format", choices=("human", "json"), default="human")
    parser.add_argument("--catalog-testid", default="catalog")
    parser.add_argument("--item-testid", default="catalog-item")
    parser.add_argument("--item-id-attribute", default="data-item-id")
    parser.add_argument("--name-testid", default="item-name")
    parser.add_argument("--price-testid", default="item-price")
    parser.add_argument("--next-page-testid", default="next-page")


def _options_from_args(args: argparse.Namespace) -> _RunOptions:
    try:
        parts = urlsplit(args.url)
    except ValueError as error:
        raise ConfigurationError("--url is malformed") from error
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise ConfigurationError("--url must be an absolute HTTP or HTTPS URL")
    try:
        origin = f"{parts.scheme}://{parts.netloc}"
    except ValueError as error:
        raise ConfigurationError("--url is malformed") from error
    target = TargetConfig(
        name=args.target_name,
        base_url=origin,
        username=os.environ.get("RBA_TARGET_USERNAME"),
        password=os.environ.get("RBA_TARGET_PASSWORD"),
    )
    job = JobSpec(
        job_id=args.job_id or str(uuid4()),
        target=target,
        target_url=args.url,
        page_limit=args.page_limit or 20,
    )
    if args.resume and not args.job_id:
        raise ConfigurationError("--resume requires an existing --job-id")
    if not args.resume and (args.resume_drop_query_parameter or args.resume_allow_query_change):
        raise ConfigurationError("resume URL options require --resume")
    evidence_path = getattr(args, "gauntlet_evidence", None)
    gauntlet_level = getattr(args, "gauntlet_level", None)
    gauntlet_run_id: str | None = None
    if (evidence_path is None) != (gauntlet_level is None):
        raise ConfigurationError("--gauntlet-evidence and --gauntlet-level must be used together")
    if evidence_path is not None:
        try:
            gauntlet_run_id = GauntletEvidenceRecorder.run_id_from_url(args.url)
        except ValueError as error:
            raise ConfigurationError(str(error)) from error
    if args.resume_page_parameter and not args.resume_page_parameter.strip():
        raise ConfigurationError("--resume-page-parameter must not be empty")
    selectors = CatalogSelectors(
        catalog=args.catalog_testid,
        item=args.item_testid,
        item_id_attribute=args.item_id_attribute,
        item_name=args.name_testid,
        item_price=args.price_testid,
        next_page=args.next_page_testid,
    )
    worker = WorkerConfig(
        job_timeout_seconds=args.job_timeout_seconds,
        operation_timeout_seconds=args.operation_timeout_seconds,
        target_min_interval_seconds=args.target_min_interval_seconds,
        retry=RetrySettings(
            max_attempts=args.retry_max_attempts,
            initial_delay_seconds=args.retry_initial_delay_seconds,
            max_delay_seconds=args.retry_max_delay_seconds,
            multiplier=args.retry_multiplier,
        ),
    )
    return _RunOptions(
        job,
        args.database,
        selectors,
        args.output_format,
        worker,
        args.login_max_attempts,
        args.resume,
        args.page_limit,
        args.resume_page_parameter,
        tuple(args.resume_drop_query_parameter),
        tuple(args.resume_allow_query_change),
        args.browser_restart_max_attempts,
        not args.no_failure_artifacts,
        args.failure_artifacts_dir
        or (
            Path(os.environ["RBA_FAILURE_ARTIFACTS_DIR"])
            if os.environ.get("RBA_FAILURE_ARTIFACTS_DIR")
            else None
        ),
        args.failure_artifact_timeout_seconds,
        args.failure_artifact_max_bytes,
        args.failure_artifact_retention,
        evidence_path,
        gauntlet_level,
        gauntlet_run_id,
    )


def _options_from_batch_record(
    args: argparse.Namespace, record: object, line_number: int
) -> _RunOptions:
    if not isinstance(record, Mapping):
        raise ConfigurationError("each input line must contain a JSON object")
    allowed_keys = {"job_id", "url", "target_name", "page_limit"}
    unknown = set(record) - allowed_keys
    if unknown:
        raise ConfigurationError(f"unknown fields: {', '.join(sorted(map(str, unknown)))}")
    job_id = record.get("job_id")
    url = record.get("url")
    if not isinstance(job_id, str) or not job_id.strip():
        raise ConfigurationError("job_id must be a non-empty string")
    if not isinstance(url, str) or not url:
        raise ConfigurationError("url must be a non-empty string")
    target_name = record.get("target_name", args.target_name)
    if not isinstance(target_name, str):
        raise ConfigurationError("target_name must be a string")
    page_limit = record.get("page_limit", args.page_limit)
    if page_limit is not None and (
        isinstance(page_limit, bool) or not isinstance(page_limit, int) or page_limit <= 0
    ):
        raise ConfigurationError("page_limit must be a positive integer")

    job_args = argparse.Namespace(**vars(args))
    job_args.url = url
    job_args.job_id = job_id
    job_args.target_name = target_name
    job_args.page_limit = page_limit
    try:
        return _options_from_args(job_args)
    except ConfigurationError as error:
        raise ConfigurationError(f"invalid job record on line {line_number}: {error}") from error


async def _execute_batch(
    args: argparse.Namespace,
    *,
    shutdown_requested: asyncio.Event | None = None,
    event_log: ExecutionEventLog | None = None,
    run_id: str | None = None,
) -> int:
    """Run JSON Lines input with fixed workers and a bounded queue."""

    event_log = event_log or ExecutionEventLog(None)
    run_id = run_id or str(uuid4())

    try:
        input_file = args.input.open("r", encoding="utf-8")
    except OSError as error:
        raise ConfigurationError(f"cannot open batch input {args.input}: {error}") from error

    queue: asyncio.Queue[_BatchEntry | None] = asyncio.Queue(maxsize=args.max_queued)
    had_errors = False

    async def read_line() -> str:
        operation = asyncio.create_task(asyncio.to_thread(input_file.readline))
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(operation)
            except Exception:
                pass
            raise

    async def enqueue(entry: _BatchEntry | None) -> bool:
        if shutdown_requested is None or entry is None:
            await queue.put(entry)
            return True
        put_task = asyncio.create_task(queue.put(entry))
        shutdown_task = asyncio.create_task(shutdown_requested.wait())
        try:
            done, _ = await asyncio.wait(
                {put_task, shutdown_task}, return_when=asyncio.FIRST_COMPLETED
            )
        except BaseException:
            put_task.cancel()
            shutdown_task.cancel()
            await asyncio.gather(put_task, shutdown_task, return_exceptions=True)
            raise
        if put_task in done:
            shutdown_task.cancel()
            await asyncio.gather(shutdown_task, return_exceptions=True)
            return True
        put_task.cancel()
        await asyncio.gather(put_task, return_exceptions=True)
        return False

    async def produce() -> None:
        nonlocal had_errors
        try:
            with input_file:
                line_number = 0
                while shutdown_requested is None or not shutdown_requested.is_set():
                    line = await read_line()
                    if line == "":
                        break
                    if shutdown_requested is not None and shutdown_requested.is_set():
                        break
                    line_number += 1
                    if not line.strip():
                        continue
                    try:
                        record = json.loads(line)
                        options = _options_from_batch_record(args, record, line_number)
                        entry = _BatchEntry(line_number, options, job_id=options.job.job_id)
                    except (json.JSONDecodeError, ConfigurationError) as error:
                        had_errors = True
                        entry = _BatchEntry(line_number, None, str(error))
                    if not await enqueue(entry):
                        break
        except (OSError, UnicodeError) as error:
            had_errors = True
            _write_batch_diagnostic(f"cannot read batch input {args.input}: {error}")
        finally:
            for _ in range(args.max_concurrency):
                await queue.put(None)

    async def consume() -> None:
        nonlocal had_errors
        while True:
            entry = await queue.get()
            try:
                if entry is None:
                    return
                if entry.options is None:
                    had_errors = True
                    summary = {
                        "job_id": entry.job_id or f"line-{entry.line_number}",
                        "target": args.target_name,
                        "outcome": "invalid_input",
                        "checkpoint_page": 0,
                        "pages_committed": 0,
                        "item_count": 0,
                        "end_reason": None,
                        "database": str(args.database),
                        "error": entry.error,
                        "error_code": None,
                        "browser_restarts": 0,
                        "run_id": run_id,
                        "unique_records_saved": 0,
                        "raw_records_extracted": 0,
                        "retry_count": 0,
                        "recovery_count": 0,
                        "duration_ms": 0,
                        "completed": False,
                        "observability_errors": event_log.failures,
                        "selector_fallbacks": [],
                        "input_line": entry.line_number,
                    }
                    _write_batch_output(args, summary, entry.error)
                    continue
                try:
                    exit_code, summary, diagnostic = await _execute(
                        entry.options,
                        propagate_cancellation=True,
                        event_log=event_log,
                        run_id=run_id,
                    )
                except Exception as error:
                    exit_code = _EXECUTION_FAILURE
                    diagnostic = redact_sensitive_text(str(error) or type(error).__name__)
                    summary = _summary(
                        entry.options.job,
                        entry.options.database,
                        outcome=JobOutcome.FAILED,
                        error=diagnostic,
                        run_id=run_id,
                        observability_errors=event_log.failures,
                    )
                if exit_code != 0:
                    had_errors = True
                summary["input_line"] = entry.line_number
                _write_batch_output(args, summary, diagnostic)
            finally:
                queue.task_done()

    producer = asyncio.create_task(produce())
    consumers = [asyncio.create_task(consume()) for _ in range(args.max_concurrency)]
    tasks = [producer, *consumers]
    try:
        await producer
        await queue.join()
        await asyncio.gather(*consumers)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    return _EXECUTION_FAILURE if had_errors else 0


def _write_batch_output(
    args: argparse.Namespace, summary: dict[str, Any], diagnostic: str | None
) -> None:
    if args.output_format == "json":
        print(json.dumps(summary, sort_keys=True, separators=(",", ":")))
    else:
        print(
            f"Input line {summary['input_line']}: job {summary['job_id']} "
            f"({summary['target']}) — {summary['outcome']}"
        )
    _write_batch_diagnostic(diagnostic)


def _write_batch_diagnostic(diagnostic: str | None) -> None:
    if diagnostic:
        print(f"error: {diagnostic}", file=sys.stderr)


def _summary(
    job: JobSpec,
    database: Path,
    *,
    outcome: JobOutcome,
    checkpoint_page: int = 0,
    item_count: int = 0,
    end_reason: str | None = None,
    error: str | None = None,
    error_code: ErrorCode | None = None,
    browser_restarts: int = 0,
    selector_fallbacks: tuple[str, ...] = (),
    run_id: str | None = None,
    raw_records_extracted: int = 0,
    retry_count: int = 0,
    recovery_count: int = 0,
    duration_ms: int = 0,
    observability_errors: int = 0,
    failure_artifact_manifest: str | None = None,
    artifact_warning: str | None = None,
    gauntlet_evidence: str | None = None,
    gauntlet_evidence_warning: str | None = None,
) -> dict[str, Any]:
    return {
        "job_id": job.job_id,
        "target": job.target.name,
        "outcome": outcome.value,
        "checkpoint_page": checkpoint_page,
        "pages_committed": checkpoint_page,
        "item_count": item_count,
        "end_reason": end_reason,
        "database": str(database),
        "error": error,
        "error_code": error_code.value if error_code is not None else None,
        "browser_restarts": browser_restarts,
        "run_id": run_id,
        "unique_records_saved": (None if outcome is JobOutcome.CANCELLED else item_count),
        "raw_records_extracted": raw_records_extracted,
        "retry_count": retry_count,
        "recovery_count": recovery_count,
        "duration_ms": duration_ms,
        "completed": outcome is JobOutcome.COMPLETED,
        "observability_errors": observability_errors,
        "selector_fallbacks": list(selector_fallbacks),
        "failure_artifact_manifest": failure_artifact_manifest,
        "artifact_warning": artifact_warning,
        "gauntlet_evidence": gauntlet_evidence,
        "gauntlet_evidence_warning": gauntlet_evidence_warning,
    }


def _selector_identity(selectors: CatalogSelectors) -> str:
    return json.dumps(asdict(selectors), sort_keys=True, separators=(",", ":"))


def _is_browser_loss_error(error: PlaywrightError) -> bool:
    """Recognize Playwright's explicit closed-target and disconnected-driver errors."""

    message = str(error).casefold()
    return any(
        marker in message
        for marker in (
            "target page, context or browser has been closed",
            "browser has been closed",
            "context has been closed",
            "connection closed",
            "browser disconnected",
        )
    )


async def _execute(
    options: _RunOptions,
    *,
    propagate_cancellation: bool = False,
    event_log: ExecutionEventLog | None = None,
    run_id: str | None = None,
) -> tuple[int, dict[str, Any], str | None]:
    event_log = event_log or ExecutionEventLog(None)
    run_id = run_id or str(uuid4())
    store = SQLiteStore(options.database)
    claimed = False
    owned = False
    try:
        await store.claim_active_job(options.job.job_id)
        claimed = True
        await store.acquire_database_ownership()
        owned = True
    except asyncio.CancelledError:
        if claimed:
            await store.release_active_job(options.job.job_id)
        raise
    except Exception as error:
        if claimed:
            await store.release_active_job(options.job.job_id)
        diagnostic = redact_sensitive_text(str(error) or type(error).__name__)
        return (
            _EXECUTION_FAILURE,
            _summary(
                options.job,
                options.database,
                outcome=JobOutcome.FAILED,
                error=diagnostic,
                run_id=run_id,
                observability_errors=event_log.failures,
            ),
            diagnostic,
        )

    try:
        return await _execute_owned(
            options,
            store,
            propagate_cancellation=propagate_cancellation,
            event_log=event_log,
            run_id=run_id,
        )
    finally:
        try:
            if owned:
                await store.release_database_ownership()
        finally:
            if claimed:
                await store.release_active_job(options.job.job_id)


async def _execute_owned(
    options: _RunOptions,
    store: SQLiteStore,
    *,
    propagate_cancellation: bool = False,
    event_log: ExecutionEventLog,
    run_id: str,
) -> tuple[int, dict[str, Any], str | None]:
    job_started_at = time.monotonic()
    job = options.job
    created = False
    new_job_insert_started = False
    outcome = JobOutcome.FAILED
    end_reason: str | None = None
    selector_fallbacks: tuple[str, ...] = ()
    error_message: str | None = None
    error_code: ErrorCode | None = None
    browser_restarts = 0
    raw_records_extracted = 0
    retry_count = 0
    recovery_count = 0
    attempt_count = 0
    attempt_started_at = job_started_at
    checkpoint_page = 0
    browser_state: StorageState | None = None
    active_capture: FailureArtifactCapture | None = None
    artifact_manifest: str | None = None
    artifact_warning: str | None = None
    terminal_error: BaseException | None = None
    evidence_recorder: GauntletEvidenceRecorder | None = None
    evidence_path: str | None = None
    evidence_warning: str | None = None
    exit_code = _EXECUTION_FAILURE

    try:
        if options.gauntlet_evidence_path is not None:
            try:
                evidence_recorder = GauntletEvidenceRecorder(
                    path=options.gauntlet_evidence_path,
                    level=cast(int, options.gauntlet_level),
                    run_id=cast(str, options.gauntlet_run_id),
                )
            except (OSError, ValueError, json.JSONDecodeError) as error:
                evidence_warning = (
                    "Gauntlet evidence could not be initialized "
                    f"({type(error).__name__}); execution continued"
                )
        await store.initialize()
        initial_page = 1
        navigation_url = job.target_url
        selector_identity = _selector_identity(options.selectors)
        stored_job = await store.get_job(job.job_id)
        if options.resume:
            if stored_job is None:
                raise ConfigurationError(f"cannot resume missing job {job.job_id!r}")
            _validate_job_compatibility(
                stored_job,
                job,
                selector_identity,
                ignored_parameters=(
                    set(options.resume_drop_query_parameters)
                    | set(options.resume_allow_query_changes)
                ),
            )
            if stored_job.state is JobState.COMPLETED:
                raise ConfigurationError(f"job {job.job_id!r} is already completed")
            checkpoint_page = stored_job.checkpoint_page
            recovery_count += 1
            page_limit = options.requested_page_limit or stored_job.page_limit
            if page_limit < checkpoint_page:
                raise ConfigurationError(
                    "resume page limit cannot be lower than the committed checkpoint"
                )
            await store.update_page_limit(job.job_id, page_limit)
            start_page = checkpoint_page + 1
            navigation_url = _resume_navigation_url(
                job.target_url,
                dropped_parameters=set(options.resume_drop_query_parameters),
                page_parameter=options.resume_page_parameter,
                page_number=start_page,
            )
            initial_page = start_page if options.resume_page_parameter else 1
            job = JobSpec(
                job_id=job.job_id,
                target=job.target,
                target_url=stored_job.target_url,
                page_limit=page_limit,
            )
        else:
            if stored_job is not None:
                _validate_job_compatibility(stored_job, job, selector_identity)
                if stored_job.state is JobState.COMPLETED:
                    item_count = len(await store.get_records(job.job_id))
                    event_log.emit("job_already_completed", job_id=job.job_id, run_id=run_id)
                    return (
                        0,
                        _summary(
                            job,
                            options.database,
                            outcome=JobOutcome.COMPLETED,
                            checkpoint_page=stored_job.checkpoint_page,
                            item_count=item_count,
                            end_reason="already_completed",
                            run_id=run_id,
                            duration_ms=max(0, round((time.monotonic() - job_started_at) * 1000)),
                            observability_errors=event_log.failures,
                        ),
                        None,
                    )
                raise ConfigurationError(
                    f"job {job.job_id!r} already exists with state "
                    f"{stored_job.state.value}; pass --resume to continue it"
                )
            new_job_insert_started = True
            await store.create_job(job, selector_identity=selector_identity)
            page_limit = job.page_limit
            start_page = 1
        created = True
        await store.set_job_state(job.job_id, JobState.RUNNING)
        if evidence_recorder is not None and options.resume:
            evidence_recorder.begin_resume(checkpoint_page, start_page)
        event_log.emit("job_started", job_id=job.job_id, run_id=run_id)
        if options.resume:
            event_log.emit(
                "job_resumed",
                job_id=job.job_id,
                run_id=run_id,
                page=checkpoint_page,
            )

        async def collect_browser_job() -> tuple[str, tuple[str, ...]]:
            nonlocal attempt_count, attempt_started_at, active_capture
            nonlocal start_page, initial_page, navigation_url
            nonlocal browser_state
            if options.resume_page_parameter and checkpoint_page >= start_page:
                start_page = checkpoint_page + 1
                initial_page = start_page
                navigation_url = _resume_navigation_url(
                    job.target_url,
                    dropped_parameters=set(options.resume_drop_query_parameters),
                    page_parameter=options.resume_page_parameter,
                    page_number=start_page,
                )
            attempt_count += 1
            attempt_started_at = time.monotonic()
            event_log.emit(
                "attempt_started",
                job_id=job.job_id,
                run_id=run_id,
                attempt=attempt_count,
                page=start_page,
            )
            target_limiter = limiter_for_target(
                job.target.base_url, options.worker.target_min_interval_seconds
            )
            capture: FailureArtifactCapture | None = None
            page_ref = None
            context_ref = None
            if options.failure_artifacts_enabled:
                if active_capture is not None:
                    await active_capture.discard()
                capture_root = options.failure_artifacts_dir or (
                    options.database.parent / "failure-artifacts"
                )
                capture = FailureArtifactCapture(
                    root=capture_root,
                    job_id=job.job_id,
                    run_id=run_id,
                    attempt=attempt_count,
                    target_name=job.target.name,
                    timeout_seconds=options.failure_artifact_timeout_seconds,
                    max_file_bytes=options.failure_artifact_max_bytes,
                    retention_count=options.failure_artifact_retention,
                )
                active_capture = capture

            @asynccontextmanager
            async def browser_job_with_capture(browser: BrowserManager) -> Any:
                job_context = (
                    browser.open_job(storage_state=browser_state)
                    if browser_state is not None
                    else browser.open_job()
                )
                async with job_context as browser_job:
                    nonlocal page_ref, context_ref
                    page_ref = getattr(browser_job, "page", None)
                    context_ref = getattr(browser_job, "context", None)
                    if capture is not None and context_ref is not None:
                        await capture.start_trace(context_ref)
                    if evidence_recorder is not None and page_ref is not None:
                        evidence_recorder.attach(page_ref)
                    try:
                        yield browser_job
                    except BaseException:
                        if capture is not None:
                            await capture.capture_attempt(page_ref, context_ref)
                        raise
                    else:
                        if capture is not None:
                            await capture.stop_trace()

            try:
                async with BrowserManager() as browser:
                    async with browser_job_with_capture(browser) as browser_job:
                        authenticator = BrowserAuthenticator(
                            job.target.username,
                            job.target.password,
                            max_attempts=options.max_login_attempts,
                            timeout_ms=int(options.worker.operation_timeout_seconds * 1000),
                            on_login_success=(
                                evidence_recorder.record_login_success
                                if evidence_recorder is not None
                                else None
                            ),
                        )

                        async def authenticate(page: Page) -> None:
                            nonlocal browser_state
                            await authenticator.authenticate_if_required(page)
                            if options.resume_page_parameter:
                                browser_state = await browser_job.context.storage_state()

                        # Subscribe before navigation so an early API error retains Retry-After.
                        adapter = CatalogAdapter(
                            browser_job.page,
                            selectors=options.selectors,
                            on_authentication_required=authenticate,
                            before_operation=target_limiter.wait_turn,
                            on_rate_limited=lambda retry_after: target_limiter.extend_cooldown(
                                retry_after,
                                fallback_seconds=options.worker.retry.initial_delay_seconds,
                            ),
                            on_raw_item_ids=(
                                evidence_recorder.record_raw_item_ids
                                if evidence_recorder is not None
                                else None
                            ),
                            on_selector_fallback=(
                                evidence_recorder.record_selector_fallback
                                if evidence_recorder is not None
                                else None
                            ),
                        )
                        await target_limiter.wait_turn()
                        response = await browser_job.page.goto(navigation_url)
                        if response is None:
                            raise TransientTargetError("catalog navigation returned no response")
                        if response.status == 429 or 500 <= response.status <= 599:
                            retry_after = await response.header_value("Retry-After")
                            if response.status == 429:
                                target_limiter.extend_cooldown(
                                    retry_after,
                                    fallback_seconds=options.worker.retry.initial_delay_seconds,
                                )
                            raise TransientTargetError(
                                f"catalog navigation failed: HTTP {response.status}",
                                retry_after=retry_after,
                            )
                        if response.status >= 400:
                            raise PermanentTargetError(
                                f"catalog navigation failed: HTTP {response.status}"
                            )
                        await authenticate(browser_job.page)

                        async def persist_page(
                            page_number: int, records: tuple[CatalogRecord, ...]
                        ) -> None:
                            nonlocal raw_records_extracted, checkpoint_page
                            if evidence_recorder is not None:
                                evidence_recorder.record_checkpoint_before_resume(checkpoint_page)
                            raw_records_extracted += len(records)
                            event_log.emit(
                                "page_extracted",
                                job_id=job.job_id,
                                run_id=run_id,
                                attempt=attempt_count,
                                page=page_number,
                                count=len(records),
                            )
                            await store.save_page(job.job_id, page_number, records)
                            checkpoint_page = page_number
                            if evidence_recorder is not None:
                                evidence_recorder.record_page_committed(page_number)
                            event_log.emit(
                                "page_committed",
                                job_id=job.job_id,
                                run_id=run_id,
                                attempt=attempt_count,
                                page=page_number,
                                count=len(records),
                            )

                        result = await adapter.extract(
                            page_limit=page_limit,
                            start_page=start_page,
                            initial_page=initial_page,
                            on_page=persist_page,
                            on_reprocessed_page=(
                                evidence_recorder.record_reprocessed_page
                                if evidence_recorder is not None
                                else None
                            ),
                        )
                        return result.end_reason.value, result.fallbacks_used
                raise AssertionError("browser job exited without a collection result")
            except BaseException:
                if capture is not None and not capture.captured:
                    await capture.capture_attempt(page_ref, context_ref)
                raise

        while True:

            def report_retry(
                attempt: int,
                error: TransientTargetError,
                delay: float,
                duration_ms: int,
            ) -> None:
                nonlocal retry_count
                retry_count += 1
                event_log.emit(
                    "retry_scheduled",
                    job_id=job.job_id,
                    run_id=run_id,
                    attempt=attempt_count,
                    page=start_page,
                    failure_category=error.code.value,
                    duration_ms=duration_ms,
                    retry_delay_ms=round(delay * 1000),
                )

            def report_retry_wait(
                attempt: int,
                error: TransientTargetError,
                delay: float,
                actual_wait: float,
            ) -> None:
                del attempt, error, delay
                if evidence_recorder is not None:
                    evidence_recorder.record_retry_wait(actual_wait)

            try:
                end_reason, selector_fallbacks = await RetryPolicy(
                    options.worker.retry,
                    job_timeout_seconds=options.worker.job_timeout_seconds,
                    operation_timeout_seconds=options.worker.operation_timeout_seconds,
                    on_retry=report_retry,
                    on_retry_wait=report_retry_wait,
                    retry_key=(
                        (lambda: checkpoint_page) if options.resume_page_parameter else None
                    ),
                ).run(collect_browser_job)
                event_log.emit(
                    "attempt_succeeded",
                    job_id=job.job_id,
                    run_id=run_id,
                    attempt=attempt_count,
                    page=start_page,
                    duration_ms=max(0, round((time.monotonic() - attempt_started_at) * 1000)),
                )
                break
            except (BrowserInfrastructureError, PlaywrightError) as error:
                if isinstance(error, PlaywrightError):
                    if not _is_browser_loss_error(error):
                        raise
                    playwright_error = error
                    error = BrowserInfrastructureError("browser process or job context was lost")
                    error.__cause__ = playwright_error
                if browser_restarts >= options.browser_restart_max_attempts:
                    raise BrowserRestartBudgetExceeded(
                        "browser infrastructure restart budget exhausted "
                        f"after {browser_restarts} restart(s): {error}"
                    ) from error
                browser_restarts += 1
                recovery_count += 1
                checkpoint_page = await store.get_checkpoint(job.job_id)
                event_log.emit(
                    "browser_recovery_started",
                    job_id=job.job_id,
                    run_id=run_id,
                    attempt=attempt_count,
                    page=checkpoint_page,
                    failure_category=ErrorCode.BROWSER_INFRASTRUCTURE.value,
                )
                start_page = checkpoint_page + 1
                initial_page = start_page if options.resume_page_parameter else 1
                if options.resume_page_parameter:
                    navigation_url = _resume_navigation_url(
                        job.target_url,
                        dropped_parameters=set(options.resume_drop_query_parameters),
                        page_parameter=options.resume_page_parameter,
                        page_number=start_page,
                    )
                else:
                    navigation_url = job.target_url
                await asyncio.sleep(min(0.1 * 2 ** (browser_restarts - 1), 1.0))
        if end_reason == "page_limit":
            outcome = JobOutcome.INCOMPLETE
            exit_code = _INCOMPLETE
            await store.set_job_state(job.job_id, JobState.INCOMPLETE)
        else:
            outcome = JobOutcome.COMPLETED
            exit_code = 0
            await store.set_job_state(job.job_id, JobState.COMPLETED)
    except asyncio.CancelledError as cancellation:
        outcome = JobOutcome.CANCELLED
        exit_code = _CANCELLED
        error_message = "job cancelled"
        if active_capture is not None:
            try:
                await active_capture.discard()
            except Exception as cleanup_error:
                cancellation.add_note(
                    f"Artifact cleanup also failed ({type(cleanup_error).__name__})."
                )
        if new_job_insert_started and not created:
            try:
                created = await store.get_job(job.job_id) is not None
            except Exception:
                created = False
        if created:
            try:
                await asyncio.shield(store.set_job_state(job.job_id, JobState.CANCELLED))
            except Exception as state_error:
                cancellation.add_note(
                    f"Cancellation state could not be persisted ({type(state_error).__name__})."
                )
                error_message = redact_sensitive_text(
                    f"{error_message}; could not persist cancelled state: {state_error}"
                )
        if propagate_cancellation:
            raise
    except Exception as error:
        terminal_error = error
        outcome = JobOutcome.FAILED
        exit_code = _EXECUTION_FAILURE
        error_message = redact_sensitive_text(str(error) or type(error).__name__)
        if isinstance(error, AutomationError):
            error_code = error.code
        if created:
            try:
                await store.set_job_state(job.job_id, JobState.FAILED)
            except Exception as state_error:
                error_message = redact_sensitive_text(
                    f"{error_message}; could not persist failed state: {state_error}"
                )

    checkpoint_page = 0
    item_count = 0
    if created and outcome is not JobOutcome.CANCELLED:
        try:
            checkpoint_page = await store.get_checkpoint(job.job_id)
            item_count = len(await store.get_records(job.job_id))
        except Exception as error:
            error_message = redact_sensitive_text(
                f"{error_message}; could not read committed progress: {error}"
            )
            outcome = JobOutcome.FAILED
            exit_code = _EXECUTION_FAILURE
            if isinstance(error, AutomationError):
                error_code = error.code

    if outcome is JobOutcome.FAILED and options.failure_artifacts_enabled:
        if terminal_error is None:
            terminal_error = RuntimeError(error_message or "job failed")
        if active_capture is None:
            capture_root = options.failure_artifacts_dir or (
                options.database.parent / "failure-artifacts"
            )
            active_capture = FailureArtifactCapture(
                root=capture_root,
                job_id=job.job_id,
                run_id=run_id,
                attempt=max(1, attempt_count),
                target_name=job.target.name,
                timeout_seconds=options.failure_artifact_timeout_seconds,
                max_file_bytes=options.failure_artifact_max_bytes,
                retention_count=options.failure_artifact_retention,
            )
        try:
            artifact_manifest = await active_capture.publish(
                error=terminal_error,
                checkpoint_page=checkpoint_page,
            )
            artifact_warning = active_capture.warning
        except Exception as capture_error:
            artifact_warning = (
                "failure artifact capture failed "
                f"({type(capture_error).__name__}); original error was preserved"
            )

    if evidence_recorder is not None:
        evidence_recorder.finalize_progress(
            checkpoint_page=checkpoint_page,
            failed=outcome is JobOutcome.FAILED,
        )
        try:
            evidence_path = await evidence_recorder.write()
        except Exception as evidence_error:
            evidence_warning = (
                "Gauntlet evidence could not be written "
                f"({type(evidence_error).__name__}); observed job outcome was preserved"
            )

    terminal_event = {
        JobOutcome.COMPLETED: "job_completed",
        JobOutcome.INCOMPLETE: "job_incomplete",
        JobOutcome.CANCELLED: "job_cancelled",
        JobOutcome.FAILED: "job_failed",
    }[outcome]
    event_log.emit(
        terminal_event,
        job_id=job.job_id,
        run_id=run_id,
        attempt=attempt_count,
        page=checkpoint_page,
        failure_category=(
            error_code.value
            if error_code is not None
            else ("unexpected" if outcome is JobOutcome.FAILED else None)
        ),
        count=None if outcome is JobOutcome.CANCELLED else item_count,
        duration_ms=max(0, round((time.monotonic() - job_started_at) * 1000)),
    )

    return (
        exit_code,
        _summary(
            job,
            options.database,
            outcome=outcome,
            checkpoint_page=checkpoint_page,
            item_count=item_count,
            end_reason=end_reason,
            error=error_message,
            error_code=error_code,
            browser_restarts=browser_restarts,
            run_id=run_id,
            raw_records_extracted=raw_records_extracted,
            retry_count=retry_count,
            recovery_count=recovery_count,
            duration_ms=max(0, round((time.monotonic() - job_started_at) * 1000)),
            observability_errors=event_log.failures,
            selector_fallbacks=selector_fallbacks,
            failure_artifact_manifest=artifact_manifest,
            artifact_warning=artifact_warning,
            gauntlet_evidence=evidence_path,
            gauntlet_evidence_warning=evidence_warning,
        ),
        error_message,
    )


def _resume_identity(url: str, ignored_parameters: set[str]) -> tuple[object, ...]:
    parts = urlsplit(url)
    query = tuple(
        sorted(
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if key not in ignored_parameters
        )
    )
    return parts.scheme.casefold(), parts.netloc.casefold(), parts.path, query, parts.fragment


def _validate_job_compatibility(
    stored_job: StoredJob,
    job: JobSpec,
    selector_identity: str,
    *,
    ignored_parameters: set[str] | None = None,
) -> None:
    ignored = ignored_parameters or set()
    if stored_job.target_name != job.target.name or _resume_identity(
        stored_job.target_url, ignored
    ) != _resume_identity(job.target_url, ignored):
        raise ConfigurationError(
            f"job ID {job.job_id!r} belongs to a different target; "
            "use the original target or choose a new job ID"
        )
    if not stored_job.selector_identity:
        raise ConfigurationError(
            f"job ID {job.job_id!r} predates selector compatibility metadata; "
            "create a new job ID instead of reusing this state"
        )
    if stored_job.selector_identity != selector_identity:
        raise ConfigurationError(
            f"job ID {job.job_id!r} was created with different catalog selectors; "
            "restore the original selector options or choose a new job ID"
        )


def _resume_navigation_url(
    url: str,
    *,
    dropped_parameters: set[str],
    page_parameter: str | None,
    page_number: int,
) -> str:
    parts = urlsplit(url)
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key not in dropped_parameters and key != page_parameter
    ]
    if page_parameter:
        query.append((page_parameter, str(page_number)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


async def _wait_for_shutdown(
    work: asyncio.Task[_T],
    shutdown_requested: asyncio.Event,
    force_shutdown: asyncio.Event,
    grace_seconds: float,
) -> _T:
    """Allow work a grace interval after shutdown, then cancel and await it."""

    requested = asyncio.create_task(shutdown_requested.wait())
    forced = asyncio.create_task(force_shutdown.wait())
    try:
        done, _ = await asyncio.wait({work, requested}, return_when=asyncio.FIRST_COMPLETED)
        if work in done:
            return await work
        done, _ = await asyncio.wait(
            {work, forced},
            timeout=grace_seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if work in done:
            return await work
        work.cancel()
        return await work
    finally:
        for waiter in (requested, forced):
            if not waiter.done():
                waiter.cancel()
        await asyncio.gather(requested, forced, return_exceptions=True)


def _write_output(
    output_format: str,
    summary: dict[str, Any],
    diagnostic: str | None,
) -> None:
    if diagnostic:
        print(f"error: {diagnostic}", file=sys.stderr)
    if output_format == "json":
        print(json.dumps(summary, sort_keys=True, separators=(",", ":")))
        return
    print(f"Job: {summary['job_id']} ({summary['target']})")
    print(f"Outcome: {summary['outcome']}")
    print(f"Committed pages: {summary['pages_committed']}")
    print(f"Persisted items: {summary['item_count']}")
    selector_fallbacks = summary.get("selector_fallbacks", [])
    if selector_fallbacks:
        print(f"Selector fallbacks: {', '.join(selector_fallbacks)}")
    print(f"Database: {summary['database']}")


async def _run_command(
    args: argparse.Namespace,
    options: _RunOptions | None,
    *,
    event_log: ExecutionEventLog | None = None,
    run_id: str | None = None,
) -> tuple[int, dict[str, Any] | None, str | None]:
    """Run a CLI command with signal-aware intake stop and bounded grace."""

    loop = asyncio.get_running_loop()
    event_log = event_log or ExecutionEventLog(None)
    run_id = run_id or str(uuid4())
    shutdown_requested = asyncio.Event()
    force_shutdown = asyncio.Event()
    signal_count = 0
    original_handlers: dict[int, Any] = {}

    def handle_shutdown(signum: int, frame: object) -> None:
        del frame
        nonlocal signal_count
        signal_count += 1
        event = shutdown_requested if signal_count == 1 else force_shutdown
        loop.call_soon_threadsafe(event.set)

    supported_signals = [signal.SIGINT]
    for name in ("SIGTERM", "SIGBREAK"):
        signum = getattr(signal, name, None)
        if signum is not None and signum not in supported_signals:
            supported_signals.append(signum)
    for signum in supported_signals:
        try:
            original_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, handle_shutdown)
        except (OSError, ValueError):
            original_handlers.pop(signum, None)

    if args.command == "run-batch":
        work: asyncio.Task[Any] = asyncio.create_task(
            _execute_batch(
                args,
                shutdown_requested=shutdown_requested,
                event_log=event_log,
                run_id=run_id,
            )
        )
    else:
        if options is None:
            raise AssertionError("single-job command requires parsed run options")
        work = asyncio.create_task(_execute(options, event_log=event_log, run_id=run_id))

    try:
        result = await _wait_for_shutdown(
            work,
            shutdown_requested,
            force_shutdown,
            args.shutdown_grace_seconds,
        )
    except asyncio.CancelledError:
        if args.command == "run-batch":
            return _CANCELLED, None, "batch cancelled after shutdown grace period"
        raise
    finally:
        for signum, handler in original_handlers.items():
            signal.signal(signum, handler)
    if args.command == "run-batch":
        return cast(int, result), None, None
    return cast(tuple[int, dict[str, Any], str | None], result)


def main(argv: Sequence[str] | None = None) -> int:
    """Run a catalog job or a bounded batch and return a stable exit status."""

    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        options = None if args.command == "run-batch" else _options_from_args(args)
    except _InvalidInputError as error:
        print(f"error: {error}", file=sys.stderr)
        return _INVALID_INPUT
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return _INVALID_INPUT

    event_log = ExecutionEventLog(args.events_jsonl)
    run_id = str(uuid4())
    if args.command == "run-batch":
        try:
            exit_code, _, diagnostic = asyncio.run(
                _run_command(args, None, event_log=event_log, run_id=run_id)
            )
        finally:
            event_log.close()
        _write_batch_diagnostic(diagnostic)
        return exit_code

    if options is None:
        raise AssertionError("single-job command requires parsed run options")
    try:
        try:
            exit_code, summary, diagnostic = asyncio.run(
                _run_command(args, options, event_log=event_log, run_id=run_id)
            )
        except KeyboardInterrupt:
            summary = _summary(
                options.job,
                options.database,
                outcome=JobOutcome.CANCELLED,
                run_id=run_id,
            )
            diagnostic = "job cancelled"
            exit_code = _CANCELLED
        except (ConfigurationError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return _INVALID_INPUT
    finally:
        event_log.close()
    if summary is None:
        return exit_code
    summary["observability_errors"] = event_log.failures
    _write_output(options.output_format, summary, diagnostic)
    return exit_code
