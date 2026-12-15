"""Forced subprocess termination and checkpoint recovery against the Test Stand."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from resilient_browser_automation import CatalogRecord
from resilient_browser_automation.storage import JobState, SQLiteStore
from resilient_browser_automation.test_runs import TestRun as RunContext

pytestmark = pytest.mark.integration


def _kill_process_tree(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        result = subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            capture_output=True,
            check=False,
            text=True,
        )
        if result.returncode != 0 and process.poll() is None:
            raise RuntimeError(f"could not terminate worker process tree: {result.stderr}")
    else:
        kill_process_group = getattr(os, "killpg")
        kill_signal = getattr(signal, "SIGKILL")
        kill_process_group(process.pid, kill_signal)
    process.wait(timeout=15)


def test_forced_worker_termination_recovers_exact_dataset(test_run: RunContext) -> None:
    database = test_run.storage_dir / "forced-termination.sqlite3"
    event_path = test_run.storage_dir / "forced-termination-events.jsonl"
    job_id = "forced-termination"
    target_url = test_run.scenario_url("success", total_pages=4)
    first_arguments = [
        "run",
        "--url",
        target_url,
        "--job-id",
        job_id,
        "--database",
        str(database),
        "--page-limit",
        "4",
        "--events-jsonl",
        str(event_path),
        "--output-format",
        "json",
    ]
    hook_directory = Path(__file__).with_name("process_hooks")
    environment = os.environ.copy()
    environment["PYTHONPATH"] = os.pathsep.join(
        filter(None, (str(hook_directory), environment.get("PYTHONPATH", "")))
    )

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(90)
        host, port = listener.getsockname()
        environment["RBA_TEST_CHECKPOINT_GATE"] = f"{host}:{port}"
        environment["RBA_TEST_CHECKPOINT_PAGE"] = "2"
        command = [sys.executable, "-m", "resilient_browser_automation", *first_arguments]
        worker = subprocess.Popen(
            command,
            cwd=Path.cwd(),
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=os.name != "nt",
        )
        try:
            connection, _ = listener.accept()
            with connection:
                message = connection.recv(128)
                assert message == b"page-committed:2\n"
                # The test-only hook blocks the worker after SQLite committed page 2.
                _kill_process_tree(worker)
        finally:
            if worker.poll() is None:
                _kill_process_tree(worker)
        stdout, stderr = worker.communicate(timeout=15)

    assert worker.returncode != 0
    assert stdout == ""
    assert stderr == ""

    async def assert_durable_checkpoint() -> tuple[CatalogRecord, ...]:
        store = SQLiteStore(database)
        job = await store.get_job(job_id)
        records = await store.get_records(job_id)
        assert job is not None and job.state is JobState.RUNNING
        assert job.checkpoint_page == 2
        assert len(records) == 10
        return records

    committed_records = asyncio.run(assert_durable_checkpoint())
    resume_arguments = [
        *first_arguments,
        "--resume",
        "--resume-page-parameter",
        "resume_page",
    ]
    resumed = subprocess.run(
        [sys.executable, "-m", "resilient_browser_automation", *resume_arguments],
        capture_output=True,
        check=False,
        env=os.environ.copy(),
        text=True,
        timeout=60,
    )
    details = f"stdout:\n{resumed.stdout}\nstderr:\n{resumed.stderr}"
    assert resumed.returncode == 0, details
    summary = json.loads(resumed.stdout)
    assert summary["outcome"] == "completed", details
    assert summary["checkpoint_page"] == 4, details
    assert summary["item_count"] == 20, details
    assert summary["completed"] is True

    events = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
    assert {event["job_id"] for event in events} == {job_id}
    assert len({event["run_id"] for event in events}) == 2
    assert any(event["event"] == "job_resumed" for event in events)

    async def assert_final_dataset() -> None:
        store = SQLiteStore(database)
        job = await store.get_job(job_id)
        records = await store.get_records(job_id)
        assert job is not None and job.state is JobState.COMPLETED
        assert job.checkpoint_page == 4
        assert len(records) == 20
        assert len({record.item_id for record in records}) == 20
        resumed_url = f"{target_url}&resume_page=3"
        expected = tuple(
            CatalogRecord(
                item_id=f"item-{number:03}",
                name=f"Catalog item {number}",
                price=Decimal(f"{number}.99"),
                source_url=target_url if number <= 10 else resumed_url,
            )
            for number in range(1, 21)
        )
        assert records == expected
        assert records[:10] == committed_records

    asyncio.run(assert_final_dataset())


def test_database_owner_rejects_second_process_and_releases_after_death(
    test_run: RunContext,
) -> None:
    database = test_run.storage_dir / "database-owner.sqlite3"
    job_id = "database-owner"
    target_url = test_run.scenario_url("success", total_pages=3)
    owner_arguments = [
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
    hook_directory = Path(__file__).with_name("process_hooks")
    environment = os.environ.copy()
    environment["PYTHONPATH"] = os.pathsep.join(
        filter(None, (str(hook_directory), environment.get("PYTHONPATH", "")))
    )

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(90)
        host, port = listener.getsockname()
        environment["RBA_TEST_CHECKPOINT_GATE"] = f"{host}:{port}"
        environment["RBA_TEST_CHECKPOINT_PAGE"] = "1"
        owner = subprocess.Popen(
            [sys.executable, "-m", "resilient_browser_automation", *owner_arguments],
            cwd=Path.cwd(),
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=os.name != "nt",
        )
        try:
            connection, _ = listener.accept()
            with connection:
                assert connection.recv(128) == b"page-committed:1\n"
                competitor_arguments = [
                    *owner_arguments[:4],
                    "different-job-same-database",
                    *owner_arguments[5:],
                ]
                competitor = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "resilient_browser_automation",
                        *competitor_arguments,
                    ],
                    capture_output=True,
                    check=False,
                    env=os.environ.copy(),
                    text=True,
                    timeout=15,
                )
                assert competitor.returncode == 1
                assert "already owned by another worker process" in competitor.stderr
                _kill_process_tree(owner)
        finally:
            if owner.poll() is None:
                _kill_process_tree(owner)
        owner.communicate(timeout=15)

    resume_arguments = [
        *owner_arguments,
        "--resume",
        "--resume-page-parameter",
        "resume_page",
    ]
    resumed = subprocess.run(
        [sys.executable, "-m", "resilient_browser_automation", *resume_arguments],
        capture_output=True,
        check=False,
        env=os.environ.copy(),
        text=True,
        timeout=60,
    )
    details = f"stdout:\n{resumed.stdout}\nstderr:\n{resumed.stderr}"
    assert resumed.returncode == 0, details
    summary = json.loads(resumed.stdout)
    assert summary["outcome"] == "completed", details
    assert summary["checkpoint_page"] == 3, details
    assert summary["item_count"] == 15, details

    async def assert_reclaimed_job() -> None:
        store = SQLiteStore(database)
        job = await store.get_job(job_id)
        records = await store.get_records(job_id)
        assert job is not None and job.state is JobState.COMPLETED
        assert job.checkpoint_page == 3
        assert tuple(record.item_id for record in records) == tuple(
            f"item-{number:03}" for number in range(1, 16)
        )

    asyncio.run(assert_reclaimed_job())
