# Resilient Browser Automation — Python

**Browser automation designed around correct data, bounded recovery, and reproducible evidence.**

[![Python package checks](https://github.com/bockuden/resilient-browser-automation-python/actions/workflows/python-package.yml/badge.svg)](https://github.com/bockuden/resilient-browser-automation-python/actions/workflows/python-package.yml)
[![Status: In development](https://img.shields.io/badge/status-in_development-FBCA04)](#project-status)
[![Python 3.11–3.14](https://img.shields.io/badge/Python-3.11--3.14-3776AB?logo=python&logoColor=white)](#planned-stack)
[![Playwright](https://img.shields.io/badge/Playwright-async_API-2EAD33)](#planned-stack)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Open issues](https://img.shields.io/github/issues/bockuden/resilient-browser-automation-python)](https://github.com/bockuden/resilient-browser-automation-python/issues)
[![Last commit](https://img.shields.io/github/last-commit/bockuden/resilient-browser-automation-python)](https://github.com/bockuden/resilient-browser-automation-python/commits/main/)

A Python and Playwright browser worker being built to handle interrupted jobs,
transient failures, expired sessions, changing selectors, and duplicate records.
The project combines a working implementation with practical walkthroughs of
the decisions behind reliable web data extraction.

[Roadmap](#roadmap) · [Engineering walkthroughs](#engineering-walkthroughs) ·
[Issues](https://github.com/bockuden/resilient-browser-automation-python/issues) ·
[Test Stand](https://github.com/bockuden/resilient-automation-test-stand) ·
[C# companion](https://github.com/bockuden/resilient-browser-automation)

## Project status

**In development.** The package includes a single-job CLI, browser lifecycle,
paginated catalog extraction, transactional SQLite persistence, and structured
job summaries. Retry orchestration, recovery, and richer diagnostics remain in
progress.

There is no published Python package release or passing CI claim yet. Start with
[issue #1: package and development toolchain](https://github.com/bockuden/resilient-browser-automation-python/issues/1)
or browse the
[milestones](https://github.com/bockuden/resilient-browser-automation-python/milestones).

## The problem

A browser script can work once and still fail as a data collection system.
Pages load late, sessions expire halfway through a job, targets return rate
limits, and processes stop after some results have already been saved.

This project focuses on what happens at those boundaries: which operations may
be retried, what state must survive a restart, how to recognize invalid data,
and what evidence explains a failure afterward.

The goal is a compact, inspectable Python implementation with explicit
guarantees, validated against a deterministic target and explained through
runnable examples.

## Planned capabilities

| Area | Intended behavior |
| --- | --- |
| Browser extraction | Asynchronous Playwright, observable readiness, validated records, and natural pagination end. |
| Retry policy | Classified transient failures, bounded backoff, `Retry-After`, and a total job deadline. |
| Authentication | Isolated job contexts, browser login, and bounded recovery after session expiry. |
| Selector changes | Explicit semantic fallbacks; ambiguous controls fail visibly. |
| Durable state | SQLite transactions that commit page records and their checkpoint together. |
| Idempotency | Stable job/item identities and duplicate delivery without duplicate persisted results. |
| Restart recovery | Continuation from durable progress, tested after forced process termination. |
| Controlled execution | Bounded intake, concurrency, per-target pacing, and graceful cancellation. |
| Diagnostics | Structured events, execution summaries, and bounded screenshot, HTML, and trace capture. |
| Verification | Real-browser E2E, independent database checks, and evidence generated from actual runs. |

## Planned architecture

```mermaid
flowchart LR
    Input["CLI / job input"] --> Worker["Bounded async worker"]
    Worker --> Runner["Job runner"]
    Runner --> Policy["Retry and deadline policy"]
    Runner --> Browser["Playwright catalog adapter"]
    Runner --> Storage["SQLite records and checkpoints"]
    Browser --> Stand["Pinned Test Stand"]
    Runner --> Evidence["Events and failure artifacts"]
    Browser --> Evidence
    Evidence --> Validator["Gauntlet evidence validator"]
```

The runner will own execution rules. The browser adapter will own target
interaction. `SQLiteStore` owns durable job state and page transaction boundaries.
Target-specific selectors and stand configuration will stay outside the
general execution logic.

The Python design will share useful behavioral guarantees with the C# companion
while using Python's own async resource management, cancellation, typing, and
testing conventions.

## Job and configuration contract

`JobSpec` contains a stable job ID, a target configuration, the target URL, and
a positive page limit. `TargetConfig` owns target-specific settings such as its
base URL and optional credentials. `WorkerConfig` owns operation and total job
timeouts plus `RetrySettings`. These immutable models validate URLs, origins,
limits, and incompatible time budgets at construction time, before a browser
can be created.

When the same setting appears in multiple sources, values resolve in this
order, from lowest to highest priority: built-in defaults, configuration file,
environment, then explicit command-line values. Callers pass normalized
environment settings to `resolve_settings`; the helper does not read or log the
process environment itself.

Configuration diagnostics report job and target names, limits, timeouts, and
retry budgets. They intentionally omit target URLs and credentials. Target
credentials are excluded from model representations as well.

Jobs report one of four terminal outcomes with stable process exit codes:

| Outcome | Exit code |
| --- | ---: |
| `completed` | 0 |
| `failed` | 1 |
| `incomplete` | 2 |
| `cancelled` | 130 |

Expected operational failures use distinct codes: transient target failures
are retryable, while permanent target responses, deadline expiry,
authentication, extraction-contract, and storage failures are classified
separately and are not retried.

`RetryPolicy` retries only `TransientTargetError`. Its attempt limit includes
the first operation; fallback waits use capped exponential backoff with full
jitter. A valid `Retry-After` delta-seconds value or HTTP-date takes precedence
over backoff. Invalid or missing headers fall back to the configured backoff.
HTTP dates are converted using wall-clock UTC; elapsed time and the total job
deadline use a monotonic clock. If a server-directed wait cannot fit inside the
remaining deadline, the job fails immediately. Permanent target responses,
other operational errors, and cancellation are not retried.

The CLI exposes these limits through `--retry-max-attempts`,
`--retry-initial-delay-seconds`, `--retry-max-delay-seconds`,
`--retry-multiplier`, `--operation-timeout-seconds`, and
`--job-timeout-seconds`. For example, `--job-timeout-seconds 20` bounds the
browser collection attempts and their page commits to twenty seconds.

## Browser ownership

`BrowserManager` owns one Playwright driver and one Chromium process. That
process is shared by the jobs opened through that manager; each call to
`open_job()` creates a fresh `BrowserContext` and page, so cookies and other
authentication state are isolated by default. Exiting a job scope closes its
context, and exiting the manager closes Chromium and Playwright:

```python
async with BrowserManager() as browser:
    async with browser.open_job() as job:
        await job.page.goto("https://example.com/")
```

Use one manager per worker session and one job scope per active job. The
integration suite opens the local Test Stand with Chromium and checks context
isolation without relying on third-party websites.

The CLI creates a separate manager for each job. A lost context or disconnected
Chromium process is classified as a browser infrastructure failure, separate
from an HTTP failure returned by the target. The CLI restarts that job up to
`--browser-restart-max-attempts` times (default `2`) and reloads its committed
SQLite checkpoint before collecting again. A page already committed before a
context loss may be visited again when the target cannot load a page directly,
but its records are idempotently upserted and its checkpoint is not moved
backward. The JSON summary reports `browser_restarts` and a stable `error_code`;
exhaustion uses `browser_infrastructure`. A value of `0` disables restarts.

Browser processes are owned per CLI job rather than shared by batch workers, so
one job's browser failure cannot invalidate another job's context. Each job has
its own finite restart budget. A restart starts a fresh collection attempt with
the configured job timeout; the worst-case collection duration therefore grows
with the configured restart count.

The CLI reads optional target credentials from `RBA_TARGET_USERNAME` and
`RBA_TARGET_PASSWORD`. When a protected target redirects to its login page, it
submits the form in the job's browser context. Keep passwords in the process
environment or a secret manager rather than command arguments or URLs. The
application does not include credential values in its errors or job summaries.

If a job operation fails while resources are closing, that operation error
remains the raised exception. Cleanup failures are attached as exception notes;
all owned resources still receive a cleanup attempt. On normal exit, a cleanup
failure is raised after the remaining resources have been closed.

## Catalog extraction

`CatalogAdapter` reads stable item IDs, names, decimal prices, and the source
URL from the rendered page. It waits for the page's observable status and uses
the next-page button instead of fixed delays. A valid end of catalog and a
configured page limit have different `CatalogEndReason` values. Loading errors
raise `TransientTargetError`; missing or ambiguous item and pagination
structure raises `ExtractionContractError` instead of returning partial empty
output as success. If a configured test ID is unavailable, it can identify an
item through its stable ID attribute or the next-page control through its
accessible button name. Hidden, disabled, and ambiguous controls fail
explicitly. `CatalogResult.fallbacks_used` and the CLI summary record each
fallback used during extraction. Delayed controls are awaited for the bounded
`selector_timeout_ms` interval (1 second by default).

A page must reach its success state and every rendered item must have a
nonblank stable ID and name plus a finite, nonnegative decimal price written
without grouping separators or exponent notation. An empty catalog is valid
when the page reports success and has neither items nor a next-page control.
Identical duplicate IDs within one page are collapsed; conflicting values for
the same ID on that page fail extraction. Across pages, records follow the
SQLite policy: the later successfully committed page replaces earlier values
for the same `(job_id, item_id)`. The adapter validates every item on a page
before invoking the page-commit callback, so a malformed row cannot advance its
checkpoint or be hidden by a duplicate ID.

```python
from resilient_browser_automation import BrowserManager, CatalogAdapter

async with BrowserManager() as browser:
    async with browser.open_job() as job:
        await job.page.goto("https://example.com/catalog")
        result = await CatalogAdapter(job.page).extract(page_limit=20)

        for record in result.records:
            print(record.item_id, record.name, record.price, record.source_url)

        print(result.end_reason, result.pages_collected)
```

The adapter accepts configurable test IDs for target pages while keeping
Test Stand scenario controls in the integration tests.

## SQLite persistence

`SQLiteStore` creates a versioned schema for job state, catalog records, and
page checkpoints. `save_page()` writes every item and advances the checkpoint
inside one transaction. A rollback leaves both unchanged. The stable item key
is `(job_id, item_id)`: replaying a page does not add duplicates, and a
conflicting successful write replaces the earlier name, price, and source URL.
Prices are stored as decimal text to retain their exact value.

SQLite operations run through `asyncio.to_thread`, with a short synchronous
transaction and a connection per operation. A slow database lock therefore
does not block unrelated browser tasks on the event loop.

```python
from resilient_browser_automation import JobSpec, JobState, SQLiteStore

store = SQLiteStore("data/automation.sqlite3")
await store.initialize()
await store.create_job(job_spec)  # a validated JobSpec
await store.set_job_state(job_spec.job_id, JobState.RUNNING)
await store.save_page(job_spec.job_id, page_number=1, records=page_records)
checkpoint = await store.get_checkpoint(job_spec.job_id)
```

Storage errors raise `StorageError`. The schema version is recorded with
SQLite's `user_version` pragma; databases with a newer unsupported schema are
rejected explicitly.

## How correctness will be demonstrated

The worker will run against the independently released
[Resilient Automation Test Stand](https://github.com/bockuden/resilient-automation-test-stand).
Its
[Automation Gauntlet](https://github.com/bockuden/resilient-automation-test-stand/blob/main/CHALLENGE.md)
defines ten levels covering pagination, retries, authentication, selector
changes, deduplication, checkpoint recovery, session expiry, rate limiting,
and combined failures.

The planned acceptance path is:

1. Run a real browser against a pinned stand release with an isolated run ID.
2. Record observed statuses, retry waits, raw item IDs, and recovery events.
3. Validate the generated evidence with the stand's published validator.
4. Independently inspect committed records and checkpoints in SQLite.
5. Retain the consumer revision, environment details, and diagnostic artifacts.

Worker-level tests will also cover forced process termination, transaction
failure windows, browser loss, and cancellation. These checks complement the
target-server scenarios.

**Gauntlet levels 1–10 pass the live browser, validator, and SQLite checks.**
See the reproduction commands for [levels 1–5](GAUNTLET_LEVELS_1_5.md) and
[levels 6–8](GAUNTLET_LEVELS_6_8.md), and [levels 9–10](GAUNTLET_LEVELS_9_10.md). Track the remaining work in
[M4 — Reproducible evidence](https://github.com/bockuden/resilient-browser-automation-python/milestone/4).

## Engineering walkthroughs

Six short walkthroughs will connect the implementation to practical automation
problems:

| Walkthrough | Question it answers |
| --- | --- |
| Readiness and extraction | How do we distinguish a ready page, a valid empty result, and a loading failure? |
| Retries and rate limits | What can we repeat safely, and when must we stop waiting? |
| Authentication and sessions | How do we restore a session and continue the intended work? |
| Transactions and recovery | What survives if the process stops while saving a page? |
| Concurrency and cancellation | How do we bound resource use and stop cleanly? |
| Diagnosis and artifacts | How do we explain a failed run without reproducing it first? |

Each chapter will include a reproducible failure, the implemented remedy, a
verification command, and its limitations. Examples will use the tested worker
modules rather than a separate tutorial implementation.

## Planned stack

- **Python 3.11–3.14** — supported runtime range; Python 3.13 is the local default.
- **uv** — dependency groups, virtual environments, and a committed lockfile.
- **pytest, Ruff, and mypy** — planned test, lint, formatting, and type-check tools.
- **Playwright / Chromium, SQLite, Docker, and GitHub Actions** — planned worker and integration infrastructure.

The `run` command connects a target URL to the catalog adapter and SQLite store.
It accepts target selectors as options so the worker orchestration does not
depend on one site's DOM conventions.

## Development

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and
[Python 3.11–3.14](https://www.python.org/downloads/), then sync the project and
its development tools:

```powershell
uv sync --locked --all-groups
```

Install Chromium, run a catalog job, and run the project checks:

```powershell
uv run --locked python -m playwright install chromium
uv run --locked resilient-browser-automation run `
  --url "https://example.com/catalog" `
  --job-id "catalog-2026-11-20" `
  --database "data/catalog.sqlite3" `
  --page-limit 20 `
  --output-format json
uv run --locked pytest
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked mypy src tests
```

The command writes each loaded page and its checkpoint together. The final
summary reports the job ID, outcome, committed page checkpoint, and number of
unique persisted items. Human output is the default; use
`--output-format json` for one JSON summary on stdout, with diagnostics kept on
stderr. Exit status is `0` for complete success, `2` when the page limit leaves
the job incomplete, `1` for execution failure, `64` for invalid input, and
`130` for cancellation.

### Execution events and summaries

Pass `--events-jsonl path/to/events.jsonl` to append structured JSON Lines
events without mixing them into stdout or stderr. Events carry a schema version,
timestamp, stable `job_id`, invocation `run_id`, elapsed time, attempt, page,
failure category, and event-specific counts or durations. The job ID links
events across separate resume invocations; the run ID identifies one process
invocation. Event types include `job_started`, `job_resumed`, `attempt_started`,
`retry_scheduled`, `page_extracted`, `page_committed`,
`browser_recovery_started`, and terminal job outcomes.

The JSON summary includes `completed`, `unique_records_saved`,
`raw_records_extracted`, `retry_count`, `recovery_count`, `duration_ms`, and
`observability_errors`. Raw extracted records count records read across retries
and recovery attempts; unique saved records count persisted item keys. A
cancelled run reports `unique_records_saved` as `null` when it cannot read the
database within its shutdown bound. Event records use an allowlist of fields
and omit target URLs, query strings, credentials, cookies, and exception text.
If opening or writing the event file fails, execution continues and the summary
reports the observability failure count without replacing the job outcome.

### Automation Gauntlet evidence

For a Test Stand Gauntlet scenario, pass `--gauntlet-level` and
`--gauntlet-evidence` to write the published schema v1 document:

```powershell
uv run --locked resilient-browser-automation run `
  --url "http://127.0.0.1:8080/catalog?scenario=success&run_id=demo&total_pages=3" `
  --job-id "gauntlet-demo" `
  --database "data/gauntlet.sqlite3" `
  --page-limit 3 `
  --gauntlet-level 1 `
  --gauntlet-evidence "evidence/level-1.json" `
  --output-format json
```

The recorder listens to browser requests and responses for `/api/catalog`,
measures retry waits, reads raw item IDs from the rendered DOM before
deduplication, and observes successful logins, session expiry, selector
fallbacks, and committed/resumed progress. It writes the exact fields accepted
by the Test Stand validator and adds no environment fields to that strict
schema. Reusing the evidence path with the same level and Test Stand `run_id`
merges observations across resume invocations. The summary reports the evidence
path or `gauntlet_evidence_warning` if evidence could not be written; evidence
errors do not change the worker outcome.

Install the pinned validator through the development dependency group, then
validate a generated file with:

```powershell
uv run --locked automation-gauntlet validate "evidence/level-1.json"
```

Evidence is generated from the live browser run and is not a fixture or a
reconstruction from the validator's expected values. The Test Stand validator
derives objective results from those observations and rejects altered status
sequences and item datasets. See the [published evidence format and level
criteria](https://github.com/bockuden/resilient-automation-test-stand/blob/main/CHALLENGE.md#evidence-format).

### Failure artifacts and privacy

Terminal `FAILED` runs capture a bounded screenshot, HTML snapshot, and
Playwright trace when the browser still makes them available. The JSON summary
contains `failure_artifact_manifest`, a path relative to the artifact directory;
if capture or manifest writing fails, `artifact_warning` explains that the
original job failure was preserved. Provisional data from retries and
successful jobs is removed.

By default bundles are written beside the SQLite database under
`failure-artifacts/`. Set `--failure-artifacts-dir` or
`RBA_FAILURE_ARTIFACTS_DIR` to select another root. Use
`--no-failure-artifacts` to opt out. `--failure-artifact-timeout-seconds`
(default 3), `--failure-artifact-max-bytes` (default 5 MiB per file), and
`--failure-artifact-retention` (default 20 bundles) bound capture and storage.
HTML is truncated at the configured per-file limit; oversized screenshots and
traces are omitted. Older bundles are pruned after a new manifest is written.

The manifest excludes target URLs and marks application-controlled metadata as
redacted. Raw screenshots, HTML, and traces are not fully sanitized: they can
contain page content, personal data, session state, or other sensitive values.
Review them before sharing and protect the artifact directory accordingly.
The GitHub Actions workflow uploads artifacts only from the pinned Test Stand
integration job, uses its controlled demo data, and retains uploads for three
days; ordinary quality jobs do not upload browser artifacts.

### Graceful shutdown and cancellation

Use `--shutdown-grace-seconds` to set how long the worker may finish active
work after a shutdown signal (default `10`). The worker stops reading new batch
input immediately, lets already accepted jobs finish during the grace period,
then cancels remaining jobs. A repeated shutdown signal skips the rest of the
grace period. A job that finishes inside the grace period keeps its normal
outcome; cancelled jobs return exit status `130` and are resumable with
`--resume`.

On Windows, Ctrl+C (`SIGINT`) and Ctrl+Break (`SIGBREAK`) request shutdown. On
POSIX, Ctrl+C (`SIGINT`) and `SIGTERM` do so. After the grace period, owned
browser context, browser, and driver cleanup are each bounded to five seconds;
SQLite calls finish or roll back their atomic transaction before cancellation
is propagated, with a five-second busy timeout. The documented upper bound is
the configured grace period plus 25 seconds for finalization and, when failure
artifacts are enabled, up to the configured artifact capture timeout. OS
scheduling delays are excluded.

Page records and their checkpoint commit in one SQLite transaction. If
cancellation arrives during a commit, the worker waits for that transaction to
finish, then marks the job cancelled and propagates cancellation. The committed
page is therefore either wholly present or absent and can be resumed safely.

### Run a bounded batch

`run-batch` reads one UTF-8 JSON object per line. Each object needs a stable
`job_id` and an absolute `url`; `target_name` and `page_limit` are optional.
Shared selectors, retry settings, credentials, resume settings, and the SQLite
database are supplied as command-line options:

```jsonl
{"job_id":"books","url":"https://example.com/catalog?category=books","page_limit":12}
{"job_id":"music","url":"https://example.com/catalog?category=music"}
```

```powershell
uv run --locked resilient-browser-automation run-batch `
  --input "jobs.jsonl" `
  --database "data/catalog.sqlite3" `
  --max-concurrency 4 `
  --max-queued 8 `
  --output-format json
```

At most `--max-concurrency` jobs run at once. The producer reads the input one
line at a time, and the bounded queue holds no more than `--max-queued` waiting
jobs, applying backpressure to file intake. Each job keeps its own browser
manager and context; pages within a job are still collected sequentially. Jobs
can safely write to the same local SQLite database.

Malformed JSON lines and records with invalid fields are reported as
`invalid_input` and skipped. A failed or incomplete job is reported without
cancelling other jobs. JSON summaries are written as jobs finish, so their
output order follows completion rather than input order. The batch exits with
status `1` if any line was invalid or any job did not complete successfully;
invalid command-line settings or an unreadable input file return `64`.

### Target pacing and rate-limit cooldown

Jobs sharing the same normalized HTTP origin share one process-wide limiter.
Catalog page navigations and pagination clicks wait for the configured
`--target-min-interval-seconds` (default `0.25` seconds) between operation
starts. Set it to `0` to disable ordinary pacing. When a catalog operation
receives HTTP `429`, a valid `Retry-After` value extends that origin's shared
cooldown; when the header is missing or invalid, the configured initial retry
delay is shared instead. Retries and other jobs on that origin wait for the
cooldown to expire. An unrelated origin has an independent schedule and can
continue during the cooldown.

The limiter covers worker-initiated catalog navigations and pagination
operations. It does not throttle every browser subresource, login flow, or
traffic from another process or machine. Use an external coordinator when
multiple workers must share a rate budget across machines. All limiter waits
occur inside the job's existing operation and total-job deadlines.

The default selector test IDs match the Test Stand. Supply
`--catalog-testid`, `--item-testid`, `--item-id-attribute`, `--name-testid`,
`--price-testid`, and `--next-page-testid` to use another target's markup.

### Resume a job

Pass the same job ID, database, target name, and target URL with `--resume` to
continue after a failed, cancelled, running, or incomplete execution:

```powershell
uv run --locked resilient-browser-automation run `
  --url "https://example.com/catalog" `
  --job-id "catalog-2026-11-20" `
  --database "data/catalog.sqlite3" `
  --resume `
  --page-limit 30 `
  --output-format json
```

The worker loads the durable checkpoint before opening the browser and starts
at the following page. The page limit is absolute; omit it to keep the stored
limit or raise it to continue a job that previously stopped at its limit.
Completed jobs, unknown job IDs, target mismatches, and limits below the
checkpoint are rejected. Keep the original target URL and selector settings
unless a target-specific recovery parameter is explicitly configured.

Targets with a direct page-addressing query parameter can avoid loading earlier
pages. For example, the Test Stand supports `resume_page`:

After a run used `scenario=resume` and failed on `fail_page=3`, the same run ID
can continue against `scenario=success` as shown here. Keep the original job ID
and database; explicitly authorize only the controlled query changes.

```powershell
uv run --locked resilient-browser-automation run `
  --url "http://127.0.0.1:8080/catalog?scenario=success&run_id=demo&total_pages=4" `
  --job-id "catalog-2026-11-20" `
  --database "data/catalog.sqlite3" `
  --resume `
  --resume-page-parameter resume_page `
  --resume-drop-query-parameter fail_page `
  --resume-allow-query-change scenario `
  --page-limit 4 `
  --output-format json
```

Dropping a query parameter or allowing one to change is an explicit
target-specific change: every other URL component and query parameter must
match the stored job. Dropped parameters are omitted from browser navigation;
allowed changes use the value supplied by the resume URL. The direct page
parameter is generated from the checkpoint and is not persisted as target
identity. On targets without a direct page parameter, the adapter clicks
through committed pages to restore browser state; those navigation requests
may be repeated, but their records and checkpoints are not written again.
When the checkpoint is already at the final page, resume probes the following
page without committing it so a process interrupted between the final page
transaction and the completed state can safely finalize.

### Job identity and database ownership

A job ID is scoped to one SQLite database. Reusing it requires the same target
name, target URL, and catalog selectors. URL query changes are allowed only
through the explicit resume options above. Page limits may be increased, and
retry, timeout, and login-attempt settings may change because they control
execution rather than the data being collected. Credentials are not persisted;
resume with the same account used for the original run. Re-delivering a
compatible completed job returns its stored outcome without opening a browser.
For an existing non-completed job, pass `--resume` to continue it.

One worker process owns a database at a time. The worker uses an OS advisory
lock on a sibling `.owner.lock` file; the file can remain after a run because
ownership is the OS lock, not the file's presence. The operating system releases
that lock when a process exits, so recovery does not depend on guessing whether
a PID in a stale lock file is still alive. Duplicate active delivery of the
same job ID is also rejected within one process. Keep the SQLite database on a
local filesystem; network filesystem locking is outside the supported contract.

The schema migration preserves older job rows. Jobs created before selector
identity was recorded are rejected for reuse because their extraction settings
cannot be verified; assign those jobs a new ID to run them under the current
compatibility contract.

### Start the integration Test Stand

Docker must be running. The harness starts the released Test Stand `1.2.0`
using its pinned OCI image digest, binds it to an ephemeral localhost port, and
waits for `GET /health` before reporting the base URL:

```powershell
uv run --locked python -m resilient_browser_automation.test_stand up
```

The command prints the container name, base URL, version, and image reference.
Stop only that harness-owned container with the printed command:

```powershell
uv run --locked python -m resilient_browser_automation.test_stand down rba-test-stand-<name>
```

Each invocation gets its own container and host port, so concurrent runs do not
share a container or reset each other's scenario state. The stand's scenario
state is isolated further by a unique `run_id` per test case. Its container
uses ephemeral storage and is removed when stopped. Pytest cleanup verifies a
harness ownership label before stopping a container; the helper exposes no
reset operation, and its scenario URLs reject a caller-supplied shared `run_id`.

Stand-backed pytest cases can request the `test_run` fixture. It provides a
fresh `run_id`, a scenario URL builder, and a per-case directory under pytest's
`tmp_path`; use `test_run.database_path` for temporary consumer state:

```python
def test_transient_recovery(test_run):
    url = test_run.scenario_url("transient", fail_for=2)
```

`test_run` starts the session-scoped stand on first use. Pytest stops only the
container it started after the session ends. `test_run.run_id` stays fixed for
every URL built from that fixture. A test that restarts its worker can attach to
the same scenario and storage by calling `resume_test_run(base_url, run_id,
storage_dir)` with the values retained alongside its checkpoint; this does not
reset the stand. For example, run the integration checks against the live
container with:

```powershell
uv run --locked pytest tests/integration -m integration
```

The forced-termination integration test supports Windows and POSIX hosts with
Docker and Chromium available. It uses a test-only `sitecustomize` hook and a
local socket handshake to pause the child worker immediately after page 2 is
committed, then kills the owned process tree (`taskkill /T /F` on Windows or a
process-group signal on POSIX). This synchronization code is isolated under
`tests/integration/process_hooks`; normal worker behavior has no test hooks.

The commands above use the committed `uv.lock` so contributors get the same
resolved versions. After intentionally changing dependency constraints, refresh
that lockfile with `uv lock` and verify it with `uv lock --check`.

## Roadmap

| Milestone | Issues | Completion goal |
| --- | --- | --- |
| [M1 — Runnable browser-to-database flow](https://github.com/bockuden/resilient-browser-automation-python/milestone/1) | #1–#8 | A real browser job with verified persisted output. |
| [M2 — Recovery and correctness](https://github.com/bockuden/resilient-browser-automation-python/milestone/2) | #9–#15 | Retries, validation, checkpoint resume, and forced-process recovery. |
| [M3 — Controlled execution and diagnostics](https://github.com/bockuden/resilient-browser-automation-python/milestone/3) | #16–#21 | Bounded concurrency, target pacing, cancellation, and artifacts. |
| [M4 — Reproducible evidence](https://github.com/bockuden/resilient-browser-automation-python/milestone/4) | #22–#27 | Live evidence, ten Gauntlet levels, and CI verification. |
| [M5 — Portfolio release](https://github.com/bockuden/resilient-browser-automation-python/milestone/5) | #28–#33 | Compatibility matrix, walkthroughs, demo, and release artifacts. |
| [M6 — Optional extensions](https://github.com/bockuden/resilient-browser-automation-python/milestone/6) | #34–#36 | Measurements, a second target, and HTTP/browser tradeoffs. |

M6 is optional and does not block the initial release. Every issue has scope,
acceptance criteria, priority, and dependency links. See the
[detailed backlog](GITHUB_BACKLOG.md) for the original plan; GitHub issues track
ongoing progress.

## Scope and guarantee boundaries

The initial deployment will support one worker process per local state database.
Distributed execution and production-scale crawling are outside the initial
scope.

Idempotent persisted results do not imply exactly-once network requests or
exactly-once external side effects. Resume behavior also depends on the target's
pagination and dataset stability; those assumptions will be documented per
adapter.

Screenshots, HTML, and traces may contain target data. Artifact capture will
have explicit controls and documented privacy limits. Deterministic test-stand
success establishes behavior for the tested contract, not universal website
compatibility.

## Related projects

| Project | Role |
| --- | --- |
| [Resilient Automation Test Stand](https://github.com/bockuden/resilient-automation-test-stand) | Independently versioned deterministic failure scenarios and the Gauntlet validator. |
| [Resilient Browser Automation — C#](https://github.com/bockuden/resilient-browser-automation) | Companion implementation for comparing tested behavioral guarantees across languages. |

## Author and license

Created by [Yehor Maksimov](https://github.com/bockuden).

[MIT License](LICENSE) — Copyright (c) 2026 Yehor Maksimov.
