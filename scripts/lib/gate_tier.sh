# shellcheck shell=bash disable=SC2034
# The push gate's pytest tier, defined once (R30.10). `-m` takes this string in
# scripts/ci_gate.sh and scripts/check.sh; the same selection is spelled in
# .github/workflows/ci.yml, minus `after_push` (GitHub CI is off, but the file
# stays), and, minus `slow` too, in pyproject's addopts. tests/test_shell_gates.py asserts all three
# agree. Left out for time, both measured by scripts/mark_slow_tests.py:
#   `slow`        1.5 s or more (tests/slow_tests.txt); by hand, `pytest -m slow`
#   `after_push`  0.5 s or more (tests/after_push_tests.txt); scripts/after_push.sh
#                 runs them after each push
PUSH_GATE_TIER='not integration and not ml_training and not slow and not after_push'
AFTER_PUSH_TIER='after_push'

# How both are spread over the CPUs. Two workers for every three CPUs: every worker
# loads all ~15,000 tests, and past the real cores (6 here, 12 with hyperthreading)
# more of them only load slower and hold more memory. The after-push run takes half
# that, so it fits in memory beside the next gate. `worksteal`: dealt out in batches
# up front, one worker got the slow ones and ran on alone for 24 s (2026-12-29).
GATE_SPREAD=(-n "$(($(nproc) * 2 / 3 > 0 ? $(nproc) * 2 / 3 : 1))" --dist worksteal)
AFTER_PUSH_SPREAD=(-n "$(($(nproc) / 3 > 0 ? $(nproc) / 3 : 1))" --dist worksteal)
