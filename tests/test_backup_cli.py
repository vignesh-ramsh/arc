"""`arc backup` and `arc restore` as the operator runs them (arc/backupcmd.py).

The database tools are replaced by a stand-in recording what they were asked to do, so what is checked here is
the commands' behaviour: which database a restore will touch, which master key opens a backup and when this
project's own key is replaced, what is asked for, what is reported, and that failures are messages rather than
tracebacks. The real pg_dump / pg_restore round trip is in test_backup_live.py.
"""

from __future__ import annotations

import json
import secrets as stdlib_secrets
import shutil
import sqlite3
import stat
from pathlib import Path
from typing import NamedTuple

import pytest
from typer.testing import CliRunner

from arc import backupcmd, cli, masterkeycmd, store
from arc.settings import SettingsManager

from .test_backup import PASSPHRASE, STAMP, make_backup, make_project, mkey

DSN = "postgresql://shop:pw@db.internal/shopdb"
SITE_DSN = "postgresql://site:pw@restore.internal/sitedb"


class FakePgdump:
    class DumpError(RuntimeError):
        pass

    def __init__(self):
        self.calls: list[tuple] = []
        self.target_is_empty = True
        self.missing_tools: list[str] = []
        self.fail_dump = False
        self.fail_restore = False
        self.fail_describe = False
        self.watch: Path | None = None  # a project whose master key is recorded at the moment of a restore

    def require_tools(self, *names):
        for name in names:
            if name in self.missing_tools:
                raise self.DumpError(f"`{name}` not found on PATH")

    def connection_args(self, dsn):
        return ["-h", "x"], dsn.rsplit("/", 1)[1], {}

    def dump(self, dsn, path):
        self.calls.append(("dump", dsn))
        if self.fail_dump:
            raise self.DumpError("pg_dump failed (exit 1): permission denied for table _users")
        path.write_bytes(b"PGDMP-fake")

    def restore(self, dsn, path, *, replace, portable):
        key_then = (self.watch / ".arc" / "arc.mkey").read_text() if self.watch else None
        self.calls.append(("restore", dsn, replace, portable, path.read_bytes(), key_then))
        if self.fail_restore:
            raise self.DumpError("pg_restore failed (exit 1): relation already exists")

    def describe(self, path):
        self.calls.append(("describe", path.name))
        if self.fail_describe:
            raise self.DumpError("pg_restore --list failed: not a pg_dump archive")
        return "toc"

    def is_empty(self, dsn):
        self.calls.append(("is_empty", dsn))
        return self.target_is_empty

    def restores(self) -> list[tuple]:
        return [call for call in self.calls if call[0] == "restore"]


class Made(NamedTuple):
    folder: Path
    db: Path
    files: Path
    settings: Path
    key_file: Path


@pytest.fixture
def pg(monkeypatch) -> FakePgdump:
    fake = FakePgdump()
    monkeypatch.setattr(backupcmd, "_pgdump", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    monkeypatch.delenv("ARC_BACKUP_PASSPHRASE", raising=False)


@pytest.fixture
def passfile(tmp_path) -> Path:
    path = tmp_path / "pass.txt"
    path.write_text(PASSPHRASE + "\n")
    return path


@pytest.fixture
def source(tmp_path) -> Path:
    """The project a backup comes from: its own master key, database and files."""
    return make_project(tmp_path / "source")


@pytest.fixture
def made(source, tmp_path) -> Made:
    folder = make_backup(source, tmp_path / "backups")[0]
    return Made(
        folder,
        folder / f"db-{STAMP}.tar.zst.enc",
        folder / f"files-{STAMP}.tar.zst.enc",
        folder / f"settings-{STAMP}.tar.zst.enc",
        folder / "key.enc",
    )


@pytest.fixture
def made_plain(source, tmp_path) -> Made:
    folder = make_backup(source, tmp_path / "plain-backups", encrypt=False)[0]
    return Made(
        folder,
        folder / f"db-{STAMP}.tar.zst",
        folder / f"files-{STAMP}.tar.zst",
        folder / f"settings-{STAMP}.tar.zst",
        folder / "key.enc",
    )


def make_site(tmp_path: Path, monkeypatch, pg: FakePgdump, *, key: str | None = None) -> Path:
    """The project a backup is restored INTO: its own master key (unless given), its own database."""
    site = make_project(tmp_path / "site", key=key, name="site")
    manager = SettingsManager(site / ".arc")
    manager.set("pgdb_dsn", SITE_DSN, secret=True)
    manager.set("api_token", "site-token", secret=True)
    manager.set("site_title", "Old title")
    manager.set("restart_command", "echo mine", operator=True)
    shutil.rmtree(site / "files" / "sub")  # the backup has sub/b.txt; this project has only its own a.txt
    (site / "files" / "a.txt").write_text("site's own copy")
    (site / "config" / "common.toml").write_text("# site's own\n")
    monkeypatch.chdir(site)
    pg.watch = site
    return site


@pytest.fixture
def site(tmp_path, monkeypatch, pg) -> Path:
    return make_site(tmp_path, monkeypatch, pg)


@pytest.fixture
def same_key_site(tmp_path, monkeypatch, pg, source) -> Path:
    return make_site(tmp_path, monkeypatch, pg, key=mkey(source))


def run(*args: str, input: str | None = None):
    return CliRunner().invoke(cli.app, list(args), input=input)


def flat(result) -> str:
    return " ".join(result.output.split())


def secret(project: Path, key: str) -> str | None:
    """A secret as a fresh process would read it: new connection, key read from the file."""
    store._connections.clear()
    conn = sqlite3.connect(project / ".arc" / "arc.store.db")
    try:
        return store.reveal_secret(conn, project / ".arc" / "arc.mkey", key)
    finally:
        conn.close()


def plain_setting(project: Path, key: str) -> str | None:
    store._connections.clear()
    return SettingsManager(project / ".arc").get(key)


def backup_folders(project: Path) -> list[Path]:
    base = project / "backups"
    return sorted(p for p in base.iterdir() if p.is_dir()) if base.exists() else []


# --------------------------------------------------------------------------- #
# arc backup
# --------------------------------------------------------------------------- #
@pytest.fixture
def instance(tmp_path, monkeypatch, pg) -> Path:
    """A project that can be backed up: a database configured, a few files, a .gitignore."""
    project = make_project(tmp_path / "instance")
    SettingsManager(project / ".arc").set("pgdb_dsn", DSN, secret=True)
    (project / ".gitignore").write_text("logs/*\n")
    monkeypatch.chdir(project)
    return project


class TestBackup:
    def test_by_default_everything_is_backed_up_into_one_timestamped_folder(self, instance, pg, passfile):
        result = run("backup", "--passphrase-file", str(passfile))
        assert result.exit_code == 0, result.output
        (folder,) = backup_folders(instance)
        names = sorted(p.name for p in folder.iterdir())
        assert [n.split("-")[0] for n in names if n.endswith(".enc") and n != "key.enc"] == ["db", "files", "logs", "settings"]
        assert {"key.enc", "manifest.json"} <= set(names)
        assert ("dump", DSN) in pg.calls
        assert "Backup written" in flat(result) and "files [filer]: 2" in flat(result)

    def test_the_scope_flags_choose_what_is_backed_up(self, instance, pg, passfile):
        assert run("backup", "--settings", "--passphrase-file", str(passfile)).exit_code == 0
        (folder,) = backup_folders(instance)
        assert [p.name.split("-")[0] for p in folder.glob("*.tar.zst.enc")] == ["settings"]
        assert not pg.calls

    def test_several_flags_combine(self, instance, passfile):
        assert run("backup", "--db", "--files", "--passphrase-file", str(passfile)).exit_code == 0
        (folder,) = backup_folders(instance)
        assert sorted(p.name.split("-")[0] for p in folder.glob("*.tar.zst.enc")) == ["db", "files"]

    def test_the_passphrase_can_come_from_the_environment(self, instance, monkeypatch):
        monkeypatch.setenv("ARC_BACKUP_PASSPHRASE", PASSPHRASE)
        assert run("backup").exit_code == 0 and len(backup_folders(instance)) == 1

    def test_or_be_asked_for_twice(self, instance, monkeypatch):
        answers = iter([PASSPHRASE, PASSPHRASE])
        monkeypatch.setattr(backupcmd.getpass, "getpass", lambda prompt="": next(answers))
        assert run("backup").exit_code == 0

    def test_two_different_answers_are_refused(self, instance, monkeypatch):
        answers = iter([PASSPHRASE, "something else entirely"])
        monkeypatch.setattr(backupcmd.getpass, "getpass", lambda prompt="": next(answers))
        result = run("backup")
        assert result.exit_code == 1 and "differ" in flat(result) and backup_folders(instance) == []

    def test_a_short_passphrase_is_refused_before_dumping(self, instance, pg, tmp_path):
        short = tmp_path / "short.txt"
        short.write_text("tooshort")
        result = run("backup", "--passphrase-file", str(short))
        assert result.exit_code == 1 and "at least 12" in flat(result) and backup_folders(instance) == []
        assert not pg.calls

    def test_an_unreadable_passphrase_file_is_a_message(self, instance, tmp_path):
        result = run("backup", "--passphrase-file", str(tmp_path / "missing.txt"))
        assert result.exit_code == 1 and "cannot read the passphrase file" in flat(result)

    def test_no_encrypt_writes_plain_archives_and_says_so(self, instance, passfile):
        result = run("backup", "--no-encrypt", "--passphrase-file", str(passfile))
        assert result.exit_code == 0 and "NOT encrypted" in flat(result)
        (folder,) = backup_folders(instance)
        assert sorted(p.suffix for p in folder.glob("*-*.tar.zst")) == [".zst"] * 4
        assert (folder / "key.enc").exists()

    def test_the_backup_folder_is_kept_out_of_git(self, instance, passfile):
        result = run("backup", "--passphrase-file", str(passfile))
        assert "backups/*" in (instance / ".gitignore").read_text() and ".gitignore" in flat(result)

    def test_the_key_file_warning_is_given(self, instance, passfile):
        assert "Keep key.enc and its passphrase somewhere other than the archives" in flat(
            run("backup", "--passphrase-file", str(passfile))
        )

    def test_without_a_database_configured_it_says_so_and_still_works(self, instance, pg, passfile):
        SettingsManager(instance / ".arc").delete("pgdb_dsn")
        result = run("backup", "--passphrase-file", str(passfile))
        assert result.exit_code == 0 and "no database configured" in flat(result) and not pg.calls
        assert sorted(p.name.split("-")[0] for p in backup_folders(instance)[0].glob("*.tar.zst.enc")) == ["files", "logs", "settings"]

    def test_asking_for_the_database_without_one_is_an_error(self, instance, passfile):
        SettingsManager(instance / ".arc").delete("pgdb_dsn")
        result = run("backup", "--db", "--passphrase-file", str(passfile))
        assert result.exit_code == 1 and "pgdb_dsn is not set" in flat(result) and backup_folders(instance) == []

    def test_the_dumping_tool_missing_is_a_message(self, instance, pg, passfile):
        pg.missing_tools = ["pg_dump"]
        result = run("backup", "--passphrase-file", str(passfile))
        assert result.exit_code == 1 and "pg_dump" in flat(result) and backup_folders(instance) == []

    def test_a_failing_dump_is_a_message_and_leaves_nothing_behind(self, instance, pg, passfile):
        pg.fail_dump = True
        result = run("backup", "--passphrase-file", str(passfile))
        assert result.exit_code == 1 and "permission denied" in flat(result) and "Traceback" not in result.output
        assert backup_folders(instance) == [] and not list((instance / "backups").glob(".*"))

    def test_s3_storage_is_called_out_as_not_included(self, instance, passfile):
        SettingsManager(instance / ".arc").set("filer_default_storage", "s3")
        assert "S3" in flat(run("backup", "--passphrase-file", str(passfile)))

    def test_files_in_a_custom_root_are_found(self, instance, tmp_path, passfile, source):
        elsewhere = tmp_path / "uploads"
        elsewhere.mkdir()
        (elsewhere / "x.pdf").write_bytes(b"%PDF")
        SettingsManager(instance / ".arc").set("filer_local_root", str(elsewhere), operator=True)
        assert run("backup", "--files", "--passphrase-file", str(passfile)).exit_code == 0
        archive = next(backup_folders(instance)[0].glob("files-*.enc"))
        from arc import backup

        assert backup.scan(archive, mkey(instance), kind="files").members == {"files/filer/x.pdf": 4}

    def test_a_chosen_folder_outside_the_project(self, instance, tmp_path, passfile):
        out = tmp_path / "elsewhere"
        assert run("backup", "--out", str(out), "--passphrase-file", str(passfile)).exit_code == 0
        assert len(list(out.iterdir())) == 1 and backup_folders(instance) == []

    def test_keep_prunes_the_old_folders_but_not_the_new(self, instance, passfile):
        assert run("backup", "--settings", "--passphrase-file", str(passfile)).exit_code == 0
        (real,) = backup_folders(instance)
        manifest = json.loads((real / "manifest.json").read_text())
        shutil.rmtree(real)
        for day, other in ((1, {"project": "another"}), (2, {"key_check": "0" * 32}), (3, {}), (4, {}), (5, {})):
            folder = real.with_name(f"2020010{day}T000000Z")
            folder.mkdir()
            (folder / "manifest.json").write_text(json.dumps({**manifest, **other}))
        result = run("backup", "--settings", "--passphrase-file", str(passfile), "--keep", "2")
        assert result.exit_code == 0
        remaining = [p.name for p in backup_folders(instance)]
        assert [name[:8] for name in remaining[:3]] == ["20200101", "20200102", "20200105"]
        assert len(remaining) == 4 and remaining[3] > "2026"
        output = " ".join(result.output.split())
        assert "--keep left 1 older backup(s) made with another master key: 20200102T000000Z" in output
        assert "20200101" not in output  # another project's is none of its business

    def test_it_needs_a_project(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert "Not an ARC project" in run("backup").output

    def test_the_old_subcommands_are_gone(self, instance):
        assert run("backup", "create").exit_code != 0


# --------------------------------------------------------------------------- #
# arc restore: the database and the master key
# --------------------------------------------------------------------------- #
class TestRestoreDatabase:
    def test_with_the_same_key_it_restores_into_this_projects_database_and_changes_no_key(
        self, same_key_site, pg, made
    ):
        key_before = mkey(same_key_site)
        result = run("restore", str(made.db))
        assert result.exit_code == 0, result.output
        assert [c[:4] for c in pg.restores()] == [("restore", SITE_DSN, False, True)]
        assert pg.restores()[0][4] == b"PGDMP-fake"
        assert ("is_empty", SITE_DSN) in pg.calls
        assert mkey(same_key_site) == key_before and "Old master key" not in result.output
        assert secret(same_key_site, "api_token") == "site-token"  # secrets are never restored by default
        assert plain_setting(same_key_site, "site_title") == "Old title"  # and a database restore touches no settings

    def test_a_database_that_already_has_tables_is_refused_without_force(self, same_key_site, pg, made):
        pg.target_is_empty = False
        result = run("restore", str(made.db))
        assert result.exit_code == 1 and "already has tables" in flat(result) and not pg.restores()

    def test_force_replaces_it(self, same_key_site, pg, made):
        pg.target_is_empty = False
        result = run("restore", str(made.db), "--force", "--yes")
        assert result.exit_code == 0, result.output
        assert [c[:4] for c in pg.restores()] == [("restore", SITE_DSN, True, True)]

    def test_another_masters_key_is_needed_and_a_script_must_say_where_it_is(self, site, pg, made):
        result = run("restore", str(made.db), "--yes")
        assert result.exit_code == 1 and "--key-file" in flat(result) and not pg.restores()
        assert result.exception is None or isinstance(result.exception, SystemExit)

    def test_given_the_backups_key_the_project_adopts_it_and_re_encrypts_its_secrets(self, site, pg, made, source, tmp_path):
        site_key = mkey(site)
        key_file = tmp_path / "source.key"
        key_file.write_text(mkey(source))
        old_file = tmp_path / "old.key"
        result = run("restore", str(made.db), "--key-file", str(key_file), "--old-key-file", str(old_file), "--yes")
        assert result.exit_code == 0, result.output
        assert [c[:4] for c in pg.restores()] == [("restore", SITE_DSN, False, True)]
        assert pg.restores()[0][5] == site_key  # the database went in BEFORE the key changed
        assert mkey(site) == mkey(source)
        assert old_file.read_text() == site_key and stat.S_IMODE(old_file.stat().st_mode) == 0o600
        assert secret(site, "api_token") == "site-token" and secret(site, "pgdb_dsn") == SITE_DSN
        assert "now uses the backup's master key" in flat(result) and site_key not in result.output

    def test_the_old_key_is_printed_when_nobody_names_a_file_and_a_person_is_at_the_terminal(
        self, site, pg, made, source, tmp_path, monkeypatch
    ):
        site_key = mkey(site)
        key_file = tmp_path / "source.key"
        key_file.write_text(mkey(source))
        monkeypatch.setattr(backupcmd, "interactive", lambda: True)
        monkeypatch.setattr(masterkeycmd, "interactive", lambda: True)
        result = run("restore", str(made.db), "--key-file", str(key_file), input="y\n")
        assert result.exit_code == 0, result.output
        assert "REPLACE this project's" in flat(result) and "can FAIL" in flat(result)
        assert site_key in result.output.split()

    def test_declining_the_confirmation_changes_nothing(self, site, pg, made, source, tmp_path, monkeypatch):
        key_before = mkey(site)
        key_file = tmp_path / "source.key"
        key_file.write_text(mkey(source))
        monkeypatch.setattr(backupcmd, "interactive", lambda: True)
        monkeypatch.setattr(masterkeycmd, "interactive", lambda: True)
        result = run("restore", str(made.db), "--key-file", str(key_file), input="n\n")
        assert result.exit_code == 1 and "Cancelled" in flat(result)
        assert not pg.restores() and mkey(site) == key_before

    def test_the_key_is_asked_for_at_the_prompt_until_it_fits(self, site, pg, made, source, monkeypatch):
        answers = iter(["not hex", stdlib_secrets.token_hex(32), mkey(source)])
        monkeypatch.setattr(backupcmd, "interactive", lambda: True)
        monkeypatch.setattr(masterkeycmd, "interactive", lambda: True)
        monkeypatch.setattr(backupcmd.getpass, "getpass", lambda prompt="": next(answers))
        result = run("restore", str(made.db), input="y\n")
        assert result.exit_code == 0, result.output
        assert mkey(site) == mkey(source)
        assert "that is not the master key" in flat(result)

    def test_three_wrong_keys_at_the_prompt_give_up_with_nothing_changed(self, site, pg, made, monkeypatch):
        key_before = mkey(site)
        monkeypatch.setattr(backupcmd, "interactive", lambda: True)
        monkeypatch.setattr(backupcmd.getpass, "getpass", lambda prompt="": stdlib_secrets.token_hex(32))
        result = run("restore", str(made.db))
        assert result.exit_code == 1 and "nothing was changed" in flat(result)
        assert not pg.restores() and mkey(site) == key_before

    def test_a_wrong_key_file_is_refused_with_nothing_changed(self, site, pg, made, tmp_path):
        key_before = mkey(site)
        key_file = tmp_path / "wrong.key"
        key_file.write_text(stdlib_secrets.token_hex(32))
        result = run("restore", str(made.db), "--key-file", str(key_file), "--yes", "--old-key-file", str(tmp_path / "o"))
        assert result.exit_code == 1 and "not the master key" in flat(result)
        assert not pg.restores() and mkey(site) == key_before

    def test_the_backups_key_enc_works_in_place_of_the_key(self, site, pg, made, source, tmp_path, passfile):
        result = run(
            "restore", str(made.db), "--key-file", str(made.key_file), "--passphrase-file", str(passfile),
            "--old-key-file", str(tmp_path / "old.key"), "--yes",
        )
        assert result.exit_code == 0, result.output
        assert mkey(site) == mkey(source)

    def test_a_key_enc_with_the_wrong_passphrase_is_a_message(self, site, pg, made, tmp_path):
        wrong = tmp_path / "wrong-pass.txt"
        wrong.write_text("not the passphrase at all")
        result = run("restore", str(made.db), "--key-file", str(made.key_file), "--passphrase-file", str(wrong), "--yes")
        assert result.exit_code == 1 and "wrong passphrase" in flat(result) and not pg.restores()

    def test_without_a_terminal_it_will_not_lose_the_old_key(self, site, pg, made, source, tmp_path):
        key_before = mkey(site)
        key_file = tmp_path / "source.key"
        key_file.write_text(mkey(source))
        result = run("restore", str(made.db), "--key-file", str(key_file), "--yes")
        assert result.exit_code == 1 and "--old-key-file" in flat(result)
        assert not pg.restores() and mkey(site) == key_before

    def test_without_a_terminal_it_will_not_ask_for_confirmation(self, site, pg, made, source, tmp_path):
        key_file = tmp_path / "source.key"
        key_file.write_text(mkey(source))
        result = run("restore", str(made.db), "--key-file", str(key_file), "--old-key-file", str(tmp_path / "o"))
        assert result.exit_code == 1 and "pass --yes" in flat(result) and not pg.restores()

    def test_a_failing_restore_is_a_message_and_the_key_is_untouched(self, site, pg, made, source, tmp_path):
        pg.fail_restore = True
        key_before = mkey(site)
        key_file = tmp_path / "source.key"
        key_file.write_text(mkey(source))
        result = run("restore", str(made.db), "--key-file", str(key_file), "--old-key-file", str(tmp_path / "o"), "--yes")
        assert result.exit_code == 1 and "relation already exists" in flat(result) and "Traceback" not in result.output
        assert mkey(site) == key_before

    def test_a_project_without_a_database_cannot_restore_one(self, site, pg, made):
        SettingsManager(site / ".arc").delete("pgdb_dsn")
        result = run("restore", str(made.db))
        assert result.exit_code == 1 and "pgdb_dsn is not set" in flat(result)

    def test_without_the_pgdb_plugin_it_says_so(self, site, made, monkeypatch):
        monkeypatch.setattr(backupcmd, "_pgdump", lambda: None)
        result = run("restore", str(made.db))
        assert result.exit_code == 1 and "pgdb plugin" in flat(result)

    def test_the_restore_tool_missing_is_a_message(self, same_key_site, pg, made):
        pg.missing_tools = ["pg_restore"]
        result = run("restore", str(made.db))
        assert result.exit_code == 1 and "pg_restore" in flat(result)

    def test_a_dump_pg_restore_cannot_read_is_caught_before_anything_changes(self, site, pg, made, source, tmp_path):
        pg.fail_describe = True
        key_before = mkey(site)
        key_file = tmp_path / "source.key"
        key_file.write_text(mkey(source))
        result = run("restore", str(made.db), "--key-file", str(key_file), "--old-key-file", str(tmp_path / "o"), "--yes")
        assert result.exit_code == 1 and "not readable" in flat(result) and "nothing was restored" in flat(result)
        assert not pg.restores() and mkey(site) == key_before

    def test_a_tampered_archive_is_refused_before_anything_is_written(self, same_key_site, pg, made):
        raw = bytearray(made.db.read_bytes())
        raw[len(raw) // 2] ^= 0x01
        made.db.write_bytes(bytes(raw))
        (made.folder / "manifest.json").unlink()  # so only the encryption can notice
        result = run("restore", str(made.db))
        assert result.exit_code == 1 and "nothing was restored" in flat(result) and not pg.restores()

    def test_an_archive_changed_after_the_manifest_was_written_is_refused(self, same_key_site, pg, made):
        made.db.write_bytes(made.db.read_bytes() + b"x")
        result = run("restore", str(made.db))
        assert result.exit_code == 1 and "manifest.json" in flat(result) and not pg.restores()

    def test_the_wrong_kind_of_file_is_named(self, same_key_site, pg, made):
        result = run("restore", str(made.settings))
        assert result.exit_code == 1 and "not a 'db' one" in flat(result) and not pg.restores()

    def test_a_missing_file_and_an_empty_command_are_messages(self, same_key_site, tmp_path):
        assert "does not exist" in flat(run("restore", str(tmp_path / "nope.enc")))
        assert "say what to restore" in flat(run("restore"))

    def test_an_old_format_file_is_refused_as_such(self, same_key_site, tmp_path):
        old = tmp_path / "arc-backup-shop.tar"
        old.write_bytes(b"\x00" * 600)
        result = run("restore", str(old))
        assert result.exit_code == 1 and "older versions" in flat(result)

    def test_it_needs_a_project(self, tmp_path, monkeypatch, made):
        monkeypatch.chdir(tmp_path)
        assert "Not an ARC project" in run("restore", str(made.db)).output


# --------------------------------------------------------------------------- #
# arc restore: files and settings
# --------------------------------------------------------------------------- #
class TestRestoreFiles:
    def test_files_with_the_backups_key_never_change_this_projects_key(self, site, pg, made, source, tmp_path):
        key_before = mkey(site)
        key_file = tmp_path / "source.key"
        key_file.write_text(mkey(source))
        result = run("restore", "--files", str(made.files), "--key-file", str(key_file))
        assert result.exit_code == 0, result.output
        assert (site / "files" / "sub" / "b.txt").read_text() == "nested"
        assert (site / "files" / "a.txt").read_text() == "site's own copy"  # left alone without --force
        assert mkey(site) == key_before and "Old master key" not in result.output
        assert not pg.restores() and "1 already there" in flat(result)

    def test_force_overwrites_existing_files(self, site, made, source, tmp_path):
        key_file = tmp_path / "source.key"
        key_file.write_text(mkey(source))
        assert run("restore", "--files", str(made.files), "--key-file", str(key_file), "--force", "--yes").exit_code == 0
        assert (site / "files" / "a.txt").read_text() == "uploaded"

    def test_the_configured_files_folder_is_where_they_go(self, site, made, source, tmp_path):
        elsewhere = tmp_path / "uploads"
        SettingsManager(site / ".arc").set("filer_local_root", str(elsewhere), operator=True)
        key_file = tmp_path / "source.key"
        key_file.write_text(mkey(source))
        assert run("restore", "--files", str(made.files), "--key-file", str(key_file)).exit_code == 0
        assert (elsewhere / "a.txt").read_text() == "uploaded"

    def test_plain_files_need_no_key_and_ask_to_be_confirmed(self, site, made_plain):
        refused = run("restore", "--files", str(made_plain.files))
        assert refused.exit_code == 1 and "pass --yes" in flat(refused) and "is not encrypted" in flat(refused)
        done = run("restore", "--files", str(made_plain.files), "--yes")
        assert done.exit_code == 0, done.output
        assert (site / "files" / "sub" / "b.txt").read_text() == "nested"

    def test_a_check_changes_nothing(self, site, made, source, tmp_path):
        key_file = tmp_path / "source.key"
        key_file.write_text(mkey(source))
        result = run("restore", "--files", str(made.files), "--key-file", str(key_file), "--check")
        assert result.exit_code == 0 and "nothing was changed" in flat(result)
        assert not (site / "files" / "sub").exists()


class TestRestoreSettings:
    @pytest.fixture
    def key_file(self, source, tmp_path) -> Path:
        path = tmp_path / "source.key"
        path.write_text(mkey(source))
        return path

    def test_plain_settings_are_merged_and_secrets_are_skipped_by_default(self, site, made, key_file):
        result = run("restore", "--settings", str(made.settings), "--key-file", str(key_file))
        assert result.exit_code == 0, result.output
        assert plain_setting(site, "site_title") == "Shop"
        assert secret(site, "api_token") == "site-token" and secret(site, "pgdb_dsn") == SITE_DSN
        assert SettingsManager(site / ".arc").get("restart_command") == "echo mine"
        assert "not restored (secrets / operator-only)" in flat(result) and "--secrets" in flat(result)
        assert (site / "config" / "common.toml").read_text() == "# common overrides\n"
        assert "arc.toml and plugins.lock are not restored" in flat(result)

    def test_settings_never_change_this_projects_key(self, site, made, key_file):
        key_before = mkey(site)
        run("restore", "--settings", str(made.settings), "--key-file", str(key_file), "--secrets", "--yes")
        assert mkey(site) == key_before

    def test_with_secrets_they_are_restored_under_this_projects_key_after_a_warning(self, site, made, key_file):
        refused = run("restore", "--settings", str(made.settings), "--key-file", str(key_file), "--secrets")
        assert refused.exit_code == 1 and "pass --yes" in flat(refused)
        assert "pgdb_dsn" in flat(refused) and "redix_url" in flat(refused) and "--exclude" in flat(refused)
        done = run("restore", "--settings", str(made.settings), "--key-file", str(key_file), "--secrets", "--yes")
        assert done.exit_code == 0, done.output
        assert secret(site, "api_token") == "token-value"
        assert SettingsManager(site / ".arc").get("restart_command") == "systemctl restart shop"

    def test_exclude_skips_chosen_secrets(self, site, made, key_file):
        result = run(
            "restore", "--settings", str(made.settings), "--key-file", str(key_file), "--secrets", "--yes",
            "--exclude", "pgdb-dsn", "--exclude", "restart_command,site_title",
        )
        assert result.exit_code == 0, result.output
        assert secret(site, "pgdb_dsn") == SITE_DSN and secret(site, "api_token") == "token-value"
        assert SettingsManager(site / ".arc").get("restart_command") == "echo mine"
        assert plain_setting(site, "site_title") == "Old title"
        assert "left alone (--exclude)" in flat(result)

    def test_encrypted_settings_still_need_the_key_even_without_secrets(self, site, made):
        result = run("restore", "--settings", str(made.settings))
        assert result.exit_code == 1 and "--key-file" in flat(result)
        assert plain_setting(site, "site_title") == "Old title"

    def test_plain_settings_without_secrets_need_no_key_at_all(self, site, made_plain):
        result = run("restore", "--settings", str(made_plain.settings), "--yes")
        assert result.exit_code == 0, result.output
        assert plain_setting(site, "site_title") == "Shop" and "Old master key" not in result.output

    def test_plain_settings_with_secrets_do_need_the_key(self, site, made_plain, key_file):
        assert run("restore", "--settings", str(made_plain.settings), "--secrets", "--yes").exit_code == 1
        done = run("restore", "--settings", str(made_plain.settings), "--secrets", "--yes", "--key-file", str(key_file))
        assert done.exit_code == 0, done.output
        assert secret(site, "api_token") == "token-value"

    def test_a_check_changes_nothing(self, site, made, key_file):
        result = run("restore", "--settings", str(made.settings), "--key-file", str(key_file), "--secrets", "--check")
        assert result.exit_code == 0 and "nothing was changed" in flat(result)
        assert plain_setting(site, "site_title") == "Old title" and secret(site, "api_token") == "site-token"
        assert (site / "config" / "common.toml").read_text() == "# site's own\n"


class TestRestoreEverything:
    def test_database_files_and_settings_together_with_the_same_key(self, same_key_site, pg, made):
        result = run("restore", str(made.db), "--files", str(made.files), "--settings", str(made.settings))
        assert result.exit_code == 0, result.output
        assert len(pg.restores()) == 1
        assert (same_key_site / "files" / "sub" / "b.txt").read_text() == "nested"
        assert plain_setting(same_key_site, "site_title") == "Shop"
        assert secret(same_key_site, "api_token") == "site-token"

    def test_with_another_key_the_database_decides_that_the_key_is_adopted_and_the_rest_follows(
        self, site, pg, made, source, tmp_path
    ):
        key_file = tmp_path / "source.key"
        key_file.write_text(mkey(source))
        old_file = tmp_path / "old.key"
        site_key = mkey(site)
        result = run(
            "restore", str(made.db), "--files", str(made.files), "--settings", str(made.settings),
            "--secrets", "--exclude", "pgdb_dsn", "--key-file", str(key_file), "--old-key-file", str(old_file), "--yes",
        )
        assert result.exit_code == 0, result.output
        assert mkey(site) == mkey(source) and old_file.read_text() == site_key
        assert secret(site, "api_token") == "token-value"  # restored AFTER the switch, under the adopted key
        assert secret(site, "pgdb_dsn") == SITE_DSN  # excluded: still this project's own
        assert plain_setting(site, "site_title") == "Shop"
        assert (site / "files" / "sub" / "b.txt").read_text() == "nested"

    def test_the_summary_json_of_the_manifest_is_not_needed_to_restore(self, same_key_site, pg, made):
        (made.folder / "manifest.json").unlink()
        assert run("restore", str(made.db)).exit_code == 0

    def test_secret_references_are_pointed_out_after_a_database_restore(self, same_key_site, pg, made):
        result = run("restore", str(made.db))
        assert "secret_ref" in flat(result) and "--secrets" in flat(result)

    def test_the_manifest_is_valid_json_that_names_every_archive(self, made):
        manifest = json.loads((made.folder / "manifest.json").read_text())
        assert set(manifest["archives"]) == {made.db.name, made.files.name, made.settings.name, f"logs-{STAMP}.tar.zst.enc"}

    def test_logs_go_beside_the_live_ones(self, site, passfile):
        """The running system writes to logs/: a restore must not replace them under it."""
        live = site / "logs" / "system.jsonl"
        live.parent.mkdir(exist_ok=True)
        live.write_text("then")
        assert run("backup", "--logs", "--passphrase-file", str(passfile)).exit_code == 0
        (archive,) = backup_folders(site)[0].glob("logs-*")
        live.write_text("now")
        result = run("restore", "--logs", str(archive), "--yes")
        assert result.exit_code == 0, result.output
        (restored,) = (site / "restored-logs").glob("*/system.jsonl")
        assert (restored.read_text(), live.read_text()) == ("then", "now")
