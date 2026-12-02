# Shutdown contract

The HTTP server uses **fast exit**, not an unbounded drain, on its first Ctrl+C (SIGINT).
This contract is the same with and without model profiles.

1. Stop admitting public operations and registering/starting background workers atomically.
   New HTTP operations return 503 with `proxy_stopping` and close their connection. Chat/count calls
   queued on the request lock recheck stop before starting managed work.
2. Signal a stable snapshot of registered autosave/archive workers. A profile autosaver waiting for the
   dispatcher lock checks stop every 50 ms, checks again after acquisition, and always releases the lock.
   A tick already admitted before stop can finish; stop does not cancel network I/O.
3. Wait at most **0.5 seconds total** for admitted operations and registered workers to settle, not
   0.5 seconds per worker. Request-owned prepare workers remain covered by their caller, which still
   joins them before releasing the request lock (including on client disconnection, issue #109).
4. Only when no admitted operation or registered worker remains, close SQLite stores normally.
   Otherwise leave **all** stores open and exit the HTTP process with `os._exit(0)`. This avoids SQLite
   use-after-close, Python finalization races, and releasing the data-directory lock while live daemon
   threads could still mutate data. The operating system releases resources together at process death.

In-flight responses can be truncated and uncommitted work can be lost. Completed SQLite transactions
remain recoverable through SQLite/WAL recovery. This is not a last-minute save or a promise to cancel
backend inference. The 0.5-second budget bounds cooperative waiting, not filesystem/OS scheduling or
SQLite closure when idle. CPU/loopback regression tests require process exit within **1.2 seconds** of
first SIGINT while decode or note generation remains blocked, then restart on the same data and read
previously committed archive rows. They do not qualify Windows console signals or SIGTERM.

## Embedding

`Proxy.close()` and `ProfileProxy.close()` return `True` only after stores are safely closed. `False`
means admission is stopped but existing users/workers still exist: stores remain open. Wait for callers
and retry close. They never kill the embedding process. `close()` is idempotent and serialized.

Use the dispatcher, not a profile child's `close()`, as the resource owner. Public chat/count and
archive/state operations participate in lifecycle admission; raw `.store` access, private Manager calls,
and holding a Store returned by `store_for()` beyond its operation require the embedder's own lifetime
coordination. All HTTP archive reads remain admitted for their entire use of that Store.

## Notes and diagnostics

Handoff notes are generated summaries, not independently verified history or fresh user instructions.
Both instruction languages require attribution/uncertainty even when a prior note is assertive, and
separate previous summary, new observations and unverified claims. Authentic user constraints stay
binding. This is a prompt/label mitigation only: synthetic tests can still transport false notes.
The retained tail is still available to the generator; archived-prefix-only proposal B is not included.
New instructions and labels change physical prompt prefixes and may invalidate old checkpoint matches;
persisted note contents are not migrated.

`strata_state_lost` retains its policy and includes `expected_requests`, `observed_requests`, `model`
and `tracker_id` (a random, nonpersisted per-Tracker identifier). A counter mismatch does not identify
an external client: internal probes/retries or backend counter semantics can also cause divergence.
