# Synthetic end-to-end goldens

The eight `.txt` and `.json` files are reviewed, static baselines. Regression
checks compare exact UTF-8 bytes, including whitespace, marker escaping, token
counts, facts, and budget fields. No timestamp, identifier, or counter is masked.
Every baseline has an explicit comparison in `tests/test_twin_e2e.py`.

## Regression checking

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest -v tests.test_twin_e2e tests.test_twin_golden
```

The baselines are compared as exact UTF-8 bytes, so they must never be line-ending converted on
checkout: `.gitattributes` marks this directory `-text`. Without that, a Windows checkout rewrites
every byte comparison here into a failure.

Tests do not create or update source baselines. Missing baselines fail. Runtime
captures are temporary by default. To retain actual output, set
`CTX_TWIN_EVIDENCE` to an explicit directory outside the repository. A capture
directory or target symlink resolving into the repository is refused. Capturing
actual output does not suppress a failed comparison.

The end-to-end class snapshots all baseline-directory file hashes before its
requests and checks them afterwards. Checker tests also verify source hashes,
reject mutations of every baseline, and exercise the invariance guard using
only temporary fixtures.

## Intentional authoring, separate from regression checks

There is no update mode in the test runner. For an intentional behavior change:

1. Run regression checks with an explicit external capture directory. Differences
   must still fail; preserve that failing result.
2. Compare each actual capture with its source baseline. Inspect protocol
   semantics and existing assertions, not just the snapshot diff.
3. Edit only the reviewed baseline files as a separate authoring operation.
   Never copy captures automatically from test code.
4. Explain the accepted differences here, rerun regression checks, and verify
   that baseline hashes are identical before and after the run.

## Reviewed refresh

The checker initially exposed five different baselines, rather than silently
replacing them:

- `physical-drop.txt`: the hidden block count is consistently 669 tokens in its
  placeholder and index, rather than a recalibrated 699. Replayed assistant
  markers are escaped in the physical prompt after their effects are applied.
- `physical-facts.txt`: the replayed assistant fact marker is escaped, while the
  authoritative facts register still contains the original accepted fact.
- `physical-hostile.txt`: the untrusted marker is followed only by a synthetic
  English sample label, not an instruction. Its escaped opening remains tested.
- `prefix-cache.json`: the state count is 236 rather than 247, using the stable,
  uncalibrated state-rendering counter. Other measured fields are unchanged;
  the cause string is an exact implementation enum, not translated test data.
- `recall-result.txt`: recall selects the first replica as requested, so the
  result is block `c0` and port `47000`, rather than `c8` and port `47008`.
  The fake policy finds the tool result by `tool_call_id=q1`, not by the last
  message. Both physical rounds assert that the index/state message is last.

`physical-twin-on.txt`, `physical-twin-off.txt`, and `sse-strip.json` are unchanged.
All conversation content and resource names are synthetic.
