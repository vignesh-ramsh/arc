"""The backup every night (arc/nightly.py): the line in the crontab, the passphrase, the run and its proof, and what
`arc doctor` says. The crontab is a stand-in (conftest.py) and so are the database tools; test_backup_live.py does the
run on a real database."""

import json
import os
import shutil
import stat
import subprocess
import time

import pytest
from typer.testing import CliRunner

from arc import backup, backupcmd, cli, nightly

from .test_backup import make_project
from .test_backup_cli import FakePgdump

THEIRS = ["# my own jobs", "0 */6 * * * bench backup # bench auto backups", ""]


class Pgdump(FakePgdump):
    class NoTrial(Exception):
        pass

    rows = {"invoice": 2, "customer": 1}
    trial = rows

    def dump_and_count(self, dsn, path):
        self.dump(dsn, path)
        return dict(self.rows)

    def restore_trial(self, dsn, path):
        self.calls.append(("trial", dsn, path.read_bytes()))
        if isinstance(self.trial, Exception):
            raise self.trial
        return dict(self.trial)


@pytest.fixture
def pg(monkeypatch):
    fake = Pgdump()
    for module in (backupcmd, nightly):
        monkeypatch.setattr(module, "_pgdump", lambda: fake)
    return fake


@pytest.fixture
def shop(tmp_path, monkeypatch, pg, crontab):
    root = make_project(tmp_path / "my shop")
    (root / "logs").mkdir(exist_ok=True)
    (root / "logs" / "system.jsonl").write_text('{"message": "hello"}\n')
    monkeypatch.chdir(root)
    return root


def arc(*args):
    return CliRunner().invoke(cli.app, ["backup", *args])


def backups(root):
    folder = root / nightly.FOLDER
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


# --------------------------------------------------------------------------- #
# the crontab
# --------------------------------------------------------------------------- #
def test_a_line_is_added_changed_and_removed_and_the_others_stay(shop, crontab):
    crontab.write_text("\n".join(THEIRS) + "\n")
    assert arc("schedule").exit_code == 0
    *others, ours = crontab.read_text().splitlines()
    assert others == THEIRS
    assert ours.startswith("1 0 * * * cd ") and "backup nightly --keep 14 >>" in ours

    assert arc("schedule", "--at", "23:30", "--keep", "3", "--no-test-restore").exit_code == 0
    *others, ours = crontab.read_text().splitlines()
    assert others == THEIRS
    assert ours.startswith("30 23 * * * ") and "--keep 3 --no-test-restore" in ours

    assert arc("schedule", "--off").exit_code == 0
    assert crontab.read_text().splitlines() == THEIRS


def test_two_projects_have_a_line_each(tmp_path, crontab):
    one, two = tmp_path / "shop", tmp_path / "shop2"
    for root in (one, two, one):
        nightly.set_schedule(root, nightly.cron_line(root))
    assert len(crontab.read_text().splitlines()) == 2
    nightly.set_schedule(one, None)
    assert nightly.scheduled(one) is None and nightly.scheduled(two)


@pytest.mark.parametrize("name", ["my shop", "it's 100% ours", "$HOME;ls"])
def test_the_line_runs_in_the_project_whatever_its_name(tmp_path, name):
    root = tmp_path / name
    (root / ".venv/bin").mkdir(parents=True)
    (root / "logs").mkdir()
    (root / ".venv/bin/arc").write_text('#!/bin/sh\npwd; echo "$@"\n')
    (root / ".venv/bin/arc").chmod(0o755)
    command = nightly.cron_line(root).split(" ", 5)[5]
    assert "%" not in command.replace(r"\%", "")
    subprocess.run(["/bin/sh", "-c", command.replace(r"\%", "%")], check=True)  # as cron does
    assert (root / "logs/backup.log").read_text().splitlines() == [os.path.realpath(root), "backup nightly --keep 14"]


@pytest.mark.parametrize("at", ["24:00", "7", "12:60", "noon", "1:2"])
def test_a_time_that_does_not_exist_changes_nothing(shop, crontab, at):
    result = arc("schedule", "--at", at)
    assert result.exit_code == 1 and "not a time of day" in result.output
    assert not crontab.exists() and not (shop / nightly.PASSPHRASE).exists()


def test_a_crontab_that_cannot_be_read_is_not_overwritten(shop, crontab, tmp_path, monkeypatch):
    tool = tmp_path / "crontab"
    tool.write_text(f'#!/bin/sh\n[ "$1" = "-l" ] && {{ echo "permission denied" >&2; exit 1; }}\ntouch "{crontab}"\n')
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    result = arc("schedule")
    assert result.exit_code == 1 and "permission denied" in result.output
    assert not crontab.exists()


# --------------------------------------------------------------------------- #
# arc init
# --------------------------------------------------------------------------- #
@pytest.fixture
def init(tmp_path, monkeypatch, crontab):
    monkeypatch.setattr(cli, "run", lambda *args, **kwargs: None)
    root = tmp_path / "new"

    def run():
        result = CliRunner().invoke(cli.app, ["init", str(root), "--kernel-repo", "x"])
        assert result.exit_code == 0, result.output
        return result.output

    return root, run


def test_init_always_turns_it_on(init, crontab):
    root, run = init
    output = run()
    assert crontab.read_text().splitlines() == [nightly.cron_line(root)]
    assert "every night at 00:01" in output
    assert stat.S_IMODE((root / "logs/backup.log").stat().st_mode) & 0o027 == 0
    passphrase = root / nightly.PASSPHRASE
    assert stat.S_IMODE(passphrase.stat().st_mode) == 0o600 and len(passphrase.read_text()) >= backup.MIN_PASSPHRASE_LENGTH
    assert passphrase.read_text() not in output  # not a terminal: it would end up in a script's log
    assert ".arc/backup.passphrase" in (root / ".gitignore").read_text().splitlines()


def test_init_again_keeps_the_time_and_the_passphrase(init, crontab):
    root, run = init
    run()
    before = (root / nightly.PASSPHRASE).read_text()
    nightly.set_schedule(root, nightly.cron_line(root, at="05:00"))
    run()
    assert crontab.read_text().splitlines() == [nightly.cron_line(root, at="05:00")]
    assert (root / nightly.PASSPHRASE).read_text() == before


def test_init_goes_on_without_cron(init, monkeypatch):
    root, run = init
    monkeypatch.setattr(nightly.shutil, "which", lambda name: None)
    output = " ".join(run().split())
    assert "No nightly backup was set up: this machine has no cron" in output and "arc backup nightly" in output


# --------------------------------------------------------------------------- #
# the run
# --------------------------------------------------------------------------- #
def test_a_night(shop, pg):
    arc("schedule")
    result = arc("nightly")
    assert result.exit_code == 0, result.output
    (name,) = backups(shop)
    kinds = {record["kind"] for record in backup.read_manifest(shop / nightly.FOLDER / name)["archives"].values()}
    assert kinds == {"db", "files", "settings", "logs"}
    assert ("trial", backup_dsn(shop), b"PGDMP-fake") in pg.calls
    said = json.loads((shop / "logs/system.jsonl").read_text().splitlines()[-1])
    assert "2 tables with 3 rows" in said["message"], said


def backup_dsn(root):
    return nightly.SettingsManager(root / ".arc").get("pgdb_dsn", reveal=True)


def test_without_a_trial_database_it_says_so(shop, pg):
    arc("schedule")
    pg.trial = pg.NoTrial("may not create databases")
    assert arc("nightly").exit_code == 0
    assert "No trial restore: may not create databases" in (shop / "logs/system.jsonl").read_text()
    pg.calls.clear()
    time.sleep(1.1)  # a backup's name is its second
    assert arc("nightly", "--no-test-restore").exit_code == 0
    assert not [call for call in pg.calls if call[0] == "trial"]


@pytest.mark.parametrize("trial, reason", [
    ({"invoice": 1, "customer": 1}, "invoice: 2 -> 1"),
    ({"invoice": 2}, "customer: 1 -> no table"),
    (FakePgdump.DumpError("pg_restore failed"), "pg_restore failed"),
])  # fmt: skip
def test_a_bad_backup_is_an_error_and_pushes_no_good_one_out(shop, pg, trial, reason):
    arc("schedule")
    assert arc("nightly").exit_code == 0
    (good,) = backups(shop)
    pg.trial = trial
    time.sleep(1.1)
    assert arc("nightly", "--keep", "1").exit_code == 1
    assert good in backups(shop)
    assert reason in (shop / "logs/errors.jsonl").read_text()


def test_a_dump_that_fails_is_an_error_with_its_reason(shop, pg):
    arc("schedule")
    pg.fail_dump = True
    assert arc("nightly").exit_code == 1
    assert backups(shop) == [] and "permission denied for table" in (shop / "logs/errors.jsonl").read_text()


def test_only_the_newest_are_kept_and_never_one_made_by_hand(shop):
    arc("schedule")
    by_hand = shop / "backups" / "20200101T000000Z"
    shutil.copytree(shop / ".arc", by_hand)
    for _ in range(3):
        assert arc("nightly", "--keep", "2").exit_code == 0
        time.sleep(1.1)
    assert len(backups(shop)) == 2 and by_hand.is_dir()


def test_before_a_database_is_connected(shop, monkeypatch):
    nightly.SettingsManager(shop / ".arc").delete("pgdb_dsn")
    arc("schedule")
    result = arc("nightly")
    assert result.exit_code == 0, result.output
    assert "there is no database yet" in (shop / "logs/system.jsonl").read_text()


def test_without_its_passphrase(shop):
    assert arc("nightly").exit_code == 1
    assert "backup.passphrase is missing" in (shop / "logs/errors.jsonl").read_text()


# --------------------------------------------------------------------------- #
# arc doctor
# --------------------------------------------------------------------------- #
def test_what_doctor_says(shop):
    assert "arc backup schedule" in nightly.problem(shop)
    arc("schedule")
    assert nightly.problem(shop) is None  # the first night is still to come
    long_ago = time.time() - 3 * 86400
    os.utime(shop / nightly.PASSPHRASE, (long_ago, long_ago))
    assert "no nightly backup was ever made; see logs/backup.log" in nightly.problem(shop)
    folder = shop / nightly.FOLDER
    (folder / "20260101T000000Z").mkdir(parents=True)
    assert "2026-01-01" in nightly.problem(shop)
    arc("schedule", "--off")
    assert "not in the crontab" in nightly.problem(shop)
    (folder / time.strftime(backup.STAMP_FORMAT, time.gmtime())).mkdir()
    assert nightly.problem(shop) is None
