# shellcheck shell=bash
# What scripts/ci_gate.sh and scripts/after_push.sh share: a kept worktree on one
# commit, and reading the failed tests out of a pytest log.

# gate_tree <repo> <dir> <sha>: check <sha> out in the kept worktree <dir>.
#
# A fresh tree has no bytecode, so every pytest worker compiled the same ~1,200
# files at once: collection took 16 s cold against 5 s warm (2026-10-23). A kept
# tree is checked out to the commit and cleaned of everything untracked except
# __pycache__ and node_modules. Checkout rewrites only the files that differ, which
# gives them a new mtime, so Python and pytest's assertion rewriter recompile exactly
# those; a deleted module cannot import from its stale __pycache__ entry. A tree that
# a killed run left half-written (an index.lock, a missing .git file) is rebuilt
# rather than trusted. The caller holds the lock that makes <dir> its own.
gate_tree() {
  local repo="$1" dir="$2" sha="$3"
  [[ "$(git -C "$dir" rev-parse --show-toplevel 2>/dev/null)" == "$dir" ]] \
    && git -C "$dir" checkout -q --detach --force "$sha" >/dev/null 2>&1 \
    && git -C "$dir" clean -q -ffdx -e __pycache__ -e node_modules \
    && return 0
  rm -rf -- "${dir:?}"
  git -C "$repo" worktree prune
  git -C "$repo" worktree add --detach --force "$dir" "$sha" >/dev/null 2>&1
}

# failed_tests <log>: the ids pytest's short summary (-rfE) names, one a line. An id
# may contain spaces; the message after " - " is dropped.
failed_tests() {
  sed -nE 's/^(FAILED|ERROR) (.*)$/\2/p' "$1" | sed -E 's/ - .*$//' | sort -u
}
