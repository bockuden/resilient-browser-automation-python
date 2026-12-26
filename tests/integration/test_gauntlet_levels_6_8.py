"""Verify recovery objectives with live browser requests and committed SQLite state."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import urlopen

import pytest
from resilient_automation_test_stand.gauntlet import LEVELS  # type: ignore[import-untyped]

import resilient_browser_automation.cli as cli
from resilient_browser_automation.test_runs import TestRun as RunContext

pytestmark = pytest.mark.integration


def _scenario_url(test_run: RunContext, entry: str) -> str:
    query = dict(parse_qsl(urlsplit(entry).query))
    query.pop("resume_page", None)
    query["run_id"] = test_run.run_id
    return f"{test_run.base_url}/catalog?{urlencode(query)}"


def _database_state(database: Path) -> tuple[tuple[str, int], list[tuple[str, str, str]]]:
    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as connection:
        job = connection.execute(
            "SELECT state, checkpoint_page FROM jobs WHERE job_id = ?", ("gauntlet",)
        ).fetchone()
        rows = connection.execute(
            "SELECT item_id, name, price FROM catalog_records WHERE job_id = ? ORDER BY item_id",
            ("gauntlet",),
        ).fetchall()
    assert job is not None
    return job, rows


def _assert_items(rows: list[tuple[str, str, str]], count: int) -> None:
    assert [row[0] for row in rows] == [f"item-{number:03}" for number in range(1, count + 1)]
    for item_id, name, price in rows:
        number = int(item_id.removeprefix("item-"))
        assert name == f"Catalog item {number}"
        assert Decimal(price) == Decimal(number) + Decimal("0.99")


@pytest.mark.parametrize("level", [6, 7, 8])
def test_gauntlet_recovery_and_committed_state(
    level: int,
    test_run: RunContext,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = LEVELS[level]
    database = test_run.storage_dir / "gauntlet.sqlite3"
    evidence_path = test_run.storage_dir / "evidence.json"
    monkeypatch.setenv("RBA_TARGET_USERNAME", "demo")
    monkeypatch.setenv("RBA_TARGET_PASSWORD", "automation")
    common = [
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

    def run(arguments: list[str]) -> tuple[int, dict[str, object]]:
        code = cli.main(["run", *arguments])
        return code, json.loads(capsys.readouterr().out)

    url = _scenario_url(test_run, spec.entry_urls[0])
    if level == 6:
        # The scripted failure is a separate invocation from the resume.
        code, first = run(["--url", url, *common, "--retry-max-attempts", "1"])
        assert code == 1, first
        job, committed = _database_state(database)
        assert job == ("failed", 2)
        _assert_items(committed, 10)
        resume_url = _scenario_url(test_run, spec.entry_urls[1])
        code, summary = run(
            [
                "--url",
                resume_url,
                *common,
                "--resume",
                "--resume-page-parameter",
                "resume_page",
                "--resume-drop-query-parameter",
                "fail_page",
                "--resume-allow-query-change",
                "scenario",
            ]
        )
    elif level == 8:
        code, summary = run(["--url", url, *common, "--resume-page-parameter", "resume_page"])
    else:
        code, summary = run(["--url", url, *common])
    assert code == 0, summary
    assert summary["gauntlet_evidence_warning"] is None
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["run_id"] == test_run.run_id
    assert evidence["reprocessed_pages"] == []
    if level == 6:
        assert evidence["checkpoint_after_page"] == 2
        assert evidence["resumed_at_page"] == 3
        assert [page["statuses"] for page in evidence["pages"]] == [[200], [200], [500, 200], [200]]
    elif level == 7:
        assert evidence["logins"] == 2
        assert evidence["session_expirations"] == 1
        assert evidence["resumed_at_page"] == 3
        assert evidence["checkpoint_after_page"] == 2
        assert [page["statuses"] for page in evidence["pages"]] == [[200], [200], [401, 200], [200]]
    else:
        for page in evidence["pages"]:
            assert page["statuses"] == [429, 429, 200]
            assert len(page["retry_wait_seconds"]) == 2
            assert all(wait >= 1 for wait in page["retry_wait_seconds"])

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
    job, rows = _database_state(database)
    assert job == ("completed", spec.total_pages)
    _assert_items(rows, spec.total_pages * 5)
    if level == 6:
        assert rows[:10] == committed
        # Inspect stand counters after the browser has finished. A second request
        # for either committed page would return an attempt greater than one.
        for page in (1, 2):
            probe = test_run.scenario_api_url("resume", page=page, total_pages=4, fail_page=3)
            with urlopen(probe, timeout=5) as response:
                assert json.load(response)["attempt"] == 2
