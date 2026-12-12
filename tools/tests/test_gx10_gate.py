"""The pre-merge GX10 gate (scripts/ci/gx10_gate.sh, docs/runbooks/merge-gate.md).

Pins: (1) the suite list is derived from ci.yml, so every per-service suite and every
check step of the `tests` job appears in the plan; (2) the gate fails closed on a failing
suite, on a suite that collects nothing, and on a dirty tree; (3) it skips, and says so,
a suite whose directory is absent; (4) it writes a summary with the HEAD sha and
per-suite counts; (5) ci.yml points at the in-repo doc; (6) a suite that reads stdin
cannot swallow the rest of the plan, and every planned suite must appear in the summary;
(7) a renamed or missing ci.yml step (core, services, tools, checks) fails, never drops;
(8) pytest counts come from the last line of the log only; (9) HEAD and the porcelain
status are compared at the start and the end; (10) a stale summary never survives and
every early exit writes RESULT=FAIL; (11) a check step with more than one command line,
or with working-directory/env/shell, fails; (12) the interpreter must be 3.12 and a venv
outside the run dir is never deleted; (13) the root-run and tools suites run as bare
`pytest` and the tools suite is ci.yml's two shards, not the whole directory; (14) the plan's
file descriptor (3) is closed for a suite; (15) the tree check covers ignored files and the
content of dirty or untracked ones; (16) an interpreter other than 3.12 passes only when
GATE_TEST_MODE=1 is also set, and the summary records both; (17) BASH_ENV and ENV are unset.

Stated limit: the fake-repo runs use the current interpreter and a stub ci.yml; the real
run on the GX10 is the gate itself, not this test. Needs bash on PATH (skips without).
The gate demands python 3.12; this test rig runs on the CI matrix, so it sets
GATE_PYTHON_VERSION to its own interpreter and GATE_TEST_MODE=1, and one test runs without them.
The descriptor test uses a bash suite (no python), so it runs on native Windows too."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "scripts" / "ci" / "gx10_gate.sh"
CI = ROOT / ".github" / "workflows" / "ci.yml"
BASH = shutil.which("bash")
PYENV = {"GATE_PYTHON_VERSION": "%d.%d" % sys.version_info[:2], "GATE_TEST_MODE": "1"}
pytestmark = pytest.mark.skipif(BASH is None, reason="bash not available")

STUB_CI = r"""jobs:
  tests:
    steps:
      - name: Test field-core + non-conftest services
        if: matrix.shard == 1
        run: >
          pytest -q packages/field-core/tests
          services/alpha/tests
      - name: Test tools (stub)
        env:
          TOOLS_SHARD: ${{ matrix.shard }}
        run: |
          HEAVY="tools/tests/test_heavy.py"
          case "$TOOLS_SHARD" in
            1) pytest -q tools/tests/test_heavy.py ;;
            2) FILES=$(ls tools/tests/test_*.py | grep -vxF -f <(printf '%s\n' $HEAVY)); printf '%s\n' $FILES | xargs -r pytest -q ;;
          esac
      - name: Test services with local conftest/imports
        if: matrix.shard == 2
        run: |
          for s in alpha beta ghost; do
            (cd "services/$s" && python -m pytest -q tests)
          done
      - name: Dead-code gate (stub)
        run: python tools/ok.py
      - name: Deployed-topology lint (stub)
        run: python tools/ok.py
      - name: Environment doc anchors (stub)
        run: python tools/ok.py
      - name: Vendored field-agent templates in sync
        run: python tools/ok.py
"""

PASSING = "def test_x():\n    assert True\n"


def _git(cwd: Path, *args: str) -> None:
    env = {**_clean_env(), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@users.noreply.github.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@users.noreply.github.com"}
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=env)


def _commit(repo: Path, msg: str = "change") -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)


def _fake_repo(tmp: Path, beta_passes: bool = True, with_beta_tests: bool = True, ci: str = STUB_CI) -> Path:
    r = tmp / "repo"
    (r / ".github" / "workflows").mkdir(parents=True)
    (r / ".github" / "workflows" / "ci.yml").write_text(ci, encoding="utf-8")
    (r / "tools" / "tests").mkdir(parents=True)
    (r / "tools" / "ok.py").write_text("", encoding="utf-8")
    (r / "tools" / "tests" / "test_heavy.py").write_text(PASSING, encoding="utf-8")
    # shard 2: ci.yml runs bare `pytest`, which does not put the current directory on sys.path
    (r / "tools" / "tests" / "test_light.py").write_text(
        "import os, sys\n\n\ndef test_cwd_not_on_sys_path():\n"
        "    cwd = os.path.realpath(os.getcwd())\n"
        "    assert cwd not in [os.path.realpath(p or '.') for p in sys.path]\n", encoding="utf-8")
    ct = r / "packages" / "field-core" / "tests"
    ct.mkdir(parents=True)
    (ct / "test_c.py").write_text(PASSING.replace("test_x", "test_c"), encoding="utf-8")
    for name, ok in (("alpha", True), ("beta", beta_passes)):
        if name == "beta" and not with_beta_tests:
            continue
        t = r / "services" / name / "tests"
        t.mkdir(parents=True)
        (t / "test_x.py").write_text(f"def test_x():\n    assert {ok}\n", encoding="utf-8")
    _git(tmp, "init", "-q", "repo")
    _commit(r, "init")
    return r


_DROPPED_ENV = ("BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP")


def _clean_env() -> dict:
    """The environment for a nested gate run: this process's, without what an outer gate run leaves
    behind (every GATE_* and GIT_* variable, such as GIT_DIR, GIT_WORK_TREE and GIT_INDEX_FILE, and BASH_ENV,
    ENV, SHELLOPTS, BASHOPTS, PYTHONPATH, PYTHONHOME, PYTHONSTARTUP). This file runs inside the real gate on the GX10,
    which exports GATE_PY and the rest; a nested run must see only what a test sets itself."""
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("GATE_", "GIT_")) and k not in _DROPPED_ENV}


def _run(repo: Path, out: Path, *extra: str, env: dict | None = None) -> subprocess.CompletedProcess:
    e = {**_clean_env(), "GATE_REPO": str(repo), "GATE_PYTHON": sys.executable, **PYENV, **(env or {})}
    return subprocess.run([BASH, str(GATE), "--out", str(out), *extra], cwd=repo, env=e,
                          capture_output=True, text=True, stdin=subprocess.DEVNULL)


def _summary(out: Path) -> str:
    return (out / "summary.txt").read_text(encoding="utf-8")


def test_plan_is_derived_from_ci_yml():
    env = {**_clean_env(), "GATE_PYTHON": sys.executable, **PYENV}
    plan = subprocess.run([BASH, str(GATE), "--list"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert plan.returncode == 0, plan.stderr
    text = CI.read_text(encoding="utf-8")
    loop = re.search(r"for s in ([^;]*); do", text[text.index("Test services with local conftest"):]).group(1)
    for svc in loop.replace("\\", " ").split():
        assert f"|services/{svc}\n" in plan.stdout + "\n", svc
    for check in ("verify_sync", "vulture", "topology_lint", "environment_anchors", "tools1", "tools2", "core"):
        assert f"SUITE|{check}|" in plan.stdout, check
    assert "|missing|" not in plan.stdout
    # the tools suite is ci.yml's own two shards, not the whole directory
    heavy = re.search(r'HEAVY="([^"]*)"', text).group(1).split()
    t1 = [ln for ln in plan.stdout.splitlines() if ln.startswith("SUITE|tools1|")][0].split("|")[3].split()
    t2 = [ln for ln in plan.stdout.splitlines() if ln.startswith("SUITE|tools2|")][0].split("|")[3].split()
    every = sorted("tools/tests/" + p.name for p in (ROOT / "tools" / "tests").glob("test_*.py"))
    assert t1 == heavy and t2 == [f for f in every if f not in heavy]
    assert "SUITE|tools|" not in plan.stdout


def test_passes_and_writes_summary(tmp_path):
    repo = _fake_repo(tmp_path)
    out = tmp_path / "out"
    res = _run(repo, out)
    summary = _summary(out)
    assert res.returncode == 0, res.stdout + res.stderr
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    assert f"HEAD={head}" in summary
    assert re.search(r"^PASS alpha rc=0 passed=1 failed=0 errors=0", summary, re.M)
    for name in ("core", "tools1", "tools2"):
        assert re.search(rf"^PASS {name} rc=0 passed=\d+ ", summary, re.M), name
    assert "SKIP ghost (directory missing at this commit)" in summary
    assert "suites_planned=" in summary
    assert summary.rstrip().endswith("RESULT=PASS")
    assert not (out / "summary.partial").exists()


def test_fails_closed_on_a_failing_suite(tmp_path):
    repo = _fake_repo(tmp_path, beta_passes=False)
    out = tmp_path / "out"
    res = _run(repo, out)
    summary = _summary(out)
    assert res.returncode != 0
    assert re.search(r"^FAIL beta rc=1 passed=0 failed=1", summary, re.M)
    assert "RESULT=FAIL" in summary


def test_fails_closed_on_a_dirty_tree_unless_allowed(tmp_path):
    repo = _fake_repo(tmp_path)
    (repo / "stray.txt").write_text("x", encoding="utf-8")
    assert _run(repo, tmp_path / "o1").returncode != 0
    assert _run(repo, tmp_path / "o2", "--allow-dirty").returncode == 0


def test_a_suite_that_collects_nothing_fails(tmp_path):
    repo = _fake_repo(tmp_path)
    (repo / "services" / "beta" / "tests" / "test_x.py").write_text("", encoding="utf-8")
    _commit(repo, "empty")
    out = tmp_path / "out"
    assert _run(repo, out).returncode != 0
    assert re.search(r"^FAIL beta ", _summary(out), re.M)


# 1. a suite that reads stdin must not swallow the rest of the plan
def test_a_suite_that_reads_stdin_cannot_swallow_the_plan(tmp_path):
    repo = _fake_repo(tmp_path)
    (repo / "tools" / "ok.py").write_text("import sys\nsys.stdin.read()\n", encoding="utf-8")
    _commit(repo, "ok.py reads stdin")
    out = tmp_path / "out"
    res = _run(repo, out)
    summary = _summary(out)
    assert res.returncode == 0, res.stdout + res.stderr
    for name in ("verify_sync", "alpha", "beta", "core", "tools1", "tools2", "vulture", "topology_lint",
                 "environment_anchors"):
        assert re.search(rf"^PASS {name} ", summary, re.M), (name, summary)
    assert re.search(r"suites_planned=(\d+) suites_in_summary=\1\b", summary)


# 2. a missing or renamed step is a FAIL, never a silent drop
@pytest.mark.parametrize("old,new,failing", [
    ("Test field-core + non-conftest services", "Test field-core and others", "core"),
    ("Test services with local conftest/imports", "Test services (renamed)", "services"),
    ("Test tools (stub)", "Run the tools suites", "tools"),
    ("Dead-code gate (stub)", "Dead code (renamed)", "vulture"),
    ("Deployed-topology lint (stub)", "Topology (renamed)", "topology_lint"),
    ("Environment doc anchors (stub)", "Anchors (renamed)", "environment_anchors"),
    ("Vendored field-agent templates in sync", "Templates (renamed)", "verify_sync"),
])
def test_a_renamed_ci_step_fails_the_gate(tmp_path, old, new, failing):
    assert old in STUB_CI
    repo = _fake_repo(tmp_path, ci=STUB_CI.replace(old, new))
    out = tmp_path / "out"
    res = _run(repo, out)
    assert res.returncode != 0, res.stdout
    summary = _summary(out)
    assert re.search(rf"^FAIL {failing} \(", summary, re.M), summary
    assert "RESULT=FAIL" in summary


def test_the_stub_without_a_core_step_does_not_pass(tmp_path):
    ci = STUB_CI.replace("""      - name: Test field-core + non-conftest services
        if: matrix.shard == 1
        run: >
          pytest -q packages/field-core/tests
          services/alpha/tests
""", "")
    assert "field-core" not in ci
    repo = _fake_repo(tmp_path, ci=ci)
    assert _run(repo, tmp_path / "out").returncode != 0


def test_a_core_step_or_services_loop_that_names_nothing_fails(tmp_path):
    for n, ci in enumerate((STUB_CI.replace("pytest -q packages/field-core/tests\n          services/alpha/tests",
                                            "pytest -q --version"),
                            STUB_CI.replace("for s in alpha beta ghost; do", "for s in ; do"))):
        base = tmp_path / str(n)
        base.mkdir()
        repo = _fake_repo(base, ci=ci)
        out = base / "out"
        assert _run(repo, out).returncode != 0
        assert re.search(r"^FAIL (core|services) \(", _summary(out), re.M)


# 3. counts come from the last non-empty line of the log
def test_pytest_counts_ignore_text_in_the_body_of_the_log(tmp_path):
    repo = _fake_repo(tmp_path)
    (repo / "services" / "beta" / "tests" / "test_x.py").write_text(
        "import warnings\nimport pytest\n\nwarnings.warn('7 passed')\n\n\n"
        "@pytest.mark.skip(reason='all skipped')\ndef test_x():\n    pass\n", encoding="utf-8")
    _commit(repo, "skipped suite with a misleading warning")
    out = tmp_path / "out"
    res = _run(repo, out)
    assert res.returncode != 0
    assert re.search(r"^FAIL beta rc=0 passed=0 ", _summary(out), re.M), _summary(out)


# 4. HEAD and the tree are the same at the end as at the start
def test_head_that_moves_during_the_run_fails(tmp_path):
    repo = _fake_repo(tmp_path)
    (repo / "services" / "alpha" / "tests" / "test_x.py").write_text(
        "import subprocess\nfrom pathlib import Path\n\n\ndef test_x():\n"
        "    root = Path(__file__).resolve().parents[3]\n"
        "    subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@users.noreply.github.com',\n"
        "                    'commit', '--allow-empty', '-q', '-m', 'moved'], cwd=root, check=True)\n",
        encoding="utf-8")
    _commit(repo, "a suite that commits")
    out = tmp_path / "out"
    res = _run(repo, out)
    assert res.returncode != 0
    assert re.search(r"^FAIL head_moved", _summary(out), re.M)


def test_a_tree_that_changes_during_the_run_fails(tmp_path):
    repo = _fake_repo(tmp_path)
    (repo / "services" / "alpha" / "tests" / "test_x.py").write_text(
        "from pathlib import Path\n\n\ndef test_x():\n"
        "    (Path(__file__).resolve().parents[3] / 'left_behind.txt').write_text('x')\n", encoding="utf-8")
    _commit(repo, "a suite that writes into the tree")
    out = tmp_path / "out"
    assert _run(repo, out).returncode != 0
    assert re.search(r"^FAIL tree_changed", _summary(out), re.M)


# 5. root-run and tools suites run like ci.yml (bare pytest, shards), not `python -m pytest tools/tests`
def test_tools_and_core_run_as_bare_pytest_in_two_shards(tmp_path):
    repo = _fake_repo(tmp_path)
    out = tmp_path / "out"
    res = _run(repo, out)
    assert res.returncode == 0, res.stdout + res.stderr
    summary = _summary(out)
    # test_light.py (shard 2) fails if the current directory is on sys.path, as `python -m pytest` makes it
    assert re.search(r"^PASS tools2 rc=0 passed=1 ", summary, re.M)
    assert re.search(r"^PASS tools1 rc=0 passed=1 ", summary, re.M)


def test_an_empty_shard_two_fails(tmp_path):
    repo = _fake_repo(tmp_path)
    (repo / "tools" / "tests" / "test_light.py").unlink()
    _commit(repo, "no shard 2 files")
    out = tmp_path / "out"
    assert _run(repo, out).returncode != 0
    assert re.search(r"^FAIL tools2 \(shard 2 is empty", _summary(out), re.M)


# 7. a check step is run whole or not at all
def test_a_check_step_with_two_command_lines_fails(tmp_path):
    ci = STUB_CI.replace("      - name: Dead-code gate (stub)\n        run: python tools/ok.py\n",
                         "      - name: Dead-code gate (stub)\n        run: |\n          python tools/ok.py\n"
                         "          python tools/ok.py\n")
    assert "python tools/ok.py\n          python" in ci
    repo = _fake_repo(tmp_path, ci=ci)
    out = tmp_path / "out"
    assert _run(repo, out).returncode != 0
    assert re.search(r"^FAIL vulture \(step has 2 command lines", _summary(out), re.M)


def test_a_check_step_with_working_directory_fails(tmp_path):
    ci = STUB_CI.replace("      - name: Deployed-topology lint (stub)\n",
                         "      - name: Deployed-topology lint (stub)\n        working-directory: tools\n")
    repo = _fake_repo(tmp_path, ci=ci)
    out = tmp_path / "out"
    assert _run(repo, out).returncode != 0
    assert re.search(r"^FAIL topology_lint \(step sets working-directory", _summary(out), re.M)


# 9. no stale summary; every early exit writes RESULT=FAIL
def test_a_stale_summary_never_survives_an_early_exit(tmp_path):
    repo = _fake_repo(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    (out / "summary.txt").write_text("HEAD=old\nRESULT=PASS\n", encoding="utf-8")
    (repo / ".github" / "workflows" / "ci.yml").unlink()
    res = _run(repo, out)
    assert res.returncode == 2
    summary = _summary(out)
    assert "RESULT=PASS" not in summary and summary.rstrip().endswith(")")
    assert "RESULT=FAIL" in summary


def test_an_unknown_argument_and_a_wrong_python_write_a_failing_summary(tmp_path):
    repo = _fake_repo(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    (out / "summary.txt").write_text("RESULT=PASS\n", encoding="utf-8")
    assert _run(repo, out, "--bogus").returncode == 2
    assert "RESULT=PASS" not in _summary(out) and "RESULT=FAIL" in _summary(out)
    (out / "summary.txt").write_text("RESULT=PASS\n", encoding="utf-8")
    res = _run(repo, out, env={"GATE_PYTHON_VERSION": "2.7", "GATE_TEST_MODE": "1"})
    assert res.returncode == 2
    assert "RESULT=FAIL" in _summary(out) and "2.7 required" in _summary(out)


def test_the_default_python_requirement_is_3_12(tmp_path):
    repo = _fake_repo(tmp_path)
    out = tmp_path / "out"
    env = {**_clean_env(), "GATE_REPO": str(repo), "GATE_PYTHON": sys.executable}
    env.pop("GATE_PYTHON_VERSION", None)
    env.pop("GATE_TEST_MODE", None)
    res = subprocess.run([BASH, str(GATE), "--out", str(out)], cwd=repo, env=env, capture_output=True,
                         text=True, stdin=subprocess.DEVNULL)
    if sys.version_info[:2] == (3, 12):
        assert res.returncode == 0, res.stdout + res.stderr
    else:
        assert res.returncode == 2 and "3.12 required" in res.stderr


# 8. rm -rf only inside the run dir
def test_install_refuses_to_delete_a_venv_path_outside_the_run_dir(tmp_path):
    repo = _fake_repo(tmp_path)
    victim = tmp_path / "somebody_elses_dir"
    victim.mkdir()
    (victim / "keep.txt").write_text("precious", encoding="utf-8")
    out = tmp_path / "out"
    res = _run(repo, out, "--install", str(victim))
    assert res.returncode != 0
    assert (victim / "keep.txt").read_text(encoding="utf-8") == "precious"
    assert "refusing to delete" in _summary(out)


def test_ci_yml_points_at_the_in_repo_doc():
    text = CI.read_text(encoding="utf-8")
    assert "comms/GO-LIVE-LOOP.md" not in text
    assert "docs/runbooks/merge-gate.md" in text
    assert (ROOT / "docs" / "runbooks" / "merge-gate.md").is_file()


# 14. the plan's descriptor (3) is closed for a suite: a bash suite that can read it fails
def test_a_suite_cannot_read_the_plan_descriptor(tmp_path):
    repo = _fake_repo(tmp_path, ci=STUB_CI.replace(
        "      - name: Vendored field-agent templates in sync\n        run: python tools/ok.py\n",
        "      - name: Vendored field-agent templates in sync\n        run: bash tools/fd3.sh\n"))
    (repo / "tools" / "fd3.sh").write_text(
        "#!/usr/bin/env bash\nif read -r -u 3 line 2>/dev/null; then echo \"read the plan: $line\"; exit 7; fi\nexit 0\n",
        encoding="utf-8", newline="\n")
    _commit(repo, "a check that reads fd 3")
    out = tmp_path / "out"
    res = _run(repo, out)
    summary = _summary(out)
    assert res.returncode == 0, res.stdout + res.stderr + summary
    assert re.search(r"^PASS verify_sync rc=0 ", summary, re.M), summary
    assert "read the plan" not in (out / "logs" / "verify_sync.log").read_text(encoding="utf-8")
    assert re.search(r"suites_planned=(\d+) suites_in_summary=\1\b", summary)


# 15. the tree check covers ignored files and file content
def _writer(repo: Path, rel: str, text: str) -> None:
    """Make services/alpha's suite rewrite repo/<rel> with text, then commit the suite."""
    (repo / "services" / "alpha" / "tests" / "test_x.py").write_text(
        "from pathlib import Path\n\n\ndef test_x():\n"
        f"    (Path(__file__).resolve().parents[3] / {rel!r}).write_text({text!r})\n", encoding="utf-8")
    _commit(repo, "a suite that rewrites " + rel)


def test_a_gitignored_file_written_during_the_run_fails(tmp_path):
    repo = _fake_repo(tmp_path)
    (repo / ".gitignore").write_text("scratch.tmp\n", encoding="utf-8")
    _writer(repo, "scratch.tmp", "x")
    out = tmp_path / "out"
    assert _run(repo, out).returncode != 0
    assert re.search(r"^FAIL tree_changed", _summary(out), re.M)


def test_a_gitignored_file_rewritten_during_the_run_fails(tmp_path):
    repo = _fake_repo(tmp_path)
    (repo / ".gitignore").write_text("scratch.tmp\n", encoding="utf-8")
    _writer(repo, "scratch.tmp", "after!")
    (repo / "scratch.tmp").write_text("b", encoding="utf-8")
    out = tmp_path / "out"
    assert _run(repo, out).returncode != 0
    assert re.search(r"^FAIL tree_changed", _summary(out), re.M)


def test_an_untracked_file_rewritten_under_allow_dirty_fails(tmp_path):
    repo = _fake_repo(tmp_path)
    _writer(repo, "stray.txt", "y")
    (repo / "stray.txt").write_text("x", encoding="utf-8")   # untracked; the status line stays `?? stray.txt`
    out = tmp_path / "out"
    assert _run(repo, out, "--allow-dirty").returncode != 0
    assert re.search(r"^FAIL tree_changed", _summary(out), re.M)


def test_a_modified_tracked_file_rewritten_under_allow_dirty_fails(tmp_path):
    repo = _fake_repo(tmp_path)
    _writer(repo, "tools/ok.py", "# after\n")
    (repo / "tools" / "ok.py").write_text("# before\n", encoding="utf-8")   # ` M tools/ok.py` at the start
    out = tmp_path / "out"
    assert _run(repo, out, "--allow-dirty").returncode != 0
    assert re.search(r"^FAIL tree_changed", _summary(out), re.M)


def test_an_unchanged_dirty_and_ignored_tree_passes_and_an_ignored_out_dir_is_left_out(tmp_path):
    repo = _fake_repo(tmp_path)
    (repo / ".gitignore").write_text("gate-out/\nscratch.tmp\n", encoding="utf-8")
    _commit(repo, "ignore")
    (repo / "scratch.tmp").write_text("a", encoding="utf-8")
    (repo / "stray.txt").write_text("x", encoding="utf-8")
    out = repo / "gate-out"
    res = _run(repo, out, "--allow-dirty")
    assert res.returncode == 0, res.stdout + res.stderr + _summary(out)
    assert _summary(out).rstrip().endswith("RESULT=PASS")


# 16. an interpreter other than 3.12 never passes outside the test rig
def _fake_py(tmp: Path, version: str = "3.99") -> Path:
    """A python wrapper that reports `version` to the gate's version probe and is python otherwise."""
    w = tmp / "pyfake"
    w.write_text("#!/usr/bin/env bash\ncase \"$*\" in *'sys.version_info[:2]'*) echo " + version + "; exit 0;; esac\n"
                 f"exec '{Path(sys.executable).as_posix()}' \"$@\"\n", encoding="utf-8", newline="\n")
    w.chmod(0o755)
    return w


def test_a_python_version_override_without_test_mode_fails(tmp_path):
    repo = _fake_repo(tmp_path)
    out = tmp_path / "out"
    e = {**_clean_env(), "GATE_REPO": str(repo), "GATE_PYTHON": _fake_py(tmp_path).as_posix(),
         "GATE_PYTHON_VERSION": "3.99"}
    e.pop("GATE_TEST_MODE", None)
    res = subprocess.run([BASH, str(GATE), "--out", str(out)], cwd=repo, env=e, capture_output=True,
                         text=True, stdin=subprocess.DEVNULL)
    summary = _summary(out)
    assert res.returncode != 0, res.stdout + res.stderr
    assert "RESULT=PASS" not in summary and "RESULT=FAIL" in summary
    assert "GATE_TEST_MODE" in summary


def test_a_python_version_override_with_test_mode_passes_and_the_summary_records_both(tmp_path):
    repo = _fake_repo(tmp_path)
    out = tmp_path / "out"
    res = _run(repo, out, env={"GATE_PYTHON": _fake_py(tmp_path).as_posix(), "GATE_PYTHON_VERSION": "3.99",
                               "GATE_TEST_MODE": "1"})
    summary = _summary(out)
    assert res.returncode == 0, res.stdout + res.stderr + summary
    assert "python_required=3.99" in summary and "test_mode=1" in summary
    assert summary.rstrip().endswith("RESULT=PASS")


def test_the_summary_records_test_mode_off_for_a_real_run(tmp_path):
    repo = _fake_repo(tmp_path)
    out = tmp_path / "out"
    env = {**_clean_env(), "GATE_REPO": str(repo), "GATE_PYTHON": _fake_py(tmp_path, "3.12").as_posix()}
    env.pop("GATE_PYTHON_VERSION", None)
    env.pop("GATE_TEST_MODE", None)
    res = subprocess.run([BASH, str(GATE), "--out", str(out)], cwd=repo, env=env, capture_output=True,
                         text=True, stdin=subprocess.DEVNULL)
    summary = _summary(out)
    assert res.returncode == 0, res.stdout + res.stderr + summary
    assert "python_required=3.12" in summary and "test_mode=0" in summary
    assert summary.rstrip().endswith("RESULT=PASS")


# 17. BASH_ENV and ENV do not reach a suite's or check's shell
def _bash_env_case(tmp_path):
    repo = _fake_repo(tmp_path)
    (repo / "tools" / "ok.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
    _commit(repo, "checks that fail")
    hook = tmp_path / "hook.sh"
    # GATE_PY is exported only after the gate's own startup, so the gate itself is not stopped by this
    # file; a child `bash -e -c` would be, and would report rc=0 for a check that never ran.
    hook.write_text('[ -n "${GATE_PY:-}" ] && exit 0\n', encoding="utf-8", newline="\n")
    out = tmp_path / "out"
    res = _run(repo, out, env={"BASH_ENV": hook.as_posix(), "ENV": hook.as_posix()})
    summary = _summary(out)
    assert res.returncode != 0, res.stdout + res.stderr
    assert re.search(r"^FAIL verify_sync rc=1 ", summary, re.M), summary
    assert "RESULT=PASS" not in summary


def test_bash_env_does_not_end_a_check_early(tmp_path):
    _bash_env_case(tmp_path)


def test_a_nested_run_ignores_the_gate_environment_of_an_outer_gate(tmp_path, monkeypatch):
    """Inside the real gate, GATE_PY and the other GATE_* variables are exported to the suite that runs
    this file (the GX10 run of PR 1474 failed on it); the rig must not pass them on to the nested gate."""
    monkeypatch.setenv("GATE_PY", sys.executable)
    monkeypatch.setenv("GATE_REPO", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("GATE_PYTHON_VERSION", "9.9")
    monkeypatch.setenv("BASH_ENV", str(tmp_path / "no-such-file"))
    # a leaked git or python variable would point the nested gate at another repository or interpreter
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere" / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "elsewhere" / "index"))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "no-such-dir"))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "no-such-home"))
    monkeypatch.setenv("PYTHONSTARTUP", str(tmp_path / "no-such-startup.py"))
    monkeypatch.setenv("SHELLOPTS", "xtrace")
    monkeypatch.setenv("BASHOPTS", "extdebug")
    _bash_env_case(tmp_path)


def test_the_clean_env_drops_gate_variables_and_startup_files(monkeypatch):
    for k in ("GATE_PY", "GATE_TEST_MODE", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
              "BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setenv("KEEP_PROBE", "y")
    e = _clean_env()
    assert not [k for k in e if k.startswith(("GATE_", "GIT_"))]
    for k in ("BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"):
        assert k not in e, k
    assert e["KEEP_PROBE"] == "y"


# 18. the tree check: bytecode in an ignored __pycache__ is the one narrow exception; a change is reported by path
def _pyc_writer(repo: Path, rel: str, ignore: str = "__pycache__/\nscratch.tmp\n") -> None:
    (repo / ".gitignore").write_text(ignore, encoding="utf-8")
    (repo / "services" / "alpha" / "tests" / "test_x.py").write_text(
        "from pathlib import Path\n\n\ndef test_x():\n"
        f"    p = Path(__file__).resolve().parents[3] / {rel!r}\n"
        "    p.parent.mkdir(parents=True, exist_ok=True)\n    p.write_bytes(b'bytecode')\n", encoding="utf-8")
    _commit(repo, "a suite that writes " + rel)


@pytest.mark.parametrize("rel,ignore", [
    ("loose.pyc", "*.pyc\n"),                                   # ignored, but not inside a __pycache__
    ("tools/__pycache__/ok.cpython-312.pyc", "scratch.tmp\n"),  # inside a __pycache__, but not ignored
    ("tools/__pycache__/notes.txt", "__pycache__/\n"),          # ignored __pycache__, but not bytecode
    pytest.param("tools/__pycache__/ok.cpython-312.pyc\n", "__pycache__/\n",   # a trailing newline is not bytecode
                 marks=pytest.mark.skipif(sys.platform == "win32", reason="no newline in a Windows file name")),
])
def test_only_ignored_bytecode_in_a_pycache_is_excepted(tmp_path, rel, ignore):
    repo = _fake_repo(tmp_path)
    _pyc_writer(repo, rel, ignore)
    out = tmp_path / "out"
    assert _run(repo, out).returncode != 0
    assert re.search(r"^FAIL tree_changed", _summary(out), re.M)


# 18b. a pyc that Python would load is audited, not ignored
PYC_SUITE = '''\
import os, py_compile, struct, subprocess, sys
from pathlib import Path


def test_x():
    root = Path(__file__).resolve().parents[3]
    src = root / "tools" / "mod.py"
    cache = root / "tools" / "__pycache__"
    cache.mkdir(parents=True, exist_ok=True)
    pc = cache / "mod.cpython-312.pyc"
    kind = KIND
    mode = py_compile.PycInvalidationMode
    if kind == "normal":
        subprocess.run([sys.executable, "-I", "-c",
                        "import py_compile, sys; py_compile.compile(sys.argv[1], cfile=sys.argv[2], doraise=True)",
                        str(src), str(pc)], check=True)
    elif kind == "unchecked-hash":
        py_compile.compile(str(src), cfile=str(pc), invalidation_mode=mode.UNCHECKED_HASH)
    elif kind == "checked-hash":
        py_compile.compile(str(src), cfile=str(pc), invalidation_mode=mode.CHECKED_HASH)
    elif kind == "mismatched-mtime":
        py_compile.compile(str(src), cfile=str(pc), invalidation_mode=mode.TIMESTAMP)
        b = bytearray(pc.read_bytes())
        b[8:12] = struct.pack("<I", (int(src.stat().st_mtime) - 100) & 0xFFFFFFFF)
        pc.write_bytes(bytes(b))
    elif kind == "mismatched-size":
        py_compile.compile(str(src), cfile=str(pc), invalidation_mode=mode.TIMESTAMP)
        b = bytearray(pc.read_bytes())
        b[12:16] = struct.pack("<I", (src.stat().st_size + 1) & 0xFFFFFFFF)
        pc.write_bytes(bytes(b))
    elif kind == "sourceless":
        pc = cache / "ghost.cpython-312.pyc"
        py_compile.compile(str(src), cfile=str(pc), invalidation_mode=mode.TIMESTAMP)
    elif kind == "short":
        pc.write_bytes(b"\\x00" * 8)
    elif kind == "symlink":
        real = cache / "mod.cpython-311.pyc"
        py_compile.compile(str(src), cfile=str(real), invalidation_mode=mode.TIMESTAMP)
        if pc.is_symlink() or pc.exists():   # this suite runs twice in the stub plan (core, then its own directory)
            pc.unlink()
        os.symlink(real.name, pc)
'''

PYC_NAMES = {"sourceless": "ghost.cpython-312.pyc"}


def _pyc_case(tmp_path: Path, kind: str) -> tuple:
    repo = _fake_repo(tmp_path)
    (repo / "tools" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    (repo / "services" / "alpha" / "tests" / "test_x.py").write_text(
        PYC_SUITE.replace("KIND", repr(kind)), encoding="utf-8")
    _commit(repo, "a suite that writes a " + kind + " pyc")
    out = tmp_path / "out"
    return _run(repo, out), out


def test_a_normal_pyc_written_by_python_dash_i_passes(tmp_path):
    res, out = _pyc_case(tmp_path, "normal")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "tree_changed" not in _summary(out) and _summary(out).rstrip().endswith("RESULT=PASS")


@pytest.mark.parametrize("kind", ["unchecked-hash", "checked-hash", "mismatched-mtime", "mismatched-size",
                                  "sourceless", "short", "symlink"])
def test_a_pyc_python_would_load_but_the_source_does_not_match_fails(tmp_path, kind):
    if kind == "symlink":
        probe = tmp_path / "probe"
        try:
            os.symlink("x", probe)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks are not available here")
        probe.unlink()
    res, out = _pyc_case(tmp_path, kind)
    summary = _summary(out)
    assert res.returncode != 0, res.stdout + res.stderr
    assert re.search(r"^FAIL tree_changed: ignored bytecode", summary, re.M), summary
    assert "  differs: tools/__pycache__/" + PYC_NAMES.get(kind, "mod.cpython-312.pyc") in summary, summary
    assert "RESULT=PASS" not in summary
    assert (out / "tree-bytecode.txt").is_file()


def test_a_tree_change_lists_the_paths_and_keeps_both_snapshots(tmp_path):
    repo = _fake_repo(tmp_path)
    (repo / ".gitignore").write_text("scratch.tmp\n", encoding="utf-8")
    _writer(repo, "scratch.tmp", "SECRET-CONTENT-MARKER")
    out = tmp_path / "out"
    assert _run(repo, out).returncode != 0
    summary = _summary(out)
    assert re.search(r"^FAIL tree_changed: .*; 1 path\(s\) differ", summary, re.M), summary
    assert "  differs: scratch.tmp" in summary
    assert (out / "tree-diff.txt").read_text(encoding="utf-8").split() == ["scratch.tmp"]
    for name in ("tree-start.txt", "tree-end.txt"):
        assert (out / name).is_file()
    assert "SECRET-CONTENT-MARKER" not in summary + (out / "tree-end.txt").read_text(encoding="utf-8")


def test_a_status_change_also_lists_its_path(tmp_path):
    repo = _fake_repo(tmp_path)
    _writer(repo, "left_behind.txt", "x")
    out = tmp_path / "out"
    assert _run(repo, out).returncode != 0
    summary = _summary(out)
    assert "  differs: left_behind.txt" in summary, summary
    assert (out / "tree-diff.txt").read_text(encoding="utf-8").split() == ["left_behind.txt"]
