# CI verification

Pull requests and pushes to `main` run the same checks. Static checks cover
lint, formatting and types. The unit and SQLite tests run on Python 3.11–3.14
to cover the supported interpreter range. Browser acceptance uses Linux,
Python 3.13 and Chromium to keep the expensive checks on one platform.

The integration job runs the browser and storage suite against the pinned
Test Stand image. The separate Gauntlet job runs levels 1–10 in fresh temporary
directories. Levels 9 and 10 run twice. The exporter validates each evidence
file with the stand validator, checks the SQLite results and compares repeated
results before producing reports.

Browser jobs print and upload the checked-out consumer revision, PR head when
available, Python, Playwright, Chromium and pinned stand versions and image
digest. The checked-out revision may be GitHub's test merge commit on PRs.
JUnit reports and validated evidence are retained for a limited period.
Browser failure bundles are uploaded only on failure and retained for three
days. Raw temporary databases are not uploaded.

The stand fixture owns and stops its container in a `finally` block. Jobs have
time limits, and superseded runs are cancelled. GitHub-hosted runners provide
an isolated environment for containers and temporary files.

To reproduce the Gauntlet on a committed revision with Docker available,
install the locked dependencies and Chromium, then run

```sh
uv sync --locked --all-groups
uv run --locked playwright install chromium
uv run --locked python scripts/record_ci_environment.py artifacts/ci/environment.json
uv run --locked pytest -m integration tests/integration/test_gauntlet_levels_1_5.py --basetemp artifacts/ci/run-1-5
uv run --locked python scripts/export_gauntlet_evidence.py artifacts/ci/run-1-5 artifacts/ci/report-1-5 --levels 1 2 3 4 5
```

Repeat with the level 6–8 and 9–10 test files using separate base directories.
Pass `--levels 6 7 8` or `--levels 9 10 --repeats 2` to the exporter.
Each pytest base directory is replaced on the next run.
