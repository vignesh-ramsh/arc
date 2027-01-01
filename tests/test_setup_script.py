"""setup.sh for one user, without root: on a simulated Linux and on this machine's own bash. The tools it calls (uname,
id, git, uv) are stand-ins; what is checked is where it writes and what it asks an administrator for."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "setup.sh"


@pytest.fixture
def machine(tmp_path):
    """run(os, uid, without=...) -> the finished process; its home is tmp_path/home."""
    home, tools = tmp_path / "home", tmp_path / "tools"
    home.mkdir()
    tools.mkdir()
    (home / ".bashrc").write_text("# mine\n")

    def tool(name, body):
        (tools / name).write_text(f"#!/bin/bash\n{body}\n")
        (tools / name).chmod(0o755)

    for name in ("bash", "sh", "dirname", "basename", "mkdir", "ln", "readlink", "touch", "grep", "cat", "ls", "chmod", "rm"):
        (tools / name).symlink_to(shutil.which(name))
    tool("python3.12", "echo Python 3.12")
    tool("git", 'if [ "$1" = clone ]; then mkdir -p "${@: -1}/.git"; else echo "git version 2"; fi')
    tool(
        "uv",
        f'''case "$1" in
venv) mkdir -p "$2/bin"; ln -s "{sys.executable}" "$2/bin/python" ;;
pip) printf '#!/bin/bash\\necho arc\\n' > "$(dirname "$4")/arc"; chmod +x "$(dirname "$4")/arc" ;;
*) echo "uv 1" ;;
esac''',
    )
    tool("apt-get", f'echo "$@" >> "{tmp_path}/apt"')
    tool("crontab", "true")

    def run(system="Linux", uid=1000, without=(), **env):
        tool("uname", f"echo {system}")
        tool("id", f"echo {uid}")
        for name in without:
            (tools / name).unlink()
        env = {"HOME": str(home), "PATH": str(tools), "ARC_KERNEL_REPO": "/some/repo", "SHELL": "/bin/bash", **env}
        done = subprocess.run([shutil.which("bash"), str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
        return done, done.stdout + done.stderr

    run.home, run.apt = home, tmp_path / "apt"
    return run


def test_linux_without_root_installs_under_home(machine):
    done, output = machine()
    assert done.returncode == 0, output
    assert (machine.home / ".local/share/arc/kernel/.git").is_dir()
    assert os.access(machine.home / ".local/bin/arc", os.X_OK) and os.access(machine.home / ".local/bin/uv", os.X_OK)
    assert not machine.apt.exists()


def test_a_new_terminal_finds_arc_and_a_second_run_adds_nothing(machine):
    machine()
    first = (machine.home / ".bashrc").read_text()
    done, output = machine()
    assert done.returncode == 0, output
    assert (machine.home / ".bashrc").read_text().split() == first.split()
    assert first.startswith("# mine\n") and first.count("export ARC_KERNEL_REPO") == 1
    seen = subprocess.run(
        ["/bin/bash", "-c", '. "$HOME/.bashrc"; command -v arc; echo "$ARC_KERNEL_REPO"'],
        env={"HOME": str(machine.home), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True,
    )  # fmt: skip
    assert seen.stdout.split() == [str(machine.home / ".local/bin/arc"), "/some/repo"]


def test_what_only_an_administrator_can_install_is_asked_for_and_not_tried(machine):
    done, output = machine(without=["crontab"])
    assert done.returncode == 0 and "sudo apt-get install cron" in output  # Arc works without it
    done, output = machine(without=["git"])
    assert done.returncode == 1 and "sudo apt-get install git" in output
    assert not machine.apt.exists()


def test_a_mac_still_refuses_root(machine):
    done, output = machine("Darwin", uid=0)
    assert done.returncode == 1 and "not root" in output


def test_the_repository_must_be_named(machine):
    done, output = machine(ARC_KERNEL_REPO="")
    assert done.returncode == 1 and "ARC_KERNEL_REPO is not set" in output
