"""Verify published Gauntlet objectives against a browser and SQLite."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from decimal import Decimal
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest
from resilient_automation_test_stand.gauntlet import LEVELS  # type: ignore[import-untyped]

import resilient_browser_automation.cli as cli
from resilient_browser_automation.test_runs import TestRun as RunContext

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("level", range(1, 6))
def test_gauntlet_objective_and_persisted_dataset(
    level: int,
    test_run: RunContext,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = LEVELS[level]
    query = dict(parse_qsl(urlsplit(spec.entry_urls[0]).query))
    query["run_id"] = test_run.run_id
    url = f"{test_run.base_url}/catalog?{urlencode(query)}"
    database = test_run.storage_dir / "gauntlet.sqlite3"
    evidence_path = test_run.storage_dir / "evidence.json"
    monkeypatch.setenv("RBA_TARGET_USERNAME", "demo")
    monkeypatch.setenv("RBA_TARGET_PASSWORD", "automation")
    args = [
        "run",
        "--url",
        url,
        "--job-id",
        "gauntlet",
        "--database",
        str(database),
        "--page-limit",
        str(spec.total_pages),
        "--gauntlet-level",
        str(level),
        "--gauntlet-evidence",
        str(evidence_path),
        "--output-format",
        "json",
    ]
    if level == 2:
        args.extend(["--resume-page-parameter", "resume_page"])
    exit_code = cli.main(args)
    summary = json.loads(capsys.readouterr().out)
    assert exit_code == 0, summary
    assert summary["outcome"] == "completed"
    assert summary["gauntlet_evidence_warning"] is None

    validation = subprocess.run(
        [
            sys.executable,
            "-m",
            "resilient_automation_test_stand.gauntlet",
            "validate",
            str(evidence_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    report = json.loads(validation.stdout)
    assert validation.returncode == 0, report
    assert report["passed"] is True
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["run_id"] == test_run.run_id
    if spec.expected_logins is not None:
        assert evidence["logins"] == spec.expected_logins
    assert evidence["selector_changes_handled"] == list(spec.expected_selector_changes)
    for page in evidence["pages"]:
        failures = spec.fail_for if spec.fail_status else 0
        assert page["statuses"] == [spec.fail_status] * failures + [200]
        assert len(page["retry_wait_seconds"]) == failures
        assert all(wait >= 1 for wait in page["retry_wait_seconds"])

    expected_raw: list[str] = []
    for page_number in range(1, spec.total_pages + 1):
        first = (page_number - 1) * 5 + 1
        ids = list(range(first, first + 5))
        if page_number in spec.duplicate_pages:
            ids[0] = first - 1
        expected_raw.extend(f"item-{number:03}" for number in ids)
    actual_raw = [item for page in evidence["pages"] for item in page["item_ids"]]
    assert actual_raw == expected_raw

    with sqlite3.connect(database) as connection:
        job = connection.execute(
            "SELECT state, checkpoint_page FROM jobs WHERE job_id = ?", ("gauntlet",)
        ).fetchone()
        rows = connection.execute(
            "SELECT item_id, name, price FROM catalog_records WHERE job_id = ? ORDER BY item_id",
            ("gauntlet",),
        ).fetchall()
    assert job == ("completed", spec.total_pages)
    expected_ids = sorted(set(expected_raw))
    assert [row[0] for row in rows] == expected_ids
    for item_id, name, price in rows:
        number = int(item_id.split("-")[1])
        assert name == f"Catalog item {number}"
        assert Decimal(price) == Decimal(number) + Decimal("0.99")
