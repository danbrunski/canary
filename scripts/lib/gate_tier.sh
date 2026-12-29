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
