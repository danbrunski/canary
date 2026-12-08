# shellcheck shell=bash disable=SC2034
# The push gate's pytest tier, defined once (R30.10). `-m` takes this string in
# scripts/ci_gate.sh and scripts/check.sh; the same selection is spelled in
# .github/workflows/ci.yml (GitHub CI is off, but the file stays) and, minus
# `slow`, in pyproject's addopts. tests/test_shell_gates.py asserts all three
# agree. The `slow` tier is the tests measured at 1.5 s or more
# (tests/slow_tests.txt): run it by hand with `pytest -m slow`.
PUSH_GATE_TIER='not integration and not ml_training and not slow'
