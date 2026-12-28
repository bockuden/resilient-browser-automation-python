"""Export verified evidence and SQLite results from a Gauntlet pytest run."""

from __future__ import annotations

import argparse
import json
import os
import platform
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from decimal import Decimal
from importlib.metadata import version
from pathlib import Path
from typing import Any


def _normalize(evidence: dict[str, Any]) -> dict[str, Any]:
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("output_directory", type=Path)
    parser.add_argument("--levels", nargs="+", type=int, default=list(range(1, 6)))
    parser.add_argument("--repeats", type=int, default=1)
    args = parser.parse_args()
    expected_levels = set(args.levels)
    if not expected_levels or not expected_levels <= set(range(1, 11)):
        parser.error("levels must be between 1 and 10")
    if args.repeats < 1:
        parser.error("repeats must be positive")
    results: dict[int, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    run_ids: set[str] = set()
    for evidence_path in args.run_directory.rglob("evidence.json"):
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        level = evidence["level"]
        if level not in expected_levels or evidence["run_id"] in run_ids:
            raise ValueError("Expected one distinct run for each requested level")
        run_ids.add(evidence["run_id"])
        validation = subprocess.run(
            [
                sys.executable,
                "-m",
                "resilient_automation_test_stand.gauntlet",
                "validate",
                str(evidence_path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        report = json.loads(validation.stdout)
        if not report["passed"]:
            raise ValueError(f"Level {level} failed validation")
        database = (evidence_path.parent / "gauntlet.sqlite3").resolve()
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
            job = connection.execute(
                "SELECT state, checkpoint_page FROM jobs WHERE job_id = ?", ("gauntlet",)
            ).fetchone()
            rows = connection.execute(
                "SELECT item_id, name, price FROM catalog_records "
                "WHERE job_id = ? ORDER BY item_id",
                ("gauntlet",),
            ).fetchall()
        raw_ids = {item for page in evidence["pages"] for item in page["item_ids"]}
        if (
            job is None
            or job != ("completed", len(evidence["pages"]))
            or [row[0] for row in rows] != sorted(raw_ids)
        ):
            raise ValueError(f"Level {level} database differs from observed items")
        for item_id, name, price in rows:
            number = int(item_id.removeprefix("item-"))
            if name != f"Catalog item {number}" or Decimal(price) != Decimal(number) + Decimal(
                "0.99"
            ):
                raise ValueError(f"Level {level} has unexpected values for {item_id}")
        results.setdefault(level, []).append(
            (
                evidence,
                {
                    "validation": report,
                    "database": {"state": job[0], "checkpoint_page": job[1], "items": rows},
                },
            )
        )
    if set(results) != expected_levels:
        raise ValueError("Missing one or more requested levels")
    for level, runs in results.items():
        if len(runs) != args.repeats:
            raise ValueError(f"Level {level} requires {args.repeats} distinct runs")
        runs.sort(key=lambda run: run[0]["run_id"])
        for evidence, report in runs[1:]:
            if (
                _normalize(evidence) != _normalize(runs[0][0])
                or report["database"] != runs[0][1]["database"]
            ):
                raise ValueError(f"Level {level} has inconsistent repeated results")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    manifest = {
        "source_revision": revision,
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "python": platform.python_version(),
        "test_stand": version("resilient-automation-test-stand"),
        "stand_mode": os.environ.get("RBA_TEST_STAND_MODE", "docker"),
        "levels": {
            str(level): (
                results[level][0][1]
                if args.repeats == 1
                else {"normalized_results_match": True, "runs": [run[1] for run in results[level]]}
            )
            for level in sorted(results)
        },
    }
    args.output_directory.mkdir(parents=True, exist_ok=True)
    for level, runs in sorted(results.items()):
        for index, (evidence, _) in enumerate(runs, 1):
            suffix = f"-run-{index}" if args.repeats > 1 else ""
            (args.output_directory / f"level-{level}{suffix}.json").write_text(
                json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
    (args.output_directory / "verification.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
