"""Safe JSON Lines execution events for operational correlation."""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO
from urllib.parse import urlsplit, urlunsplit

_URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_HEADER_PATTERN = re.compile(r"(?im)\b(?:set-cookie|cookie|authorization)\s*:\s*[^\r\n]+")
_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)\b(password|passwd|token|secret|authorization|cookie)\b(\s*[:=]\s*)[^&\s,;]+"
)


def redact_sensitive_text(value: str) -> str:
    """Remove URL queries, user info, and common credential assignments."""

    def redact_url(match: re.Match[str]) -> str:
        candidate = match.group(0)
        suffix = ""
        while candidate and candidate[-1] in ".,);]":
            suffix = candidate[-1] + suffix
            candidate = candidate[:-1]
        try:
            parts = urlsplit(candidate)
            netloc = parts.netloc.rsplit("@", 1)[-1]
            safe_url = urlunsplit((parts.scheme, netloc, parts.path, "", ""))
        except ValueError:
            safe_url = "[URL REDACTED]"
        return safe_url + suffix

    without_urls = _URL_PATTERN.sub(redact_url, value)
    without_headers = _HEADER_PATTERN.sub(
        lambda match: f"{match.group(0).split(':', 1)[0]}: [REDACTED]", without_urls
    )
    return _ASSIGNMENT_PATTERN.sub(r"\1\2[REDACTED]", without_headers)


class ExecutionEventLog:
    """Write a privacy-conscious event stream without affecting job decisions."""

    def __init__(self, path: Path | None) -> None:
        self._stream: TextIO | None = None
        self.failures = 0
        self._started_at = time.monotonic()
        self._closed = False
        if path is not None:
            try:
                self._stream = path.open("a", encoding="utf-8", newline="\n")
            except Exception:
                self.failures += 1

    @property
    def elapsed_ms(self) -> int:
        """Return elapsed milliseconds since this CLI process started."""

        return max(0, round((time.monotonic() - self._started_at) * 1000))

    def emit(
        self,
        event: str,
        *,
        job_id: str,
        run_id: str,
        attempt: int | None = None,
        page: int | None = None,
        failure_category: str | None = None,
        duration_ms: int | None = None,
        count: int | None = None,
        retry_delay_ms: int | None = None,
    ) -> None:
        """Append one event containing only explicitly approved fields."""

        if self._stream is None or self._closed:
            return
        record: dict[str, str | int | None] = {
            "schema_version": 1,
            "timestamp": datetime.now(UTC).isoformat(),
            "event": event,
            "job_id": job_id,
            "run_id": run_id,
            "elapsed_ms": self.elapsed_ms,
            "attempt": attempt,
            "page": page,
            "failure_category": failure_category,
            "duration_ms": duration_ms,
            "count": count,
            "retry_delay_ms": retry_delay_ms,
        }
        try:
            self._stream.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
            self._stream.flush()
        except Exception:
            self.failures += 1
            self.close()

    def close(self) -> None:
        """Close the event file, suppressing observability-only failures."""

        if self._closed:
            return
        self._closed = True
        stream = self._stream
        self._stream = None
        if stream is not None:
            try:
                stream.close()
            except Exception:
                self.failures += 1
