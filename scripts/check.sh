#!/usr/bin/env bash
# Local gate by hand: the push gate's checks (scripts/ci_gate.sh) on the working
# tree, in the same order: ruff check, ruff format --check, mypy, then pytest on
# the push-gate tier (scripts/lib/gate_tier.sh: everything but the `slow`,
# `integration` and `ml_training` tiers). GitHub CI is off (AGENTS.md); when it
# is on, ci.yml runs the same selection. The tracked pre-commit hook runs the
# fast subset of this automatically.
#
#   scripts/check.sh          # ruff -> ruff format -> mypy -> pytest (push-gate tier)
#   scripts/check.sh --full   # ... and pytest with the default selection: slow tier too
#   scripts/check.sh --fast   # skip pytest (what the pre-commit hook runs)
#   scripts/check.sh --fix    # auto-apply `ruff format` + `ruff check --fix`, then gate
#   scripts/check.sh --no-env-check   # skip the venv-vs-constraints check (upgrading only)
#
# First it checks that the venv matches constraints-dev.txt, the exact versions
# CI installs. A gate run on other versions proves nothing about CI (2026-09-23:
# mypy 2.x + numpy 2.5 stubs failed CI on code the laptop's mypy 1.20 passed).
#
# Order (ci.yml and ci_gate.sh): ruff check .  ->  ruff format --check .  ->  mypy  ->  pytest
set -uo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
# shellcheck source=scripts/lib/gate_tier.sh
source scripts/lib/gate_tier.sh
VENV=".venv/bin"

fix=0
fast=0
full=0
env_check=1
for arg in "$@"; do
  case "$arg" in
    --fix) fix=1 ;;
    --fast) fast=1 ;;
    --full) full=1 ;;
    --no-env-check) env_check=0 ;;
    *) echo "usage: scripts/check.sh [--fix] [--fast] [--full] [--no-env-check]" >&2; exit 2 ;;
  esac
done

if [[ $env_check -eq 1 ]]; then
  echo "==> venv matches constraints-dev.txt"
  "$VENV/python" "$(dirname -- "${BASH_SOURCE[0]}")/check_dev_env.py" constraints-dev.txt || exit 1
fi

if [[ $fix -eq 1 ]]; then
  echo "==> ruff format ."        ; "$VENV/ruff" format .
  echo "==> ruff check --fix ."   ; "$VENV/ruff" check --fix . || true
fi

rc=0
echo "==> ruff check ."           ; "$VENV/ruff" check .          || rc=1
echo "==> ruff format --check ."  ; "$VENV/ruff" format --check . || rc=1
echo "==> mypy"                   ; "$VENV/mypy"                  || rc=1
if [[ $rc -ne 0 ]]; then
  echo "✗ fast gate failed — fix the above, or run: scripts/check.sh --fix" >&2
  exit 1
fi
if [[ $fast -eq 1 ]]; then
  echo "✓ fast gate passed (ruff, ruff-format, mypy) — pytest skipped (--fast)"
  exit 0
fi
if [[ $full -eq 1 ]]; then
  echo "==> pytest -v (default selection: slow tier included)"; "$VENV/pytest" -v || rc=1
else
  echo "==> pytest -v -m '$PUSH_GATE_TIER' (push-gate tier; --full adds the slow tier)"
  "$VENV/pytest" -v -m "$PUSH_GATE_TIER" || rc=1
fi
if [[ $rc -ne 0 ]]; then echo "✗ pytest failed" >&2; exit 1; fi
echo "✓ ALL GATES PASSED (ruff, ruff-format, mypy, pytest)"
