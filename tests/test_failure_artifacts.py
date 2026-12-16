"""Tests for bounded terminal failure evidence."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from resilient_browser_automation.errors import PermanentTargetError
from resilient_browser_automation.failure_artifacts import FailureArtifactCapture


class _Tracing:
    def __init__(self, trace: bytes = b"trace-data") -> None:
        self.trace = trace
        self.started = False

    async def start(self, **_: Any) -> None:
        self.started = True

    async def stop(self, *, path: str | None = None) -> None:
        self.started = False
        if path is not None:
            Path(path).write_bytes(self.trace)


class _Context:
    def __init__(self, trace: bytes = b"trace-data") -> None:
        self.tracing = _Tracing(trace)


class _Page:
    def __init__(self, markup: str = "<main>safe test page</main>") -> None:
        self.markup = markup

    def is_closed(self) -> bool:
        return False

    async def screenshot(self, **_: Any) -> bytes:
        return b"png-data"

    async def content(self) -> str:
        return self.markup


def _capture(root: Path, **overrides: Any) -> FailureArtifactCapture:
    options: dict[str, Any] = {
        "root": root,
        "job_id": "job-private-token=abc123",
        "run_id": "12345678-1234-5678-1234-567812345678",
        "attempt": 1,
        "target_name": "catalog",
        "timeout_seconds": 1,
        "max_file_bytes": 1024,
        "retention_count": 20,
    }
    options.update(overrides)
    return FailureArtifactCapture(**options)


def test_publish_writes_artifacts_and_redacts_manifest_metadata(tmp_path: Path) -> None:
    async def scenario() -> None:
        context = _Context()
        capture = _capture(tmp_path)
        await capture.start_trace(context)  # type: ignore[arg-type]
        await capture.capture_attempt(_Page(), context)  # type: ignore[arg-type]

        relative_manifest = await capture.publish(
            error=PermanentTargetError("failed at https://example.test/path?token=secret"),
            checkpoint_page=3,
        )

        assert relative_manifest is not None
        bundle = tmp_path / relative_manifest
        manifest = json.loads((tmp_path / relative_manifest).read_text(encoding="utf-8"))
        assert (bundle.parent / "screenshot.png").read_bytes() == b"png-data"
        assert (bundle.parent / "page.html").read_text(encoding="utf-8") == (
            "<main>safe test page</main>"
        )
        assert (bundle.parent / "trace.zip").read_bytes() == b"trace-data"
        assert manifest["failure_category"] == "permanent_target"
        assert manifest["checkpoint_page"] == 3
        assert manifest["metadata_redacted"] is True
        assert manifest["artifacts"]["trace"]["status"] == "available"
        assert "?token=secret" not in manifest["error"]
        assert "abc123" not in manifest["job_id"]

    asyncio.run(scenario())


def test_capture_failures_preserve_error_and_publish_partial_manifest(
    tmp_path: Path,
) -> None:
    class _ClosedPage(_Page):
        def is_closed(self) -> bool:
            return True

    async def scenario() -> None:
        capture = _capture(tmp_path)
        original = RuntimeError("original navigation failure")
        await capture.capture_attempt(_ClosedPage(), _Context())  # type: ignore[arg-type]
        manifest_path = await capture.publish(error=original, checkpoint_page=0)

        assert manifest_path is not None
        manifest = json.loads((tmp_path / manifest_path).read_text(encoding="utf-8"))
        assert manifest["error"] == "original navigation failure"
        assert manifest["artifacts"]["screenshot"]["status"] == "unavailable"
        assert manifest["artifacts"]["html"]["status"] == "unavailable"
        assert manifest["partial_artifacts"]

    asyncio.run(scenario())


def test_html_and_trace_respect_file_limit(tmp_path: Path) -> None:
    async def scenario() -> None:
        context = _Context(trace=b"t" * 50)
        capture = _capture(tmp_path, max_file_bytes=8)
        await capture.start_trace(context)  # type: ignore[arg-type]
        await capture.capture_attempt(_Page("<main>long content</main>"), context)  # type: ignore[arg-type]
        manifest_path = await capture.publish(error=RuntimeError("failed"), checkpoint_page=0)

        assert manifest_path is not None
        bundle = (tmp_path / manifest_path).parent
        manifest = json.loads((tmp_path / manifest_path).read_text(encoding="utf-8"))
        assert (bundle / "page.html").stat().st_size <= 8
        assert manifest["artifacts"]["html"]["status"] == "truncated"
        assert manifest["artifacts"]["trace"]["status"] == "unavailable"
        assert not (bundle / "trace.zip").exists()

    asyncio.run(scenario())


def test_capture_timeout_and_retention_are_bounded(tmp_path: Path) -> None:
    async def scenario() -> None:
        class _SlowPage(_Page):
            async def screenshot(self, **_: Any) -> bytes:
                await asyncio.sleep(0.05)
                return b"late-image"

        timed = _capture(tmp_path / "timed", timeout_seconds=0.001)
        await timed.capture_attempt(_SlowPage(), None)  # type: ignore[arg-type]
        timed_path = await timed.publish(error=RuntimeError("slow failure"), checkpoint_page=0)
        assert timed_path is not None
        timed_manifest = json.loads((tmp_path / "timed" / timed_path).read_text(encoding="utf-8"))
        assert timed_manifest["artifacts"]["screenshot"]["status"] == "unavailable"
        assert "time limit" in timed_manifest["artifacts"]["screenshot"]["reason"]

        root = tmp_path / "retained"
        for index in range(3):
            capture = _capture(
                root,
                run_id=f"12345678-1234-5678-1234-56781234567{index}",
                attempt=index + 1,
                retention_count=2,
            )
            await capture.capture_attempt(None, None)
            await capture.publish(error=RuntimeError("controlled failure"), checkpoint_page=0)

        assert len(list(root.glob("job-*/run-*/attempt-*/manifest.json"))) == 2

    asyncio.run(scenario())
