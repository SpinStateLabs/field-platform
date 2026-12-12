"""The merge-step re-check of a GX10 gate run (scripts/ci/gx10_merge_check.sh, docs/runbooks/merge-gate.md).

It reads a gate run's summary.txt and the run's checkout and exits 0 only when: the last line is exactly
RESULT=PASS (one RESULT= line, no FAIL line); HEAD= equals the expected full sha; test_mode=0,
python_required=3.12 and dirty_files=0 (one line each); the checkout's HEAD is still the expected one; and
`git status --porcelain --ignored --untracked-files=all` there is empty. Exit 1 on any failure (all listed),
2 on a usage error. The summary files here are written by hand: a real gate run in this rig has test_mode=1 and
the interpreter of the CI matrix, which is exactly what the check must refuse. Needs bash and git."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / "scripts" / "ci" / "gx10_merge_check.sh"
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None or shutil.which("git") is None, reason="bash or git not available")

_ENV_DROP = ("BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS")


def _env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k not in _ENV_DROP}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@users.noreply.github.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@users.noreply.github.com")
    return env


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env=_env()).stdout.strip()


def _run_dir(tmp: Path, lines: list[str] | None = None) -> tuple[Path, Path, str]:
    """<tmp>/repo (one commit, clean), <tmp>/out/summary.txt (a passing summary unless `lines` is given)."""
    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (repo / "a.txt").write_text("a", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    head = _git(repo, "rev-parse", "HEAD")
    out = tmp / "out"
    out.mkdir()
    (out / "summary.txt").write_text("\n".join(lines if lines is not None else _good(head)) + "\n",
                                     encoding="utf-8", newline="\n")
    return repo, out, head


def _good(head: str) -> list[str]:
    return [f"HEAD={head}", "started=2026-12-12T00:00:00Z", "dirty_files=0", "python_required=3.12", "test_mode=0",
            "install rc=0 secs=1 python=Python 3.12.3", "PASS core rc=0 passed=3 failed=0 errors=0 skipped=0 secs=1",
            "suites_planned=1 suites_in_summary=1", "pyc_purged=0 leftovers_killed=0",
            "finished=2026-12-12T00:01:00Z", "RESULT=PASS"]


def _check(out: Path, head: str, repo: Path | None = None) -> subprocess.CompletedProcess:
    args = [BASH, str(CHECK), str(out), head] + ([str(repo)] if repo is not None else [])
    return subprocess.run(args, capture_output=True, text=True, env=_env(), stdin=subprocess.DEVNULL)


def test_a_clean_passing_run_passes(tmp_path):
    repo, out, head = _run_dir(tmp_path)
    res = _check(out, head)                     # the repo defaults to <out>/../repo
    assert res.returncode == 0, res.stdout + res.stderr
    assert res.stdout.rstrip().endswith("MERGE_CHECK=PASS") and not any(ln.startswith("FAIL") for ln in res.stdout.splitlines())
    assert _check(out, head, repo).returncode == 0


@pytest.mark.parametrize("edit", [
    lambda L, h: L[:-1] + ["RESULT=FAIL (1)"],                          # the run failed
    lambda L, h: L[:-1] + ["RESULT=PASS ", ],                           # not exactly RESULT=PASS
    lambda L, h: L + ["extra line after the result"],                   # RESULT=PASS is not the last line
    lambda L, h: L + [""],                                              # an empty last line
    lambda L, h: ["RESULT=PASS"] + L,                                   # a second RESULT= line
    lambda L, h: L[:-1] + ["FAIL tree_changed: 1 path(s) differ", "RESULT=PASS"],   # a FAIL line above a PASS
    lambda L, h: [f"HEAD={'0' * 40}"] + L[1:],                          # another HEAD
])
def test_a_summary_that_is_not_a_clean_pass_is_refused(tmp_path, edit):
    repo, out, head = _run_dir(tmp_path)
    lines = edit(_good(head), head)
    (out / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    res = _check(out, head)
    assert res.returncode == 1, res.stdout + res.stderr
    assert "MERGE_CHECK=FAIL" in res.stdout and "MERGE_CHECK=PASS" not in res.stdout


@pytest.mark.parametrize("old,new", [
    ("test_mode=0", "test_mode=1"),
    ("python_required=3.12", "python_required=3.14"),
    ("dirty_files=0", "dirty_files=2"),
])
def test_a_test_rig_wrong_interpreter_or_dirty_start_is_never_a_merge_result(tmp_path, old, new):
    repo, out, head = _run_dir(tmp_path)
    lines = [new if ln == old else ln for ln in _good(head)]
    assert lines != _good(head)
    (out / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    res = _check(out, head)
    assert res.returncode == 1 and f"FAIL {old.split('=')[0]}=" in res.stdout, res.stdout


@pytest.mark.parametrize("key", ["test_mode", "python_required", "dirty_files", "HEAD"])
def test_a_missing_or_duplicated_key_line_is_refused(tmp_path, key):
    repo, out, head = _run_dir(tmp_path)
    good = _good(head)
    line = next(ln for ln in good if ln.startswith(key + "="))
    for variant in ([ln for ln in good if ln != line], good[:1] + [line] + good[1:]):
        (out / "summary.txt").write_text("\n".join(variant) + "\n", encoding="utf-8", newline="\n")
        assert _check(out, head).returncode == 1, variant


def test_the_expected_head_must_match_the_summary_and_the_checkout(tmp_path):
    repo, out, head = _run_dir(tmp_path)
    other = "1" * 40
    assert _check(out, other).returncode == 1                           # neither the summary nor the repo is at `other`
    (out / "summary.txt").write_text("\n".join(_good(other)) + "\n", encoding="utf-8", newline="\n")
    res = _check(out, other)                                           # the summary says `other`; the checkout does not
    assert res.returncode == 1 and "repo HEAD is" in res.stdout, res.stdout


def test_a_checkout_whose_head_moved_after_the_run_is_refused(tmp_path):
    repo, out, head = _run_dir(tmp_path)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "moved after the gate")
    res = _check(out, head)
    assert res.returncode == 1 and "repo HEAD is" in res.stdout, res.stdout


@pytest.mark.parametrize("rel,text", [
    ("stray.txt", "untracked"),            # `?? stray.txt`
    ("ignored.txt", "ignored"),            # `!! ignored.txt`: only --ignored shows it
    ("sub/deep/leftover.pyc", "bytecode"),  # an untracked file in a new directory is listed by file
])
def test_a_file_left_in_the_checkout_is_refused(tmp_path, rel, text):
    repo, out, head = _run_dir(tmp_path)
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")
    res = _check(out, head)
    assert res.returncode == 1 and "git status --porcelain --ignored lists" in res.stdout, res.stdout
    assert Path(rel).name in res.stdout                                  # the path is shown


def test_a_modified_tracked_file_is_refused(tmp_path):
    repo, out, head = _run_dir(tmp_path)
    (repo / "a.txt").write_text("changed", encoding="utf-8")
    assert _check(out, head).returncode == 1


def test_a_missing_summary_or_checkout_is_refused(tmp_path):
    repo, out, head = _run_dir(tmp_path)
    (out / "summary.txt").unlink()
    res = _check(out, head)
    assert res.returncode == 1 and "summary.txt: not found" in res.stdout
    res = _check(tmp_path / "no-such-out", head, tmp_path / "no-such-repo")
    assert res.returncode == 1 and "not a git checkout" in res.stdout
    plain = tmp_path / "plain"
    plain.mkdir()
    assert _check(out, head, plain).returncode == 1                      # a directory that is not a checkout


def test_a_usage_error_is_status_2(tmp_path):
    repo, out, head = _run_dir(tmp_path)
    for args in ([str(out)], [str(out), "main"], [str(out), head.upper()], [str(out), head[:12]], [str(out), ""]):
        res = subprocess.run([BASH, str(CHECK), *args], capture_output=True, text=True, env=_env(),
                             stdin=subprocess.DEVNULL)
        assert res.returncode == 2, (args, res.stdout, res.stderr)
        assert "MERGE_CHECK=PASS" not in res.stdout


def test_a_pre_set_git_dir_does_not_redirect_the_check(tmp_path):
    repo, out, head = _run_dir(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    env = {**_env(), "GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}
    res = subprocess.run([BASH, str(CHECK), str(out), head], capture_output=True, text=True, env=env,
                         stdin=subprocess.DEVNULL)
    assert res.returncode == 0, res.stdout + res.stderr
