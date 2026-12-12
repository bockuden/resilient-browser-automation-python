"""Per-origin pacing and shared rate-limit cooldown for worker operations."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from resilient_browser_automation.retry import parse_retry_after


class TargetOperationLimiter:
    """Space operation starts and share ``Retry-After`` cooldown per target."""

    def __init__(
        self,
        min_interval_seconds: float,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        wall_time: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if (
            isinstance(min_interval_seconds, bool)
            or not isinstance(min_interval_seconds, (int, float))
            or not math.isfinite(min_interval_seconds)
            or min_interval_seconds < 0
        ):
            raise ValueError("min_interval_seconds must be nonnegative and finite")
        self._min_interval_seconds = float(min_interval_seconds)
        self._monotonic = monotonic
        self._wall_time = wall_time
        self._sleep = sleep
        self._next_start = 0.0
        self._cooldown_until = 0.0

    def ensure_min_interval(self, value: float) -> None:
        """Apply the most conservative interval requested by active jobs."""

        if not math.isfinite(value) or value < 0:
            raise ValueError("min_interval_seconds must be nonnegative and finite")
        self._min_interval_seconds = max(self._min_interval_seconds, value)

    def extend_cooldown(self, retry_after: str | None, *, fallback_seconds: float = 0.0) -> None:
        """Extend the target-wide cooldown from a valid server hint."""

        if not math.isfinite(fallback_seconds) or fallback_seconds < 0:
            raise ValueError("fallback_seconds must be nonnegative and finite")
        delay = parse_retry_after(retry_after, now=self._wall_time())
        if delay is None:
            delay = fallback_seconds
        if delay > 0:
            self._cooldown_until = max(self._cooldown_until, self._monotonic() + delay)

    async def wait_turn(self) -> None:
        """Wait until this target may start another worker operation."""

        while True:
            now = self._monotonic()
            delay = max(self._next_start, self._cooldown_until) - now
            if delay <= 0:
                self._next_start = now + self._min_interval_seconds
                return
            await self._sleep(delay)


_LIMITER_GUARD = threading.Lock()
_TARGET_LIMITERS: dict[str, TargetOperationLimiter] = {}


def target_key(url: str) -> str:
    """Return the normalized HTTP origin used to coordinate target jobs."""

    parts = urlsplit(url)
    scheme = parts.scheme.casefold()
    host = (parts.hostname or "").casefold()
    port = parts.port or (443 if scheme == "https" else 80)
    return f"{scheme}://{host}:{port}"


def limiter_for_target(url: str, min_interval_seconds: float) -> TargetOperationLimiter:
    """Get the process-wide limiter shared by jobs on the same origin."""

    key = target_key(url)
    with _LIMITER_GUARD:
        limiter = _TARGET_LIMITERS.get(key)
        if limiter is None:
            limiter = TargetOperationLimiter(min_interval_seconds)
            _TARGET_LIMITERS[key] = limiter
        else:
            limiter.ensure_min_interval(min_interval_seconds)
        return limiter
