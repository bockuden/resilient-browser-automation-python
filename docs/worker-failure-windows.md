# Worker failure windows

The tests use temporary SQLite databases and reopen them to inspect durable
state. Browser boundaries are controlled for worker-level tests. Live browser
and process recovery are covered by the integration suite.

| Failure window | Expected durable state |
| --- | --- |
| Before checkpoint update | Previous checkpoint and records remain unchanged |
| During record insertion | Entire page rolls back, including checkpoint and earlier inserts |
| Cancellation inside a page transaction | Cancellation propagates after the transaction settles; readers see the previous state until commit |
| After page commit, before completion | Committed records and checkpoint survive; a failed completion does not mark the job complete |
| SQLite write lock | Write fails within the configured SQLite busy timeout; checkpoint and records remain unchanged |
| Retry wait | Cancellation stops the wait without another attempt; the job deadline also bounds a stalled wait |
| Cleanup or cancellation-state write failure | Cancellation remains the primary exception; the last durable state is retained if the state write fails |
| Diagnostic publication failure | The original failure remains visible and the job stays failed |

Run the focused tests with

```sh
python -m pytest tests/test_failure_windows.py tests/test_worker_failure_windows.py
```

SQLite operations run in a thread. Cancellation waits for an in-flight atomic
operation to settle, so the SQLite busy timeout and filesystem responsiveness
also affect shutdown latency.
