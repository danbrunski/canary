# shellcheck shell=bash
# The one definition of "documentation only" (R30.10), sourced by
# scripts/git-hooks/pre-commit, scripts/git-hooks/pre-push and scripts/push.sh.
# A commit or push made only of documentation skips the gate, so the rule must
# be the same in all three: it used to be a case-glob in the pre-commit hook
# and a regex (looser) in the other two. This is the strictest of those: a
# path is documentation when it is
#
#   - any *.md or *.mdx file, at any depth;
#   - anything under docs/;
#   - a top-level README, CHANGELOG or LICENSE file: the bare name, or the name
#     followed by `.<anything>` (README.rst, LICENSE.txt).
#
# Nothing else. Not README-foo or LICENSE-MIT (the regex counted them), not a
# file in a directory named README/ or README.x/ (nor did the glob mean to).
# `.claude/`, `data/`, `scripts/` and every source file are code. An empty
# list of paths is documentation-only (nothing to gate); callers that must
# treat "no changes" differently check for it first.

is_documentation_path() {
  case "$1" in
    *.md|*.mdx|docs/*) return 0 ;;
    */*) return 1 ;;                       # any other nested path is code
    README|README.*|CHANGELOG|CHANGELOG.*|LICENSE|LICENSE.*) return 0 ;;
    *) return 1 ;;
  esac
}

# documentation_only_paths PATH...: 0 when every path is documentation.
documentation_only_paths() {
  local p
  for p in "$@"; do
    is_documentation_path "$p" || return 1
  done
  return 0
}

# range_is_documentation_only A B: 0 when the diff A..B touches documentation
# only. A diff that cannot be computed (a sha this clone does not have) is NOT
# documentation-only: the old regex form read git's failure as an empty diff
# and waved the push through. NUL-separated, so an odd file name cannot split
# into two paths and slip a code file behind a documentation-looking half.
range_is_documentation_only() {
  local tmp rc=0
  local -a paths=()
  tmp="$(mktemp)" || return 1
  if git diff --name-only -z "$1" "$2" >"$tmp" 2>/dev/null; then
    mapfile -d '' -t paths <"$tmp"
    documentation_only_paths "${paths[@]}" || rc=1
  else
    rc=1
  fi
  rm -f -- "$tmp"
  return $rc
}
