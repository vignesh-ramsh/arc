"""`arc run` for real, in a terminal of its own: what is left of it when that terminal goes away, and what `arc kill` finds
(see arc.testing; needs ARC_TEST_PG_DSN and the plugins beside this folder)."""

import json
import os
import pty
import select
import signal
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from arc import events
from arc.testing import arc_command, live_project

PLUGINS = Path(__file__).parents[2] / "plugins"


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    with live_project(tmp_path_factory.mktemp("run"), PLUGINS, ("pgdb", "redix", "gateway", "lineup", "relay")) as project:
        project.arc("settings", "set", "gateway_workers", "2")
        project.arc("settings", "set", "lineup_workers", "1")
        yield project


class Run:
    """`arc run` in a terminal: `close()` is the user closing its window."""

    def __init__(self, project, *before):
        self.root = project.root
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        self.terminal, inside = pty.openpty()
        self.output = b""
        self.proc = subprocess.Popen(
            [*before, arc_command(), "run", "--port", str(self.port)], cwd=project.root, env=project.env,
            stdin=inside, stdout=inside, stderr=inside, preexec_fn=lambda: (os.setsid(), take_terminal()),
        )  # fmt: skip
        os.close(inside)
        self.closing = threading.Event()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.wait_for(self.answers, 60, "to answer")
        self.children = json.loads((self.root / ".arc" / "runtime" / "arc_run.children.json").read_text())
        # the gateway and its two workers, the job worker, the scheduler: on a busy computer the last ones come later
        self.wait_for(lambda: len(self._find()) >= 5, 30, "to start all its processes")
        self.pids = self._find()

    def _find(self):
        return {child["pid"] for child in self.children} | {p["pid"] for p in events.list_processes(self.root)}

    def _read(self):
        while not self.closing.is_set():
            try:
                if select.select([self.terminal], [], [], 0.1)[0]:
                    self.output += os.read(self.terminal, 65536)
            except OSError:
                return

    def wait_for(self, true, seconds, what):
        end = time.monotonic() + seconds
        while not true():
            assert time.monotonic() < end, f"arc run took too long {what}:\n{self.output.decode(errors='replace')[-3000:]}"
            time.sleep(0.1)

    def answers(self):
        try:
            return urllib.request.urlopen(f"http://127.0.0.1:{self.port}/healthz", timeout=2).status == 200
        except OSError:
            return False

    def close(self):
        self.closing.set()
        self.reader.join()  # macOS never returns from closing a terminal that is being read
        os.close(self.terminal)

    def left(self):
        return {pid for pid in self.pids if events._pid_alive(pid)}

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            self.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        for child in getattr(self, "children", []):
            if events._process_matches(child["pid"], child.get("start_time")):
                os.killpg(child["pid"], signal.SIGKILL)


def take_terminal():
    import fcntl
    import termios

    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


@pytest.fixture
def start(project):
    runs = []

    def start(*before):
        runs.append(Run(project, *before))
        return runs[-1]

    yield start
    for run in runs:
        run.stop()


def test_closing_the_terminal_stops_everything(start):
    run = start()
    run.close()
    run.proc.wait(timeout=20)
    run.wait_for(lambda: not run.left(), 10, "to stop its children")
    assert not run.answers()
    runtime = run.root / ".arc" / "runtime"
    assert not (runtime / "arc_run.lock").exists() and not (runtime / "arc_run.children.json").exists()


def test_under_nohup_it_goes_on_without_its_terminal(start):
    run = start("nohup")
    run.close()
    time.sleep(3)
    assert run.proc.poll() is None and run.answers() and run.left() == run.pids
    run.proc.send_signal(signal.SIGTERM)
    assert run.proc.wait(timeout=20) == 0
    run.wait_for(lambda: not run.left(), 10, "to stop its children")


def test_kill_finds_the_children_of_a_run_that_died(start, project):
    run = start()
    for child in run.children:
        assert child["start_time"] == events._pid_start_time(child["pid"])
    run.proc.kill()
    run.proc.wait()
    assert run.left() == run.pids  # the reason `arc kill` exists
    bystander = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        path = run.root / ".arc" / "runtime" / "arc_run.children.json"
        path.write_text(json.dumps([*run.children, {"pid": bystander.pid, "role": "gateway", "start_time": 1}]))
        output = project.arc("kill", "--yes")
        assert "Done" in output and str(bystander.pid) not in output
        run.wait_for(lambda: not run.left(), 5, "to stop")
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait()


def test_ctrl_c_still_stops_it(start):
    run = start()
    os.write(run.terminal, b"\x03")
    assert run.proc.wait(timeout=20) == 0
    run.wait_for(lambda: not run.left(), 10, "to stop its children")
    assert b"stopping" in run.output
