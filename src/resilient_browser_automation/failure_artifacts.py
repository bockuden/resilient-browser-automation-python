"""Bounded, privacy-aware artifacts captured for terminal browser failures."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from playwright.async_api import BrowserContext, Page

from resilient_browser_automation.errors import AutomationError
from resilient_browser_automation.events import redact_sensitive_text

_JOB_COMPONENT_PATTERN = re.compile(r"^job-[0-9a-f]{16}$")
_RUN_COMPONENT_PATTERN = re.compile(r"^run-[0-9a-fA-F-]{36}$")
_ATTEMPT_COMPONENT_PATTERN = re.compile(r"^attempt-[0-9]{4,}$")


class FailureArtifactCapture:
    """Collect bounded browser evidence, then publish it only for a terminal failure."""

    def __init__(
        self,
        *,
        root: Path,
        job_id: str,
        run_id: str,
        attempt: int,
        target_name: str,
        timeout_seconds: float,
        max_file_bytes: int,
        retention_count: int,
    ) -> None:
        job_key = hashlib.sha256(job_id.encode("utf-8")).hexdigest()[:16]
        self._root = root
        self._job_id = redact_sensitive_text(job_id)
        self._run_id = run_id
        self._attempt = attempt
        self._target_name = redact_sensitive_text(target_name)
        self._timeout_seconds = timeout_seconds
        self._max_file_bytes = max_file_bytes
        self._retention_count = retention_count
        self._directory = root / f"job-{job_key}" / f"run-{run_id}" / f"attempt-{attempt:04d}"
        self._trace_context: BrowserContext | None = None
        self._trace_started = False
        self._captured = False
        self.warning: str | None = None
        self._artifacts: dict[str, dict[str, Any]] = {
            "screenshot": {"status": "unavailable", "reason": "no page was available"},
            "html": {"status": "unavailable", "reason": "no page was available"},
            "trace": {"status": "unavailable", "reason": "no browser context was available"},
        }

    @property
    def captured(self) -> bool:
        """Whether this attempt has already tried to collect its browser evidence."""

        return self._captured

    async def start_trace(self, context: BrowserContext) -> None:
        """Start a low-volume trace; diagnostics remain best-effort."""

        self._trace_context = context
        try:
            async with asyncio.timeout(self._timeout_seconds):
                await context.tracing.start(
                    screenshots=False,
                    snapshots=False,
                    sources=False,
                )
            self._trace_started = True
            self._artifacts["trace"] = {"status": "pending"}
        except Exception as error:
            self._artifacts["trace"] = {
                "status": "unavailable",
                "reason": f"trace could not start ({type(error).__name__})",
            }

    async def capture_attempt(self, page: Page | None, context: BrowserContext | None) -> None:
        """Capture screenshot, HTML, and trace under one time budget."""

        if self._captured:
            return
        self._captured = True
        if context is not None and self._trace_context is None:
            self._trace_context = context
        if page is not None:
            self._artifacts["screenshot"] = {"status": "pending"}
            self._artifacts["html"] = {"status": "pending"}
        try:
            async with asyncio.timeout(self._timeout_seconds):
                await asyncio.to_thread(self._directory.mkdir, parents=True, exist_ok=True)
                if page is not None:
                    await self._capture_screenshot(page)
                    await self._capture_html(page)
                if self._trace_started and context is not None:
                    await self._capture_trace(context)
        except TimeoutError:
            self._mark_pending_unavailable("capture time limit reached")
        except Exception as error:
            self._mark_pending_unavailable(f"capture failed ({type(error).__name__})")

    async def stop_trace(self) -> None:
        """Stop a successful attempt's trace without retaining it."""

        if not self._trace_started or self._trace_context is None:
            return
        try:
            async with asyncio.timeout(self._timeout_seconds):
                await self._trace_context.tracing.stop()
        except Exception:
            pass
        finally:
            self._trace_started = False

    async def discard(self) -> None:
        """Delete provisional data after a retry or a successful run."""

        await self.stop_trace()
        try:
            if self._directory.exists():
                await asyncio.to_thread(shutil.rmtree, self._directory)
        except Exception:
            pass

    async def publish(
        self,
        *,
        error: BaseException,
        checkpoint_page: int,
    ) -> str | None:
        """Write a redacted manifest and prune older bundles after a terminal failure."""

        if not self._captured:
            await self.capture_attempt(None, None)
        partial = [
            f"{name}: {details['reason']}"
            for name, details in self._artifacts.items()
            if details["status"] != "available"
        ]
        failure_category = error.code.value if isinstance(error, AutomationError) else None
        manifest = {
            "schema_version": 1,
            "job_id": self._job_id,
            "run_id": self._run_id,
            "attempt": self._attempt,
            "target": self._target_name,
            "checkpoint_page": checkpoint_page,
            "captured_at": datetime.now(UTC).isoformat(),
            "failure_category": failure_category,
            "error_type": type(error).__name__,
            "error": redact_sensitive_text(str(error) or type(error).__name__),
            "metadata_redacted": True,
            "artifacts": self._artifacts,
            "partial_artifacts": partial,
        }
        manifest_path = self._directory / "manifest.json"
        try:
            await asyncio.to_thread(self._write_manifest, manifest_path, manifest)
            await asyncio.to_thread(self._prune_old_bundles)
        except Exception as capture_error:
            self.warning = (
                "failure artifact manifest could not be written "
                f"({type(capture_error).__name__}); original error was preserved"
            )
            return None
        return manifest_path.relative_to(self._root).as_posix()

    async def _capture_screenshot(self, page: Page) -> None:
        try:
            if page.is_closed():
                raise RuntimeError("page is closed")
            image = await page.screenshot(full_page=False, type="png")
            if len(image) > self._max_file_bytes:
                self._artifacts["screenshot"] = {
                    "status": "unavailable",
                    "reason": "screenshot exceeded the configured file size limit",
                }
                return
            await asyncio.to_thread((self._directory / "screenshot.png").write_bytes, image)
            self._artifacts["screenshot"] = {"status": "available", "bytes": len(image)}
        except Exception as error:
            self._artifacts["screenshot"] = {
                "status": "unavailable",
                "reason": f"screenshot capture failed ({type(error).__name__})",
            }

    async def _capture_html(self, page: Page) -> None:
        try:
            if page.is_closed():
                raise RuntimeError("page is closed")
            markup = (await page.content()).encode("utf-8")
            truncated = len(markup) > self._max_file_bytes
            if truncated:
                markup = markup[: self._max_file_bytes]
                while True:
                    try:
                        markup.decode("utf-8")
                        break
                    except UnicodeDecodeError:
                        markup = markup[:-1]
            await asyncio.to_thread((self._directory / "page.html").write_bytes, markup)
            status = "truncated" if truncated else "available"
            details: dict[str, Any] = {"status": status, "bytes": len(markup)}
            if truncated:
                details["reason"] = "HTML was truncated to the configured file size limit"
            self._artifacts["html"] = details
        except Exception as error:
            self._artifacts["html"] = {
                "status": "unavailable",
                "reason": f"HTML capture failed ({type(error).__name__})",
            }

    async def _capture_trace(self, context: BrowserContext) -> None:
        trace_path = self._directory / "trace.zip"
        try:
            await context.tracing.stop(path=str(trace_path))
            self._trace_started = False
            size = trace_path.stat().st_size
            if size > self._max_file_bytes:
                trace_path.unlink(missing_ok=True)
                self._artifacts["trace"] = {
                    "status": "unavailable",
                    "reason": "trace exceeded the configured file size limit",
                }
            else:
                self._artifacts["trace"] = {"status": "available", "bytes": size}
        except Exception as error:
            self._trace_started = False
            try:
                trace_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._artifacts["trace"] = {
                "status": "unavailable",
                "reason": f"trace capture failed ({type(error).__name__})",
            }

    def _mark_pending_unavailable(self, reason: str) -> None:
        for details in self._artifacts.values():
            if details["status"] == "pending":
                details.update(status="unavailable", reason=reason)

    @staticmethod
    def _write_manifest(path: Path, manifest: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(manifest, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)

    def _prune_old_bundles(self) -> None:
        candidates: list[tuple[float, Path]] = []
        if not self._root.exists():
            return
        for manifest_path in self._root.glob("job-*/run-*/attempt-*/manifest.json"):
            attempt_dir = manifest_path.parent
            run_dir = attempt_dir.parent
            job_dir = run_dir.parent
            if not (
                _JOB_COMPONENT_PATTERN.fullmatch(job_dir.name)
                and _RUN_COMPONENT_PATTERN.fullmatch(run_dir.name)
                and _ATTEMPT_COMPONENT_PATTERN.fullmatch(attempt_dir.name)
                and not job_dir.is_symlink()
                and not run_dir.is_symlink()
                and not attempt_dir.is_symlink()
            ):
                continue
            try:
                candidates.append((manifest_path.stat().st_mtime, attempt_dir))
            except OSError:
                continue
        candidates.sort(reverse=True)
        for _, old_bundle in candidates[self._retention_count :]:
            try:
                shutil.rmtree(old_bundle)
            except OSError:
                continue
