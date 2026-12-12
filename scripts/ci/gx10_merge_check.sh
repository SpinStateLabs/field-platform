#!/usr/bin/env bash
# Merge-step re-check of a GX10 gate run (docs/runbooks/merge-gate.md).
#
# Usage: scripts/ci/gx10_merge_check.sh <out-dir> <expected-head> [<repo-dir>]
#   out-dir        the --out directory of the gate run (holds summary.txt)
#   expected-head  the full 40-character sha of the commit about to be merged
#   repo-dir       the checkout the gate ran in (default: <out-dir>/../repo)
#
# Exit status 0 only when all of these hold, 1 when any fails (every failure is listed), 2 on a usage error:
#   - summary.txt exists, its last line is exactly RESULT=PASS, and it holds exactly one RESULT= line and no
#     line that starts with FAIL;
#   - it holds exactly one HEAD= line and it equals <expected-head>;
#   - it holds exactly one test_mode=, python_required= and dirty_files= line, equal to test_mode=0,
#     python_required=3.12 and dirty_files=0 (a test-rig run, another interpreter or a dirty start is never a
#     merge result);
#   - in repo-dir, HEAD is still <expected-head> and `git status --porcelain --ignored --untracked-files=all` is
#     empty (the run left nothing behind and nothing was written since: a write after the gate ended is outside
#     what the gate can see).
# The last line printed is MERGE_CHECK=PASS or MERGE_CHECK=FAIL. This script reads files and runs read-only git
# commands; it changes nothing. It checks the run's record and the tree, not the tests: review of the pull
# request diff (tests, conftest, process-spawning code) is still the defence against hostile test code.
set -u
unset BASH_ENV ENV GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE

if [ $# -lt 2 ] || [ $# -gt 3 ]; then
  echo "usage: $0 <out-dir> <expected-head> [<repo-dir>]" >&2
  exit 2
fi
OUT=$1; HEAD_WANT=$2; REPO=${3:-$1/../repo}
case $HEAD_WANT in
  *[!0-9a-f]*|"") echo "merge-check: expected-head must be a full lowercase sha, got '$HEAD_WANT'" >&2; exit 2 ;;
esac
[ "${#HEAD_WANT}" = 40 ] || { echo "merge-check: expected-head must be 40 hex characters, got ${#HEAD_WANT}" >&2; exit 2; }

BAD=0
bad() { echo "FAIL $*"; BAD=$((BAD + 1)); }
ok() { echo "ok   $*"; }

SUMMARY=$OUT/summary.txt
if [ ! -f "$SUMMARY" ]; then
  bad "summary.txt: not found in $OUT"
else
  last=$(tail -n 1 "$SUMMARY")
  if [ "$last" = "RESULT=PASS" ]; then ok "last line is RESULT=PASS"; else bad "last line is not exactly RESULT=PASS"; fi
  # one_line KEY WANT: exactly one line starts with KEY= and it is exactly KEY=WANT.
  one_line() {
    local n
    n=$(grep -c "^$1=" "$SUMMARY")
    if [ "$n" != 1 ]; then bad "$1=: $n lines (exactly one required)"
    elif grep -qxF -- "$1=$2" "$SUMMARY"; then ok "$1=$2"
    else bad "$1= is not $2"; fi
  }
  one_line RESULT PASS
  one_line HEAD "$HEAD_WANT"
  one_line test_mode 0
  one_line python_required 3.12
  one_line dirty_files 0
  nfail=$(grep -c '^FAIL' "$SUMMARY")
  if [ "$nfail" = 0 ]; then ok "no FAIL line"; else bad "$nfail line(s) start with FAIL"; fi
fi

if [ ! -d "$REPO" ] || ! git -C "$REPO" rev-parse --git-dir > /dev/null 2>&1; then
  bad "repo: $REPO is not a git checkout"
else
  now=$(git -C "$REPO" rev-parse HEAD 2>/dev/null)
  if [ "$now" = "$HEAD_WANT" ]; then ok "repo HEAD is the expected head"; else bad "repo HEAD is '${now:-unreadable}', not the expected head"; fi
  if st=$(git -C "$REPO" status --porcelain --ignored --untracked-files=all 2>/dev/null); then
    if [ -z "$st" ]; then ok "git status --porcelain --ignored is empty"; else
      bad "git status --porcelain --ignored lists $(printf '%s\n' "$st" | grep -c .) path(s) (first 20 follow)"
      printf '%s\n' "$st" | head -20 | sed 's/^/     /'
    fi
  else
    bad "git status failed in $REPO"
  fi
fi

if [ "$BAD" = 0 ]; then echo "MERGE_CHECK=PASS"; exit 0; fi
echo "MERGE_CHECK=FAIL ($BAD)"
exit 1
