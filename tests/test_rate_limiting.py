"""Deterministic tests for aggregate target pacing."""

from __future__ import annotations

import asyncio

from resilient_browser_automation.rate_limiting import TargetOperationLimiter, target_key


class _ManualClock:
    def __init__(self) -> None:
        self.now = 0.0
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
