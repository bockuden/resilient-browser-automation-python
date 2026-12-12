"""Deterministic tests for aggregate target pacing."""

from __future__ import annotations

import asyncio

from resilient_browser_automation.config import RetrySettings
from resilient_browser_automation.errors import JobDeadlineExceeded, TransientTargetError
from resilient_browser_automation.rate_limiting import TargetOperationLimiter, target_key
from resilient_browser_automation.retry import RetryPolicy


class _ManualClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.wall_now = 1_700_000_000.0
        self.sleeps: list[tuple[float, asyncio.Future[None]]] = []

    async def sleep(self, delay: float) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.sleeps.append((self.now + delay, future))
        await future

    def advance(self, amount: float) -> None:
        self.now += amount
        for due_at, future in self.sleeps:
            if due_at <= self.now and not future.done():
                future.set_result(None)

    async def wait_for_sleep_count(self, expected: int) -> None:
        while len(self.sleeps) < expected:
            await asyncio.sleep(0)


def test_target_keys_normalize_scheme_host_and_default_port() -> None:
    assert target_key("HTTPS://Catalog.Example/items") == "https://catalog.example:443"
    assert target_key("https://catalog.example:443/other") == "https://catalog.example:443"
    assert target_key("http://catalog.example") == "http://catalog.example:80"


def test_limiter_registry_shares_normalized_origins_and_keeps_others_separate() -> None:
    from resilient_browser_automation.rate_limiting import limiter_for_target

    first = limiter_for_target("http://Catalog.Example:80/a", 0.0)
    same_origin = limiter_for_target("http://catalog.example/b", 0.5)
    other_origin = limiter_for_target("https://catalog.example/a", 0.0)

    assert first is same_origin
    assert first is not other_origin


def test_jobs_sharing_a_target_are_spaced_while_other_origins_keep_progressing() -> None:
    async def run() -> None:
        clock = _ManualClock()
        shared_target = TargetOperationLimiter(1.0, monotonic=lambda: clock.now, sleep=clock.sleep)
        other_target = TargetOperationLimiter(1.0, monotonic=lambda: clock.now, sleep=clock.sleep)
        starts: list[float] = []

        async def start_with(limiter: TargetOperationLimiter) -> None:
            await limiter.wait_turn()
            starts.append(clock.now)

        first = asyncio.create_task(start_with(shared_target))
        await asyncio.sleep(0)
        second = asyncio.create_task(start_with(shared_target))
        await clock.wait_for_sleep_count(1)
        unrelated = asyncio.create_task(start_with(other_target))
        await asyncio.sleep(0)
        assert starts == [0.0, 0.0]

        clock.advance(1.0)
        await asyncio.gather(first, second, unrelated)
        assert sorted(starts) == [0.0, 0.0, 1.0]

    asyncio.run(run())


def test_429_cooldown_blocks_same_target_but_not_another_origin() -> None:
    async def run() -> None:
        clock = _ManualClock()
        limited = TargetOperationLimiter(
            0.0,
            monotonic=lambda: clock.now,
            wall_time=lambda: clock.wall_now,
            sleep=clock.sleep,
        )
        independent = TargetOperationLimiter(
            0.0,
            monotonic=lambda: clock.now,
            wall_time=lambda: clock.wall_now,
            sleep=clock.sleep,
        )
        limited.extend_cooldown("invalid", fallback_seconds=5.0)
        waiting_job = asyncio.create_task(limited.wait_turn())
        await clock.wait_for_sleep_count(1)
        assert clock.sleeps[0][0] == 5.0

        await independent.wait_turn()
        assert clock.now == 0.0
        clock.advance(5.0)
        await waiting_job
        assert clock.now == 5.0

    asyncio.run(run())


def test_retry_waits_for_shared_cooldown_and_stays_within_job_deadline() -> None:
    async def run() -> None:
        clock = _ManualClock()
        limiter = TargetOperationLimiter(
            0.5,
            monotonic=lambda: clock.now,
            wall_time=lambda: clock.wall_now,
            sleep=clock.sleep,
        )
        attempts = 0

        async def attempt() -> float:
            nonlocal attempts
            await limiter.wait_turn()
            attempts += 1
            if attempts == 1:
                limiter.extend_cooldown("2")
                raise TransientTargetError("rate limited", retry_after="2")
            return clock.now

        policy = RetryPolicy(
            RetrySettings(max_attempts=2),
            job_timeout_seconds=5.0,
            monotonic=lambda: clock.now,
            wall_time=lambda: clock.wall_now,
            sleep=clock.sleep,
        )
        retry_task = asyncio.create_task(policy.run(attempt))
        await clock.wait_for_sleep_count(1)
        assert clock.sleeps[0][0] == 2.0
        clock.advance(2.0)
        assert await retry_task == 2.0
        assert attempts == 2

        overdue_clock = _ManualClock()
        overdue_limiter = TargetOperationLimiter(
            0.0,
            monotonic=lambda: overdue_clock.now,
            wall_time=lambda: overdue_clock.wall_now,
            sleep=overdue_clock.sleep,
        )
        overdue_attempts = 0

        async def overdue_attempt() -> None:
            nonlocal overdue_attempts
            await overdue_limiter.wait_turn()
            overdue_attempts += 1
            overdue_limiter.extend_cooldown("6")
            raise TransientTargetError("rate limited", retry_after="6")

        deadline_policy = RetryPolicy(
            RetrySettings(max_attempts=3),
            job_timeout_seconds=5.0,
            monotonic=lambda: overdue_clock.now,
            wall_time=lambda: overdue_clock.wall_now,
            sleep=overdue_clock.sleep,
        )
        try:
            await deadline_policy.run(overdue_attempt)
        except JobDeadlineExceeded as error:
            assert "retry delay" in str(error)
        else:
            raise AssertionError("retry exceeding the job deadline unexpectedly continued")
        assert overdue_attempts == 1
        assert overdue_clock.sleeps == []

    asyncio.run(run())
