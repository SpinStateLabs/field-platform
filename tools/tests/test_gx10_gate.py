"""The pre-merge GX10 gate (scripts/ci/gx10_gate.sh, docs/runbooks/merge-gate.md).

Pins: (1) the suite list is derived from ci.yml, so every per-service suite and every
check step of the `tests` job appears in the plan; (2) the gate fails closed on a failing
suite, on a suite that collects nothing, and on a dirty tree; (3) it skips, and says so,
a suite whose directory is absent; (4) it writes a summary with the HEAD sha and
per-suite counts; (5) ci.yml points at the in-repo doc.

Stated limit: the fake-repo runs use the current interpreter and a stub ci.yml; the real
run on the GX10 is the gate itself, not this test. Needs bash on PATH (skips without)."""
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
pytestmark = pytest.mark.skipif(BASH is None, reason="bash not available")

STUB_CI = """\
jobs:
  tests:
    steps:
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


def _git(cwd: Path, *args: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@users.noreply.github.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@users.noreply.github.com"}
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=env)


def _fake_repo(tmp: Path, beta_passes: bool = True, with_beta_tests: bool = True) -> Path:
    r = tmp / "repo"
    (r / ".github" / "workflows").mkdir(parents=True)
    (r / ".github" / "workflows" / "ci.yml").write_text(STUB_CI, encoding="utf-8")
    (r / "tools").mkdir()
    (r / "tools" / "ok.py").write_text("", encoding="utf-8")
    for name, ok in (("alpha", True), ("beta", beta_passes)):
        if name == "beta" and not with_beta_tests:
            continue
        t = r / "services" / name / "tests"
        t.mkdir(parents=True)
        (t / "test_x.py").write_text(f"def test_x():\n    assert {ok}\n", encoding="utf-8")
    _git(tmp, "init", "-q", "repo")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "init")
    return r


def _run(repo: Path, out: Path, *extra: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "GATE_REPO": str(repo), "GATE_PYTHON": sys.executable}
    return subprocess.run([BASH, str(GATE), "--out", str(out), *extra], cwd=repo, env=env,
                          capture_output=True, text=True)


def test_plan_is_derived_from_ci_yml():
    env = {**os.environ, "GATE_PYTHON": sys.executable}
    plan = subprocess.run([BASH, str(GATE), "--list"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert plan.returncode == 0, plan.stderr
    text = CI.read_text(encoding="utf-8")
    loop = re.search(r"for s in ([^;]*); do", text[text.index("Test services with local conftest"):]).group(1)
    for svc in loop.replace("\\", " ").split():
        assert f"|services/{svc}\n" in plan.stdout + "\n", svc
    for check in ("verify_sync", "vulture", "topology_lint", "environment_anchors", "tools", "core"):
        assert f"SUITE|{check}|" in plan.stdout, check
    assert "|missing|" not in plan.stdout


def test_passes_and_writes_summary(tmp_path):
    repo = _fake_repo(tmp_path)
    out = tmp_path / "out"
    res = _run(repo, out)
    summary = (out / "summary.txt").read_text(encoding="utf-8")
    assert res.returncode == 0, res.stdout + res.stderr
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    assert f"HEAD={head}" in summary
    assert re.search(r"^PASS alpha rc=0 passed=1 failed=0 errors=0", summary, re.M)
    assert "SKIP ghost (directory missing at this commit)" in summary
    assert summary.rstrip().endswith("RESULT=PASS")


def test_fails_closed_on_a_failing_suite(tmp_path):
    repo = _fake_repo(tmp_path, beta_passes=False)
    out = tmp_path / "out"
    res = _run(repo, out)
    summary = (out / "summary.txt").read_text(encoding="utf-8")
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
    _git(repo, "commit", "-q", "-am", "empty")
    out = tmp_path / "out"
    assert _run(repo, out).returncode != 0
    assert re.search(r"^FAIL beta ", (out / "summary.txt").read_text(encoding="utf-8"), re.M)


def test_ci_yml_points_at_the_in_repo_doc():
    text = CI.read_text(encoding="utf-8")
    assert "comms/GO-LIVE-LOOP.md" not in text
    assert "docs/runbooks/merge-gate.md" in text
    assert (ROOT / "docs" / "runbooks" / "merge-gate.md").is_file()
