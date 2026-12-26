# Gauntlet levels 6–8

These checks use the pinned Test Stand contract, Chromium, and a fresh run ID
per level. The published validator checks the recorded browser observations.
Independent SQLite queries verify the final values and checkpoint.

| Level | Recovery | Expected checkpoint |
| --- | --- | --- |
| 6 | Scripted HTTP 500 on page 3, followed by a separate resume | 2 before resume, 4 on completion |
| 7 | Session expires after page 2, followed by a second successful login | 4 on completion |
| 8 | Two HTTP 429 responses per page, with measured Retry-After waits | 3 on completion |

Level 6 preserves the run ID and database across both invocations. The test
checks the committed rows before and after resuming and probes the stand's
request counters after completion to confirm pages 1 and 2 were never fetched
again. The forced process termination test in `test_process_recovery.py` is a
separate recovery exercise.

## Reproduce

Install the locked development dependencies and Chromium, and start Docker.
The test fixture starts and stops the pinned stand container.

```powershell
uv sync --locked --all-groups
uv run --locked playwright install chromium
New-Item -ItemType Directory -Force artifacts/gauntlet | Out-Null
uv run --locked pytest -m integration 'tests/integration/test_gauntlet_levels_6_8.py::test_gauntlet_recovery_and_committed_state[6]' --basetemp artifacts/gauntlet/level-6
uv run --locked pytest -m integration 'tests/integration/test_gauntlet_levels_6_8.py::test_gauntlet_recovery_and_committed_state[7]' --basetemp artifacts/gauntlet/level-7
uv run --locked pytest -m integration 'tests/integration/test_gauntlet_levels_6_8.py::test_gauntlet_recovery_and_committed_state[8]' --basetemp artifacts/gauntlet/level-8
```

Each command replaces its own base directory. Evidence and SQLite remain in
the run ID subdirectory. The [retained report](evidence/gauntlet/levels-6-8/verification.json)
records the validated results and source revision.

To export a new complete run, keep the same committed revision checked out
throughout these commands

```powershell
uv run --locked pytest -m integration tests/integration/test_gauntlet_levels_6_8.py --basetemp artifacts/gauntlet/verified-6-8
uv run --locked python scripts/export_gauntlet_evidence.py artifacts/gauntlet/verified-6-8 evidence/gauntlet/levels-6-8 --levels 6 7 8
```
