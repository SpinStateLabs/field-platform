#!/usr/bin/env bash
# Pre-merge GX10 gate (owner decision 2026-11-22; docs/runbooks/merge-gate.md).
#
# Pull requests run no GitHub CI. A change merges only after this script has run on
# the exact commit, on the GX10, and its summary.txt ends in RESULT=PASS with the
# matching HEAD= (never on the exit status alone). The suite list is read from
# .github/workflows/ci.yml at the checked-out commit, not copied here, so a suite
# added to ci.yml is run here too. Fail closed: any failed suite or check, a suite
# that collects no passing test, a failed install, a dirty tree, an empty plan, a
# ci.yml step this script reads that is missing or renamed (every one of them: the
# vendored-templates, field-core, tools, services, dead-code, topology and anchors
# steps, and "Install platform" under --install), a check step it cannot run
# faithfully (more than one command line, or working-directory/env/shell keys), a
# planned suite with no line in the summary, a commit or a working tree that is not
# the same at the end as at the start, or an interpreter that is not python 3.12
# makes the exit status non-zero. Every suite runs with stdin from /dev/null, so no
# suite can swallow the plan. Pytest counts are read from the last non-empty line of
# a suite's log only. A stale summary.txt is removed at the start; every exit after
# that leaves summary.txt ending in RESULT=FAIL unless the run passed.
#
# Usage: scripts/ci/gx10_gate.sh [--install [VENV_DIR]] [--out DIR] [--allow-dirty] [--list]
#   --install   create a fresh venv (python 3.12) and run ci.yml's "Install platform"
#               step in it (pinned recipe). Without it, the python on PATH is used.
#               A VENV_DIR that already exists outside the run dir is never deleted:
#               the gate refuses.
#   --out DIR   where the logs and summary.txt go (default: <tmp>/fp-gate-<sha12>,
#               outside the repository). summary.txt: HEAD sha, one line per suite
#               (rc, passed/failed/errors/skipped), final line RESULT=PASS|FAIL.
#   --allow-dirty  do not fail on uncommitted changes at the start (the summary
#               records them); the tree must still be unchanged at the end.
#   --list      print the derived plan and exit 0; runs nothing.
# Env: GATE_REPO (repo root; default: this script's repo), GATE_PYTHON (bootstrap
#      python), GATE_PYTHON_VERSION (required major.minor; default 3.12) and
#      GATE_TEST_MODE (set to 1 only by the test rig of this script). A
#      GATE_PYTHON_VERSION other than 3.12 without GATE_TEST_MODE=1 makes the run
#      RESULT=FAIL; with both set the run may pass, and the summary records
#      python_required= and test_mode=1, so a test-rig PASS is never a merge PASS.
#      BASH_ENV and ENV are unset at the top, so no ambient startup file runs in a
#      suite's or check's shell; run the gate itself with `env -u BASH_ENV -u ENV`
#      because bash reads BASH_ENV before this script's first line.
# Isolation: stdin is /dev/null and the plan's file descriptor (3) is closed for every
# suite, so a suite can read neither. The commit and the tree are compared at the
# start and the end, including ignored files and the content of dirty or untracked
# ones (the --out directory and the venv are excluded). The one thing the gate does to the
# tree itself is the bytecode purge: every ignored *.pyc and *.pyo anywhere in the tree (and an
# ignored symlink named __pycache__) is deleted before the install, before the first snapshot,
# before every suite and before the last snapshot (counts in logs/purge.log and in the
# summary line pyc_purged=). A `python -I` or `-E` child writes bytecode whatever
# PYTHONDONTWRITEBYTECODE says; the purge removes the bytecode that was in the tree before the run or
# that an earlier suite wrote before the next suite starts, and none is left for the end snapshot. A run
# fails at once, running nothing, if git tracks a .pyc/.pyo, a path inside a __pycache__, or a
# path with a control character. A path or a symlink target in a snapshot row is escaped
# (backslash, TAB, newline, CR and the other control characters become \\, \t, \n, \r, \xNN), so a name cannot forge a row. Each suite (and the install) is started
# as the leader of its own process group; whatever is still running in it when it ends is
# killed (logs/leftovers.log, leftovers_killed= in the summary). A process that starts its
# own session escapes that, and a write after the run is outside it: the merge step re-checks
# `git status --porcelain --ignored` and HEAD before merging (docs/runbooks/merge-gate.md).
# On a tree difference the summary names the differing paths, at most the first 50 (paths only, never file
# contents); tree-diff.txt (every path), tree-start.txt and tree-end.txt hold the list and the snapshots:
# paths with the sha256 of each dirty or untracked file and the size and mtime of each ignored file.
# Do not share the out dir.
#
# Threat model. In scope: the committed source of an honest pull request run on a runner that may be dirty
# (stale bytecode, ignored leftovers, an old summary), accidental shadowing (a root module named like a
# standard-library module) and accidental leftovers (a background process a suite forgot). Out of scope:
# deliberately hostile test code. The gate runs the pull request's own code on the host, so it is not a
# security boundary against it: a conftest hook can fake an outcome, a suite can start a daemon in its own
# session or process group (setsid, setpgid) that outlives the reaper below, and under --allow-dirty an
# untracked symlink can be followed. The defence against those is review of the pull request diff (tests,
# conftest, and any code that spawns processes), and, for a merge decision, a run from a fresh clone without
# --allow-dirty followed by scripts/ci/gx10_merge_check.sh. The purge below removes ignored bytecode so that a
# later suite does not load what was left in the tree; it is not a defence against code that writes bytecode
# itself.
# Every python the gate runs for itself (the plan, the snapshots, the purge, the tracked-file check, the
# version probes, the venv creation) is started `python -I` from a scratch directory outside the repository, so
# a module committed at the repository root (subprocess.py, re.py, hashlib.py ...) cannot shadow the standard
# library for the gate. The launcher that starts each suite is `python -I` too (it must keep the repository as
# its working directory, because the suite runs there, and -I keeps that directory off its import path).
set -u
unset BASH_ENV ENV

# absolute PATH: PATH made absolute against the current directory (unchanged when it already is absolute).
absolute() { case $1 in /*|[A-Za-z]:[\\/]*) printf '%s' "$1" ;; *) printf '%s/%s' "$PWD" "$1" ;; esac; }

REPO=${GATE_REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}
REPO=$(absolute "$REPO")
BOOT_PY=${GATE_PYTHON:-$(command -v python3.12 || command -v python3 || command -v python)}
case $BOOT_PY in */*) BOOT_PY=$(absolute "$BOOT_PY") ;; esac
REQ_PY=${GATE_PYTHON_VERSION:-3.12}
TEST_MODE=0; [ "${GATE_TEST_MODE:-}" = 1 ] && TEST_MODE=1
INSTALL=0; VENV=""; OUT=""; ALLOW_DIRTY=0; LIST=0

# First pass: find --out and --list so every later exit can write the summary.
args=("$@"); i=0
while [ "$i" -lt "${#args[@]}" ]; do
  case "${args[$i]}" in
    --out) OUT=${args[$((i + 1))]:-}; i=$((i + 1)) ;;
    --list) LIST=1 ;;
  esac
  i=$((i + 1))
done

[ -z "$OUT" ] || OUT=$(absolute "$OUT")
SHA=$(git -C "$REPO" rev-parse HEAD 2>/dev/null) || SHA=""
SUMMARY=""; FINAL=""
if [ "$LIST" != 1 ]; then
  [ -n "$OUT" ] || OUT="${TMPDIR:-/tmp}/fp-gate-${SHA:0:12}"
  mkdir -p "$OUT/logs" || { echo "gate: cannot create $OUT" >&2; exit 2; }
  FINAL="$OUT/summary.txt"
  SUMMARY="$OUT/summary.partial"
  # A stale PASS must never survive: replace it now, and keep a FAIL there until a run finishes.
  rm -f "$FINAL" "$SUMMARY"
  echo "RESULT=FAIL (run did not finish)" > "$FINAL"
  : > "$SUMMARY"
fi

# abort MESSAGE: record the failure in the summary (when there is one) and exit 2.
abort() {
  echo "gate: $*" >&2
  if [ -n "$SUMMARY" ]; then
    { cat "$SUMMARY" 2>/dev/null; echo "FAIL gate ($*)"; echo "RESULT=FAIL (aborted)"; } > "$FINAL"
    rm -f "$SUMMARY"
  fi
  exit 2
}

while [ $# -gt 0 ]; do
  case "$1" in
    --install) INSTALL=1; if [ $# -gt 1 ] && [ "${2#--}" = "$2" ]; then VENV=$2; shift; fi ;;
    --out) [ $# -gt 1 ] || abort "--out needs a directory"; shift ;;
    --allow-dirty) ALLOW_DIRTY=1 ;;
    --list) ;;
    *) abort "unknown argument: $1" ;;
  esac
  shift
done

if [ "$REQ_PY" != 3.12 ] && [ "$TEST_MODE" != 1 ]; then
  abort "GATE_PYTHON_VERSION=$REQ_PY is not 3.12 and GATE_TEST_MODE=1 is not set; only the gate's own test rig may relax the interpreter"
fi
CI_YML="$REPO/.github/workflows/ci.yml"
[ -f "$CI_YML" ] || abort "$CI_YML not found"
[ -n "$BOOT_PY" ] || abort "no python found"
cd "$REPO" || abort "cannot enter $REPO"
[ -n "$SHA" ] || abort "$REPO is not a git checkout"
# gpy ARGS: the gate's own python. -I (isolated: no current directory, no user site, no PYTHON* variables on
# the import path) and a scratch working directory outside the repository, so nothing committed in the
# repository can shadow a standard-library module for the gate. The repository is always passed as an argument.
NEUTRAL=$(mktemp -d "${TMPDIR:-/tmp}/gate-neutral.XXXXXX") || abort "cannot create a scratch directory"
trap 'rm -rf -- "$NEUTRAL"' EXIT
gpy() { ( cd "$NEUTRAL" && exec "$BOOT_PY" -I "$@" ); }
GOT_PY=$(gpy -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null | tr -d '\r')
[ "$GOT_PY" = "$REQ_PY" ] || abort "python ${GOT_PY:-unknown} found, $REQ_PY required (set GATE_PYTHON to a $REQ_PY interpreter)"
STATUS0=$(git status --porcelain 2>/dev/null | tr -d '\r')
DIRTY=$(printf '%s\n' "$STATUS0" | grep -c . || true)

# gate_py MODE REPO [EXCLUDED_DIR...]: the gate's own work on the tree (standard library only), one place
# for what the three modes share. MODE is one of:
#   snapshot  one line per path git reports as changed, untracked or ignored: status, path, and a
#             signature. Dirty and untracked files are signed by the sha256 of their content (so a rewrite
#             that leaves the status line alone is seen); ignored files by size and mtime (so a large ignored
#             tree is not read). A path or a signature (a symlink target) can hold any byte a file name can,
#             so each is escaped before it goes into the tab-separated row: backslash, TAB, newline, CR and
#             every other control character become \\ \t \n \r \xNN. A name cannot forge a second row or a
#             second field, and the escaping is reversible, so two different names never give one row.
#   purge     delete every ignored compiled-bytecode file and print how many: a row git reports as ignored
#             ("!!") whose path ends in .pyc or .pyo, anywhere in the repository (inside a __pycache__, or a
#             sourceless <dir>/<mod>.pyc beside the sources), regular files and symlinks alike (a symlink is
#             unlinked, never followed), and an ignored symlink named __pycache__ itself (python would read
#             through it). Nothing is deleted unless every directory above it is a real directory
#             inside the repository (no symlink on the way), so nothing outside the repository is touched.
#   tracked   list (escaped, one per line) the tracked paths the gate refuses: any path with a __pycache__
#             component, ending in .pyc or .pyo, or holding a control character; exit 1 if there are any.
# The excluded directories (the --out directory and the venv) are left out of snapshot and purge: the gate
# writes there itself.
gate_py() {
  gpy - "$@" <<'PY'
import hashlib, os, re, stat, subprocess, sys
mode = sys.argv[1]
repo = os.path.realpath(sys.argv[2])
excl = []
for p in sys.argv[3:]:
    if not p:
        continue
    rp = os.path.realpath(p)
    try:
        if rp != repo and os.path.commonpath([rp, repo]) == repo:
            excl.append(os.path.normcase(rp))
    except ValueError:
        pass

def esc(s):
    out = []
    for ch in s:
        o = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif o < 32 or o == 127 or 0x80 <= o <= 0x9F:
            out.append("\\x%02x" % o)
        else:
            out.append(ch)
    return "".join(out)

def git(*args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True).stdout

def status_rows():
    """(xy, path, original path or None, full path) for each row of git status, excluded ones left out."""
    parts = git("status", "--porcelain", "--ignored", "--untracked-files=all", "-z").split(b"\0")
    i = 0
    while i < len(parts):
        e = parts[i]
        i += 1
        if len(e) < 4:
            continue
        xy, path = e[:2].decode("ascii", "replace"), e[3:].decode("utf-8", "surrogateescape")
        orig = None
        if "R" in xy or "C" in xy:   # -z: the original path follows as its own entry
            orig = parts[i].decode("utf-8", "surrogateescape")
            i += 1
        full = os.path.normcase(os.path.abspath(os.path.join(repo, path)))
        if any(full == x or full.startswith(x + os.sep) for x in excl):
            continue
        yield xy, path, orig, full

def out(lines):
    sys.stdout.buffer.write(("".join(l + "\n" for l in lines)).encode("utf-8", "surrogateescape"))

if mode == "snapshot":
    rows = []
    for xy, path, orig, full in status_rows():
        try:
            if os.path.islink(full):
                sig = "link:" + os.readlink(full)
            elif os.path.isfile(full):
                if xy == "!!":
                    st = os.stat(full)
                    sig = "stat:%d:%d" % (st.st_size, st.st_mtime_ns)
                else:
                    h = hashlib.sha256()
                    with open(full, "rb") as fh:
                        for blk in iter(lambda: fh.read(1 << 20), b""):
                            h.update(blk)
                    sig = "sha256:" + h.hexdigest()
            elif os.path.isdir(full):
                sig = "dir"
            else:
                sig = "absent"
        except OSError as err:
            sig = "unreadable:" + type(err).__name__
        shown = esc(path) + ("" if orig is None else " <- " + esc(orig))
        rows.append("%s\t%s\t%s" % (xy, shown, esc(sig)))
    out(sorted(rows))
elif mode == "purge":
    PYC = re.compile(r"(?s).*\.py[co]")
    CACHE = re.compile(r"(?s)(?:.*/)?__pycache__")
    n = 0
    for xy, path, orig, full in status_rows():
        if xy != "!!" or not (PYC.fullmatch(path) or (CACHE.fullmatch(path) and os.path.islink(full))):
            continue
        cur, ok = repo, True
        d = os.path.dirname(path)
        for part in (d.split("/") if d else []):
            cur = os.path.join(cur, part)
            if os.path.islink(cur) or not os.path.isdir(cur):
                ok = False
                break
        if not ok:
            continue
        try:
            st = os.lstat(full)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
            os.unlink(full)
            n += 1
    out([str(n)])
elif mode == "tracked":
    bad = []
    for raw in git("ls-files", "-z").split(b"\0"):
        if not raw:
            continue
        path = raw.decode("utf-8", "surrogateescape")
        if "__pycache__" in path.split("/") or path.endswith((".pyc", ".pyo")) or re.search(r"[\x00-\x1f\x7f]", path):
            bad.append(esc(path))
    out(sorted(bad))
    sys.exit(1 if bad else 0)
else:
    sys.exit("gate_py: unknown mode " + mode)
PY
}

tree_snapshot() { gate_py snapshot "$REPO" "$OUT" "${VENV:-}"; }

# purge_pyc WHEN: delete the ignored bytecode in the tree (gate_py purge), add the count to PURGED and
# log it in logs/purge.log. The gate runs this before the install, before the first snapshot, before every
# suite and before the last snapshot, so python never loads a pyc that was in the tree before the gate
# started or that an earlier suite wrote, and no pyc is left to differ between the two snapshots. A purge
# that fails fails the run.
PURGED=0
purge_pyc() {
  local n
  n=$(gate_py purge "$REPO" "$OUT" "${VENV:-}" 2>> "$OUT/logs/purge.err") || stop "purge: could not remove the ignored bytecode before $1 (see logs/purge.err)"
  n=${n//$'\r'/}
  case "$n" in ''|*[!0-9]*) stop "purge: unreadable count before $1" ;; esac
  PURGED=$((PURGED + n)); echo "purge before $1: $n" >> "$OUT/logs/purge.log"
}

# The gate starts the install and every suite as the leader of its own process group (and session), so
# that what it leaves running can be killed when it ends. LAUNCHER sets that up and execs the command: the
# process keeps its pid, which is the group id, and the gate knows it as $!. Where python has no setsid
# (native Windows) the command runs as it is and nothing is reaped.
LAUNCH='import os, sys
try:
    os.setsid()
except OSError:
    pass
os.execvp(sys.argv[1], sys.argv[1:])'
HAVE_SETSID=0; LAUNCHER=()
if gpy -c 'import os, sys; sys.exit(0 if hasattr(os, "setsid") else 1)' 2>/dev/null; then
  HAVE_SETSID=1; LAUNCHER=("$BOOT_PY" -I -c "$LAUNCH")
fi
LEFT=0
# reap NAME PGID: after NAME has ended, kill what is still alive in its process group (only processes the
# gate started, found by the group id of the child the gate itself launched, never by name or pattern).
reap() {
  [ "$HAVE_SETSID" = 1 ] || return 0
  case "$2" in ''|*[!0-9]*|0|1) return 0 ;; esac
  if kill -0 -- "-$2" 2>/dev/null; then
    kill -KILL -- "-$2" 2>/dev/null
    LEFT=$((LEFT + 1)); echo "$1: processes left running after it ended (process group $2) were killed" >> "$OUT/logs/leftovers.log"
  fi
  return 0
}

# Derive the plan from ci.yml (standard library only). Lines: SUITE|name|kind|dir-or-args
plan() {
  gpy - "$CI_YML" "$REPO" <<'PY'
import os, re, sys
ci, repo = sys.argv[1], sys.argv[2]
lines = open(ci, encoding="utf-8").read().splitlines()

def step_info(prefix):
    """(run-block text, step-level keys) of the first step whose name starts with prefix, or None."""
    for i, ln in enumerate(lines):
        m = re.match(r"(\s*)- name: (.*)", ln)
        if not (m and m.group(2).startswith(prefix)):
            continue
        ind = len(m.group(1))
        out, in_run, run_ind, keys, inline = [], False, None, set(), None
        for ln2 in lines[i + 1:]:
            if re.match(r"\s*- ", ln2) and len(ln2) - len(ln2.lstrip()) <= ind:
                break
            if not in_run:
                mk = re.match(r"\s*([A-Za-z][\w-]*):", ln2)
                if mk and len(ln2) - len(ln2.lstrip()) == ind + 2:
                    keys.add(mk.group(1))
                mi = re.match(r"\s*run: (?![|>])(\S.*)", ln2)
                if mi and inline is None:
                    inline = mi.group(1)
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
                in_run = False
                mk = re.match(r"\s*([A-Za-z][\w-]*):", ln2)
                if mk and cur == ind + 2:
                    keys.add(mk.group(1))
                continue
            out.append(ln2[run_ind:])
        return (inline if inline is not None else "\n".join(out)), keys
    return None

def step_block(prefix):
    r = step_info(prefix)
    return None if r is None else r[0]

def emit(name, kind, arg):
    print(f"SUITE|{name}|{kind}|{arg}")

def cmd_step(prefix, name):
    """A one-command check step: run it as written, or fail closed when it cannot be run faithfully."""
    r = step_info(prefix)
    if r is None or not r[0].strip():
        emit(name, "missing", "step not found in ci.yml")
        return
    run, keys = r
    cmds = [l for l in run.splitlines() if l.strip() and not l.strip().startswith("#")]
    odd = sorted(keys & {"working-directory", "env", "shell"})
    if len(cmds) != 1:
        emit(name, "missing", f"step has {len(cmds)} command lines; the gate runs exactly one")
    elif odd:
        emit(name, "missing", "step sets " + "/".join(odd) + ", which the gate does not honour")
    else:
        emit(name, "cmd", cmds[0].strip())

seen = set()
# 1. field-sync check
cmd_step("Vendored field-agent templates", "verify_sync")
# 2. root-run group (ci.yml "Test field-core + non-conftest services"), run as bare pytest like ci.yml
b = step_block("Test field-core + non-conftest")
core = [t for t in (b or "").split() if t.endswith("/tests")]
if b is None:
    emit("core", "missing", "step 'Test field-core + non-conftest' not found in ci.yml")
elif not core:
    emit("core", "missing", "step 'Test field-core + non-conftest' names no tests directory")
else:
    core_present = [t for t in core if os.path.isdir(os.path.join(repo, t))]
    for t in core:
        if t not in core_present:
            emit(t, "skip", "directory missing at this commit")
        seen.add(t)
    if core_present:
        emit("core", "pytest_bare", " ".join(core_present))
    else:
        emit("core", "missing", "none of the step's tests directories exist")
# 3. per-service group (ci.yml "Test services with local conftest/imports")
b = step_block("Test services with local conftest")
flat = (b or "").replace("\\\n", " ")
per = []
m = re.search(r"for s in ([^;]*); do", flat)
if m:
    per += ["services/" + s for s in m.group(1).split()]
per += re.findall(r"\(cd ([^ )$]+) && python -m pytest -q tests\)", flat)
if b is None:
    emit("services", "missing", "step 'Test services with local conftest' not found in ci.yml")
elif not per:
    emit("services", "missing", "step 'Test services with local conftest' names no suite")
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
# 5. the tools suite exactly as ci.yml shards it: shard 1 = the literal list, shard 2 = every other
#    tools/tests/test_*.py (computed here the way ci.yml computes it), each as bare pytest.
b = step_block("Test tools")
heavy = re.search(r'^HEAVY="([^"]*)"', b or "", re.M)
one = re.search(r"^\s*1\) pytest -q ([^;]*?)\s*;;", b or "", re.M)
if b is None or not heavy or not one:
    emit("tools", "missing", "step 'Test tools' not found in ci.yml, or its HEAVY list / shard 1 line is unreadable")
elif heavy.group(1).split() != one.group(1).split():
    emit("tools", "missing", "step 'Test tools': HEAVY differs from the shard 1 list")
else:
    h = heavy.group(1).split()
    tdir = os.path.join(repo, "tools", "tests")
    allf = sorted("tools/tests/" + f for f in os.listdir(tdir) if re.fullmatch(r"test_.*\.py", f)) if os.path.isdir(tdir) else []
    rest = [f for f in allf if f not in h]
    gone = [f for f in h if not os.path.isfile(os.path.join(repo, f))]
    if gone:
        emit("tools1", "missing", "shard 1 file missing: " + " ".join(gone))
    else:
        emit("tools1", "pytest_bare", " ".join(h))
    if rest:
        emit("tools2", "pytest_bare", " ".join(rest))
    else:
        emit("tools2", "missing", "shard 2 is empty: every tools test module is in HEAVY")
# 6. the remaining ci.yml checks
for prefix, name in (("Dead-code gate", "vulture"), ("Deployed-topology lint", "topology_lint"),
                     ("Environment doc anchors", "environment_anchors")):
    cmd_step(prefix, name)
PY
}

PLAN=$(plan) || abort "could not derive the plan from ci.yml"
PLAN=${PLAN//$'\r'/}
if [ "$LIST" = 1 ]; then echo "$PLAN"; exit 0; fi
[ -n "$PLAN" ] || abort "empty plan"
EXPECT_NAMES=$(printf '%s\n' "$PLAN" | awk -F'|' '$1 == "SUITE" { print $2 }')

{ echo "HEAD=$SHA"; echo "started=$(date -u +%FT%TZ)"; echo "dirty_files=$DIRTY"; echo "python_required=$REQ_PY"; echo "test_mode=$TEST_MODE"; } >> "$SUMMARY"
FAILS=0
fail() { FAILS=$((FAILS + 1)); }

if [ "$DIRTY" != 0 ] && [ "$ALLOW_DIRTY" != 1 ]; then
  echo "FAIL tree_clean: $DIRTY uncommitted file(s); the gate proves a commit" >> "$SUMMARY"; fail
fi

# finish: write the result, publish summary.txt, and exit with the matching status.
finish() {
  if [ "$FAILS" = 0 ]; then echo "RESULT=PASS" >> "$SUMMARY"; else echo "RESULT=FAIL ($FAILS)" >> "$SUMMARY"; fi
  mv -f "$SUMMARY" "$FINAL"
  cat "$FINAL"
  [ "$FAILS" = 0 ]
  exit $?
}
stop() { echo "FAIL $1" >> "$SUMMARY"; fail; finish; }

# A tracked bytecode file (or a __pycache__ path) would be loaded by python and cannot be purged, and a
# tracked path with a control character cannot be listed safely: the run stops before it executes anything.
# The paths are listed escaped (gate_py), so a name cannot write a line of its own into the summary.
BADTRACKED=$(gate_py tracked "$REPO" 2> "$OUT/logs/tracked.log"); rc=$?
BADTRACKED=${BADTRACKED//$'\r'/}
if [ "$rc" != 0 ]; then
  if [ -n "$BADTRACKED" ]; then
    echo "FAIL tracked_files: $(printf '%s\n' "$BADTRACKED" | grep -c .) tracked path(s) are bytecode (.pyc, .pyo), lie in a __pycache__ or hold a control character; nothing was run" >> "$SUMMARY"
    printf '%s\n' "$BADTRACKED" | head -50 | sed 's/^/  tracked: /' >> "$SUMMARY"
    fail; finish
  fi
  stop "tracked_files: could not list the tracked files (see logs/tracked.log)"
fi
purge_pyc "the install"

PY=$BOOT_PY
if [ "$INSTALL" = 1 ]; then
  [ -n "$VENV" ] || VENV="$OUT/venv"
  VENV=$(absolute "$VENV")
  if [ -e "$VENV" ]; then
    if gpy -c 'import os, sys; v, o = [os.path.normcase(os.path.realpath(p)) for p in sys.argv[1:3]]; sys.exit(0 if v != o and os.path.commonpath([v, o]) == o else 1)' "$VENV" "$OUT" 2>/dev/null; then
      rm -rf -- "$VENV"
    else
      stop "venv: refusing to delete $VENV, which exists outside the run dir $OUT; remove it yourself or choose another path"
    fi
  fi
  gpy -m venv "$VENV" > "$OUT/logs/venv.log" 2>&1 || stop "venv: could not create $VENV"
  if [ -x "$VENV/bin/python" ]; then PY="$VENV/bin/python"; PYBIN="$VENV/bin"; else PY="$VENV/Scripts/python"; PYBIN="$VENV/Scripts"; fi
  INSTALL_BLOCK=$(gpy - "$CI_YML" <<'PY'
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
  [ -n "$INSTALL_BLOCK" ] || stop "install: no 'Install platform' step in ci.yml"
  printf '%s\n' "$INSTALL_BLOCK" > "$OUT/install.sh"
  s=$(date +%s)
  ( export PATH="$PYBIN:$PATH" VIRTUAL_ENV="$VENV"; exec ${LAUNCHER[@]+"${LAUNCHER[@]}"} bash -e "$OUT/install.sh" ) > "$OUT/logs/install.log" 2>&1 < /dev/null &
  gp=$!; wait "$gp"; rc=$?
  reap install "$gp"
  echo "install rc=$rc secs=$(( $(date +%s) - s )) python=$("$PY" -V 2>&1)" >> "$SUMMARY"
  if [ "$rc" != 0 ]; then fail; finish; fi
else
  echo "install skipped (python on PATH: $("$PY" -V 2>&1))" >> "$SUMMARY"
fi
[ -n "${PYBIN:-}" ] && export PATH="$PYBIN:$PATH"
# Taken after the install (an editable install writes ignored egg-info into the tree) and
# before the first suite. A snapshot that cannot be taken fails the run: no guessing.
purge_pyc "the first snapshot"
SNAP0=$(tree_snapshot 2> "$OUT/logs/snapshot0.log") || stop "tree_snapshot: could not snapshot the tree at the start (see logs/snapshot0.log)"
# No pytest cache: a suite must not leave files in the tree, and the end-of-run tree check relies on it.
export CI=true PYTHONDONTWRITEBYTECODE=1 GATE_PY="$PY" PYTEST_ADDOPTS="-p no:cacheprovider"

# Bare `pytest` as ci.yml runs it: same interpreter as `python -m pytest`, but without the
# current directory on sys.path (which `-m` adds and changes what imports resolve).
BARE_PYTEST='import sys; sys.path[:] = [p for p in sys.path if p not in ("", ".")]; from pytest import console_main; sys.exit(console_main())'

# Counts come from the last non-empty line of the log only (the pytest summary line), never from
# the body: a warning or a print that says "7 passed" must not count.
LAST=""
count() { printf '%s\n' "$LAST" | grep -oE "[0-9]+ $1" | tail -1 | grep -oE '[0-9]+' || echo 0; }
record() { # name rc secs kind logfile
  local n=$1 rc=$2 secs=$3 kind=$4 log=$5 p f e k verdict=PASS
  if [ "$kind" = pytest ]; then
    LAST=$(tr -d '\r' < "$log" | awk 'NF { l = $0 } END { print l }')
    p=$(count passed); f=$(count failed); e=$(count 'errors?'); k=$(count skipped)
    { [ "$rc" != 0 ] || [ "$p" = 0 ] || [ "$f" != 0 ] || [ "$e" != 0 ]; } && verdict=FAIL
    echo "$verdict $n rc=$rc passed=$p failed=$f errors=$e skipped=$k secs=$secs" >> "$SUMMARY"
  else
    [ "$rc" != 0 ] && verdict=FAIL
    echo "$verdict $n rc=$rc secs=$secs" >> "$SUMMARY"
  fi
  [ "$verdict" = FAIL ] && fail
  return 0
}
run() { # name kind cmd...   (stdin is /dev/null and fd 3, the plan, is closed: a suite cannot read the plan)
  local n=$1 kind=$2 log=$OUT/logs/$1.log s rc gp; shift 2
  purge_pyc "suite $n"
  s=$(date +%s)
  ( exec ${LAUNCHER[@]+"${LAUNCHER[@]}"} "$@" ) > "$log" 2>&1 < /dev/null 3<&- &
  gp=$!; wait "$gp"; rc=$?
  reap "$n" "$gp"
  record "$n" "$rc" "$(( $(date +%s) - s ))" "$kind" "$log"
}

RAN=0
while IFS='|' read -r tag name kind arg <&3; do
  [ "$tag" = SUITE ] || continue
  case "$kind" in
    skip)    echo "SKIP $name ($arg)" >> "$SUMMARY" ;;
    missing) echo "FAIL $name ($arg)" >> "$SUMMARY"; fail ;;
    pytest_bare) RAN=$((RAN + 1)); run "$name" pytest "$PY" -c "$BARE_PYTEST" -q $arg ;;
    pytest_cd)   RAN=$((RAN + 1)); run "$name" pytest bash -c "cd '$arg' && \"\$GATE_PY\" -m pytest -q tests" ;;
    cmd)         RAN=$((RAN + 1)); c=$arg
                 case "$c" in python\ *|python3\ *) c="\"\$GATE_PY\" ${c#* }" ;; esac
                 run "$name" cmd bash -e -c "$c" ;;
    *)           echo "FAIL $name (unknown plan kind $kind)" >> "$SUMMARY"; fail ;;
  esac
done 3<<< "$PLAN"

[ "$RAN" -gt 0 ] || { echo "FAIL plan: no suite ran" >> "$SUMMARY"; fail; }

# Every planned suite must have a line in the summary: a loop that stopped early cannot pass.
NEXPECT=0; NFOUND=0
while IFS= read -r n; do
  [ -n "$n" ] || continue
  NEXPECT=$((NEXPECT + 1))
  if grep -qF -e "PASS $n " -e "FAIL $n " -e "SKIP $n " "$SUMMARY"; then NFOUND=$((NFOUND + 1)); else
    echo "FAIL $n (planned suite has no line in the summary)" >> "$SUMMARY"; fail
  fi
done <<< "$EXPECT_NAMES"
echo "suites_planned=$NEXPECT suites_in_summary=$NFOUND" >> "$SUMMARY"

# tree_changed MESSAGE BEFORE AFTER: fail the run, keep both snapshots in the out dir and list the
# differing paths (paths only; the snapshots hold hashes and stats, never contents) in tree-diff.txt and, the first 50, in the summary.
tree_changed() {
  local msg=$1 before=$2 after=$3 paths n
  printf '%s\n' "$before" > "$OUT/tree-start.txt"; printf '%s\n' "$after" > "$OUT/tree-end.txt"
  paths=$(diff <(printf '%s\n' "$before") <(printf '%s\n' "$after") | sed -n 's/^[<>] //p' \
    | awk -F'\t' 'NF >= 3 { print $2; next } { print substr($0, 4) }' | sort -u)
  printf '%s\n' "$paths" > "$OUT/tree-diff.txt"
  n=$(printf '%s\n' "$paths" | grep -c . || true)
  echo "FAIL tree_changed: $msg; $n path(s) differ (all in $OUT/tree-diff.txt; snapshots in tree-start.txt and tree-end.txt)" >> "$SUMMARY"
  printf '%s\n' "$paths" | grep . | head -50 | sed 's/^/  differs: /' >> "$SUMMARY"
  [ "$n" -le 50 ] || echo "  differs: ... and $((n - 50)) more" >> "$SUMMARY"
  fail
}

# The commit and the tree must be what they were at the start.
SHA1=$(git rev-parse HEAD 2>/dev/null) || SHA1=""
STATUS1=$(git status --porcelain 2>/dev/null | tr -d '\r')
if [ "$SHA1" != "$SHA" ]; then echo "FAIL head_moved: HEAD was $SHA at the start and is ${SHA1:-unreadable} at the end" >> "$SUMMARY"; fail; fi
if [ "$STATUS1" != "$STATUS0" ]; then tree_changed "git status --porcelain differs between the start and the end of the run" "$STATUS0" "$STATUS1"; fi
# Bytecode left by the last suite goes before the last snapshot, as it went before every suite.
purge_pyc "the final snapshot"
if SNAP1=$(tree_snapshot 2> "$OUT/logs/snapshot1.log"); then
  if [ "$SNAP1" != "$SNAP0" ]; then
    tree_changed "git status --porcelain --ignored, or the content of a dirty, untracked or ignored file, differs between the start and the end of the run" "$SNAP0" "$SNAP1"
  fi
else
  echo "FAIL tree_changed: could not snapshot the tree at the end (see logs/snapshot1.log)" >> "$SUMMARY"; fail
fi

echo "pyc_purged=$PURGED leftovers_killed=$LEFT" >> "$SUMMARY"
echo "finished=$(date -u +%FT%TZ)" >> "$SUMMARY"
finish
