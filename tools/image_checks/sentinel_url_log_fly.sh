#!/usr/bin/env bash
# The sentinel URL log check inside a Fly smoke machine (docs/runbooks/fly-redeploy-checklist.md, "Prove the image").
#   bash tools/image_checks/sentinel_url_log_fly.sh <app> <smoke machine id>
# Exit 0 only when BOTH scripts reported exit 0 from inside the machine. The exit status of the ssh command itself is
# not trusted: each script's own status is printed by the machine's shell and must be read back. It refuses a machine
# that has a service or a volume (a smoke machine has neither, so a serving one is never written to); it gives every
# flyctl call at most FLY_TIMEOUT seconds (default 600); and the file the machine runs must have the digest of the file
# here. FLY names the flyctl program (default "fly"), PYTHON a local Python 3 (default "python3", else "python").
set -u
export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'    # Git Bash: /tmp/... must reach flyctl unchanged
[ $# -eq 2 ] || { echo "usage: $0 <app> <smoke machine id>" >&2; exit 2; }
app=$1
machine=$2
fly=${FLY:-fly}
limit=${FLY_TIMEOUT:-600}
here=$(cd "$(dirname "$0")" && pwd)
py=
for candidate in ${PYTHON:-python3 python}; do
  "$candidate" -c 'import sys; sys.exit(sys.version_info[0] != 3)' >/dev/null 2>&1 && { py=$candidate; break; }
done
[ -n "$py" ] || { echo "STOP: no local Python 3 to read the machine list: do not deploy"; exit 1; }

listed=$(timeout "$limit" "$fly" machine list -a "$app" --json </dev/null) || { echo "STOP: the machine list could not be read: do not deploy"; exit 1; }
if ! printf '%s' "$listed" | "$py" -c '
import json, sys
rows = [m for m in json.load(sys.stdin) if m.get("id") == sys.argv[1]]
if len(rows) != 1:
    sys.exit("STOP: machine %s is not in the list once" % sys.argv[1])
config = rows[0].get("config")
if not isinstance(config, dict):
    sys.exit("STOP: the machine shows no configuration to judge")
if config.get("services") or config.get("mounts"):
    sys.exit("STOP: this machine has a service or a volume: it is not a smoke machine")
' "$machine"; then
  echo "do not deploy"
  exit 1
fi

for f in sentinel_url_log_cases.py sentinel_url_log_transport.py; do
  file="$here/$f"
  digest=$(sha256sum < "$file" | cut -c1-64)
  command -v cygpath >/dev/null 2>&1 && file=$(cygpath -m "$file")
  if ! timeout "$limit" "$fly" ssh sftp put "$file" "/tmp/$f" -a "$app" --machine "$machine" </dev/null; then
    echo "STOP: $f could not be put on the machine: do not deploy"
    exit 1
  fi
  out=$(timeout "$limit" "$fly" ssh console -a "$app" --machine "$machine" -C "sh -c 'sha256sum /tmp/$f; python -B /tmp/$f; echo CHECK_EXIT=\$?'" </dev/null 2>&1)
  printf '%s\n' "$out" | tr -d '\r' | grep -E '^(RESULT|FINDINGS|CHECK_EXIT)'
  if ! printf '%s\n' "$out" | tr -d '\r' | grep -qxF "$digest  /tmp/$f"; then
    echo "STOP: $f on the machine does not show the digest of the file here, or no answer within ${limit}s: do not deploy"
    exit 1
  fi
  last=$(printf '%s\n' "$out" | tr -d '\r' | grep -E '^CHECK_EXIT=' | tail -n 1)
  if [ "$last" != "CHECK_EXIT=0" ]; then
    echo "STOP: $f did not report exit 0 (${last:-no exit line}): do not deploy"
    exit 1
  fi
done
echo "sentinel URL log check PASSED"
