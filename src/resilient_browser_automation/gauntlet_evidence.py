"""Record Automation Gauntlet evidence from observed browser activity."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import Page, Request, Response


class GauntletEvidenceRecorder:
    """Collect only values observed by the browser worker and write schema v1 JSON."""

    def __init__(self, *, path: Path, level: int, run_id: str) -> None:
        self.path = path
        self.level = level
        self.run_id = run_id
        self.pages: dict[int, dict[str, Any]] = {}
        self.logins = 0
        self.session_expirations = 0
        self.checkpoint_after_page: int | None = None
        self.resumed_at_page: int | None = None
        self.reprocessed_pages: list[int] = []
        self.selector_changes_handled: list[str] = []
        self._request_starts: dict[int, float] = {}
        self._last_retry_page: int | None = None
        self._pending_session_page: int | None = None
        self._last_committed_page = 0
        self._response_tasks: set[asyncio.Task[None]] = set()
        self._load_existing()

    @staticmethod
    def run_id_from_url(url: str) -> str:
        """Read the stand-owned run ID from the scenario URL."""

        try:
            values = parse_qs(urlsplit(url).query, keep_blank_values=True).get("run_id", [])
        except ValueError as error:
            raise ValueError("Gauntlet evidence requires a valid scenario URL") from error
        if len(values) != 1 or not values[0].strip():
            raise ValueError("Gauntlet evidence requires exactly one non-empty run_id query value")
        return values[0]

    def attach(self, page: Page) -> None:
        """Observe the stand catalog API responses made by this browser page."""

        page.on("request", self._on_request)
        page.on("response", self._schedule_response)

    def _on_request(self, request: Request) -> None:
        if self._catalog_page(request.url) is not None:
            self._request_starts[id(request)] = time.perf_counter()

    def _schedule_response(self, response: Response) -> None:
        task = asyncio.create_task(self._on_response(response))
        self._response_tasks.add(task)
        task.add_done_callback(self._response_tasks.discard)

    async def _on_response(self, response: Response) -> None:
        page_number = self._catalog_page(response.url)
        if page_number is None:
            return
        page = self._page(page_number)
        page["statuses"].append(response.status)
        started = self._request_starts.pop(id(response.request), None)
        if started is not None and response.status < 400:
            page["elapsed_ms"] = max(0, round((time.perf_counter() - started) * 1000))
        if response.status in {429, 503}:
            self._last_retry_page = page_number
        elif response.status == 200 and self._pending_session_page == page_number:
            self.resumed_at_page = page_number
            self._pending_session_page = None
        elif response.status == 401 and self.logins > 0:
            # The browser only reaches the catalog API after successful login. A 401
            # at this point is therefore an observed session expiry. Classify it
            # synchronously so the following 200 response cannot race this update.
            self.session_expirations += 1
            if self._last_committed_page > 0 and self.checkpoint_after_page is None:
                self.checkpoint_after_page = self._last_committed_page
            self._pending_session_page = page_number
            self._last_retry_page = page_number

    async def flush(self) -> None:
        """Wait for response bodies, including the stand's 401 classification, to settle."""

        while self._response_tasks:
            await asyncio.gather(*tuple(self._response_tasks), return_exceptions=True)

    def record_login_success(self) -> None:
        self.logins += 1

    def record_retry_wait(self, seconds: float) -> None:
        if self._last_retry_page is None:
            return
        page_number = self._last_retry_page
        self._last_retry_page = None
        self._page(page_number)["retry_wait_seconds"].append(round(max(0.0, seconds), 3))

    def record_raw_item_ids(self, page_number: int, item_ids: tuple[str, ...]) -> None:
        self._page(page_number)["item_ids"] = list(item_ids)

    def record_selector_fallback(self, fallback: str, page_number: int) -> None:
        target = fallback.split(":", maxsplit=1)[0]
        value = f"{target}@{page_number}"
        if value not in self.selector_changes_handled:
            self.selector_changes_handled.append(value)

    def record_reprocessed_page(self, page_number: int) -> None:
        if page_number not in self.reprocessed_pages:
            self.reprocessed_pages.append(page_number)

    def begin_resume(self, checkpoint_page: int, resumed_at_page: int) -> None:
        if checkpoint_page > 0:
            self.checkpoint_after_page = checkpoint_page
            self._last_committed_page = checkpoint_page
        self.resumed_at_page = resumed_at_page

    def record_page_committed(self, page_number: int) -> None:
        self._last_committed_page = max(self._last_committed_page, page_number)

    def record_checkpoint_before_resume(self, checkpoint_page: int) -> None:
        if (
            checkpoint_page > 0
            and self.resumed_at_page is not None
            and self.checkpoint_after_page is None
        ):
            self.checkpoint_after_page = checkpoint_page

    def finalize_progress(self, *, checkpoint_page: int, failed: bool) -> None:
        if (
            failed
            and checkpoint_page > 0
            and self.checkpoint_after_page is None
            and self.resumed_at_page is None
        ):
            self.checkpoint_after_page = checkpoint_page

    async def write(self) -> str:
        """Write the evidence document without adding fixture-derived observations."""

        await self.flush()
        if not self.pages:
            raise ValueError("no catalog API responses were observed; Gauntlet evidence is empty")
        document = {
            "schema_version": 1,
            "level": self.level,
            "run_id": self.run_id,
            "pages": [
                {"page": number, **self.pages[number]}
                for number in sorted(self.pages)
                if self.pages[number]["statuses"]
            ],
            "logins": self.logins,
            "session_expirations": self.session_expirations,
            "checkpoint_after_page": self.checkpoint_after_page,
            "resumed_at_page": self.resumed_at_page,
            "reprocessed_pages": sorted(self.reprocessed_pages),
            "selector_changes_handled": self.selector_changes_handled,
        }
        if not document["pages"]:
            raise ValueError("no catalog response statuses were observed")
        await asyncio.to_thread(self._write_document, document)
        return str(self.path)

    def _load_existing(self) -> None:
        if not self.path.exists():
            return
        existing = json.loads(self.path.read_text(encoding="utf-8"))
        if (
            not isinstance(existing, dict)
            or existing.get("schema_version") != 1
            or existing.get("level") != self.level
            or existing.get("run_id") != self.run_id
        ):
            raise ValueError("existing Gauntlet evidence belongs to a different run or level")
        self.logins = existing.get("logins", 0)
        self.session_expirations = existing.get("session_expirations", 0)
        self.checkpoint_after_page = existing.get("checkpoint_after_page")
        self.resumed_at_page = existing.get("resumed_at_page")
        self.reprocessed_pages = list(existing.get("reprocessed_pages", []))
        self.selector_changes_handled = list(existing.get("selector_changes_handled", []))
        for entry in existing.get("pages", []):
            number = entry["page"]
            self.pages[number] = {
                "statuses": list(entry.get("statuses", [])),
                "retry_wait_seconds": list(entry.get("retry_wait_seconds", [])),
                "item_ids": list(entry.get("item_ids", [])),
                "elapsed_ms": entry.get("elapsed_ms", 0),
            }

    def _page(self, page_number: int) -> dict[str, Any]:
        return self.pages.setdefault(
            page_number,
            {"statuses": [], "retry_wait_seconds": [], "item_ids": [], "elapsed_ms": 0},
        )

    @staticmethod
    def _catalog_page(url: str) -> int | None:
        try:
            parts = urlsplit(url)
            if parts.path.rstrip("/") != "/api/catalog":
                return None
            values = parse_qs(parts.query, keep_blank_values=True).get("page", [])
            return int(values[0]) if len(values) == 1 else None
        except (TypeError, ValueError):
            return None

    def _write_document(self, document: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(document, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, self.path)
