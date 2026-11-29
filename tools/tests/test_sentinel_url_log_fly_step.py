"""The Fly deploy step of the sentinel URL log check stops the deploy on any failure (tools/image_checks).

A stand-in for flyctl runs the real wrapper script: it "puts" files by recording them, and runs the remote command in a
local shell with `python` replaced by a stand-in whose exit status the test chooses. No network, no Fly.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WRAPPER = ROOT / "tools" / "image_checks" / "sentinel_url_log_fly.sh"
CASES = "sentinel_url_log_cases.py"
TRANSPORT = "sentinel_url_log_transport.py"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(
    BASH is None or os.name == "nt", reason="needs a POSIX bash"
)

FAKE_FLY = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_DIR/calls"
if [ "$1 $2" = "machine list" ]; then
  [ "${NO_LIST:-}" = 1 ] && exit 1
  printf '%s' "$MACHINES"
  exit 0
fi
if [ "$2" = sftp ]; then
  case "$4" in *"${FAIL_PUT:-nothing}") exit 1 ;; esac
  mkdir -p "$FAKE_DIR/machine/tmp" && cp "$4" "$FAKE_DIR/machine$5"
  [ "${CHANGE_ON_PUT:-}" = "${4##*/}" ] && echo "# changed" >> "$FAKE_DIR/machine$5"
  exit 0
fi
[ -n "${HANG:-}" ] && sleep "$HANG"
while [ $# -gt 0 ]; do [ "$1" = -C ] && { cmd=$2; break; }; shift; done
[ "${NO_SESSION:-}" = 1 ] && { echo "Error: could not connect"; exit 1; }
PATH="$FAKE_DIR/bin:$PATH" sh -c "$(printf '%s' "$cmd" | sed "s#/tmp/sentinel#$FAKE_DIR/machine/tmp/sentinel#g")" | sed "s#$FAKE_DIR/machine##"
exit "${SSH_EXIT:-0}"
"""

FAKE_PYTHON = """#!/usr/bin/env bash
file=${2##*/}
echo "RESULT stand-in for $file"
case "$file" in
  "${FAIL_CHECK:-nothing}") exit "${FAIL_STATUS:-1}" ;;
esac
exit 0
"""


def run(tmp_path: Path, **env: str) -> tuple[int, str, list[str]]:
    (tmp_path / "bin").mkdir(exist_ok=True)
    for path, body in (
        (tmp_path / "fly", FAKE_FLY),
        (tmp_path / "bin" / "python", FAKE_PYTHON),
    ):
        path.write_text(body, encoding="utf-8", newline="\n")
        path.chmod(0o755)
    calls = tmp_path / "calls"
    calls.write_text("", encoding="utf-8")
    done = subprocess.run(
        [str(BASH), str(WRAPPER), "app-name", "machine-id"],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            **os.environ,
            "FLY": str(tmp_path / "fly"),
            "FAKE_DIR": str(tmp_path),
            "MACHINES": '[{"id": "machine-id", "config": {"image": "x"}}]',
            **env,
        },
        check=False,
    )
    return (
        done.returncode,
        done.stdout + done.stderr,
        calls.read_text(encoding="utf-8").splitlines(),
    )


def test_both_checks_passing_is_the_only_way_to_exit_zero(tmp_path: Path) -> None:
    code, out, calls = run(tmp_path)
    assert code == 0, out
    assert "sentinel URL log check PASSED" in out
    assert [c.split()[1] for c in calls] == [
        "list",
        "sftp",
        "console",
        "sftp",
        "console",
    ]
    assert all("--machine machine-id" in c and "-a app-name" in c for c in calls[1:])


@pytest.mark.parametrize(
    "machines",
    [
        '[{"id": "machine-id", "config": {"services": [{"internal_port": 8080}]}}]',
        '[{"id": "machine-id", "config": {"mounts": [{"volume": "v"}]}}]',
        '[{"id": "machine-id"}]',
        '[{"id": "other", "config": {}}]',
        "[]",
        "not json",
        "",
    ],
)
def test_nothing_is_put_on_a_machine_that_is_not_shown_to_be_a_smoke_machine(
    tmp_path: Path, machines: str
) -> None:
    code, out, calls = run(tmp_path, MACHINES=machines)
    assert code == 1 and "do not deploy" in out, out
    assert [c.split()[1] for c in calls] == ["list"]


def test_an_unreadable_machine_list_stops(tmp_path: Path) -> None:
    code, out, calls = run(tmp_path, NO_LIST="1")
    assert code == 1 and "machine list could not be read" in out
    assert len(calls) == 1


@pytest.mark.parametrize("changed", [CASES, TRANSPORT])
def test_a_file_that_differs_on_the_machine_stops(tmp_path: Path, changed: str) -> None:
    code, out, _ = run(tmp_path, CHANGE_ON_PUT=changed)
    assert (
        code == 1 and f"STOP: {changed} on the machine does not show the digest" in out
    )
    assert "PASSED" not in out


def test_a_call_that_hangs_stops_at_the_time_limit(tmp_path: Path) -> None:
    code, out, _ = run(tmp_path, HANG="20", FLY_TIMEOUT="2")
    assert code == 1 and "no answer within 2s" in out and "PASSED" not in out


@pytest.mark.parametrize("failing", [CASES, TRANSPORT])
@pytest.mark.parametrize("status", ["1", "2", "139"])
def test_a_failing_check_stops_even_when_ssh_exits_zero(
    tmp_path: Path, failing: str, status: str
) -> None:
    code, out, calls = run(
        tmp_path, FAIL_CHECK=failing, FAIL_STATUS=status, SSH_EXIT="0"
    )
    assert code == 1, out
    assert f"STOP: {failing} did not report exit 0 (CHECK_EXIT={status})" in out
    assert "PASSED" not in out
    assert len(calls) == (3 if failing == CASES else 5)


def test_no_exit_line_stops(tmp_path: Path) -> None:
    code, out, _ = run(tmp_path, NO_SESSION="1")
    assert code == 1 and "does not show the digest" in out and "PASSED" not in out


def test_a_file_that_cannot_be_put_stops_before_anything_runs(tmp_path: Path) -> None:
    code, out, calls = run(tmp_path, FAIL_PUT=CASES)
    assert code == 1 and "could not be put" in out
    assert len(calls) == 2


def test_a_passing_report_counts_even_when_the_ssh_command_exits_nonzero(
    tmp_path: Path,
) -> None:
    code, out, _ = run(
        tmp_path, SSH_EXIT="1"
    )  # seen with flyctl on Windows after a successful command
    assert code == 0, out


def test_the_runbook_names_the_wrapper() -> None:
    text = (ROOT / "docs" / "runbooks" / "fly-redeploy-checklist.md").read_text(
        encoding="utf-8"
    )
    assert "tools/image_checks/sentinel_url_log_fly.sh" in text
