#!/usr/bin/env bash
# The tests the push gate leaves out for time (`after_push`, tests/after_push_tests.txt),
# run on the commit that was just pushed. scripts/push.sh starts it; nothing waits.
#
#   scripts/after_push.sh wait     # block until the latest run is done; exit 1 if red
#   scripts/after_push.sh status   # the latest verdict, and what still blocks a push
#   scripts/after_push.sh start <commit>    # queue a commit and run it, detached
#
# - A red run is a red main. The tests that failed are kept in
#   .git/ci-gate/after-push/failing, and the next push gate runs them too, so nothing
#   else reaches main until they pass. The next run here rewrites that list.
# - One run at a time, in a worktree of its own. A push during a run is queued; two
#   pushes during a run leave only the newer queued, because it contains the older.
# - The lowest CPU priority and a few workers, so a gate started meanwhile gets the
#   cores and there is memory for both.
# - Failures are re-run serially once, as in the gate. Passing then is flaky under load.
set -uo pipefail
repo_root="$(git rev-parse --show-toplevel)"
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/gate_tier.sh
source "$here/lib/gate_tier.sh"
# shellcheck source=scripts/lib/gate_run.sh
source "$here/lib/gate_run.sh"
pytest="${CANARY_AFTER_PUSH_PYTEST:-$repo_root/.venv/bin/pytest}"
gate_dir="$(git rev-parse --path-format=absolute --git-common-dir)/ci-gate"
state="$gate_dir/after-push"
wt="$gate_dir/worktrees/after-push"
mkdir -p "$state/logs" "$gate_dir/worktrees"

# say <sha> <verdict...>: the one line `status` and `wait` report.
say() { printf '%s %s %s\n' "$1" "$(date -u +%FT%TZ)" "${*:2}" >"$state/verdict"; }

# Is a run going on now?
busy() { ! flock -n "$state/lock" true; }

run_one() {
  local sha="$1" log rc start failed
  log="$state/logs/$(date -u +%Y%m%dT%H%M%SZ)-${sha:0:7}.log"
  start=$(date +%s)
  if ! gate_tree "$repo_root" "$wt" "$sha"; then
    say "$sha" "red: could not check the commit out in $wt"
    return
  fi
  cd "$wt" || return
  export PYTHONPATH="$wt" # import this commit's src/, not the editable install's
  "$pytest" -q -rfE -p no:cacheprovider "${AFTER_PUSH_SPREAD[@]}" -m "$AFTER_PUSH_TIER" >"$log" 2>&1
  rc=$?
  mapfile -t failed < <(failed_tests "$log")
  if [[ $rc -eq 0 ]]; then
    : >"$state/failing"
    say "$sha" "green in $(($(date +%s) - start))s: $(tail -1 "$log")"
  elif [[ $rc -ne 1 || ${#failed[@]} -eq 0 ]]; then
    # Interrupted, out of memory, or not collected: no list of failures to trust, so
    # the last one stands.
    say "$sha" "red: pytest did not finish (exit $rc); log $log"
  else
    "$pytest" -q -n0 -rfE -p no:cacheprovider "${failed[@]}" >"$log.serial" 2>&1
    rc=$?
    if [[ $rc -eq 0 ]]; then
      : >"$state/failing"
      say "$sha" "green in $(($(date +%s) - start))s, FLAKY UNDER LOAD (record in T01):" \
        "${failed[*]}"
    else
      failed_tests "$log.serial" >"$state/failing"
      # The serial run broke before naming one: keep what the parallel run named.
      [[ -s "$state/failing" ]] || printf '%s\n' "${failed[@]}" >"$state/failing"
      say "$sha" "red: $(wc -l <"$state/failing") test(s) failed twice; log $log.serial"
    fi
  fi
  find "$state/logs" -type f -printf '%T@ %p\n' | sort -rn | tail -n +41 | cut -d' ' -f2- \
    | xargs -r -d '\n' rm -f --
}

case "${1:-}" in
  start)
    sha="$(git rev-parse --verify "${2:-HEAD}^{commit}")" || exit 2
    echo "$sha" >"$state/queued.$$" && mv "$state/queued.$$" "$state/queued"
    setsid nohup nice -n 19 "$here/after_push.sh" run >>"$state/runner.log" 2>&1 </dev/null &
    echo "after_push: the tests left out of the gate are running on ${sha:0:7}." \
      "Result: scripts/after_push.sh wait"
    ;;
  run)
    # Waits its turn rather than giving up: a run that is just finishing may already
    # have looked at the queue.
    exec 9>"$state/lock"
    flock 9
    while [[ -e "$state/queued" ]]; do
      mv "$state/queued" "$state/running"
      # Children do not get the lock, so a test's stray process cannot hold it.
      run_one "$(cat "$state/running")" 9>&-
      rm -f "$state/running"
    done
    ;;
  wait | status)
    if [[ "$1" == wait ]]; then
      # A queued commit nobody picks up for 30 s has lost its runner (a reboot).
      idle=0
      while busy || { [[ -e "$state/queued" ]] && ((idle++ < 15)); }; do
        busy && idle=0
        sleep 2
      done
    fi
    if busy; then
      echo "after_push: running on $(cut -c1-7 "$state/running" 2>/dev/null)"
    elif [[ -e "$state/queued" || -e "$state/running" ]]; then
      # Nobody holds the lock but the marker stayed.
      echo "after_push: the run on $(cat "$state/running" "$state/queued" 2>/dev/null | tail -1 | cut -c1-7)" \
        "never finished; scripts/after_push.sh start <commit> runs it again" >&2
      exit 1
    fi
    [[ -e "$state/verdict" ]] || { echo "after_push: no run yet"; exit 0; }
    echo "after_push: last verdict: $(cat "$state/verdict")"
    if [[ -s "$state/failing" ]]; then
      echo "these block the next push until they pass:"
      sed 's/^/    /' "$state/failing"
    fi
    read -r _ _ verdict _ <"$state/verdict"
    [[ "$verdict" == green* ]]
    ;;
  *)
    echo "usage: scripts/after_push.sh wait | status | start <commit>" >&2
    exit 2
    ;;
esac
