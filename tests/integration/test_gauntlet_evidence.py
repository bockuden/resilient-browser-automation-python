"""Automation Gauntlet evidence must reflect live browser observations."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import resilient_browser_automation.cli as cli
from resilient_browser_automation import BrowserJob, BrowserManager
from resilient_browser_automation.test_runs import TestRun as RunContext

pytestmark = pytest.mark.integration


def _validate(evidence_path: Path) -> tuple[int, dict[str, object]]:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "resilient_automation_test_stand.gauntlet",
            "validate",
            str(evidence_path),
        ],
        capture_output=True,
        check=False,
        text=True,
    )
    return result.returncode, json.loads(result.stdout)


def test_live_browser_evidence_passes_validator_and_detects_tampering(
    test_run: RunContext, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence_path = test_run.storage_dir / "gauntlet-level-1.json"
    database = test_run.storage_dir / "gauntlet-level-1.sqlite3"
    browser_jobs = 0
    original_open_job = BrowserManager.open_job

    def track_browser_job(manager: BrowserManager) -> BrowserJob:
        nonlocal browser_jobs
        browser_jobs += 1
        return original_open_job(manager)

    monkeypatch.setattr(BrowserManager, "open_job", track_browser_job)
    exit_code = cli.main(
        [
            "run",
            "--url",
            test_run.scenario_url("success", total_pages=3),
            "--job-id",
            "gauntlet-live-pagination",
            "--database",
            str(database),
            "--page-limit",
            "3",
            "--gauntlet-level",
            "1",
            "--gauntlet-evidence",
            str(evidence_path),
            "--output-format",
            "json",
        ]
    )

    summary = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert browser_jobs == 1
    assert summary["gauntlet_evidence"] == str(evidence_path)
    assert summary["gauntlet_evidence_warning"] is None
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["run_id"] == test_run.run_id
    assert [page["page"] for page in evidence["pages"]] == [1, 2, 3]
    assert all(page["statuses"] == [200] for page in evidence["pages"])
    assert evidence["pages"][0]["item_ids"] == [f"item-{number:03}" for number in range(1, 6)]

    validation_exit, report = _validate(evidence_path)
    assert validation_exit == 0
    assert report["passed"] is True

    for name in ("sequence", "dataset"):
        altered = json.loads(json.dumps(evidence))
        if name == "sequence":
            altered["pages"][0]["statuses"][0] = 503
        else:
            altered["pages"][0]["item_ids"][0] = "tampered-item"
        altered_path = test_run.storage_dir / f"tampered-{name}.json"
        altered_path.write_text(json.dumps(altered), encoding="utf-8")
        altered_exit, altered_report = _validate(altered_path)
        assert altered_exit == 1
        assert altered_report["passed"] is False


def test_live_retry_evidence_contains_observed_statuses_and_waits(
    test_run: RunContext, capsys: pytest.CaptureFixture[str]
) -> None:
    evidence_path = test_run.storage_dir / "gauntlet-retry.json"
    exit_code = cli.main(
        [
            "run",
            "--url",
            test_run.scenario_url("transient", total_pages=1, fail_for=2),
            "--job-id",
            "gauntlet-live-retry",
            "--database",
            str(test_run.storage_dir / "gauntlet-retry.sqlite3"),
            "--page-limit",
            "1",
            "--gauntlet-level",
            "2",
            "--gauntlet-evidence",
            str(evidence_path),
            "--output-format",
            "json",
        ]
    )
    summary = json.loads(capsys.readouterr().out)
    assert exit_code == 0, summary
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    page = evidence["pages"][0]
    assert page["statuses"] == [503, 503, 200]
    assert len(page["retry_wait_seconds"]) == 2
    assert all(wait >= 1 for wait in page["retry_wait_seconds"])


@pytest.mark.parametrize(
    ("level", "scenario", "total_pages", "parameters"),
    [
        (3, "success", 3, {"protected": True}),
        (
            4,
            "selector-failure",
            3,
            {
                "selector_failure_target": "next_page",
                "selector_failure_mode": "changed",
                "selector_failure_page": 2,
            },
        ),
        (5, "duplicates", 3, {}),
        (7, "success", 4, {"protected": True, "expire_session_after_page": 2}),
    ],
)
def test_live_recovery_observations_match_the_published_schema(
    test_run: RunContext,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    level: int,
    scenario: str,
    total_pages: int,
    parameters: dict[str, str | int | bool],
) -> None:
    monkeypatch.setenv("RBA_TARGET_USERNAME", "demo")
    monkeypatch.setenv("RBA_TARGET_PASSWORD", "automation")
    evidence_path = test_run.storage_dir / f"gauntlet-level-{level}.json"
    exit_code = cli.main(
        [
            "run",
            "--url",
            test_run.scenario_url(scenario, total_pages=total_pages, **parameters),
            "--job-id",
            f"gauntlet-live-{level}",
            "--database",
            str(test_run.storage_dir / f"gauntlet-level-{level}.sqlite3"),
            "--page-limit",
            str(total_pages),
            "--gauntlet-level",
            str(level),
            "--gauntlet-evidence",
            str(evidence_path),
            "--output-format",
            "json",
        ]
    )
    summary = json.loads(capsys.readouterr().out)
    assert exit_code == 0, summary
    assert summary["outcome"] == "completed"
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    validation_exit, report = _validate(evidence_path)
    assert validation_exit == 0, {"report": report, "evidence": evidence}
    assert report["passed"] is True

    if level == 3:
        assert evidence["logins"] == 1
    elif level == 4:
        assert evidence["selector_changes_handled"] == ["next_page@2"]
    elif level == 5:
        raw_ids = [item_id for page in evidence["pages"] for item_id in page["item_ids"]]
        assert len(raw_ids) == 15
        assert len(set(raw_ids)) == 13
    elif level == 7:
        assert evidence["session_expirations"] == 1
        assert evidence["logins"] == 2
        assert evidence["checkpoint_after_page"] == 2
        assert evidence["resumed_at_page"] == 3
