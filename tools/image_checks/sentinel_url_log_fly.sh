#!/usr/bin/env bash
# The sentinel URL log check inside a Fly smoke machine (docs/runbooks/fly-redeploy-checklist.md, "Prove the image").
#   bash tools/image_checks/sentinel_url_log_fly.sh <app> <smoke machine id>
# Exit 0 only when BOTH scripts reported exit 0 from inside the machine. The exit status of the ssh command itself is
# not trusted: each script's own status is printed by the machine's shell and must be read back. Run it against the
# smoke machine only, never a serving one. FLY names the flyctl program (default "fly").
set -u
export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'    # Git Bash: /tmp/... must reach flyctl unchanged
[ $# -eq 2 ] || { echo "usage: $0 <app> <smoke machine id>" >&2; exit 2; }
app=$1
machine=$2
fly=${FLY:-fly}
here=$(cd "$(dirname "$0")" && pwd)

for f in sentinel_url_log_cases.py sentinel_url_log_transport.py; do
  file="$here/$f"
  command -v cygpath >/dev/null 2>&1 && file=$(cygpath -m "$file")
  if ! "$fly" ssh sftp put "$file" "/tmp/$f" -a "$app" --machine "$machine" </dev/null; then
    echo "STOP: $f could not be put on the machine: do not deploy"
    exit 1
  fi
  out=$("$fly" ssh console -a "$app" --machine "$machine" -C "sh -c 'python -B /tmp/$f; echo CHECK_EXIT=\$?'" </dev/null 2>&1)
  printf '%s\n' "$out" | tr -d '\r' | grep -E '^(RESULT|FINDINGS|CHECK_EXIT)'
  last=$(printf '%s\n' "$out" | tr -d '\r' | grep -E '^CHECK_EXIT=' | tail -n 1)
  if [ "$last" != "CHECK_EXIT=0" ]; then
    echo "STOP: $f did not report exit 0 (${last:-no exit line}): do not deploy"
    exit 1
  fi
done
echo "sentinel URL log check PASSED"
