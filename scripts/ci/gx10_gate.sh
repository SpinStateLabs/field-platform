#!/usr/bin/env bash
# Pre-merge GX10 gate (owner decision 2026-11-22; docs/runbooks/merge-gate.md).
#
# Pull requests run no GitHub CI. A change merges only after this script exits 0
# on the exact commit, on the GX10. The suite list is read from
# .github/workflows/ci.yml at the checked-out commit, not copied here, so a suite
# added to ci.yml is run here too. Fail closed: any failed suite or check, a suite
# that collects no passing test, a failed install, a dirty tree, or an empty plan
# makes the exit status non-zero.
#
# Usage: scripts/ci/gx10_gate.sh [--install [VENV_DIR]] [--out DIR] [--allow-dirty] [--list]
#   --install   create a fresh venv (python3.12) and run ci.yml's "Install platform"
#               step in it (pinned recipe). Without it, the python on PATH is used.
#   --out DIR   where the logs and summary.txt go (default: <tmp>/fp-gate-<sha12>,
#               outside the repository). summary.txt: HEAD sha, one line per suite
#               (rc, passed/failed/errors/skipped), final line RESULT=PASS|FAIL.
#   --allow-dirty  do not fail on uncommitted changes (the summary records them).
#   --list      print the derived plan and exit 0; runs nothing.
# Env: GATE_REPO (repo root; default: this script's repo), GATE_PYTHON (bootstrap python).
set -u

REPO=${GATE_REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}
BOOT_PY=${GATE_PYTHON:-$(command -v python3.12 || command -v python3 || command -v python)}
INSTALL=0; VENV=""; OUT=""; ALLOW_DIRTY=0; LIST=0
while [ $# -gt 0 ]; do
  case "$1" in
    --install) INSTALL=1; if [ $# -gt 1 ] && [ "${2#--}" = "$2" ]; then VENV=$2; shift; fi ;;
    --out) OUT=${2:?--out needs a directory}; shift ;;
    --allow-dirty) ALLOW_DIRTY=1 ;;
    --list) LIST=1 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

CI_YML="$REPO/.github/workflows/ci.yml"
[ -f "$CI_YML" ] || { echo "gate: $CI_YML not found" >&2; exit 2; }
[ -n "$BOOT_PY" ] || { echo "gate: no python found" >&2; exit 2; }
cd "$REPO" || exit 2
SHA=$(git rev-parse HEAD 2>/dev/null) || { echo "gate: $REPO is not a git checkout" >&2; exit 2; }
DIRTY=$(git status --porcelain 2>/dev/null | wc -l | tr -d ' ')

# Derive the plan from ci.yml (standard library only). Lines: SUITE|name|kind|dir-or-args
plan() {
  "$BOOT_PY" - "$CI_YML" "$REPO" <<'PY'
import os, re, sys
ci, repo = sys.argv[1], sys.argv[2]
lines = open(ci, encoding="utf-8").read().splitlines()

def step_block(prefix):
    """Run-block text of the first step in job 'tests' whose name starts with prefix."""
    for i, ln in enumerate(lines):
        m = re.match(r"(\s*)- name: (.*)", ln)
        if not (m and m.group(2).startswith(prefix)):
            continue
        ind = len(m.group(1))
        out, in_run, run_ind = [], False, None
        for ln2 in lines[i + 1:]:
            if re.match(r"\s*- ", ln2) and len(ln2) - len(ln2.lstrip()) <= ind:
                break
            if not in_run:
                mi = re.match(r"\s*run: (?![|>])(\S.*)", ln2)
                if mi:
                    return mi.group(1)
                if re.match(r"\s*run: [|>]", ln2):
                    in_run, run_ind = True, None
                continue
            if ln2.strip() == "":
                out.append("")
                continue
            cur = len(ln2) - len(ln2.lstrip())
            if run_ind is None:
                run_ind = cur
            if cur < run_ind:
                break
            out.append(ln2[run_ind:])
        return "\n".join(out)
    return None

def emit(name, kind, arg):
    print(f"SUITE|{name}|{kind}|{arg}")

seen = set()
# 1. field-sync check
b = step_block("Vendored field-agent templates")
if b:
    emit("verify_sync", "cmd", b.strip().splitlines()[0])
else:
    emit("verify_sync", "missing", "step not found in ci.yml")
# 2. root-run group (ci.yml "Test field-core + non-conftest services")
b = step_block("Test field-core + non-conftest")
core = [t for t in (b or "").split() if t.endswith("/tests")]
core_present = [t for t in core if os.path.isdir(os.path.join(repo, t))]
for t in core:
    if t not in core_present:
        emit(t, "skip", "directory missing at this commit")
    seen.add(t)
if core_present:
    emit("core", "pytest_root", " ".join(core_present))
# 3. per-service group (ci.yml "Test services with local conftest/imports")
b = step_block("Test services with local conftest") or ""
flat = b.replace("\\\n", " ")
per = []
m = re.search(r"for s in ([^;]*); do", flat)
if m:
    per += ["services/" + s for s in m.group(1).split()]
per += re.findall(r"\(cd ([^ )$]+) && python -m pytest -q tests\)", flat)
for d in per:
    seen.add(d + "/tests")
    if os.path.isdir(os.path.join(repo, d, "tests")):
        emit(os.path.basename(d), "pytest_cd", d)
    else:
        emit(os.path.basename(d), "skip", "directory missing at this commit")
# 4. suites present in the tree but not named in ci.yml (for example a service merged
#    after this derivation was written): run them per-directory, never silently omit.
for top in ("services", "packages", "defence-shield"):
    base = os.path.join(repo, top)
    if not os.path.isdir(base):
        continue
    for n in sorted(os.listdir(base)):
        if os.path.isdir(os.path.join(base, n, "tests")) and f"{top}/{n}/tests" not in seen:
            emit(n, "pytest_cd", f"{top}/{n}")
# 5. the whole tools suite (both ci.yml shards), then the remaining ci.yml checks
if os.path.isdir(os.path.join(repo, "tools", "tests")):
    emit("tools", "pytest_root", "tools/tests")
else:
    emit("tools", "skip", "directory missing at this commit")
for prefix, name in (("Dead-code gate", "vulture"), ("Deployed-topology lint", "topology_lint"),
                     ("Environment doc anchors", "environment_anchors")):
    b = step_block(prefix)
    if b:
        emit(name, "cmd", b.strip().splitlines()[0])
    else:
        emit(name, "missing", "step not found in ci.yml")
PY
}

PLAN=$(plan) || { echo "gate: could not derive the plan from ci.yml" >&2; exit 2; }
PLAN=${PLAN//$'\r'/}
if [ "$LIST" = 1 ]; then echo "$PLAN"; exit 0; fi
[ -n "$PLAN" ] || { echo "gate: empty plan" >&2; exit 2; }

[ -n "$OUT" ] || OUT="${TMPDIR:-/tmp}/fp-gate-${SHA:0:12}"
mkdir -p "$OUT/logs" || exit 2
SUMMARY="$OUT/summary.txt"
{ echo "HEAD=$SHA"; echo "started=$(date -u +%FT%TZ)"; echo "dirty_files=$DIRTY"; } > "$SUMMARY"
FAILS=0
fail() { FAILS=$((FAILS + 1)); }

if [ "$DIRTY" != 0 ] && [ "$ALLOW_DIRTY" != 1 ]; then
  echo "FAIL tree_clean: $DIRTY uncommitted file(s); the gate proves a commit" >> "$SUMMARY"; fail
fi

PY=$BOOT_PY
if [ "$INSTALL" = 1 ]; then
  [ -n "$VENV" ] || VENV="$OUT/venv"
  rm -rf "$VENV"
  if ! "$BOOT_PY" -m venv "$VENV" > "$OUT/logs/venv.log" 2>&1; then
    echo "FAIL venv: could not create $VENV" >> "$SUMMARY"; echo "RESULT=FAIL" >> "$SUMMARY"; exit 1
  fi
  if [ -x "$VENV/bin/python" ]; then PY="$VENV/bin/python"; PYBIN="$VENV/bin"; else PY="$VENV/Scripts/python"; PYBIN="$VENV/Scripts"; fi
  INSTALL_BLOCK=$("$BOOT_PY" - "$CI_YML" <<'PY'
import re, sys
lines = open(sys.argv[1], encoding="utf-8").read().splitlines()
for i, ln in enumerate(lines):
    if re.match(r"\s*- name: Install platform", ln):
        out, run_ind, on = [], None, False
        for l2 in lines[i + 1:]:
            if re.match(r"\s*- ", l2) and len(l2) - len(l2.lstrip()) <= len(ln) - len(ln.lstrip()):
                break
            if not on:
                on = bool(re.match(r"\s*run: \|", l2)); continue
            if l2.strip() == "":
                out.append(""); continue
            cur = len(l2) - len(l2.lstrip())
            run_ind = cur if run_ind is None else run_ind
            if cur < run_ind: break
            out.append(l2[run_ind:])
        print("\n".join(out)); break
PY
  )
  if [ -z "$INSTALL_BLOCK" ]; then
    echo "FAIL install: no 'Install platform' step in ci.yml" >> "$SUMMARY"; echo "RESULT=FAIL" >> "$SUMMARY"; exit 1
  fi
  printf '%s\n' "$INSTALL_BLOCK" > "$OUT/install.sh"
  s=$(date +%s)
  ( export PATH="$PYBIN:$PATH" VIRTUAL_ENV="$VENV"; bash -e "$OUT/install.sh" ) > "$OUT/logs/install.log" 2>&1; rc=$?
  echo "install rc=$rc secs=$(( $(date +%s) - s )) python=$("$PY" -V 2>&1)" >> "$SUMMARY"
  if [ "$rc" != 0 ]; then echo "RESULT=FAIL" >> "$SUMMARY"; cat "$SUMMARY"; exit 1; fi
else
  echo "install skipped (python on PATH: $("$PY" -V 2>&1))" >> "$SUMMARY"
fi
[ -n "${PYBIN:-}" ] && export PATH="$PYBIN:$PATH"
export CI=true PYTHONDONTWRITEBYTECODE=1 GATE_PY="$PY"

count() { grep -oE "[0-9]+ $2" "$1" | tail -1 | grep -oE '[0-9]+' || echo 0; }
record() { # name rc secs kind logfile
  local n=$1 rc=$2 secs=$3 kind=$4 log=$5 p f e k verdict=PASS
  if [ "$kind" = pytest ]; then
    p=$(count "$log" passed); f=$(count "$log" failed); e=$(count "$log" 'errors?'); k=$(count "$log" skipped)
    { [ "$rc" != 0 ] || [ "$p" = 0 ] || [ "$f" != 0 ] || [ "$e" != 0 ]; } && verdict=FAIL
    echo "$verdict $n rc=$rc passed=$p failed=$f errors=$e skipped=$k secs=$secs" >> "$SUMMARY"
  else
    [ "$rc" != 0 ] && verdict=FAIL
    echo "$verdict $n rc=$rc secs=$secs" >> "$SUMMARY"
  fi
  [ "$verdict" = FAIL ] && fail
  return 0
}
run() { # name kind logfile cmd...
  local n=$1 kind=$2 log=$OUT/logs/$1.log s rc; shift 2
  s=$(date +%s); ( "$@" ) > "$log" 2>&1; rc=$?
  record "$n" "$rc" "$(( $(date +%s) - s ))" "$kind" "$log"
}

RAN=0
while IFS='|' read -r tag name kind arg; do
  [ "$tag" = SUITE ] || continue
  case "$kind" in
    skip)    echo "SKIP $name ($arg)" >> "$SUMMARY" ;;
    missing) echo "FAIL $name ($arg)" >> "$SUMMARY"; fail ;;
    pytest_root) RAN=$((RAN + 1)); run "$name" pytest "$PY" -m pytest -q $arg ;;
    pytest_cd)   RAN=$((RAN + 1)); run "$name" pytest bash -c "cd '$arg' && \"\$GATE_PY\" -m pytest -q tests" ;;
    cmd)         RAN=$((RAN + 1)); c=$arg
                 case "$c" in python\ *|python3\ *) c="\"\$GATE_PY\" ${c#* }" ;; esac
                 run "$name" cmd bash -c "$c" ;;
    *)           echo "FAIL $name (unknown plan kind $kind)" >> "$SUMMARY"; fail ;;
  esac
done <<< "$PLAN"

[ "$RAN" -gt 0 ] || { echo "FAIL plan: no suite ran" >> "$SUMMARY"; fail; }
echo "finished=$(date -u +%FT%TZ)" >> "$SUMMARY"
if [ "$FAILS" = 0 ]; then echo "RESULT=PASS" >> "$SUMMARY"; else echo "RESULT=FAIL ($FAILS)" >> "$SUMMARY"; fi
cat "$SUMMARY"
[ "$FAILS" = 0 ]
