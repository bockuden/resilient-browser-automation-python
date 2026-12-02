"""Live Chromium smoke test for owned browser and job resources."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest
from playwright.async_api import Browser, BrowserContext, Page

from resilient_browser_automation import (
    BrowserManager,
    CatalogAdapter,
    CatalogEndReason,
    CatalogRecord,
    ExtractionContractError,
    JobSpec,
    SQLiteStore,
    TargetConfig,
    TransientTargetError,
)
from resilient_browser_automation.storage import JobState
from resilient_browser_automation.test_runs import TestRun as RunContext

pytestmark = pytest.mark.integration


def test_chromium_opens_page_and_closes_owned_resources(test_run: RunContext) -> None:
    async def run() -> None:
        manager = BrowserManager()
        browser: Browser | None = None
        context: BrowserContext | None = None
        page: Page | None = None

        async with manager:
            browser = manager.browser
            async with manager.open_job() as job:
                context = job.context
                page = job.page
                response = await page.goto(test_run.scenario_url("success"))
                assert response is not None
                assert response.status == 200
                assert await page.title() == "Deterministic demo catalog"

            assert page is not None and page.is_closed()
            assert context is not None and context.pages == []

        assert browser is not None
        assert not browser.is_connected()

    asyncio.run(run())


def test_job_contexts_do_not_share_authentication_state(test_run: RunContext) -> None:
    async def run() -> None:
        async with BrowserManager() as manager:
            async with manager.open_job() as first_job:
                await first_job.page.goto(f"{test_run.base_url}/health")
                await first_job.context.add_cookies(
                    [{"name": "session", "value": "first-job", "url": test_run.base_url}]
                )

                async with manager.open_job() as second_job:
                    first_cookies = await first_job.context.cookies()
                    second_cookies = await second_job.context.cookies()

                    assert any(cookie["value"] == "first-job" for cookie in first_cookies)
                    assert second_cookies == []

    asyncio.run(run())


def test_catalog_adapter_extracts_records_through_browser_pagination(test_run: RunContext) -> None:
    async def run() -> None:
        async with BrowserManager() as manager:
            async with manager.open_job() as job:
                response = await job.page.goto(test_run.scenario_url("success", total_pages=3))
                assert response is not None and response.status == 200

                committed_pages: list[tuple[int, int]] = []

                async def record_page(page_number: int, records: tuple[object, ...]) -> None:
                    committed_pages.append((page_number, len(records)))

                result = await CatalogAdapter(job.page).extract(page_limit=3, on_page=record_page)

        assert result.end_reason is CatalogEndReason.NATURAL_END
        assert result.pages_collected == 3
        assert committed_pages == [(1, 5), (2, 5), (3, 5)]
        assert [record.item_id for record in result.records] == [
            f"item-{item_id:03d}" for item_id in range(1, 16)
        ]
        assert [record.price for record in result.records] == [
            Decimal(f"{item_id}.99") for item_id in range(1, 16)
        ]
        assert all(
            record.source_url == test_run.scenario_url("success", total_pages=3)
            for record in result.records
        )

    asyncio.run(run())


def test_catalog_adapter_reports_page_limit_separately(test_run: RunContext) -> None:
    async def run() -> None:
        async with BrowserManager() as manager:
            async with manager.open_job() as job:
                response = await job.page.goto(test_run.scenario_url("success", total_pages=4))
                assert response is not None and response.status == 200

                result = await CatalogAdapter(job.page).extract(page_limit=2)

        assert result.end_reason is CatalogEndReason.PAGE_LIMIT
        assert result.pages_collected == 2
        assert len(result.records) == 10

    asyncio.run(run())


def test_catalog_loading_failure_is_not_successful_empty_output(test_run: RunContext) -> None:
    async def run() -> None:
        async with BrowserManager() as manager:
            async with manager.open_job() as job:
                response = await job.page.goto(test_run.scenario_url("permanent"))
                assert response is not None and response.status == 200

                with pytest.raises(TransientTargetError, match="HTTP 500"):
                    await CatalogAdapter(job.page).extract(page_limit=1)

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["changed", "missing"])
def test_catalog_item_selector_change_uses_stable_id_fallback(
    test_run: RunContext,
    mode: str,
) -> None:
    async def run() -> None:
        async with BrowserManager() as manager:
            async with manager.open_job() as job:
                response = await job.page.goto(
                    test_run.scenario_url(
                        "selector-failure",
                        selector_failure_target="item",
                        selector_failure_mode=mode,
                        selector_failure_page=1,
                    )
                )
                assert response is not None and response.status == 200

                result = await CatalogAdapter(job.page).extract(page_limit=1)

        assert result.end_reason is CatalogEndReason.PAGE_LIMIT
        assert [record.item_id for record in result.records] == [
            f"item-{item_id:03d}" for item_id in range(1, 6)
        ]
        assert result.fallbacks_used == ("item:[data-item-id]",)

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["changed", "missing"])
def test_catalog_next_page_selector_change_uses_accessible_button(
    test_run: RunContext,
    mode: str,
) -> None:
    async def run() -> None:
        async with BrowserManager() as manager:
            async with manager.open_job() as job:
                response = await job.page.goto(
                    test_run.scenario_url(
                        "selector-failure",
                        total_pages=3,
                        selector_failure_target="next_page",
                        selector_failure_mode=mode,
                        selector_failure_page=1,
                    )
                )
                assert response is not None and response.status == 200

                result = await CatalogAdapter(job.page).extract(page_limit=3)

        assert result.pages_collected == 3
        assert [record.item_id for record in result.records] == [
            f"item-{item_id:03d}" for item_id in range(1, 16)
        ]
        assert result.fallbacks_used == ("next_page:role=button[name='Next page']",)

    asyncio.run(run())


def test_catalog_waits_for_a_delayed_next_page_control(test_run: RunContext) -> None:
    async def run() -> None:
        async with BrowserManager() as manager:
            async with manager.open_job() as job:
                response = await job.page.goto(
                    test_run.scenario_url(
                        "selector-failure",
                        total_pages=2,
                        selector_failure_target="next_page",
                        selector_failure_mode="delayed",
                        selector_failure_page=1,
                        selector_failure_delay_ms=750,
                    )
                )
                assert response is not None and response.status == 200

                result = await CatalogAdapter(job.page).extract(page_limit=2)

        assert result.pages_collected == 2
        assert [record.item_id for record in result.records] == [
            f"item-{item_id:03d}" for item_id in range(1, 11)
        ]
        assert result.fallbacks_used == ()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("mode", "message"),
    [("hidden", "hidden"), ("disabled", "disabled"), ("multiple", "ambiguous")],
)
def test_catalog_rejects_unsafe_next_page_controls(
    test_run: RunContext,
    mode: str,
    message: str,
) -> None:
    async def run() -> None:
        async with BrowserManager() as manager:
            async with manager.open_job() as job:
                response = await job.page.goto(
                    test_run.scenario_url(
                        "selector-failure",
                        total_pages=3,
                        selector_failure_target="next_page",
                        selector_failure_mode=mode,
                        selector_failure_page=1,
                    )
                )
                assert response is not None and response.status == 200

                with pytest.raises(ExtractionContractError, match=message):
                    await CatalogAdapter(job.page).extract(page_limit=3)

    asyncio.run(run())


def test_catalog_missing_required_field_is_not_an_empty_record(test_run: RunContext) -> None:
    async def run() -> None:
        async with BrowserManager() as manager:
            async with manager.open_job() as job:
                response = await job.page.goto(test_run.scenario_url("success", total_pages=1))
                assert response is not None and response.status == 200
                await job.page.get_by_test_id("item-price").first.evaluate(
                    "element => element.remove()"
                )

                with pytest.raises(ExtractionContractError, match="missing its price element"):
                    await CatalogAdapter(job.page).extract(page_limit=1)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("field", "bad_value", "message"),
    [
        ("id", "  ", "invalid stable ID"),
        ("name", "  ", "empty name value"),
        ("price", "NaN", "invalid price representation"),
        ("price", "-1.25", "invalid price representation"),
        ("price", "1e3", "invalid price representation"),
    ],
)
def test_catalog_rejects_malformed_required_values(
    test_run: RunContext,
    field: str,
    bad_value: str,
    message: str,
) -> None:
    async def run() -> None:
        async with BrowserManager() as manager:
            async with manager.open_job() as job:
                response = await job.page.goto(test_run.scenario_url("success", total_pages=1))
                assert response is not None and response.status == 200
                if field == "id":
                    await job.page.get_by_test_id("catalog-item").first.evaluate(
                        "(element, value) => element.setAttribute('data-item-id', value)", bad_value
                    )
                else:
                    test_id = "item-name" if field == "name" else "item-price"
                    await job.page.get_by_test_id(test_id).first.evaluate(
                        "(element, value) => element.textContent = value", bad_value
                    )

                with pytest.raises(ExtractionContractError, match=message):
                    await CatalogAdapter(job.page).extract(page_limit=1)

    asyncio.run(run())


@pytest.mark.parametrize("conflicting", [False, True])
def test_catalog_same_page_duplicates_are_checked_before_commit(
    test_run: RunContext,
    conflicting: bool,
) -> None:
    async def run() -> None:
        async with BrowserManager() as manager:
            async with manager.open_job() as job:
                response = await job.page.goto(test_run.scenario_url("success", total_pages=1))
                assert response is not None and response.status == 200
                await job.page.get_by_test_id("catalog-item").first.evaluate(
                    "(element, conflicting) => { const copy = element.cloneNode(true); "
                    "if (conflicting) copy.querySelector("
                    "'[data-testid=item-name]').textContent = 'Conflict'; "
                    "element.parentElement.append(copy); }",
                    conflicting,
                )

                if conflicting:
                    with pytest.raises(ExtractionContractError, match="conflicting records"):
                        await CatalogAdapter(job.page).extract(page_limit=1)
                    return
                result = await CatalogAdapter(job.page).extract(page_limit=1)

        assert len(result.records) == 5
        assert len({record.item_id for record in result.records}) == 5

    asyncio.run(run())


def test_invalid_page_does_not_advance_checkpoint_or_persist_partial_rows(
    test_run: RunContext,
) -> None:
    async def run() -> None:
        database = test_run.storage_dir / "invalid-page.sqlite3"
        target_url = test_run.scenario_url("duplicates", total_pages=2)
        job_id = "invalid-second-page"
        store = SQLiteStore(database)
        await store.initialize()
        await store.create_job(
            JobSpec(
                job_id=job_id,
                target=TargetConfig(name="test-catalog", base_url=test_run.base_url),
                target_url=target_url,
                page_limit=2,
            )
        )
        await store.set_job_state(job_id, JobState.RUNNING)

        async with BrowserManager() as manager:
            async with manager.open_job() as job:
                await job.page.add_init_script(
                    """(() => {
                      const originalFetch = window.fetch.bind(window);
                      window.fetch = async (...args) => {
                        const response = await originalFetch(...args);
                        const requestUrl = new URL(
                          args[0] instanceof Request ? args[0].url : String(args[0]),
                          window.location.href,
                        );
                        if (
                          requestUrl.pathname === '/api/catalog' &&
                          requestUrl.searchParams.get('page') === '2'
                        ) {
                          const payload = await response.clone().json();
                          payload.items[0].price = -1.25;
                          return new Response(JSON.stringify(payload), {
                            status: response.status,
                            headers: { 'content-type': 'application/json' },
                          });
                        }
                        return response;
                      };
                    })()"""
                )
                response = await job.page.goto(target_url)
                assert response is not None and response.status == 200

                async def commit_page(
                    page_number: int,
                    records: tuple[CatalogRecord, ...],
                ) -> None:
                    await store.save_page(job_id, page_number, records)

                with pytest.raises(ExtractionContractError, match="invalid price representation"):
                    await CatalogAdapter(job.page).extract(page_limit=2, on_page=commit_page)

        assert await store.get_checkpoint(job_id) == 1
        records = await store.get_records(job_id)
        assert tuple(record.item_id for record in records) == tuple(
            f"item-{item_id:03d}" for item_id in range(1, 6)
        )
        assert len(records) == 5

    asyncio.run(run())


def test_successful_empty_catalog_is_a_valid_natural_end() -> None:
    async def run() -> None:
        async with BrowserManager() as manager:
            async with manager.open_job() as job:
                await job.page.set_content(
                    '<p role="status" data-state="success">Page 1 loaded</p>'
                    '<section data-testid="catalog"></section><nav></nav>'
                )
                result = await CatalogAdapter(job.page).extract(page_limit=5)

        assert result.records == ()
        assert result.pages_collected == 1
        assert result.end_reason is CatalogEndReason.NATURAL_END

    asyncio.run(run())


def test_page_number_mismatch_is_rejected_before_checkpoint_commit(test_run: RunContext) -> None:
    async def run() -> None:
        database = test_run.storage_dir / "page-mismatch.sqlite3"
        target_url = test_run.scenario_url("success", total_pages=2)
        job_id = "page-mismatch"
        store = SQLiteStore(database)
        await store.initialize()
        await store.create_job(
            JobSpec(
                job_id=job_id,
                target=TargetConfig(name="test-catalog", base_url=test_run.base_url),
                target_url=target_url,
                page_limit=2,
            )
        )

        async with BrowserManager() as manager:
            async with manager.open_job() as job:
                response = await job.page.goto(target_url)
                assert response is not None and response.status == 200
                await job.page.get_by_role("status").evaluate(
                    "element => element.textContent = 'Page 2 loaded'"
                )

                async def commit_page(
                    page_number: int,
                    records: tuple[CatalogRecord, ...],
                ) -> None:
                    await store.save_page(job_id, page_number, records)

                with pytest.raises(TransientTargetError, match="page 1 did not become ready"):
                    await CatalogAdapter(job.page, readiness_timeout_ms=100).extract(
                        page_limit=2,
                        on_page=commit_page,
                    )

        assert await store.get_checkpoint(job_id) == 0
        assert await store.get_records(job_id) == ()

    asyncio.run(run())
