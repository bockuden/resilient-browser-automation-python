# Gauntlet levels 9–10

Each composite scenario runs twice in Chromium with independent run IDs and
databases. The tests validate each evidence file, compare recovery sequences and
datasets, and check committed SQLite rows after every page. Timing values may
vary between runs. Retry waits and response delays still have to satisfy the
published minimums.

| Level | Events |
| --- | --- |
| 9 | Two 503 responses on page 2, duplicates on page 4, a 250 ms delay on page 6 |
| 10 | The same retry and duplicate events, session expiry on page 5, selector change on page 7, a 3000 ms delay on page 9 |

The checks identify the first page and field that violate the contract. Earlier
committed rows are compared with the final database to detect changes during
later recovery. The browser retains authentication in memory across retry
contexts when direct page addressing is enabled.

## Reproduce

Start Docker and install the locked dependencies and Chromium. The test fixture
manages the pinned stand container.

```powershell
uv sync --locked --all-groups
uv run --locked playwright install chromium
New-Item -ItemType Directory -Force artifacts/gauntlet | Out-Null
uv run --locked pytest -m integration 'tests/integration/test_gauntlet_levels_9_10.py::test_composite_runs_are_repeatable[9]' --basetemp artifacts/gauntlet/level-9
uv run --locked pytest -m integration 'tests/integration/test_gauntlet_levels_9_10.py::test_composite_runs_are_repeatable[10]' --basetemp artifacts/gauntlet/level-10
```

Each command replaces its own base directory. Evidence and SQLite files remain
in the run directories. For a combined export, use the same committed revision
for the test and export commands

```powershell
uv run --locked pytest -m integration tests/integration/test_gauntlet_levels_9_10.py --basetemp artifacts/gauntlet/verified-9-10
uv run --locked python scripts/export_gauntlet_evidence.py artifacts/gauntlet/verified-9-10 evidence/gauntlet/levels-9-10 --levels 9 10 --repeats 2
```

The [retained report](evidence/gauntlet/levels-9-10/verification.json) includes
the validator and SQLite results for both runs of each level.

If Docker is unavailable, set `$env:RBA_TEST_STAND_MODE='local'` before the
test and export commands. This starts the same pinned Test Stand Python package
on a loopback port and records the mode in the report. Docker remains the default.
Remove the variable with `Remove-Item Env:RBA_TEST_STAND_MODE` to restore it.
