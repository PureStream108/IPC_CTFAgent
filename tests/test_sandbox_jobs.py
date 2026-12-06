from __future__ import annotations

import os
import shutil
import shlex
import signal
import subprocess
import tempfile
import time
from contextlib import suppress
from pathlib import Path

import pytest

from backend.sandbox.task_sandbox import (
    JOBS_DIR,
    job_cancel_script,
    job_dir,
    job_launch_script,
    job_probe_script,
    parse_job_probe,
)


def find_bash() -> str | None:
    if os.name == "nt":
        git = shutil.which("git")
        if git:
            root = Path(git).resolve().parent.parent
            for relative in ("bin/bash.exe", "usr/bin/bash.exe"):
                candidate = root / relative
                if candidate.is_file():
                    return str(candidate)
        return None
    return shutil.which("bash")


BASH = find_bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="requires a POSIX bash")

# These two exercise the container's kernel contracts: /proc/<pid>/stat for
# pid-reuse detection and negative-PID process groups for cancellation. Git
# Bash on Windows has neither (the product uses taskkill there instead), so
# running them through it would test the emulation, not the script.
POSIX_KERNEL = pytest.mark.skipif(
    os.name == "nt",
    reason="container job scripts need /proc and POSIX process groups",
)


def posix(path: Path) -> str:
    """Render a local path the way the shell under test sees it.

    In the container every path is already POSIX. On Windows the tests drive
    Git Bash, which needs ``/c/Users/...`` rather than ``C:\\Users\\...``;
    without this the scripts fail on path handling instead of on the quoting
    behaviour they exist to check.
    """
    text = str(path)
    if len(text) > 1 and text[1] == ":":
        return "/" + text[0].lower() + text[2:].replace("\\", "/")
    return text.replace("\\", "/")


def run(script: str, cwd: Path) -> subprocess.CompletedProcess:
    """Run a wrapper script and always reap the whole process tree.

    The wrappers start background work that inherits the shell's stdio. A
    plain subprocess.run(timeout=...) kills only the direct bash and then
    blocks in its second communicate() while the surviving subshell holds the
    pipes open (reproduced on Git Bash for the cancel test). Writing to files
    and killing the tree on expiry keeps this helper bounded.
    """

    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(
            [BASH, "-lc", script], cwd=str(cwd),
            stdin=subprocess.DEVNULL, stdout=out, stderr=err,
            start_new_session=os.name != "nt",
            creationflags=(
                subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            ),
        )
        timed_out = False
        try:
            proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(proc)
        out.seek(0)
        err.seek(0)
        stdout = out.read().decode("utf-8", "replace")
        stderr = err.read().decode("utf-8", "replace")
    if timed_out:
        stderr += chr(10) + "[wrapper timed out after 60s]"
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)


def _kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            capture_output=True, check=False,
        )
    else:
        with suppress(ProcessLookupError):
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=10)


def launch(directory: Path, command: str, cwd: Path) -> subprocess.CompletedProcess:
    return run(job_launch_script(posix(directory), command, posix(cwd)), cwd)


def probe(directory: Path, cwd: Path) -> dict:
    result = run(job_probe_script(posix(directory)), cwd)
    return parse_job_probe(result.stdout)


def wait_for(predicate, timeout=25.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    return None


def test_job_dir_is_inside_the_workspace_volume_and_sanitized():
    assert job_dir("abc123").startswith(JOBS_DIR)
    assert "/" not in job_dir("../../etc/passwd").removeprefix(JOBS_DIR + "/")
    assert ";" not in job_dir("a;rm -rf /")


def test_launch_records_pid_and_real_exit_status(tmp_path):
    directory = tmp_path / "job"
    result = launch(directory, "echo one; sleep 1; echo two; exit 5", tmp_path)
    assert result.returncode == 0, result.stderr
    pid = int(result.stdout.strip().splitlines()[-1])
    assert pid > 0

    early = probe(directory, tmp_path)
    assert early["state"] in {"running", "exited"}

    def completed_job():
        view = probe(directory, tmp_path)
        return view if view["state"] == "exited" else None

    final = wait_for(completed_job)
    assert final is not None, "job never recorded a status"
    assert final["exit_code"] == 5
    assert (directory / "stdout").read_text().split() == ["one", "two"]


def test_launch_survives_a_command_full_of_shell_metacharacters(tmp_path):
    directory = tmp_path / "job"
    command = """printf '%s\\n' "it's \\$HOME; \\`echo hi\\` | done" """
    result = launch(directory, command, tmp_path)
    assert result.returncode == 0, result.stderr

    assert wait_for(
        lambda: probe(directory, tmp_path)["state"] == "exited"
    ), "job never exited"
    written = (directory / "stdout").read_text()
    assert "it's $HOME; `echo hi` | done" in written


def test_launch_does_not_let_a_command_escape_into_the_wrapper(tmp_path):
    directory = tmp_path / "job"
    marker = tmp_path / "escaped"
    command = f"echo safe' ; touch {posix(marker)} ; echo '"
    launch(directory, command, tmp_path)
    wait_for(lambda: probe(directory, tmp_path)["state"] == "exited")
    assert not marker.exists(), "command text escaped the wrapper quoting"


def test_a_vanished_process_without_a_status_file_reads_as_lost(tmp_path):
    directory = tmp_path / "job"
    directory.mkdir()
    (directory / "pid").write_text("2147483646")
    state = probe(directory, tmp_path)
    assert state["state"] == "lost"
    assert state["exit_code"] is None


@POSIX_KERNEL
def test_cancel_kills_the_whole_process_group(tmp_path):
    directory = tmp_path / "job"
    child_marker = tmp_path / "child-alive"
    command = (
        f"( while true; do touch {shlex.quote(posix(child_marker))}; sleep 1; done ) & "
        "wait"
    )
    launch(directory, command, tmp_path)
    assert wait_for(lambda: child_marker.exists()), "child never started"

    assert run(job_cancel_script(posix(directory)), tmp_path).returncode == 0
    child_marker.unlink()
    time.sleep(3)
    assert not child_marker.exists(), "a descendant survived job_cancel"


def test_cancel_reports_failure_when_there_is_no_pid_file(tmp_path):
    directory = tmp_path / "missing"
    directory.mkdir()
    assert run(job_cancel_script(posix(directory)), tmp_path).returncode == 1


def test_probe_parsing_distinguishes_the_three_states():
    assert parse_job_probe("pid=12 status=0 alive=no stdout=5 stderr=0") == {
        "state": "exited", "exit_code": 0, "pid": 12,
        "stdout_bytes": 5, "stderr_bytes": 0,
    }
    assert parse_job_probe("pid=12 status= alive=yes stdout=5 stderr=1")["state"] == "running"
    assert parse_job_probe("pid=12 status= alive=no stdout=0 stderr=0")["state"] == "lost"
    signalled = parse_job_probe("pid=12 status=-9 alive=no stdout=0 stderr=0")
    assert signalled["state"] == "exited"
    assert signalled["exit_code"] == -9


@POSIX_KERNEL
def test_a_recycled_pid_is_not_mistaken_for_the_original_job(tmp_path):
    """A container restart resets pids, so pid alone is not identity.

    Without the start-time check a stale pid file that happens to match some
    unrelated process makes a long-dead job report as still running forever -
    and the model keeps polling output that will never grow.
    """
    directory = tmp_path / "job"
    launch(directory, "sleep 30", tmp_path)
    live = probe(directory, tmp_path)
    assert live["state"] == "running"
    assert (directory / "starttime").read_text().strip(), "no start time recorded"

    (directory / "starttime").write_text("1\n")
    assert probe(directory, tmp_path)["state"] == "lost"

    run(job_cancel_script(posix(directory)), tmp_path)


def test_a_missing_start_time_does_not_downgrade_a_live_job(tmp_path):
    """Unknown identity must not turn a running job into a lost one.

    The start time comes from /proc, which may be unreadable. Preferring
    "lost" there would abandon work that is genuinely still running.
    """
    directory = tmp_path / "job"
    launch(directory, "sleep 30", tmp_path)
    (directory / "starttime").write_text("")
    assert probe(directory, tmp_path)["state"] == "running"
    run(job_cancel_script(posix(directory)), tmp_path)
