"""Tests for safe, failure-isolated JSON Lines execution events."""

from __future__ import annotations

import json
from pathlib import Path

from resilient_browser_automation.events import ExecutionEventLog, redact_sensitive_text


def test_jsonl_events_include_correlation_and_timing_without_freeform_fields(
    tmp_path: Path,
) -> None:
    event_path = tmp_path / "events.jsonl"
    event_log = ExecutionEventLog(event_path)
    event_log.emit(
        "retry_scheduled",
        job_id="stable-job",
        run_id="invocation-001",
        attempt=2,
        page=3,
        failure_category="transient_target",
        duration_ms=125,
        retry_delay_ms=500,
    )
    event_log.close()

    record = json.loads(event_path.read_text(encoding="utf-8"))
    assert record == {
        "attempt": 2,
        "count": None,
        "duration_ms": 125,
        "elapsed_ms": record["elapsed_ms"],
        "event": "retry_scheduled",
        "failure_category": "transient_target",
        "job_id": "stable-job",
        "page": 3,
        "retry_delay_ms": 500,
        "run_id": "invocation-001",
        "schema_version": 1,
        "timestamp": record["timestamp"],
    }
    assert record["elapsed_ms"] >= 0


def test_unwritable_event_sink_is_counted_and_never_raises(tmp_path: Path) -> None:
    event_path = tmp_path / "events-directory"
    event_path.mkdir()
    event_log = ExecutionEventLog(event_path)

    assert event_log.failures == 1
    event_log.emit("job_started", job_id="job", run_id="run")
    event_log.close()
    assert event_log.failures == 1


def test_diagnostic_redaction_removes_url_queries_userinfo_and_credentials() -> None:
    diagnostic = (
        "navigation failed at https://user:pass@example.test/path?token=query-secret "
        "password=body-secret; Cookie: session=cookie-secret"
    )

    safe = redact_sensitive_text(diagnostic)

    assert "https://example.test/path" in safe
    for secret in ("user:pass@", "query-secret", "body-secret", "cookie-secret"):
        assert secret not in safe
