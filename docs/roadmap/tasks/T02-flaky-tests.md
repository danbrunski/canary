# T02 — Flaky tests, a standing log

Opened 2027-01-01, when [T01](archive/T01-test-suite-reliability.md) was archived with all its
items done. This file is never finished, so it stays in `tasks/` even with every box ticked.

When `scripts/ci_gate.sh` prints `FLAKY UNDER LOAD`, add an item here: the test, the commit, the
load average, and the log's path (copy the log out, the gate's are not kept for good). `[x]` only
with the cause found and the fixed test passing beside other load. T01 has the method and the
usual causes: a wall-clock limit too short for a busy laptop, or a check by time where order would do.
