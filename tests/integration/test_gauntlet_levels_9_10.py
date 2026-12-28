"""Repeat composite Gauntlet scenarios and verify the first violated invariant."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest
from resilient_automation_test_stand.gauntlet import LEVELS, LevelSpec  # type: ignore[import-untyped]

import resilient_browser_automation.cli as cli
from resilient_browser_automation.storage import SQLiteStore
from resilient_browser_automation.test_runs import TestRun as RunContext
from resilient_browser_automation.test_runs import new_test_run

pytestmark = pytest.mark.integration


def _check_evidence(evidence: dict[str, Any], spec: LevelSpec) -> None:
    """Report the earliest page and field that differ from the challenge."""

    pages = {page["page"]: page for page in evidence["pages"]}
    for number in range(1, spec.total_pages + 1):
        if number not in pages:
            raise AssertionError(f"level {spec.level} page {number}: missing observations")
        page = pages[number]
        statuses = [200]
        if spec.expected_session_expirations and number == spec.expected_resume_page:
            statuses = [401, 200]
        elif spec.fail_status and number == 2:
            statuses = [spec.fail_status] * spec.fail_for + [200]
        if page["statuses"] != statuses:
            raise AssertionError(
                f"level {spec.level} page {number}: statuses {page['statuses']} != {statuses}"
            )
        first = (number - 1) * 5 + 1
        ids = list(range(first, first + 5))
        if number in spec.duplicate_pages:
            ids[0] = first - 1
        expected_ids = [f"item-{item:03}" for item in ids]
        if page["item_ids"] != expected_ids:
            raise AssertionError(
                f"level {spec.level} page {number}: item_ids {page['item_ids']} != {expected_ids}"
            )
        waits = page["retry_wait_seconds"]
        if len(waits) != statuses.count(503) or any(wait < 1 for wait in waits):
            raise AssertionError(f"level {spec.level} page {number}: invalid retry waits {waits}")
        if number == spec.delayed_page and page["elapsed_ms"] < spec.minimum_delay_ms:
            raise AssertionError(f"level {spec.level} page {number}: delay below contract")
    for field, expected in (
        ("logins", spec.expected_logins),
        ("session_expirations", spec.expected_session_expirations),
        ("resumed_at_page", spec.expected_resume_page),
    ):
        if expected is not None and evidence[field] != expected:
            raise AssertionError(f"level {spec.level} {field}: {evidence[field]} != {expected}")
    if evidence["selector_changes_handled"] != list(spec.expected_selector_changes):
        raise AssertionError(f"level {spec.level}: unexpected selector changes")


def _rows(database: Path) -> list[tuple[str, str, str]]:
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        return connection.execute(
            "SELECT item_id, name, price FROM catalog_records WHERE job_id = ? ORDER BY item_id",
            ("gauntlet",),
        ).fetchall()


def _normalized(evidence: dict[str, Any]) -> dict[str, Any]:
    """Keep recovery order and dataset while allowing measured timing to vary."""

    return {
        **{key: value for key, value in evidence.items() if key not in {"run_id", "pages"}},
        "pages": [
            {
                "page": page["page"],
                "statuses": page["statuses"],
                "item_ids": page["item_ids"],
                "retry_count": len(page["retry_wait_seconds"]),
            }
            for page in evidence["pages"]
        ],
    }


def _run_composite(
    run: RunContext, level: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[dict[str, Any], list[tuple[str, str, str]]]:
    spec = LEVELS[level]
    query = dict(parse_qsl(urlsplit(spec.entry_urls[0]).query))
    query["run_id"] = run.run_id
    database = run.storage_dir / "gauntlet.sqlite3"
    evidence_path = run.storage_dir / "evidence.json"
    snapshots: list[list[tuple[str, str, str]]] = []
    original_save = SQLiteStore.save_page

    async def observe_save(
        store: SQLiteStore, job_id: str, page_number: int, records: tuple[Any, ...]
    ) -> None:
        await original_save(store, job_id, page_number, records)
        snapshots.append(_rows(database))

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteStore, "save_page", observe_save)
        patch.setenv("RBA_TARGET_USERNAME", "demo")
        patch.setenv("RBA_TARGET_PASSWORD", "automation")
        code = cli.main(
            [
                "run",
                "--url",
                f"{run.base_url}/catalog?{urlencode(query)}",
                "--job-id",
                "gauntlet",
                "--database",
                str(database),
                "--page-limit",
                str(spec.total_pages),
                "--resume-page-parameter",
                "resume_page",
                "--operation-timeout-seconds",
                "180",
                "--job-timeout-seconds",
                "300",
                "--no-failure-artifacts",
                "--gauntlet-level",
                str(level),
                "--gauntlet-evidence",
                str(evidence_path),
                "--output-format",
                "json",
            ]
        )
    summary = json.loads(capsys.readouterr().out)
    evidence = (
        json.loads(evidence_path.read_text(encoding="utf-8")) if evidence_path.exists() else None
    )
    if evidence is not None:
        _check_evidence(evidence, spec)
    assert code == 0 and evidence is not None, summary
    assert evidence["run_id"] == run.run_id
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
    assert validation.returncode == 0, validation.stdout
    assert json.loads(validation.stdout)["passed"] is True
    rows = _rows(database)
    final_by_id = {row[0]: row for row in rows}
    for snapshot in snapshots:
        for row in snapshot:
            assert final_by_id.get(row[0]) == row, f"committed record changed: {row[0]}"
    with closing(sqlite3.connect(database)) as connection:
        job = connection.execute(
            "SELECT state, checkpoint_page FROM jobs WHERE job_id='gauntlet'"
        ).fetchone()
    assert job == ("completed", spec.total_pages)
    raw_ids = {item for page in evidence["pages"] for item in page["item_ids"]}
    assert sorted(final_by_id) == sorted(raw_ids)
    for item_id, name, price in rows:
        number = int(item_id.removeprefix("item-"))
        assert name == f"Catalog item {number}"
        assert Decimal(price) == Decimal(number) + Decimal("0.99")
    return evidence, rows


@pytest.mark.parametrize("level", [9, 10])
def test_composite_runs_are_repeatable(
    level: int,
    test_run: RunContext,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first = new_test_run(test_run.base_url, test_run.storage_dir)
    second = new_test_run(test_run.base_url, test_run.storage_dir)
    first_evidence, first_rows = _run_composite(first, level, monkeypatch, capsys)
    second_evidence, second_rows = _run_composite(second, level, monkeypatch, capsys)
    assert first.run_id != second.run_id
    assert _normalized(first_evidence) == _normalized(second_evidence)
    assert first_rows == second_rows


def test_diagnostics_identify_first_violated_page() -> None:
    evidence: dict[str, Any] = {
        "pages": [{"page": 1, "statuses": [503], "item_ids": [], "retry_wait_seconds": []}]
    }
    with pytest.raises(AssertionError, match=r"level 9 page 1: statuses"):
        _check_evidence(evidence, LEVELS[9])
