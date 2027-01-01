"""`arc backup` and `arc restore` for real: throw-away projects with their own databases, the real pg_dump and pg_restore
(see arc.testing; needs ARC_TEST_PG_DSN and the plugins beside this folder). The commands' prompts and messages are in
test_backup_cli.py, the archive format in test_backup.py."""

import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from arc import nightly
from arc.settings import SettingsManager
from arc.testing import live_project

PLUGINS = Path(__file__).parents[2] / "plugins"
LIVE = Path(__file__).parent / "live"
PASSPHRASE = {"ARC_BACKUP_PASSPHRASE": "a passphrase for the drill"}


def settle(project):
    """Keep the secrets where an installed project has them, encrypted in its store: a backup must carry them."""
    toml = project.root / ".arc" / "arc.toml"
    toml.write_text(toml.read_text().replace('provider = "env"', 'provider = "local_file"'))
    settings = SettingsManager(project.root / ".arc")
    for name in [name for name in project.env if name.startswith("ARC_SECRET_")]:
        settings.set(name.removeprefix("ARC_SECRET_").lower(), project.env.pop(name), secret=True, operator=True)
    project.use_pg_tools()


def back_up(project):
    project.arc("backup", **PASSPHRASE)
    folder = max((project.root / "backups").iterdir())
    part = {name: str(next(folder.glob(f"{name}-*"))) for name in ("db", "files", "settings")}
    return SimpleNamespace(**part, key=str(folder / "key.enc"))


def read(project, key):
    return SettingsManager(project.root / ".arc").get(key, reveal=True)


def master_key(project):
    return (project.root / ".arc" / "arc.mkey").read_text().strip()


def files(project):
    root = project.root / "files"
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def difference(before, after):
    return sorted(set(before) ^ set(after))[:20]


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    """A filled project and its backup, with what it held at that moment."""
    with live_project(tmp_path_factory.mktemp("source"), PLUGINS) as project:
        settle(project)
        settings = SettingsManager(project.root / ".arc")
        settings.set("trial_title", "Before")
        settings.set("trial_token", "source token", secret=True)
        facts = project.root / "facts.json"
        project.run(LIVE / "backup_fill.py", str(facts))
        content = project.database_content()
        yield SimpleNamespace(project=project, facts=str(facts), content=content, files=files(project), backup=back_up(project))


@pytest.fixture(scope="module")
def other(tmp_path_factory):
    """Another project: its own master key, its own tables."""
    with live_project(tmp_path_factory.mktemp("other"), PLUGINS) as project:
        settle(project)
        SettingsManager(project.root / ".arc").set("own_token", "own token", secret=True)
        yield project


def test_a_damaged_project_is_put_back(source):
    project, backup = source.project, source.backup
    project.sql("UPDATE trialorder SET customer = 'overwritten'")
    project.sql("DELETE FROM _users")
    project.sql("DROP TABLE trialnote CASCADE")
    project.sql("ALTER TABLE trialorder DROP CONSTRAINT trialorder_number_key")
    project.sql("INSERT INTO trialorder (number) VALUES ('added later')")
    for path in (project.root / "files").rglob("*"):
        if path.is_file():
            path.unlink()
    settings = SettingsManager(project.root / ".arc")
    settings.set("trial_title", "After")
    settings.set("trial_token", "lost", secret=True)

    project.arc("restore", backup.db, "--files", backup.files, "--settings", backup.settings, "--secrets", "--force", "--yes")

    assert difference(source.content, project.database_content()) == []
    assert files(project) == source.files
    assert (read(project, "trial_title"), read(project, "trial_token")) == ("Before", "source token")
    project.run(LIVE / "backup_works.py", source.facts)


def test_a_new_machine_takes_over(source, tmp_path):
    """Nothing but the backup folder and its passphrase: an empty database, and a master key of its own."""
    backup = source.backup
    with live_project(tmp_path, PLUGINS, migrate=False) as project:
        settle(project)
        SettingsManager(project.root / ".arc").set("own_token", "own token", secret=True)
        own_key, own_dsn = master_key(project), read(project, "pgdb_dsn")
        old_key = tmp_path / "old.key"

        project.arc(
            "restore", backup.db, "--files", backup.files, "--settings", backup.settings, "--secrets",
            "--exclude", "pgdb_dsn", "--exclude", "redix_url", "--key-file", backup.key, "--old-key-file", str(old_key), "--yes",
            **PASSPHRASE,
        )  # fmt: skip

        assert difference(source.content, project.database_content()) == []
        assert files(project) == source.files
        assert master_key(project) == master_key(source.project)
        assert old_key.read_text().strip() == own_key
        assert (read(project, "pgdb_dsn"), read(project, "own_token")) == (own_dsn, "own token")
        assert (read(project, "trial_title"), read(project, "trial_token")) == ("Before", "source token")

        assert "No schema changes to apply" in project.arc("pgdb", "migrate", "--yes")
        project.run(LIVE / "backup_works.py", source.facts)


@pytest.mark.parametrize("problem", ["no --force", "wrong passphrase", "cut short", "one byte changed"])
def test_a_refused_restore_changes_nothing(source, other, tmp_path, problem):
    archive = Path(source.backup.db)
    data = archive.read_bytes()
    broken = tmp_path / archive.name
    broken.write_bytes(data)
    if problem == "cut short":
        broken.write_bytes(data[:-100])
    elif problem == "one byte changed":
        broken.write_bytes(data[: len(data) // 2] + bytes([data[len(data) // 2] ^ 1]) + data[len(data) // 2 + 1 :])
    before = other.database_content(), master_key(other), files(other), read(other, "own_token")

    options = ["--key-file", source.backup.key, "--old-key-file", str(tmp_path / "old.key"), "--yes"]
    if problem != "no --force":
        options.append("--force")
    passphrase = {"ARC_BACKUP_PASSPHRASE": "not the passphrase"} if problem == "wrong passphrase" else PASSPHRASE
    output = other.arc("restore", str(broken), "--files", source.backup.files, *options, fails=True, **passphrase)

    expected = {"no --force": "already has tables", "wrong passphrase": "wrong passphrase"}.get(problem, "nothing was restored")
    assert expected in " ".join(output.split())
    assert (other.database_content(), master_key(other), files(other), read(other, "own_token")) == before
    assert not (tmp_path / "old.key").exists()


def test_a_forced_restore_that_fails_half_way_changes_nothing(source, other, tmp_path):
    """A table made after the backup points at an old one, which therefore cannot be dropped."""
    other.sql("CREATE TABLE later (id uuid PRIMARY KEY, number varchar(40) REFERENCES trialorder (number))")
    before = other.database_content()
    options = ["--key-file", source.backup.key, "--old-key-file", str(tmp_path / "old.key"), "--force", "--yes"]
    output = " ".join(other.arc("restore", source.backup.db, *options, fails=True, **PASSPHRASE).split())
    assert difference(before, other.database_content()) == []
    assert "The database was not changed. Tables that this dump does not hold: later." in output, output


def test_a_backup_made_while_the_system_is_in_use(tmp_path):
    """No half-saved work in it, and every file it knows of."""
    stop = tmp_path / "stop"
    pairs = "SELECT (SELECT count(*) FROM trialorder), (SELECT count(*) FROM trialnote), (SELECT count(*) FROM filerfile)"
    with live_project(tmp_path / "busy", PLUGINS) as project:
        settle(project)
        busy = subprocess.Popen(
            [sys.executable, str(LIVE / "backup_busy.py"), str(stop)], cwd=project.root, env=project.env, stdout=subprocess.DEVNULL
        )
        try:
            end = time.monotonic() + 20
            while project.sql(pairs)[0][2] < 20 and time.monotonic() < end:
                time.sleep(0.05)
            backup = back_up(project)
        finally:
            stop.touch()
            assert busy.wait(20) == 0
        last = project.sql(pairs)[0]
        for path in (project.root / "files").rglob("*"):
            if path.is_file():
                path.unlink()

        project.arc("restore", backup.db, "--files", backup.files, "--force", "--yes")

        orders, notes, uploads = project.sql(pairs)[0]
        assert orders == notes and 20 <= uploads <= orders < last[0], (orders, notes, uploads, last)
        known = {key for (key,) in project.sql("SELECT storage_key FROM filerfile WHERE status IN ('clean', 'skipped')")}
        assert len(known) >= 20 and known <= set(files(project)), sorted(known - set(files(project)))[:5]


TRIALS = "SELECT count(*) FROM pg_database WHERE datname LIKE 'arc\\_restore\\_check\\_%'"


def test_the_nightly_backup_is_restored_on_trial(tmp_path):
    """While the system is in use, too: the rows counted are those of the dump's own moment."""
    stop = tmp_path / "stop"
    with live_project(tmp_path / "night", PLUGINS) as project:
        settle(project)
        nightly.ensure_passphrase(project.root)
        busy = subprocess.Popen(
            [sys.executable, str(LIVE / "backup_busy.py"), str(stop)], cwd=project.root, env=project.env, stdout=subprocess.DEVNULL
        )
        try:
            end = time.monotonic() + 20
            while project.sql("SELECT count(*) FROM trialorder")[0][0] < 20 and time.monotonic() < end:
                time.sleep(0.05)
            project.arc("backup", "nightly")
        finally:
            stop.touch()
            assert busy.wait(20) == 0
        said = "".join(path.read_text() for path in (project.root / "logs").glob("system*.jsonl"))
        assert "restored on trial: " in said, said[-2000:]
        assert project.sql(TRIALS) == [(0,)]
