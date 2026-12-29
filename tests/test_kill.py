"""`arc kill` stops this project's processes and nothing else: a process id belongs to another program once the one it
was written down for has ended."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from arc import cli, events


@pytest.fixture
def program():
    """program(*code) -> a running process in a session of its own, as `arc run` starts its children."""
    running = []

    def start(code: str = "") -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-c", f"import time, signal; {code}\nprint('up', flush=True); time.sleep(60)"],
            start_new_session=True, stdout=subprocess.PIPE,
        )  # fmt: skip
        assert proc.stdout.readline() == b"up\n"
        threading.Thread(target=proc.wait, daemon=True).start()  # until someone does, an ended process counts as alive
        running.append(proc)
        return proc

    yield start
    for proc in running:
        proc.kill()
        proc.wait()


@pytest.fixture
def runtime(project: Path, monkeypatch) -> Path:
    monkeypatch.chdir(project)
    path = project / ".arc" / "runtime"
    path.mkdir()
    return path


def write(path: Path, content) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(content))


def entry(proc, **changes) -> dict:
    return {"pid": proc.pid, "role": "gateway", "start_time": events._pid_start_time(proc.pid), **changes}


def kill(*args, **options) -> str:
    result = CliRunner().invoke(cli.app, ["kill", *args], **options)
    assert result.exit_code == 0, result.output
    return " ".join(result.output.split())


def ended(proc) -> int | None:
    try:
        return proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        return None


@pytest.mark.parametrize("where", ["arc_run.lock", "arc_run.children.json", "processes/1.json"])
def test_the_program_that_was_written_down_is_stopped(runtime, program, where):
    proc = program()
    write(runtime / where, [entry(proc)] if "children" in where else entry(proc))
    assert "Done" in kill("--yes")
    assert ended(proc) == -signal.SIGTERM
    assert not (runtime / where).exists()


@pytest.mark.parametrize("where", ["arc_run.lock", "arc_run.children.json", "processes/1.json"])
@pytest.mark.parametrize("force", [[], ["--force"]])
def test_another_program_with_the_same_number_is_left_alone(runtime, program, where, force):
    proc = program()
    other = entry(proc, start_time=events._pid_start_time(proc.pid) - 100)
    write(runtime / where, [other] if "children" in where else other)
    assert "nothing to kill" in kill("--yes", *force)
    assert proc.poll() is None


@pytest.mark.parametrize("missing", [{"start_time": None}, "absent"])
def test_without_the_moment_it_started_it_is_named_and_left_alone(runtime, program, missing):
    old, known = program(), program()
    unsure = entry(old)
    if missing == "absent":
        del unsure["start_time"]
    else:
        unsure.update(missing)
    write(runtime / "arc_run.children.json", [unsure, entry(known)])
    output = kill("--yes")
    assert f"Left alone: pid {old.pid} (gateway" in output and f"kill {old.pid}" in output
    assert old.poll() is None and ended(known) == -signal.SIGTERM
    assert (runtime / "arc_run.children.json").exists()  # the only trace of the one left


def test_another_file_may_know_when_it_started(runtime, program):
    proc = program()
    write(runtime / "arc_run.children.json", [entry(proc, start_time=None)])
    write(runtime / "processes" / "1.json", entry(proc))
    assert "Left alone" not in kill("--yes")
    assert ended(proc) == -signal.SIGTERM


def test_it_looks_again_after_the_question(runtime, program, monkeypatch):
    """The number changes hands while the question waits for its answer."""
    proc = program()
    write(runtime / "arc_run.children.json", [entry(proc)])

    def answer(*args, **kwargs):
        monkeypatch.setattr(events, "_pid_start_time", lambda pid: 1)
        return True

    monkeypatch.setattr(cli.typer, "confirm", answer)
    assert f"already gone pid {proc.pid}" in kill()
    assert proc.poll() is None


def test_one_that_does_not_stop_is_killed_only_while_it_is_the_same(runtime, program, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock.append(clock[-1] + 4) or clock[-1])
    stubborn = "signal.signal(signal.SIGTERM, signal.SIG_IGN)"
    proc = program(stubborn)
    write(runtime / "arc_run.children.json", [entry(proc)])
    assert "didn't stop in time" in kill("--yes")
    assert ended(proc) == -signal.SIGKILL

    proc = program(stubborn)
    write(runtime / "arc_run.children.json", [entry(proc)])
    real, asked = events._pid_start_time, []
    # the same twice (found, first signal), then another program
    monkeypatch.setattr(events, "_pid_start_time", lambda pid: asked.append(pid) or (real(pid) if len(asked) < 3 else 1))
    assert "didn't stop in time" not in kill("--yes")
    assert proc.poll() is None


def test_what_a_child_started_stops_with_it(runtime, program):
    proc = program(
        "import subprocess, sys; child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(runtime / 'grandchild')!r}, 'w').write(str(child.pid))"
    )
    grandchild = int((runtime / "grandchild").read_text())
    write(runtime / "arc_run.children.json", [entry(proc)])
    kill("--yes")
    assert ended(proc) == -signal.SIGTERM
    for _ in range(50):
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    raise AssertionError("the grandchild still runs")


@pytest.mark.parametrize("content", ["", "{", "[]", "{}", '[{"pid": "x"}, 5, null]', '{"pid": null}'])
def test_a_damaged_file_is_no_reason_to_fail(runtime, content):
    for name in ("arc_run.lock", "arc_run.children.json"):
        (runtime / name).write_text(content)
    assert "nothing to kill" in kill("--yes")
