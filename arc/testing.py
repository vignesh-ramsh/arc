"""Run a plugin's checks against a real, throw-away project: its own PostgreSQL database, its own Redis, its own copy of
the plugins. Nothing of the project you are working in is read or written.

A plugin's `tests/test_live.py` starts the project and runs the scripts in `tests/live/` in it, each in a process of its
own (`arc.boot()` is once per process, and the other tests put fakes in `arc`):

    @pytest.fixture(scope="module")
    def project(tmp_path_factory):
        with live_project(tmp_path_factory.mktemp("live"), Path(__file__).parents[2]) as project:
            yield project

    def test_live(project):
        project.run(Path(__file__).parent / "live" / "sign_in.py")

Needs ARC_TEST_PG_DSN (databases are created and dropped beside the one it names) and valkey-server or redis-server;
skipped otherwise. Every project has one extra plugin, `trial`: the tables `trialorder`, `trialnote` and `trialline`, and the jobs in
TRIAL_JOBS below.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import tomllib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

PLUGINS = ("pgdb", "redix", "gateway", "lineup", "relay", "mail", "filer", "authn", "admin")

_NOT_COPIED = shutil.ignore_patterns(".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", "ui", "tests", "docs")

_TABLES = {
    "TrialOrder": [
        {"id": "AA01", "name": "number", "type": "STRING", "length": 40, "required": True, "unique": True},
        {"id": "AA02", "name": "customer", "type": "STRING", "length": 80},
    ],
    "TrialNote": [
        {"id": "AA01", "name": "title", "type": "STRING", "length": 80, "required": True, "unique": True},
        {"id": "AA02", "name": "notes", "type": "TEXT"},
    ],
    "TrialLine": [
        {"id": "AA01", "name": "note", "type": "REFERENCE", "target": "TrialNote"},
        {"id": "AA02", "name": "note_title", "type": "REFERENCE", "target": "TrialNote", "target_field": "title"},
        {"id": "AA03", "name": "item", "type": "STRING", "length": 40},
        {"id": "AA04", "name": "day", "type": "DATE"},
        {"id": "AA05", "name": "due", "type": "DATETIME"},
        {"id": "AA06", "name": "starts", "type": "TIME"},
        {"id": "AA07", "name": "price", "type": "DECIMAL", "precision": 10, "scale": 2},
        {"id": "AA08", "name": "weight", "type": "FLOAT"},
    ],
}

_TRIAL = '''from pathlib import Path


def register(kernel):
    kernel.get("pgdb").register_model(Path(__file__).parent.parent / "schemas")
    kernel.get("pgdb").register_routines(Path(__file__).parent.parent / "routines")
    if kernel.has("relay"):
        kernel.get("relay").register_tasks(Path(__file__).parent / "tasks")
    kernel.export("trial", object(), requires=["pgdb"], optional_requires=["relay"])
'''

TRIAL_NIGHTLY = '''"""A scheduled job. Its schedule never comes round during a test."""

import asyncio
import uuid

import arc


@arc.relay.task(queue="default", cron="0 0 29 2 *")
async def nightly(seconds=3):
    """Leaves a note only when it reaches its end."""
    await asyncio.sleep(seconds)
    await arc.relay.save("trialnote", {"title": f"nightly {uuid.uuid4()}"})
'''

TRIAL_JOBS = '''"""Functions to run as a job, a command or a stream. Rows are named "<n>-a", "<n>-b", ..."""

import asyncio
import os
import signal

import arc
import typer


async def add(number, **options):
    return await arc.relay.save("trialorder", {"number": number, "customer": "t"}, **options)


async def refused():
    await arc.relay.save("trialnote", {"title": None})


async def two(n):
    await add(n + "-a")
    await add(n + "-b")


async def second_fails(n):
    await add(n + "-a")
    await refused()


async def one_on_its_own(n):
    await add(n + "-a", new_transaction=True)
    await add(n + "-b")
    await refused()


async def child(n):
    await add(n + "-c")


async def queues_a_job(n):
    await add(n + "-a")
    arc.relay.enqueue(child, n)


async def queues_a_job_then_fails(n):
    await add(n + "-a")
    arc.relay.enqueue(child, n)
    await refused()


async def row_by_row(n):
    for i in range(5):
        await add(f"{n}-{i}", new_transaction=True)
        if i == 2:
            await refused()


async def slow(n):
    await add(n + "-a")
    await asyncio.sleep(4)
    await add(n + "-b")


async def tries(n):
    """How often the job `n` was started before."""
    return await arc.pgdb.fetch_val("SELECT count(*) FROM trialorder WHERE number LIKE $1", n + "-try%")


async def kills_its_process(n):
    await add(f"{n}-try{await tries(n)}", new_transaction=True)
    os.kill(os.getpid(), signal.SIGKILL)


async def works_the_third_time(n, after):
    done = await tries(n)
    await add(f"{n}-try{done}", new_transaction=True)
    await add(n + "-a")
    if done < 2:
        raise arc.relay.RetryLater("not yet", after=after)


async def idle_too_long(n):
    await add(n + "-a")
    await arc.relay.sql("set idle_in_transaction_session_timeout=300")
    await asyncio.sleep(1.2)
    await add(n + "-b")


async def leaves_with_0(n):
    await add(n + "-a")
    raise typer.Exit(code=0)


async def leaves_with_3(n):
    await add(n + "-a")
    raise typer.Exit(code=3)


async def leaves_with_1(n):
    await add(n + "-a")
    raise typer.Exit(code=1)
'''


# ---- the pytest side ------------------------------------------------------------------------------------------------


class LiveProject:
    def __init__(self, root: Path, env: dict[str, str]) -> None:
        self.root = root
        self.env = env
        self.dsn = env["ARC_SECRET_PGDB_DSN"]

    def arc(self, *args: str, fails: bool = False, **env: str) -> str:
        """Run an `arc` command as an operator's script would, and return its output. An AssertionError unless it
        succeeds, or with `fails` unless it is refused."""
        done = subprocess.run(
            [arc_command(), *args], cwd=self.root, env=self.env | env, stdin=subprocess.DEVNULL, capture_output=True, text=True
        )
        output = done.stdout + done.stderr
        assert (done.returncode != 0) == fails, f"arc {' '.join(args)}: exit code {done.returncode}\n{output[-3000:]}"
        assert "Traceback" not in output, output[-3000:]
        return output

    def sql(self, statement: str) -> list[tuple]:
        async def fetch() -> list[tuple]:
            import asyncpg

            conn = await asyncpg.connect(self.dsn)
            try:
                return [tuple(row) for row in await conn.fetch(statement)]
            finally:
                await conn.close()

        return asyncio.run(fetch())

    def use_pg_tools(self) -> None:
        """Put a pg_dump and pg_restore first on the PATH that are not older than the server: they refuse a newer one."""
        import pytest

        server = int(self.sql("SHOW server_version_num")[0][0]) // 10000
        beside = [f"/opt/homebrew/opt/postgresql@{server}/bin", f"/usr/local/opt/postgresql@{server}/bin", f"/usr/lib/postgresql/{server}/bin"]
        for folder in [*os.environ.get("PATH", "").split(os.pathsep), *beside]:
            tool = Path(folder) / "pg_dump"
            if not tool.is_file() or not (Path(folder) / "pg_restore").is_file():
                continue
            version = subprocess.run([str(tool), "--version"], capture_output=True, text=True).stdout
            found = re.search(r"\b(\d+)", version)
            if found and int(found[1]) >= server:
                self.env["PATH"] = folder + os.pathsep + self.env.get("PATH", "")
                return
        pytest.skip(f"no pg_dump and pg_restore of PostgreSQL {server} or newer found")

    def database_content(self) -> list[str]:
        """Everything in the database, as sorted lines: rows, tables, keys, indexes, triggers, functions, sequences."""
        done = subprocess.run(
            ["pg_dump", "--no-owner", "--no-privileges", self.dsn], env=self.env, capture_output=True, text=True, check=True
        )
        # \restrict carries a random word
        return sorted(line for line in done.stdout.splitlines() if line and not line.startswith(("--", "\\restrict", "\\unrestrict")))

    def run(self, script: Path, *args: str, timeout: float = 120) -> None:
        """Run one script of checks and fail with its output unless every check passed."""
        done = subprocess.run(
            [sys.executable, str(script), *args], cwd=self.root, env=self.env, capture_output=True, text=True, timeout=timeout
        )
        lines = done.stdout.splitlines()
        passed = [line for line in lines if line.startswith("PASS ")]
        failed = [line for line in lines if line.startswith("FAIL ")]
        # "DONE" is the last thing a script prints: without it, some checks never ran.
        if done.returncode != 0 or failed or not passed or lines[-1] != f"DONE {len(passed)}":
            raise AssertionError(
                f"{script.name}: {len(passed)} passed, {len(failed)} failed, exit code {done.returncode}\n"
                + "\n".join(failed)
                + f"\n--- end of its output\n{done.stdout[-1500:]}\n{done.stderr[-3000:]}"
            )


@contextlib.contextmanager
def live_project(
    root: Path, plugins_dir: Path, plugins: tuple[str, ...] = PLUGINS, *, migrate: bool = True
) -> Iterator[LiveProject]:
    """`migrate=False` leaves the database empty, as on a new machine before a restore."""
    import pytest

    dsn = os.environ.get("ARC_TEST_PG_DSN")
    redis = shutil.which("valkey-server") or shutil.which("redis-server")
    if not dsn:
        pytest.skip("ARC_TEST_PG_DSN not set")
    if redis is None:
        pytest.skip("valkey-server or redis-server not found")
    missing = [name for name in plugins if not (plugins_dir / name / "plugin.toml").is_file()]
    if missing:
        pytest.skip(f"these plugins are not in {plugins_dir}: {', '.join(missing)}")

    copies = root / "plugins"
    for name in plugins:
        shutil.copytree(plugins_dir / name, copies / name, ignore=_NOT_COPIED)
    _write_trial_plugin(copies / "trial")
    _write_project(root, [*plugins, "trial"])

    database = f"arc_live_{secrets.token_hex(5)}"
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith("ARC_")}
    env |= {
        "ARC_PROJECT_ROOT": str(root),
        "ARC_SECRET_PGDB_DSN": urlunsplit(urlsplit(dsn)._replace(path=f"/{database}")),
        "ARC_SECRET_REDIX_URL": f"redis://127.0.0.1:{port}/0",
        "ARC_SECRET_FILER_SIGNING_SECRET": secrets.token_hex(32),
        "ARC_SECRET_AUTHN_CSRF_SECRET": secrets.token_hex(32),
        "PYTHONPATH": os.pathsep.join(str(copies / name) for name in [*plugins, "trial"]),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONWARNINGS": "ignore",
    }
    asyncio.run(_sql(dsn, f'CREATE DATABASE "{database}"'))
    server = None
    try:
        server = subprocess.Popen(
            [redis, "--port", str(port), "--bind", "127.0.0.1", "--save", "", "--appendonly", "no", "--dir", str(root)],
            stdout=subprocess.DEVNULL,
        )
        # Strict, so that every live test also proves that what ARC itself connects to is allowed.
        command = [arc_command(), "settings", "set", "connection_guard", "block"]
        done = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True)
        if done.returncode != 0:
            raise RuntimeError(f"arc settings set failed:\n{done.stdout[-3000:]}\n{done.stderr[-3000:]}")
        if migrate:
            command = [arc_command(), "pgdb", "migrate", "--yes"]
            migrated = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True)
            if migrated.returncode != 0:
                raise RuntimeError(f"arc pgdb migrate failed:\n{migrated.stdout[-3000:]}\n{migrated.stderr[-3000:]}")
        yield LiveProject(root, env)
    finally:
        if server is not None:
            server.kill()
            server.wait()
        asyncio.run(_sql(dsn, f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))


async def _sql(dsn: str, statement: str) -> None:
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(statement)
    finally:
        await conn.close()


def _write_trial_plugin(home: Path) -> None:
    (home / "trial" / "tasks").mkdir(parents=True)
    (home / "schemas").mkdir()
    (home / "routines").mkdir()
    (home / "plugin.toml").write_text(
        '[plugin]\nname = "trial"\nversion = "0.1.0"\ncapability = "trial"\nrequires = ["pgdb"]\noptional_requires = ["relay"]\n'
    )
    (home / "trial" / "__init__.py").write_text(_TRIAL)
    (home / "trial" / "jobs.py").write_text(TRIAL_JOBS)
    (home / "trial" / "tasks" / "nightly.py").write_text(TRIAL_NIGHTLY)
    for name, fields in _TABLES.items():
        (home / "schemas" / f"{name}.json").write_text(json.dumps({"fields": fields}))
    # What installing the plugin would leave behind: this is how arc finds its register().
    installed = home / "trial-0.1.0.dist-info"
    installed.mkdir()
    (installed / "METADATA").write_text("Metadata-Version: 2.1\nName: trial\nVersion: 0.1.0\n")
    (installed / "entry_points.txt").write_text("[arc.plugins]\ntrial = trial:register\n")


def _write_project(root: Path, plugins: list[str]) -> None:
    arc_dir = root / ".arc"
    arc_dir.mkdir()
    (arc_dir / "arc.toml").write_text('[project]\nname = "live-tests"\nenv = "dev"\n\n[secrets]\nprovider = "env"\n')
    key = arc_dir / "arc.mkey"
    key.write_text(secrets.token_hex(32))
    key.chmod(0o600)
    lock = ["[plugins]"]
    for name in plugins:
        plugin = tomllib.loads((root / "plugins" / name / "plugin.toml").read_text())["plugin"]
        lock.append(f"[plugins.{name}]")
        lock += [f"{k} = {json.dumps(plugin[k])}" for k in ("version", "capability", "requires", "optional_requires")]
        lock.append("enabled = true\n")
    (arc_dir / "plugins.lock").write_text("\n".join(lock))


# ---- the script side ------------------------------------------------------------------------------------------------


def arc_command() -> str:
    """The `arc` command of the Python that is running."""
    return str(Path(sys.executable).parent / "arc")


async def run_arc(*args: str) -> tuple[int, str]:
    """Run an `arc` command in the project: (exit code, end of its output)."""
    process = await asyncio.create_subprocess_exec(
        arc_command(), *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    out, _ = await process.communicate()
    return process.returncode or 0, out.decode()[-600:]


class Checks:
    """`check(name, condition, details)` prints one line per check; the details only when it fails."""

    def __init__(self) -> None:
        self.passed = 0

    def __call__(self, name: str, condition: Any, details: Any = "") -> None:
        self.passed += bool(condition)
        print(f"PASS {name}" if condition else f"FAIL {name}  {details!r}", flush=True)


def run_checks(main: Callable[[Checks], Awaitable[None]]) -> None:
    """Boot the project, open what a gateway worker has open, run `main(check)`, close everything."""

    async def run() -> None:
        check = Checks()
        async with opened():
            await main(check)
        print(f"DONE {check.passed}", flush=True)

    asyncio.run(run())


@contextlib.asynccontextmanager
async def opened() -> AsyncIterator[None]:
    import arc

    arc.boot()
    # a project may have been made without the last two (live_project's `plugins`)
    redix, lineup = getattr(arc, "redix", None), getattr(arc, "lineup", None)
    await arc.pgdb.open()
    if redix:
        await redix.open()
    if lineup:
        await lineup.open_producer()
    logging.disable(logging.CRITICAL)  # many checks fail on purpose
    try:
        yield
    finally:
        if lineup:
            await lineup.close()
        if redix:
            await redix.close()
        await arc.pgdb.close()


_clients = 0


def http_client() -> Any:
    """A browser of its own, at an address of its own (the sign-in limits count per address), talking to the gateway."""
    import arc
    import httpx

    global _clients
    _clients += 1
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=arc.gateway, raise_app_exceptions=False),
        base_url="http://127.0.0.1:8001",
        headers={"CF-Connecting-IP": f"198.18.{_clients // 250}.{_clients % 250 + 1}"},
    )


async def until(read: Callable[[], Awaitable[Any]], wanted: Callable[[Any], bool], timeout: float = 20) -> Any:
    """Read again and again until the value is the wanted one; the last value read, wanted or not."""
    end = time.monotonic() + timeout
    while True:
        value = await read()
        if wanted(value) or time.monotonic() > end:
            return value
        await asyncio.sleep(0.05)


@contextlib.contextmanager
def lineup_worker() -> Iterator[subprocess.Popen]:
    """A real `arc lineup worker`, killed with its children at the end."""
    import signal

    with open("worker.log", "a") as log:
        worker = subprocess.Popen([arc_command(), "lineup", "worker"], stdout=log, stderr=log, start_new_session=True)
    try:
        yield worker
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(worker.pid, signal.SIGKILL)
        worker.wait()


async def orders(n: str) -> list[str]:
    """What the rows named "<n>-..." are called after the dash, in order."""
    import arc

    rows = await arc.pgdb.fetch("SELECT number FROM trialorder WHERE number LIKE $1 ORDER BY 1", n + "-%")
    return [row["number"][len(n) + 1 :] for row in rows]


async def job_statuses(n: str) -> dict[str, str]:
    """{function name: status} of the jobs that have `n` as an argument."""
    import arc

    rows = await arc.pgdb.fetch("SELECT task_name, status FROM _job_log WHERE payload::text LIKE $1", f'%"{n}"%')
    return {row["task_name"].split(".")[-1]: row["status"] for row in rows}


async def open_transactions() -> int:
    """Connections to this database that sit in a transaction doing nothing."""
    import arc

    return await arc.pgdb.fetch_val(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND state LIKE 'idle in transaction%'"
    )
