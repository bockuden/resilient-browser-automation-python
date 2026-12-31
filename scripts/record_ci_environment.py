"""Record the exact consumer and browser environment used for acceptance tests."""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
from importlib.metadata import version
from pathlib import Path

from playwright.sync_api import sync_playwright

from resilient_browser_automation.test_stand import STAND_IMAGE, STAND_VERSION


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    stand_version = version("resilient-automation-test-stand")
    if stand_version != STAND_VERSION:
        raise RuntimeError("Installed Test Stand differs from the pinned version")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            browser_version = browser.version
        finally:
            browser.close()
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    report = {
        "consumer_revision": revision,
        "pull_request_head": os.environ.get("RBA_PR_HEAD"),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "test_stand_package": stand_version,
        "test_stand_image": STAND_IMAGE,
        "stand_mode": os.environ.get("RBA_TEST_STAND_MODE", "docker"),
        "playwright": version("playwright"),
        "browser": "chromium",
        "browser_version": browser_version,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
