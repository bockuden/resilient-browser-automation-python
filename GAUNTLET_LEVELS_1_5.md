# Gauntlet levels 1–5

Each test starts the pinned Test Stand in Docker, allocates a fresh run ID, and
uses Chromium through the worker CLI. It validates the resulting evidence with
the published validator and independently queries SQLite for the committed
checkpoint, item IDs, names, and prices. The expected values are derived from
the challenge contract in `resilient-automation-test-stand==1.2.0`.

| Level | Objective | Persisted items |
| --- | --- | --- |
| 1 | Three successful pages | 15 |
| 2 | Two HTTP 503 responses and measured waits per page | 15 |
| 3 | One successful login for three protected pages | 15 |
| 4 | Next-page selector fallback on page 2 | 15 |
| 5 | Fifteen raw IDs reduced to thirteen unique items | 13 |

## Reproduce

Install `uv`, start Docker, and install the locked development dependencies and
Chromium. The test fixture manages its own stand container. Network access is
needed to pull the pinned image on first use.

```powershell
uv sync --locked --all-groups
uv run --locked playwright install chromium
New-Item -ItemType Directory -Force artifacts/gauntlet | Out-Null
```

Run each level independently. Each command replaces its own `--basetemp`
directory. The generated evidence and SQLite database remain under that directory
in the run ID subdirectory.

```powershell
uv run --locked pytest -m integration 'tests/integration/test_gauntlet_levels_1_5.py::test_gauntlet_objective_and_persisted_dataset[1]' --basetemp artifacts/gauntlet/level-1
uv run --locked pytest -m integration 'tests/integration/test_gauntlet_levels_1_5.py::test_gauntlet_objective_and_persisted_dataset[2]' --basetemp artifacts/gauntlet/level-2
uv run --locked pytest -m integration 'tests/integration/test_gauntlet_levels_1_5.py::test_gauntlet_objective_and_persisted_dataset[3]' --basetemp artifacts/gauntlet/level-3
uv run --locked pytest -m integration 'tests/integration/test_gauntlet_levels_1_5.py::test_gauntlet_objective_and_persisted_dataset[4]' --basetemp artifacts/gauntlet/level-4
uv run --locked pytest -m integration 'tests/integration/test_gauntlet_levels_1_5.py::test_gauntlet_objective_and_persisted_dataset[5]' --basetemp artifacts/gauntlet/level-5
```

Level 2 configures `--resume-page-parameter resume_page` so a transient retry
starts at the first uncommitted page. Each page has a bounded retry budget and
all attempts share the job deadline. For targets without direct page addressing,
omit this option and retain the worker's existing retry behavior.

The [retained evidence](evidence/gauntlet/levels-1-5/verification.json) includes
validator reports, independently read database values, the source revision, and
runtime versions. Each level also has its own validator input file. To export a
new complete run, use a clean committed revision and run

```powershell
uv run --locked pytest -m integration tests/integration/test_gauntlet_levels_1_5.py --basetemp artifacts/gauntlet/verified
uv run --locked python scripts/export_gauntlet_evidence.py artifacts/gauntlet/verified evidence/gauntlet/levels-1-5
```

The export command revalidates all five files and reads the corresponding
databases before writing the reports. It records the current Git revision, so
keep the same revision checked out for the test and export commands.
