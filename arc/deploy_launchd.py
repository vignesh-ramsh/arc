"""
arc.deploy_launchd
------------------
The macOS half of `arc deploy dev` and `arc deploy prod`: the same one-process-per-job layout that arc.deploy writes as
systemd units, written as launchd LaunchAgents instead.

  * one `~/Library/LaunchAgents/<label>.plist` per process (log writer, gateway, each worker,
    scheduler), `RunAtLoad` + `KeepAlive`, so every process starts when the user logs in and launchd
    starts exactly the one that died, `ThrottleInterval` seconds later;
  * "enabled" means launchd's own enable flag (`launchctl enable`) plus the service being bootstrapped
    into the user's `gui/<uid>` domain. Written-but-not-enabled plists are `launchctl disable`d at once,
    otherwise launchd would load them at the next login: the same "written, stopped, unmanaged" default
    `arc deploy dev` has with systemd;
  * a LaunchAgent runs from login, not from power-on (a LaunchDaemon would, but needs root). It is the
    macOS counterpart of `systemctl --user enable` + `loginctl enable-linger` as far as a no-root
    command can reach.

What launchd has no equivalent of, and so is not reproduced: the systemd sandbox, `After=` ordering (every
process already tolerates the log writer being late), and the start limit (a crash-looping process is
restarted every ThrottleInterval seconds for as long as it keeps crashing).

Everything here is pure or takes the label list; arc.deploy owns the Scope and calls in.
"""

from __future__ import annotations

import os
import plistlib
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

#: Marker keys inside every plist we write: how a later run recognises what is its own (never a guess
#: from the file name), and which project it belongs to.
KEY_BASE = "ARCManagedBase"
KEY_ROOT = "ARCProjectRoot"

#: launchd's own minimum between two starts of one job is 10 s; this is what we ask for (the systemd
#: units use RestartSec=3).
THROTTLE_SECONDS = 3
#: Seconds launchd waits after SIGTERM before SIGKILL (systemd's TimeoutStopSec=30).
EXIT_TIMEOUT_SECONDS = 30

_SYSTEM_PATH = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")


class LaunchdError(RuntimeError):
    pass


def domain() -> str:
    """The launchd domain of the logged-in user's GUI session, where LaunchAgents live."""
    return f"gui/{os.getuid()}"


def label_of(plist_name: str) -> str:
    return plist_name[: -len(".plist")] if plist_name.endswith(".plist") else plist_name


def plist_name(label: str) -> str:
    return f"{label}.plist"


def build_plist(
    *,
    label: str,
    base: str,
    project_root: Path,
    argv: list[str],
    env: dict[str, str],
    log_path: Path,
) -> str:
    """One process as a launchd property list. `argv` is the arc binary and its arguments: the same
    process the systemd unit's ExecStart runs."""
    path = os.pathsep.join(dict.fromkeys([str(Path(argv[0]).parent), *_SYSTEM_PATH]))
    body = {
        "Label": label,
        KEY_BASE: base,
        KEY_ROOT: str(project_root),
        "ProgramArguments": argv,
        "WorkingDirectory": str(project_root),
        "EnvironmentVariables": {"PATH": path, **env},
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": THROTTLE_SECONDS,
        "ExitTimeOut": EXIT_TIMEOUT_SECONDS,
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
    }
    return plistlib.dumps(body, sort_keys=False).decode("utf-8")


def read_plist(path: Path) -> dict | None:
    try:
        with path.open("rb") as fh:
            data = plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    return data if isinstance(data, dict) else None


def arguments_of(data: dict) -> str | None:
    """What follows the arc binary on a plist's command line (`gateway serve --port ...`), the shape
    arc.deploy parses a unit's ExecStart into."""
    argv = data.get("ProgramArguments")
    if not isinstance(argv, list) or len(argv) < 2 or not all(isinstance(a, str) for a in argv):
        return None
    return " ".join(argv[1:])


# --------------------------------------------------------------------------- #
# talking to launchctl
# --------------------------------------------------------------------------- #
def _run(*args: str, capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=capture, text=True)


def _must(*args: str) -> None:
    result = _run(*args)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        raise LaunchdError(
            f"launchctl {' '.join(args)} exited with code {result.returncode}"
            + (f": {detail[0]}" if detail else ".")
        )


def is_loaded(label: str) -> bool:
    return _run("print", f"{domain()}/{label}").returncode == 0


def disabled_overrides() -> dict[str, bool]:
    """{label: is_disabled} for every service launchd has an enable/disable override for."""
    result = _run("print-disabled", domain())
    if result.returncode != 0:
        return {}
    return {m.group(1): m.group(2) == "disabled" for m in re.finditer(r'"([^"]+)"\s*=>\s*(enabled|disabled)', result.stdout)}


def stop(label: str, *, system: bool = False) -> None:
    """Unload a service (best effort: not loaded is not an error). `system`: a LaunchDaemon, which needs root."""
    _run("bootout", f"{'system' if system else domain()}/{label}")


def start(label: str, plist: Path) -> None:
    """Enable the service, load it fresh (so new plist content is read) and let RunAtLoad start it."""
    _must("enable", f"{domain()}/{label}")
    stop(label)
    _must("bootstrap", domain(), str(plist))


def keep_off(labels: list[str]) -> None:
    """Make launchd leave services it has never been told about alone at the next login. A service that
    already has an enable/disable override is left as the operator set it."""
    known = disabled_overrides()
    for label in labels:
        if label not in known:
            _run("disable", f"{domain()}/{label}")


def restart(label: str) -> None:
    """Kill and relaunch one loaded service."""
    result = _run("kickstart", "-k", f"{domain()}/{label}")
    if result.returncode != 0:
        raise LaunchdError(
            f"{label} is not running under launchd (launchctl kickstart exited {result.returncode}); "
            f"enable it with `arc deploy dev --enable`."
        )


@dataclass(frozen=True)
class Job:
    loaded: bool
    state: str = ""  # launchd's own word: running, waiting, xpcproxy, ...
    pid: int = 0
    runs: int = 0
    last_exit: int | None = None


def inspect(label: str) -> Job:
    result = _run("print", f"{domain()}/{label}")
    if result.returncode != 0:
        return Job(False)
    text = result.stdout

    def field(name: str) -> str | None:
        m = re.search(rf"^\t{re.escape(name)} = (.+)$", text, re.MULTILINE)
        return m.group(1).strip() if m else None

    def number(name: str) -> int | None:
        value = field(name)
        m = re.match(r"-?\d+", value or "")
        return int(m.group(0)) if m else None

    return Job(True, field("state") or "", number("pid") or 0, number("runs") or 0, number("last exit code"))
