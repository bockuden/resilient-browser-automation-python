"""Opt-in subprocess synchronization used only by forced-termination tests."""

from __future__ import annotations

import os
import socket


def _install_checkpoint_gate() -> None:
    address = os.environ.get("RBA_TEST_CHECKPOINT_GATE")
    gate_page_text = os.environ.get("RBA_TEST_CHECKPOINT_PAGE")
    if address is None or gate_page_text is None:
        return

    from resilient_browser_automation.catalog import CatalogRecord
    from resilient_browser_automation.storage import SQLiteStore

    host, port_text = address.rsplit(":", maxsplit=1)
    gate_page = int(gate_page_text)
    original_save_page = SQLiteStore.save_page

    async def save_page_and_wait_for_test(
        store: SQLiteStore,
        job_id: str,
        page_number: int,
        records: tuple[CatalogRecord, ...],
    ) -> None:
        await original_save_page(store, job_id, page_number, records)
        if page_number == gate_page:
            with socket.create_connection((host, int(port_text)), timeout=10) as connection:
                connection.sendall(f"page-committed:{page_number}\n".encode())
                connection.recv(1)

    setattr(SQLiteStore, "save_page", save_page_and_wait_for_test)


_install_checkpoint_gate()
