"""Tests for graceful work completion and forced cancellation after a grace period."""

from __future__ import annotations

import asyncio
import signal as signal_module
from pathlib import Path
from typing import Any

import pytest

import resilient_browser_automation.cli as cli
from resilient_browser_automation.cli import _wait_for_shutdown
from resilient_browser_automation.results import JobOutcome


def test_shutdown_cancels_work_after_the_configured_grace_period() -> None:
    async def run() -> None:
        shutdown_requested = asyncio.Event()
        force_shutdown = asyncio.Event()
        started = asyncio.Event()
        cleaned = asyncio.Event()

        async def work() -> None:
            started.set()
            try:
                await asyncio.Future[None]()
            finally:
                cleaned.set()

        task = asyncio.create_task(work())
        await started.wait()
        shutdown_requested.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(
                _wait_for_shutdown(task, shutdown_requested, force_shutdown, 0.02),
                timeout=0.5,
            )
        assert cleaned.is_set()

    asyncio.run(run())


def test_shutdown_allows_work_to_finish_within_the_grace_period() -> None:
    async def run() -> None:
        shutdown_requested = asyncio.Event()
        force_shutdown = asyncio.Event()
        finish = asyncio.Event()

        async def work() -> str:
            await finish.wait()
            return "finished"

        task = asyncio.create_task(work())
        shutdown_requested.set()
        asyncio.get_running_loop().call_later(0.01, finish.set)
        result = await _wait_for_shutdown(task, shutdown_requested, force_shutdown, 0.5)
        assert result == "finished"

    asyncio.run(run())


def test_sigint_waits_for_grace_then_returns_cancelled_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_signal = signal_module.signal
    scheduled = False

    def request_signal(signum: int, handler: Any) -> Any:
        nonlocal scheduled
        previous = original_signal(signum, handler)
        if (
            not scheduled
            and signum == signal_module.SIGINT
            and getattr(handler, "__name__", "") == "handle_shutdown"
        ):
            scheduled = True
            asyncio.get_running_loop().call_soon(handler, signum, None)
        return previous

    monkeypatch.setattr(signal_module, "signal", request_signal)
    args = cli.build_parser().parse_args(
        [
            "run",
            "--url",
            "https://catalog.example/items",
            "--job-id",
            "shutdown-job",
            "--database",
            str(tmp_path / "shutdown.sqlite3"),
            "--shutdown-grace-seconds",
            "0.01",
        ]
    )
    options = cli._options_from_args(args)

    async def fake_execute(
        run_options: cli._RunOptions,
        *,
        propagate_cancellation: bool = False,
        event_log: Any = None,
        run_id: str | None = None,
    ) -> tuple[int, dict[str, Any], str]:
        del propagate_cancellation, event_log, run_id
        try:
            await asyncio.Future[None]()
        except asyncio.CancelledError:
            return (
                cli._CANCELLED,
                cli._summary(run_options.job, run_options.database, outcome=JobOutcome.CANCELLED),
                "job cancelled",
            )
        raise AssertionError("the command unexpectedly completed")

    monkeypatch.setattr(cli, "_execute", fake_execute)
    exit_code, summary, diagnostic = asyncio.run(cli._run_command(args, options))

    assert scheduled
    assert exit_code == 130
    assert summary is not None and summary["outcome"] == "cancelled"
    assert diagnostic == "job cancelled"
