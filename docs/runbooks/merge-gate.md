# Merge gate: the GX10 full run

Owner decision 2026-11-22: pull requests run no GitHub CI. A pull request merges only after the full test run on
the GX10 passes on the exact head commit. `.github/workflows/ci.yml` runs on every push to `main` (the
after-merge confirmation) and by hand on any branch (`gh workflow run ci.yml --ref <branch>`); it is not the gate.

## Threat model

What the gate is for, stated plainly so nobody reads more into a `RESULT=PASS` than it says.

- **In scope:** the committed source of an honest pull request, run on a runner that may be dirty (stale or planted
  bytecode, ignored leftovers, an old `summary.txt`); accidental shadowing (a module committed at the repository
  root named like a standard-library module, such as `subprocess.py`, `re.py` or `hashlib.py`); accidental
  leftovers (a background process a suite forgot to stop).
- **Out of scope: deliberately hostile test code.** The gate runs the pull request's own code on the same host, so
  it is not a security boundary against that code. A `conftest.py` hook can fake any outcome; a suite can start a
  daemon in its own session or process group (`setsid`, `setpgid`) that outlives the reaper and writes after the
  run; under `--allow-dirty` an untracked symlink (for example a `__pycache__` link) is followed. Nothing in this
  gate contains that (no cgroups or namespaces).
- **The defence against hostile test code is review**, before the gate result is trusted: read the pull request
  diff for tests, `conftest.py`, plugins and any code that spawns processes or touches the file system outside
  `tmp_path`. For a merge decision, always run from a fresh clone without `--allow-dirty`, then run
  `scripts/ci/gx10_merge_check.sh` (below).

## Run it

On the GX10, in a fresh clone of the commit to be merged (no uncommitted files; never `--allow-dirty` for a merge
decision), with a fresh `--out` directory outside the clone, and with the shell start-up variables removed:

```
env -u BASH_ENV -u ENV scripts/ci/gx10_gate.sh --install --out <new empty directory>
```

`BASH_ENV` and `ENV` name files that a non-interactive shell runs before its first command. Bash reads
`BASH_ENV` before the script's first line, so the gate cannot protect itself from a value already in its
environment: a file that ends with `exit 0` ends the run before any suite ran, with exit status 0 and no
`summary.txt` of this run (an old one in a reused `--out` directory would still be there). The gate unsets both
variables at its top, so the shells it starts for suites and checks do not run such a file; `env -u` covers the
gate's own shell. A fresh `--out` and the rule under "Result" below catch the rest.

- `--install` builds a fresh venv with `python3.12` and runs the "Install platform" step of `ci.yml` in it
  (pinned pip, `integration/constraints.txt`, `integration/ci-constraints.txt`, build constraints). Without it the
  python on `PATH` is used and must already hold that install.
- `--out DIR` sets where logs and the summary go (default: a `fp-gate-<sha12>` folder under the temp directory,
  outside the repository).
- `--list` prints the derived plan and runs nothing. `--allow-dirty` lets a dirty tree run (the summary records
  it); do not use it for a merge decision.

## What it runs

The plan is read from `ci.yml` at the checked-out commit, not copied into the script, so a suite added to
`ci.yml` is run here too:

1. the vendored field-agent templates check (`verify_sync.sh`);
2. the root-run group of the "Test field-core + non-conftest services" step, as one pytest run;
3. every service and package in the "Test services with local conftest/imports" step, each from its own
   directory with `python -m pytest -q tests`;
4. any other `services/*/tests`, `packages/*/tests` or `defence-shield/*/tests` present in the tree but not named in
   `ci.yml`, so a newly merged service is never left out;
5. the `tools/tests` suite as `ci.yml` shards it: shard 1 is the literal `HEAVY` list, shard 2 is every other
   `tools/tests/test_*.py` (computed the way `ci.yml` computes it). The root-run group and both tools shards run as
   bare `pytest`, as in `ci.yml` (no current directory on `sys.path`); the per-service suites run as
   `python -m pytest`;
6. the dead-code gate, the deployed-topology lint and the environment-anchors check, each run whole under
   `bash -e`. A check step with more than one command line, or with `working-directory`, `env` or `shell`, is
   reported `FAIL`: the gate does not run part of a step.

Every suite runs with stdin from `/dev/null` and with the plan's file descriptor (3) closed, so a suite can neither
swallow nor read the rest of the plan. The gate also checks that every planned suite has a line in the summary
(`suites_planned=` equals `suites_in_summary=`), reads pytest counts from the last non-empty line of each suite's
log only, and requires python 3.12. `GATE_PYTHON_VERSION` set to anything but 3.12 makes the run
`RESULT=FAIL` unless `GATE_TEST_MODE=1` is also set; that variable is for the gate's own test rig. The summary
records `python_required=` and `test_mode=`; a summary with `test_mode=1` or a `python_required=` other than
`3.12` is never a merge result.

Suites in `ci.yml` whose directory does not exist at the checked-out commit are skipped and listed as `SKIP` in
the summary. The compose, Fly-image and upgrade smoke jobs (Docker) are not part of this gate.

## Result

`summary.txt` in the output folder starts with `HEAD=<sha>` and lists one line per suite:
`PASS|FAIL|SKIP <name> rc=<n> passed=<n> failed=<n> errors=<n> skipped=<n> secs=<n>`. Its last line is
`RESULT=PASS` or `RESULT=FAIL (<count>)`. Per-suite logs are in `logs/`.

**Merge only on the summary, never on the exit status.** Read `summary.txt` of this run's `--out` directory and
merge only when all of these hold: the last line is exactly `RESULT=PASS`; the `HEAD=` line equals the commit to
be merged (`git rev-parse` of the pull request head); `test_mode=0`; `python_required=3.12` (the "Merge-step
check" below does this, and more, in one command). An exit status of 0
alone proves nothing: a shell start-up file (`BASH_ENV`, `ENV`), a wrapper, or a pipeline can return 0 for a
run that did not finish, and a `summary.txt` left by an earlier run can say PASS. No `summary.txt`, or one from
another `HEAD`, is not a pass.

The gate fails closed: a non-zero exit from any suite or check, a pytest suite with no passing test or any failed
or errored test, a failed venv or install, an empty plan, a missing or renamed `ci.yml` step, or uncommitted files
all fail it. The commit and the working tree are checked at the start and again at the end of the run: if `HEAD` or
`git status --porcelain` differs, the run fails (`head_moved`, `tree_changed`). The tree check also covers ignored
files (`git status --porcelain --ignored`; the `--out` directory and the venv are left out) and the content of
dirty and untracked files (sha256), so `--allow-dirty` cannot hide a rewrite; for an ignored file it compares
size and modification time, not content. The tree snapshot is taken after the install and before the first suite
(an editable install writes ignored `*.egg-info` into the tree). When the tree differs, `summary.txt` lists the
differing paths, at most the first 50 (the rest are counted), and `tree-diff.txt` lists all of them. Output
contents: `summary.txt` and `tree-diff.txt` hold paths only; `tree-start.txt` and `tree-end.txt` hold the sha256 of
each dirty or untracked file and the size and mtime of each ignored file; no file content is stored. Do not share
the out directory. A stale `summary.txt` is removed
at the start, and any exit before the run finishes leaves `RESULT=FAIL`. Record `HEAD` and `RESULT` from the
summary in the pull request before merging. A merge of a different commit than the `HEAD` recorded is not covered
by the run.

### Bytecode, names and leftover processes

- **Bytecode is purged, not audited.** A test that starts `python -I` or `-E` writes `__pycache__/*.pyc` whatever
  `PYTHONDONTWRITEBYTECODE` says, and python loads a pyc whose header matches its source without reading the
  source; a sourceless `<dir>/<mod>.pyc` beside the sources is imported as a module. So the gate deletes every
  ignored `*.pyc` and `*.pyo` anywhere in the repository (inside a `__pycache__` or not; regular files and
  symlinks alike, never followed; an ignored symlink named `__pycache__` is unlinked too; nothing outside the
  repository, and nothing below a symlinked directory, is touched) before the install, before the first
  snapshot, before every suite and before the last snapshot. Bytecode that was in the tree before the run, or
  that an earlier suite wrote, is therefore gone before the next suite starts, and none is left to differ
  between the two snapshots. The purge does not stop a suite from writing and loading bytecode of its own
  within that suite (hostile code, see "Threat model"); it removes what an honest run leaves behind. The counts
  are in `logs/purge.log` and in the summary line `pyc_purged=`. The purge is the only thing the gate does to the
  tree; every other ignored file is compared as before. Bytecode that is not ignored (untracked, not in
  `.gitignore`) is not purged: it shows as a dirty tree, which fails the run without `--allow-dirty`.
- **The gate's own python cannot be shadowed.** Every python the gate runs for itself (plan, snapshots, purge,
  tracked-file check, version probes, venv creation, install-step extraction) is started `python -I` with a scratch
  directory outside the repository as its working directory, and gets the repository as an argument. A module
  committed at the repository root with the name of a standard-library module cannot replace the gate's
  `subprocess`, `re` or `hashlib`. The suites themselves still run in the repository, as in `ci.yml`.
- **Tracked bytecode fails the run before anything runs.** If `git ls-files` lists a `.pyc` or `.pyo`, a path
  with a `__pycache__` component, or a path holding a control character, the summary says
  `FAIL tracked_files:` with the paths (escaped) and no suite is run.
- **A name cannot forge a row.** In `tree-start.txt` and `tree-end.txt` a path or a symlink target is escaped
  (backslash, TAB, newline, CR and other control characters become `\`, `\t`, `\n`, `\r`, `\xNN`), so a file
  name or link target holding TAB or newline cannot add a row or a field. Paths in `summary.txt` and
  `tree-diff.txt` are escaped the same way.
- **Leftover processes are killed.** The install and each suite start as the leader of their own process group;
  when it ends, anything still running in that group is killed (`logs/leftovers.log`, and `leftovers_killed=` in
  the summary). The gate kills only the group it started, found by the pid of the child it launched, never by
  name. A process that starts its own session or process group (`setsid`, `setpgid`) escapes it and may write
  after the run has ended; that is out of scope (see "Threat model"), and the merge-step check below is how a
  late write is noticed. On native Windows python has no `setsid`, so no process group is made and nothing is
  killed; the GX10 is Linux.

### Merge-step check

Before merging, run this against the finished run, with the full sha of the commit to be merged:

```
scripts/ci/gx10_merge_check.sh <out dir> <full 40-character head sha> [<clone dir>]
```

`<clone dir>` defaults to `<out dir>/../repo`. The script exits 0 and prints `MERGE_CHECK=PASS` only when
`summary.txt` ends in exactly `RESULT=PASS` (one `RESULT=` line, no line starting `FAIL`), has one `HEAD=` line
equal to the sha, `test_mode=0`, `python_required=3.12` and `dirty_files=0`, and the clone's `HEAD` is still the
sha and `git status --porcelain --ignored --untracked-files=all` there prints nothing (the run left no file, and
nothing was written after it ended). Otherwise it lists every failed check, prints `MERGE_CHECK=FAIL (<n>)` and exits
1 (2 for a usage error). It reads files and runs read-only git commands. It does not replace the review of the
pull request diff.

`--install VENV_DIR` deletes `VENV_DIR` first only when it lies inside the run dir (`--out`); a path that exists
elsewhere is refused, never removed.

## Limits

- Tests here prove the code on one machine and one Python version (3.12); the after-merge `ci.yml` run covers
  3.11, 3.13 and 3.14.
- The gate reads the stage names in `ci.yml` ("Vendored field-agent templates", "Test field-core +
  non-conftest", "Test tools", "Test services with local conftest", "Install platform" under `--install`, and the
  three check steps). If any one is renamed or its content cannot be read, the gate reports `FAIL` for it and
  fails; update `scripts/ci/gx10_gate.sh` and `tools/tests/test_gx10_gate.py` with the rename.
- A suite that `ci.yml` names but whose directory is absent at the commit is listed `SKIP`, not `FAIL`
  (follow-up: decide whether that should fail).
- **A suite can falsify its own outcome.** A `conftest.py` hook, a plugin or the test itself can make pytest
  report `passed` for a test that did not hold; tree equality, the purge and the process kill cannot catch that.
  The defence is review of the test and `conftest` changes in the pull request diff, before the gate result is
  trusted. The gate proves that the committed suites, run in a tree the gate did not change, report success; it
  does not prove that the suites test what they claim.
- This document records no host, user or estate value on purpose (the repository is public).
