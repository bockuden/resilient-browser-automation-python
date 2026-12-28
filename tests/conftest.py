"""Shared fixtures for Test Stand backed integration tests."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from collections.abc import Iterator
from importlib.metadata import version
from pathlib import Path

import pytest

from resilient_browser_automation.test_runs import TestRun, new_test_run
from resilient_browser_automation.test_stand import (
    STAND_VERSION,
    StandInstance,
    _wait_until_ready,
    start_stand,
    stop_stand,
)


@pytest.fixture(scope="session")
def stand_instance(tmp_path_factory: pytest.TempPathFactory) -> Iterator[StandInstance]:
    """Own a session-scoped stand container or an explicitly requested local process."""

    if os.environ.get("RBA_TEST_STAND_MODE") == "local":
        if version("resilient-automation-test-stand") != STAND_VERSION:
            raise RuntimeError("Local Test Stand version differs from the pinned version")
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        log_path = tmp_path_factory.mktemp("stand") / "server.log"
        with log_path.open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "resilient_automation_test_stand.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
            )
            try:
                base_url = f"http://127.0.0.1:{port}"
                _wait_until_ready(base_url, 60)
                yield StandInstance("local-process", base_url)
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        return
    instance = start_stand()
    try:
        yield instance
    finally:
        stop_stand(instance.container_name)


@pytest.fixture
def test_run(stand_instance: StandInstance, tmp_path: Path) -> TestRun:
    """Give each integration test a fresh run ID and temporary storage directory."""

    return new_test_run(stand_instance.base_url, tmp_path)
