# Merge gate: the GX10 full run

Owner decision 2026-11-22: pull requests run no GitHub CI. A pull request merges only after the full test run on
the GX10 passes on the exact head commit. `.github/workflows/ci.yml` runs on every push to `main` (the
after-merge confirmation) and by hand on any branch (`gh workflow run ci.yml --ref <branch>`); it is not the gate.

## Run it

On the GX10, in a clean checkout of the commit to be merged (no uncommitted files):

```
scripts/ci/gx10_gate.sh --install
```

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
5. the whole `tools/tests` suite (both `ci.yml` shards in one run);
6. the dead-code gate, the deployed-topology lint and the environment-anchors check.

Suites in `ci.yml` whose directory does not exist at the checked-out commit are skipped and listed as `SKIP` in
the summary. The compose, Fly-image and upgrade smoke jobs (Docker) are not part of this gate.

## Result

`summary.txt` in the output folder starts with `HEAD=<sha>` and lists one line per suite:
`PASS|FAIL|SKIP <name> rc=<n> passed=<n> failed=<n> errors=<n> skipped=<n> secs=<n>`. Its last line is
`RESULT=PASS` or `RESULT=FAIL (<count>)`; the exit status is 0 only for `RESULT=PASS`. Per-suite logs are in
`logs/`.

The gate fails closed: a non-zero exit from any suite or check, a pytest suite with no passing test or any failed
or errored test, a failed venv or install, an empty plan, a missing `ci.yml` step, or uncommitted files all fail
it. Record `HEAD` and `RESULT` from the summary in the pull request before merging. A merge of a different
commit than the `HEAD` recorded is not covered by the run.

## Limits

- Tests here prove the code on one machine and one Python version (3.12); the after-merge `ci.yml` run covers
  3.11, 3.13 and 3.14.
- The gate reads the stage names in `ci.yml` ("Test field-core + non-conftest", "Test services with local
  conftest", "Install platform", and the three check steps). If one is renamed the gate reports a missing step
  and fails; update `scripts/ci/gx10_gate.sh` and `tools/tests/test_gx10_gate.py` with the rename.
- This document records no host, user or estate value on purpose (the repository is public).
