# Issue 112 regression harness

These scripts reuse the CPU investigation's `repro.py`, `sigint_repro.py`,
`server_observed.py` and `run_tests.py`, rather than replacing that test bench.
They use the real proxy entry point and loopback FakeEngine; no model or GPU.

- `repro.py REPO OUT`: original fixed-output transport/overlap controls plus an
  input-copying fake (with/without the initial assistant claim), a second-switch
  output assertion, and two explicitly distinct conversations on one Tracker.
  The fixed-output and copy-input tests intentionally still pass false notes:
  the new instructions are a mitigation, not a semantic enforcement mechanism.
- `sigint_repro.py REPO OUT [--case NAME]`: five original scenarios, now all
  requiring first-SIGINT exit within 1.2 seconds with upstream still blocked.
  Each seeds a completed SQLite transaction, checks integrity after process
  death, restarts the real server on the same data and reads the seed via HTTP.
  No second signal is used to get the first process to exit. SIGUSR1 only dumps
  stacks. The fake may report BrokenPipe after intentional proxy death.
- `server_observed.py`: only captures the bound port and installs SIGUSR1 stack
  dumps; it does not replace SIGINT, cleanup, locking or request code.
- `run_tests.py NEW_OUT`: wraps the entire canonical unittest suite, including
  `test_issue112_process` which runs both harnesses. Stores complete logs,
  commands, runtime and pre/post source integrity receipts. Do not edit the
  source tree while this runner is active.

Normal CI runs these through `python3 -m unittest discover -s tests -t . -v`.
The real-signal harness is skipped on non-POSIX platforms; no native Windows
console-signal claim follows from the CPU tests.
