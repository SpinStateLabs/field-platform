# Merge gate: the GX10 full run

Owner decision 2026-11-22: pull requests run no GitHub CI. A pull request merges only after the full test run on
the GX10 passes on the exact head commit. `.github/workflows/ci.yml` runs on every push to `main` (the
after-merge confirmation) and by hand on any branch (`gh workflow run ci.yml --ref <branch>`); it is not the gate.

## Run it

On the GX10, in a clean checkout of the commit to be merged (no uncommitted files), with a fresh `--out`
directory, and with the shell start-up variables removed:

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
be merged (`git rev-parse` of the pull request head); `test_mode=0`; `python_required=3.12`. An exit status of 0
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
(an editable install writes ignored `*.egg-info` into the tree). One narrow exception: an ignored
`<dir>/__pycache__/<mod>.<tag>.pyc` (only a path git reports as ignored, `!!`, at any depth) is not compared, because a
test that starts `python -I` or `-E` writes bytecode whatever `PYTHONDONTWRITEBYTECODE` says. Python would load such
a file, so each one that is new or changed during the run is audited: it must be a regular file (not a symlink, not
in a symlinked `__pycache__`), its source `<dir>/<mod>.py` must exist, and its PEP 552 header must be timestamp-based
(flags 0) with the source's mtime and size. A hash-based (unchecked or checked) pyc, a stale or crafted timestamp, a
pyc with no source, or a symlink fails the run as `tree_changed` and names the path (also in `tree-bytecode.txt`).
Not detected: a crafted pyc whose header matches its source. When the tree differs, `summary.txt` lists the
differing paths, at most the first 50 (the rest are counted), and `tree-diff.txt` lists all of them. Output
contents: `summary.txt` and `tree-diff.txt` hold paths only; `tree-start.txt` and `tree-end.txt` hold the sha256 of
each dirty or untracked file and the size and mtime of each ignored file; no file content is stored. Do not share
the out directory. A stale `summary.txt` is removed
at the start, and any exit before the run finishes leaves `RESULT=FAIL`. Record `HEAD` and `RESULT` from the
summary in the pull request before merging. A merge of a different commit than the `HEAD` recorded is not covered
by the run.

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
- This document records no host, user or estate value on purpose (the repository is public).
