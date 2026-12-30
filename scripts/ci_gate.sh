#!/usr/bin/env bash
# The push gate on one commit, in a worktree of its own, before anything reaches
# origin. On success it stamps that exact commit, which is what the pre-push
# hook checks. Usually run by scripts/push.sh rather than by hand.
#
# **About two minutes (operator, 2026-12-29; AGENTS.md "Lint/test gate").** The gate
# runs lint, types, and the whole suite except two measured lists: `after_push`
# (0.5 s or more), which scripts/after_push.sh runs once the commit is pushed, and
# `slow` (1.5 s or more), which is run by hand. GitHub CI is switched off (operator,
# 2026-10-13; see AGENTS.md), so this gate is the only one: the slow tier, full lint,
# vitest and e2e are run by hand after changing code they cover.
#
#   scripts/ci_gate.sh [<commit>] [<base>]    # default: HEAD against origin/main
#
# - A worktree, not the working tree: several agent sessions share this checkout,
#   and their uncommitted edits must not decide whether *your* commits pass.
#   The worktrees are kept (.git/ci-gate/worktrees/<slot>, one per concurrent
#   gate) so their bytecode survives from one gate to the next; each is reset
#   to the commit and cleaned of everything else first.
# - The venv must match constraints-dev.txt (scripts/check_dev_env.py), because
#   that file is what CI installs. Green on other versions proves nothing.
# - Python: ruff check, ruff format --check, mypy (with a cache kept between
#   gates -- cold, it is 45 s of the budget), beside pytest without
#   `slow`/`after_push`/`integration`/`ml_training`. Parallel-run
#   failures are re-run serially once (see T01). The `ml_training` tier still
#   runs here when <base>..<commit> touches scripts/ml_paths.txt, because CI
#   has no torch (operator, 2026-09-23): those pushes take minutes, not one.
# - Frontend, only when <base>..<commit> touches src/dashboard/static: pnpm
#   typecheck; ESLint and Prettier on the changed files (the whole dashboard
#   when its lint/format/TS config or dependencies changed); `vitest related`
#   on the changed files, whose failing files are re-run serially once, as
#   pytest's are (T01.10). Full lint, vitest and playwright e2e (ci.yml
#   `frontend`) are run by hand while CI is off (AGENTS.md).
#
# - Rust, only when <base>..<commit> touches rust/: rustfmt, clippy and the tests
#   of canary_acq, the programs a Pi runs (H10). Seconds, since target/ is kept.
#
# Why not inside the pre-push hook: git opens the connection to GitHub before
# the hook runs, and GitHub closed it during the ~7 min gate on 2026-09-23
# ("Connection to github.com closed by remote host"), so a green gate still
# failed the push.
set -uo pipefail
repo_root="$(git rev-parse --show-toplevel)"
# shellcheck source=scripts/lib/gate_tier.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/lib/gate_tier.sh"
# shellcheck source=scripts/lib/gate_run.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/lib/gate_run.sh"
venv="$repo_root/.venv/bin"
sha="$(git rev-parse --verify "${1:-HEAD}^{commit}")" || exit 2
base="$(git rev-parse --verify "${2:-origin/main}^{commit}" 2>/dev/null || true)"
range="${base:+$base..}$sha"
# Absolute: the worktree below has a .git *file*, so a relative ".git/..." path
# breaks inside it (mypy crashed trying to make its cache there, 2026-09-24).
stamp_dir="$(git rev-parse --path-format=absolute --git-common-dir)/ci-gate"
mkdir -p "$stamp_dir"

# A failed run's log lives in the worktree, which is deleted on exit, so the
# traceback of a test that flaked under load was lost (T01.13). Copy it out;
# keep the newest 20.
kept_logs="$stamp_dir/failed-logs"
keep_log() {
  mkdir -p "$kept_logs"
  local dest
  dest="$kept_logs/$(date -u +%Y%m%dT%H%M%SZ)-${sha:0:7}-$2.log"
  cp "$1" "$dest" && echo "  full log kept: $dest" >&2
  ls -1t "$kept_logs" | tail -n +21 | sed "s|^|$kept_logs/|" | xargs -r rm -f
}

# Kept worktrees, one per concurrent gate, each locked while a gate uses it (gate_tree
# says why they are kept). Every slot busy: a throwaway tree, cold.
slots="$stamp_dir/worktrees"
mkdir -p "$slots"
wt=""
for slot in 0 1 2; do
  exec {slot_lock}>"$slots/$slot.lock"
  if flock -n "$slot_lock"; then wt="$slots/$slot"; break; fi
  exec {slot_lock}>&-
done
if [[ -z "$wt" ]]; then
  wt="$(mktemp -d "${TMPDIR:-/tmp}/canary-gate-XXXXXX")"
  cleanup() { git -C "$repo_root" worktree remove --force "$wt" >/dev/null 2>&1; rm -rf "$wt"; }
  trap cleanup EXIT
fi
gate_tree "$repo_root" "$wt" "$sha" || { echo "ci_gate: could not check out $sha in $wt" >&2; exit 1; }

# The re-run-once rule (T01.10), shared by the pytest and vitest steps: the
# failures of a parallel run are re-run serially, once, by RUNNER (a function
# taking the failed ids). Failing again is a real failure (return 1); passing is
# named as flaky under load and written to $wt/.flaky for the stamp.
#   rerun_serially <noun> <who> <flaky-prefix> <runner> <failed>...
rerun_serially() {
  local noun="$1" who="$2" prefix="$3" runner="$4"
  shift 4
  echo "==> re-running $# failed $noun serially (load average: $(cut -d' ' -f1-3 /proc/loadavg))"
  if "$runner" "$@" 2>&1 | tail -15; [[ ${PIPESTATUS[0]} -ne 0 ]]; then
    echo "✗ ${who}failed again serially: a real failure, not load" >&2
    return 1
  fi
  echo "⚠ FLAKY UNDER LOAD -- failed in the parallel ${who}run, passed serially:" >&2
  local id
  for id in "$@"; do printf '    %s%s\n' "$prefix" "$id" >&2; done
  echo "  Stamping green anyway. Record them in docs/roadmap/tasks/T01-test-suite-reliability.md." >&2
  for id in "$@"; do printf '%s%s\n' "$prefix" "$id" >>"$wt/.flaky"; done
}
pytest_serial() { "$venv/pytest" -q -n0 -p no:cacheprovider "$@"; }
vitest_serial() { NO_COLOR=1 pnpm exec vitest run --no-file-parallelism "$@"; }

echo "ci_gate: gating ${sha:0:7} in $wt"
start=$(date +%s)
  (
    cd "$wt" || exit 1
    export PYTHONPATH="$wt"     # import this commit's src/, not the editable install's
    rc=0
    echo "==> venv matches constraints-dev.txt"
    "$venv/python" "$wt/scripts/check_dev_env.py" "$wt/constraints-dev.txt" || exit 1
    # Tests that failed after the last push run here too, until they pass.
    export CANARY_GATE_ALSO="$stamp_dir/after-push/failing"
    if [[ -s "$CANARY_GATE_ALSO" ]]; then
      echo "==> also running $(wc -l <"$CANARY_GATE_ALSO") test(s) that failed after the last push"
    fi
    # pytest starts first and lint and types run beside it, which takes their ~16 s off
    # the gate. They finish long before it does; a failure there stops it.
    echo "==> pytest, in the background (after_push tests follow the push; run -m slow by hand)"
    log="$wt/.prepush-pytest.log"
    "$venv/pytest" -q -rfE -p no:cacheprovider "${GATE_SPREAD[@]}" \
      -m "$PUSH_GATE_TIER" >"$log" 2>&1 &
    tests=$!
    echo "==> ruff check .";          "$venv/ruff" check . || rc=1
    echo "==> ruff format --check ."; "$venv/ruff" format --check . >/dev/null || { "$venv/ruff" format --check . | tail -5; rc=1; }
    echo "==> mypy";                  MYPY_CACHE_DIR="$stamp_dir/mypy-cache" "$venv/mypy" || rc=1
    if [[ $rc -ne 0 ]]; then
      kill "$tests" 2>/dev/null; wait "$tests" 2>/dev/null
      exit 1
    fi
    wait "$tests"
    prc=$?
    echo "==> pytest finished"
    tail -4 "$log"
    if [[ $prc -ne 0 ]]; then
      keep_log "$log" pytest
      # Several agent sessions share this laptop, and a parallel run under
      # someone else's load has failed tests that pass alone (tests/test_daemon.py
      # starts a real daemon and allows 1-5 s of wall clock; 2026-09-23 at load
      # average ~12). Re-run only the failures, serially, once. A regression
      # fails again and blocks the push; a flake passes and is named below.
      mapfile -t failed < <(failed_tests "$log")
      if [[ ${#failed[@]} -eq 0 ]]; then
        tail -40 "$log"; exit 1          # errors/collection failures: no re-run
      fi
      rerun_serially "test(s)" "" "" pytest_serial "${failed[@]}" || exit 1
    fi

    # The torch training suites are not a commit gate (operator, 2026-09-23):
    # bare pytest excludes `ml_training`, and it runs here only when the range
    # touches a path in scripts/ml_paths.txt (or there is no base to diff).
    if [[ "$range" != *..* ]] || "$wt/scripts/ml_changed.sh" "${range%%..*}" "$sha"; then
      # CANARY_GATE_SKIP_ML=1: the operator asked not to wait for this tier
      # (2026-12-27, a push with the truck waiting on it). The stamp says it is
      # owed; run `pytest -m ml_training` afterwards.
      if [[ "${CANARY_GATE_SKIP_ML:-}" == 1 ]]; then
        echo "⚠ ml_training SKIPPED (CANARY_GATE_SKIP_ML=1) -- owed: pytest -m ml_training" >&2
        : >"$wt/.ml-skipped"
      else
        echo "==> pytest -m ml_training"
        "$venv/pytest" -q -rf -p no:cacheprovider -m ml_training 2>&1 | tail -6
        [[ ${PIPESTATUS[0]} -ne 0 ]] && { echo "✗ ml_training tier failed" >&2; exit 1; }
      fi
    fi

    if [[ "$range" != *..* ]] \
        || ! git -C "$wt" diff --quiet "${range%%..*}" "$sha" -- rust tests/fixtures/acq_wire; then
      echo "==> rust/canary_acq: rustfmt, clippy, tests"
      export CARGO_TARGET_DIR="$stamp_dir/rust-target"
      ( cd rust && cargo fmt -p canary_acq --check \
        && cargo clippy -q --locked -p canary_acq --all-targets -- -D warnings \
        && cargo test -q --locked -p canary_acq 2>&1 | tail -30 ) || exit 1
    fi

    mapfile -t frontend < <(git -C "$wt" diff --name-only "${range%%..*}" "$sha" 2>/dev/null \
      | sed -n 's|^src/dashboard/static/||p')
    if [[ ${#frontend[@]} -gt 0 || "$range" != *..* ]]; then
      cd src/dashboard/static || exit 1
      echo "==> pnpm install --frozen-lockfile"; pnpm install --frozen-lockfile --prefer-offline >/dev/null || exit 1
      echo "==> pnpm typecheck"; pnpm typecheck || exit 1
      # Lint and format only what changed (type-aware ESLint over the whole
      # dashboard is ~40 s), unless the change can move every file's verdict.
      mapfile -t changed < <(git -C "$wt" diff --name-only --diff-filter=d "${range%%..*}" "$sha" \
        2>/dev/null | sed -n 's|^src/dashboard/static/||p')
      mapfile -t lintable < <(printf '%s\n' "${changed[@]}" | grep -E '\.(ts|tsx|js)$')
      mapfile -t formattable < <(printf '%s\n' "${changed[@]}" | grep -E '\.(ts|tsx|js|css)$')
      whole='^(eslint\.config\.js|eslint-suppressions\.json|\.prettierrc\.json|package\.json|pnpm-lock\.yaml|tsconfig.*\.json)$'
      if [[ "$range" != *..* ]] || printf '%s\n' "${frontend[@]}" | grep -qE "$whole"; then
        echo "==> eslint + prettier (whole dashboard)"
        pnpm lint || exit 1
        pnpm format:check || exit 1
      else
        if [[ ${#lintable[@]} -gt 0 ]]; then
          echo "==> eslint (${#lintable[@]} changed file(s))"
          pnpm exec eslint --max-warnings 0 "${lintable[@]}" || exit 1
        fi
        if [[ ${#formattable[@]} -gt 0 ]]; then
          echo "==> prettier --check (${#formattable[@]} changed file(s))"
          pnpm exec prettier --check "${formattable[@]}" || exit 1
        fi
      fi
      echo "==> vitest related (${#frontend[@]} changed file(s)); full vitest + e2e by hand while CI is off"
      vlog="$wt/.prepush-vitest.log"
      NO_COLOR=1 pnpm exec vitest related --run --passWithNoTests "${frontend[@]}" >"$vlog" 2>&1
      vrc=$?
      tail -6 "$vlog"
      if [[ $vrc -ne 0 ]]; then
        keep_log "$vlog" vitest
        # Same rule as the pytest step (T01.10): a vitest file that failed
        # beside every other jsdom worker is re-run alone, files one at a time,
        # once. Failing again blocks the push; passing is named as flaky.
        mapfile -t vfailed < <(sed -E 's/\x1b\[[0-9;]*m//g' "$vlog" \
          | sed -nE 's/^ *FAIL +([^ ]+\.(test|spec)\.[jt]sx?).*/\1/p' | sort -u)
        if [[ ${#vfailed[@]} -eq 0 ]]; then
          tail -40 "$vlog"; exit 1       # no failing file named: no re-run
        fi
        rerun_serially "vitest file(s)" "vitest " "src/dashboard/static/" vitest_serial \
          "${vfailed[@]}" || exit 1
      fi
    fi
  )
rc=$?
flaky="$(cat "$wt/.flaky" 2>/dev/null | tr '\n' ' ')"
ml_owed=""; [[ -e "$wt/.ml-skipped" ]] && ml_owed=" ml_training-skipped"
if [[ $rc -ne 0 ]]; then
  echo "✗ ci_gate: ${sha:0:7} is not green -- fix it before pushing." >&2
  exit 1
fi
elapsed=$(( $(date +%s) - start ))
printf '%s green %s (%ss)%s%s\n' "$sha" "$(date -u +%FT%TZ)" "$elapsed" \
  "$ml_owed" "${flaky:+ flaky-under-load: $flaky}" >"$stamp_dir/$sha"
echo "✓ ci_gate: ${sha:0:7} green in ${elapsed}s -- stamped; git push will accept it"
# Budget: about two minutes, about four with the dashboard steps (operator,
# 2026-12-29; AGENTS.md "Lint/test gate").
if [[ $elapsed -gt 300 ]]; then
  echo "  (well over the ~2 minute budget: if tests, re-measure with scripts/mark_slow_tests.py)" >&2
fi
