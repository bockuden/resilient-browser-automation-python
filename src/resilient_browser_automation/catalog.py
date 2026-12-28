"""Browser-based extraction of a paginated catalog."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from urllib.parse import urlsplit

from playwright.async_api import Locator, Page, Response
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from resilient_browser_automation.errors import (
    AuthenticationError,
    ExtractionContractError,
    PermanentTargetError,
    TransientTargetError,
)


@dataclass(frozen=True, slots=True)
class CatalogRecord:
    """One item observed in the browser, with its source page URL."""

    item_id: str
    name: str
    price: Decimal
    source_url: str


@dataclass(frozen=True, slots=True)
class CatalogSelectors:
    """Target-provided test IDs and item ID attribute used by the adapter."""

    catalog: str = "catalog"
    item: str = "catalog-item"
    item_id_attribute: str = "data-item-id"
    item_name: str = "item-name"
    item_price: str = "item-price"
    next_page: str = "next-page"

    def __post_init__(self) -> None:
        if any(not value.strip() for value in self.__slots_values()):
            raise ValueError("catalog selector values must not be empty")
        if not re.fullmatch(r"[A-Za-z_:][A-Za-z0-9_.:-]*", self.item_id_attribute):
            raise ValueError("item ID attribute must be a valid HTML attribute name")

    def __slots_values(self) -> tuple[str, ...]:
        return (
            self.catalog,
            self.item,
            self.item_id_attribute,
            self.item_name,
            self.item_price,
            self.next_page,
        )


class CatalogEndReason(StrEnum):
    """Why catalog extraction stopped."""

    NATURAL_END = "natural_end"
    PAGE_LIMIT = "page_limit"


@dataclass(frozen=True, slots=True)
class CatalogResult:
    """Records gathered before a natural end or configured page limit."""

    records: tuple[CatalogRecord, ...]
    pages_collected: int
    end_reason: CatalogEndReason
    fallbacks_used: tuple[str, ...] = ()


class CatalogAdapter:
    """Extract catalog items through observable browser interactions."""

    def __init__(
        self,
        page: Page,
        *,
        selectors: CatalogSelectors = CatalogSelectors(),
        readiness_timeout_ms: int = 10_000,
        selector_timeout_ms: int = 1_000,
        on_authentication_required: Callable[[Page], Awaitable[None]] | None = None,
        before_operation: Callable[[], Awaitable[None]] | None = None,
        on_rate_limited: Callable[[str | None], None] | None = None,
        on_raw_item_ids: Callable[[int, tuple[str, ...]], None] | None = None,
        on_selector_fallback: Callable[[str, int], None] | None = None,
    ) -> None:
        if readiness_timeout_ms <= 0 or selector_timeout_ms <= 0:
            raise ValueError("readiness and selector timeouts must be positive")
        self._page = page
        self._selectors = selectors
        self._readiness_timeout_ms = readiness_timeout_ms
        self._selector_timeout_ms = selector_timeout_ms
        self._on_authentication_required = on_authentication_required
        self._before_operation = before_operation
        self._on_rate_limited = on_rate_limited
        self._on_raw_item_ids = on_raw_item_ids
        self._on_selector_fallback = on_selector_fallback
        self._last_error_response: Response | None = None
        self._fallbacks_used: list[str] = []
        self._page_number = 1
        self._page.on("response", self._capture_error_response)

    async def extract(
        self,
        *,
        page_limit: int,
        start_page: int = 1,
        initial_page: int = 1,
        on_page: Callable[[int, tuple[CatalogRecord, ...]], Awaitable[None]] | None = None,
        on_reprocessed_page: Callable[[int], None] | None = None,
    ) -> CatalogResult:
        """Read pages from a checkpoint, navigating through prior pages as needed.

        ``initial_page`` is the page already loaded by the target URL. When a
        target supports direct page addressing it can equal ``start_page``;
        otherwise the adapter clicks through prior pages without re-persisting
        them.
        """

        if isinstance(page_limit, bool) or not isinstance(page_limit, int) or page_limit <= 0:
            raise ValueError("page_limit must be a positive integer")
        if (
            isinstance(start_page, bool)
            or not isinstance(start_page, int)
            or start_page <= 0
            or start_page > page_limit + 1
        ):
            raise ValueError("start_page must be no greater than page_limit + 1")
        if (
            isinstance(initial_page, bool)
            or not isinstance(initial_page, int)
            or initial_page <= 0
            or initial_page > start_page
        ):
            raise ValueError("initial_page must be a positive integer no greater than start_page")

        records: list[CatalogRecord] = []
        page_number = initial_page
        while True:
            self._page_number = page_number
            await self._wait_for_page(page_number)
            if page_number < start_page:
                if on_reprocessed_page is not None:
                    on_reprocessed_page(page_number)
                next_page = await self._resolve_next_page()
                if next_page is None:
                    raise ExtractionContractError(
                        f"catalog ended before the requested resume page {start_page}"
                    )
                self._last_error_response = None
                try:
                    if self._before_operation is not None:
                        await self._before_operation()
                    await next_page.click()
                except PlaywrightTimeoutError as error:
                    raise ExtractionContractError(
                        "catalog next-page control is not actionable"
                    ) from error
                page_number += 1
                continue

            page_records = tuple(await self._read_records(page_number))
            next_page = await self._resolve_next_page()
            if page_number > 1 and not page_records and next_page is None:
                return CatalogResult(
                    tuple(records),
                    page_number - 1,
                    CatalogEndReason.NATURAL_END,
                    tuple(self._fallbacks_used),
                )
            if page_number > page_limit:
                return CatalogResult(
                    tuple(records),
                    page_limit,
                    CatalogEndReason.PAGE_LIMIT,
                    tuple(self._fallbacks_used),
                )
            records.extend(page_records)
            if on_page is not None:
                await on_page(page_number, page_records)
            if next_page is None:
                return CatalogResult(
                    tuple(records),
                    page_number,
                    CatalogEndReason.NATURAL_END,
                    tuple(self._fallbacks_used),
                )
            if page_number == page_limit:
                return CatalogResult(
                    tuple(records),
                    page_number,
                    CatalogEndReason.PAGE_LIMIT,
                    tuple(self._fallbacks_used),
                )

            self._last_error_response = None
            try:
                if self._before_operation is not None:
                    await self._before_operation()
                await next_page.click()
            except PlaywrightTimeoutError as error:
                raise ExtractionContractError(
                    "catalog next-page control is not actionable"
                ) from error
            page_number += 1

    async def _resolve_next_page(self) -> Locator | None:
        primary = self._page.get_by_test_id(self._selectors.next_page)
        try:
            await self._page.wait_for_function(
                "([test_id]) => Array.from(document.querySelectorAll('[data-testid]')).some("
                "element => element.dataset.testid === test_id) || "
                "Array.from(document.querySelectorAll('button')).some(button => "
                "button.getAttribute('aria-label') === 'Next page' || "
                "button.innerText.trim() === 'Next page')",
                arg=[self._selectors.next_page],
                timeout=self._selector_timeout_ms,
            )
        except PlaywrightTimeoutError:
            pass
        count = await primary.count()
        if count > 1:
            raise ExtractionContractError(
                "catalog next-page control is ambiguous: multiple markers"
            )

        if count == 1:
            control = primary
        else:
            semantic = self._page.get_by_role(
                "button", name="Next page", exact=True, include_hidden=True
            )
            semantic_count = await semantic.count()
            if semantic_count > 1:
                raise ExtractionContractError(
                    "catalog next-page control is ambiguous: multiple semantic buttons"
                )
            if semantic_count == 0:
                if await self._page.locator("nav button").count():
                    raise ExtractionContractError(
                        "catalog next-page control is missing its required marker"
                    )
                return None
            control = semantic
            self._record_fallback("next_page:role=button[name='Next page']")

        if not await control.is_visible():
            raise ExtractionContractError("catalog next-page control is hidden")
        if not await control.is_enabled():
            raise ExtractionContractError("catalog next-page control is disabled")
        return control

    def _record_fallback(self, fallback: str) -> None:
        if fallback not in self._fallbacks_used:
            self._fallbacks_used.append(fallback)
        if self._on_selector_fallback is not None:
            self._on_selector_fallback(fallback, self._page_number)

    async def _wait_for_page(self, page_number: int) -> None:
        while True:
            if self._last_error_response is not None and self._last_error_response.status == 401:
                if not _is_login_page(self._page.url):
                    try:
                        await self._page.wait_for_url(
                            "**/login**", timeout=self._readiness_timeout_ms
                        )
                    except PlaywrightTimeoutError as error:
                        raise AuthenticationError(
                            "target session expired but the login page did not open"
                        ) from error
                await self._authenticate()
                self._last_error_response = None
                continue
            if _is_login_page(self._page.url):
                await self._authenticate()
                self._last_error_response = None
                continue

            status = self._page.get_by_role("status")
            catalog = self._page.get_by_test_id(self._selectors.catalog)
            try:
                await self._page.wait_for_function(
                    "([catalog_id]) => window.location.pathname === '/login' || "
                    "(document.querySelector('[role=status]') !== null && "
                    "Array.from(document.querySelectorAll('[data-testid]')).some("
                    "element => element.dataset.testid === catalog_id))",
                    arg=[self._selectors.catalog],
                    timeout=self._readiness_timeout_ms,
                )
            except PlaywrightTimeoutError as error:
                if _is_login_page(self._page.url) or (
                    self._last_error_response is not None
                    and self._last_error_response.status == 401
                ):
                    continue
                raise ExtractionContractError(
                    "catalog page is missing its status or catalog container"
                ) from error
            if _is_login_page(self._page.url):
                continue
            if await status.count() != 1 or await catalog.count() != 1:
                if (
                    self._last_error_response is not None
                    and self._last_error_response.status == 401
                ):
                    continue
                raise ExtractionContractError(
                    "catalog page is missing its status or catalog container"
                )
            try:
                await status.wait_for(state="visible", timeout=self._readiness_timeout_ms)
                await self._page.wait_for_function(
                    "([number]) => { if (window.location.pathname === '/login') return true; "
                    "const status = document.querySelector('[role=status]'); "
                    "return status && (status.dataset.state === 'error' || "
                    "(status.dataset.state === 'success' && "
                    "status.textContent.includes(`Page ${number} loaded`))); }",
                    arg=[page_number],
                    timeout=self._readiness_timeout_ms,
                )
            except PlaywrightTimeoutError as error:
                if _is_login_page(self._page.url):
                    continue
                raise TransientTargetError(
                    f"catalog page {page_number} did not become ready in time"
                ) from error
            if _is_login_page(self._page.url):
                continue
            if await status.get_attribute("data-state") == "error":
                message = (await status.inner_text()).strip()
                retry_after = None
                if self._last_error_response is not None:
                    if self._last_error_response.status == 401:
                        await self._authenticate()
                        continue
                    if self._last_error_response.status != 429 and not (
                        500 <= self._last_error_response.status <= 599
                    ):
                        raise PermanentTargetError(message or "catalog request failed permanently")
                    retry_after = await self._last_error_response.header_value("Retry-After")
                    if (
                        self._last_error_response.status == 429
                        and self._on_rate_limited is not None
                    ):
                        self._on_rate_limited(retry_after)
                raise TransientTargetError(
                    message or f"catalog page {page_number} failed to load",
                    retry_after=retry_after,
                )
            return

    async def _authenticate(self) -> None:
        if self._on_authentication_required is None:
            raise AuthenticationError("target session expired and credentials are unset")
        await self._on_authentication_required(self._page)

    def _capture_error_response(self, response: Response) -> None:
        if response.request.resource_type not in {"fetch", "xhr"}:
            return
        if response.status >= 400:
            self._last_error_response = response
        elif response.status == 200 and self._last_error_response is not None:
            previous = urlsplit(self._last_error_response.url)
            current = urlsplit(response.url)
            if (current.scheme, current.netloc, current.path) == (
                previous.scheme,
                previous.netloc,
                previous.path,
            ):
                self._last_error_response = None

    async def _read_records(self, page_number: int) -> list[CatalogRecord]:
        catalog = self._page.get_by_test_id(self._selectors.catalog)
        items = await self._resolve_items(catalog)
        records: list[CatalogRecord] = []
        for index in range(await items.count()):
            item = items.nth(index)
            item_id = await item.get_attribute(self._selectors.item_id_attribute)
            name = await self._required_text(item, self._selectors.item_name, "name")
            raw_price = await self._required_text(item, self._selectors.item_price, "price")
            if item_id is None or not item_id.strip() or item_id != item_id.strip():
                raise ExtractionContractError("catalog item has an invalid stable ID")
            if not name:
                raise ExtractionContractError("catalog item is missing its name")
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw_price):
                raise ExtractionContractError("catalog item has an invalid price representation")
            try:
                price = Decimal(raw_price)
            except InvalidOperation as error:
                raise ExtractionContractError("catalog item has an invalid price") from error
            if not price.is_finite():
                raise ExtractionContractError("catalog item has an invalid price")
            records.append(CatalogRecord(item_id, name, price, self._page.url))
        if self._on_raw_item_ids is not None:
            self._on_raw_item_ids(page_number, tuple(record.item_id for record in records))
        return self._deduplicate_page_records(records)

    @staticmethod
    def _deduplicate_page_records(records: list[CatalogRecord]) -> list[CatalogRecord]:
        unique: list[CatalogRecord] = []
        by_id: dict[str, CatalogRecord] = {}
        for record in records:
            previous = by_id.get(record.item_id)
            if previous is None:
                by_id[record.item_id] = record
                unique.append(record)
            elif previous != record:
                raise ExtractionContractError(
                    f"catalog page contains conflicting records for item ID {record.item_id!r}"
                )
        return unique

    async def _resolve_items(self, catalog: Locator) -> Locator:
        items = catalog.get_by_test_id(self._selectors.item)
        if await items.count():
            return items

        semantic = catalog.locator(f":scope > [{self._selectors.item_id_attribute}]")
        if await semantic.count():
            self._record_fallback(f"item:[{self._selectors.item_id_attribute}]")
            return semantic
        if await catalog.locator(":scope > *").count():
            raise ExtractionContractError("catalog contains items without the required item marker")
        return items

    async def _required_text(self, item: Locator, test_id: str, label: str) -> str:
        locator = item.get_by_test_id(test_id)
        count = await locator.count()
        if count == 0:
            raise ExtractionContractError(f"catalog item is missing its {label} element")
        if count > 1:
            raise ExtractionContractError(f"catalog item has ambiguous {label} elements")
        value = (await locator.inner_text()).strip()
        if not value:
            raise ExtractionContractError(f"catalog item has an empty {label} value")
        if not await locator.is_visible():
            raise ExtractionContractError(f"catalog item {label} element is hidden")
        return value


def _is_login_page(url: str) -> bool:
    try:
        return urlsplit(url).path.rstrip("/") == "/login"
    except ValueError:
        return False
