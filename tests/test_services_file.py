"""config/services.toml: what may stand in it, and when a change is used."""

import logging
import os
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

import arc
from arc import _services_file as file
from arc import cli, guard, http
from arc.cli import app

ONE = '[services]\nreports = "http://127.0.0.1:4200"\n'
TWO = ONE + 'legacy = "tcp://10.0.0.5:3306"\n[outside]\nallowed = ["api.one.test", "*.Two.test."]\n'


@pytest.fixture
def written(project):
    def write(text):
        (project / "config").mkdir(exist_ok=True)
        path = project / file.FILE
        path.write_text(text)
        past = time.time() - 60 - write.n  # long finished, and never the date of the one before
        os.utime(path, (past, past))
        write.n += 1
        return path

    write.n = 0
    return write


@pytest.fixture
def at_once(monkeypatch):
    monkeypatch.setattr(file, "_LOOK_AGAIN_SECONDS", 0)


def test_what_it_says():
    assert file.parse("") == file.NOTHING == file.parse(file.TEMPLATE)
    listed = file.parse(TWO)
    assert listed.services == {"reports": "http://127.0.0.1:4200", "legacy": "tcp://10.0.0.5:3306"}
    assert listed.outside == {"api.one.test", "*.two.test"}


@pytest.mark.parametrize(
    ("text", "says"),
    [
        ("[services]\nreports = http://a", "line 2"), ("[service]\na = 'http://b'", "'service' is not known"),
        ("services = 1", "must be a table"), ("[outside]\nalowed = []", "'alowed' is not known"),
        ("[outside]\nallowed = 'a.test'", "must be a list"), ("[outside]\nallowed = [1]", "must be a list"),
        ("[outside]\nallowed = ['https://a.test/']", "not a site name"), ("[outside]\nallowed = ['']", "not a site name"),
        ("[services]\nReports = 'http://a'", "Reports: the name"), ("[services]\na = 1", "a: the address must be text"),
        ("[services]\na.b = 'http://c'", "a: the address must be text"), ("[services]\na = 'ftp://b'", "must start with"),
        ("[services]\na = 'http://'", "must start with"), ("[services]\na = 'tcp://b'", "needs a port"),
        ("[services]\na = 'http://b:99999'", "not an address"), ("[services]\na = 'http://u:p@b'", "no password"),
        ("[services]\na = 'http://b?x=1'", "no password or query"), ("[services]\na = 'http://b'\na = 'http://c'", "overwrite"),
    ],
)  # fmt: skip
def test_what_is_wrong_is_said(text, says):
    with pytest.raises(file.ServicesFileError, match="^config/services.toml: ") as caught:
        file.parse(text)
    assert says in str(caught.value)


def test_a_change_is_used_without_a_restart(project, written, at_once):
    arc.boot(project, force=True, entry_points=[])
    with pytest.raises(http.NoSuchService):
        arc.http.service("reports")
    written(ONE)
    assert arc.http.service("reports").base == "http://127.0.0.1:4200"
    written(TWO)
    assert guard.allowed()[file.FILE] == ["10.0.0.5:3306", "127.0.0.1:4200"]
    assert guard._is_allowed(guard.parse_ip("10.0.0.5"), 3306)
    written("")
    assert not guard._is_allowed(guard.parse_ip("10.0.0.5"), 3306) and guard.allowed()[file.FILE] == []


def test_the_file_is_looked_at_once_a_second_and_never_half_written(project, written, monkeypatch):
    path = written(ONE)
    arc.boot(project, force=True, entry_points=[])
    path.write_text(TWO)
    file.current()
    assert "legacy" not in file.current().services
    monkeypatch.setattr(file, "_LOOK_AGAIN_SECONDS", 0)
    path.write_text(TWO + "# changed just now")
    assert "legacy" not in file.current().services
    end = time.monotonic() + 3
    while "legacy" not in file.current().services and time.monotonic() < end:
        time.sleep(0.02)
    assert "legacy" in file.current().services


def test_a_mistake_changes_nothing_in_a_running_process(project, written, at_once):
    messages = []
    handler = logging.Handler()
    handler.emit = lambda record: messages.append((record.levelname, record.getMessage()))
    written(TWO)
    arc.boot(project, force=True, entry_points=[])
    logging.getLogger("arc.guard").addHandler(handler)
    try:
        written("[services\n")
        for _ in range(3):
            assert file.current().services.keys() == {"reports", "legacy"} and file.current().outside
        assert [level for level, _ in messages] == ["ERROR"] and "stays in use" in messages[0][1]
        written(ONE)
        assert file.current().services.keys() == {"reports"} and messages[1][0] == "INFO"
    finally:
        logging.getLogger("arc.guard").removeHandler(handler)


async def test_a_process_that_starts_with_a_mistake_allows_nothing(project, written, at_once):
    written("[outside]\nallowed = 'api.one.test'")
    arc.boot(project, force=True, entry_points=[])
    for call in (lambda: http.check("https://example.com/"), lambda: http.get("https://example.com/")):
        with pytest.raises(http.Blocked, match="must be a list"):
            await call()
    with pytest.raises(http.Blocked):
        arc.http.service("reports")
    assert guard.allowed()[file.FILE] == []
    written(ONE)
    assert arc.http.service("reports")


def test_a_file_that_is_gone(project, written, at_once):
    path = written(TWO)
    arc.boot(project, force=True, entry_points=[])
    path.unlink()
    assert file.current().outside, "an editor may be about to put the new one there"
    assert file.current() == file.NOTHING


def test_doctor_says_what_is_wrong(project, written, monkeypatch):
    monkeypatch.chdir(project)
    run = CliRunner().invoke
    assert run(app, ["doctor"]).exit_code == 0
    written("[services]\nreports = 'ftp://a'")
    done = run(app, ["doctor"])
    assert done.exit_code == 1 and "must start with http" in " ".join(done.output.split())
    done = run(app, ["doctor", "--json"])
    assert done.exit_code == 1 and '"problem": "config/services.toml: [services] reports' in done.output


def test_a_new_project_has_one(tmp_path, monkeypatch):
    def fake_run(cmd, cwd):
        if cmd[:2] == ["git", "clone"]:
            Path(cmd[-1]).mkdir(parents=True)

    monkeypatch.setattr(cli, "run", fake_run)
    done = CliRunner().invoke(app, ["init", str(tmp_path / "shop"), "--kernel-repo", "https://example.invalid/arc.git"])
    found = list(tmp_path.rglob("services.toml"))
    assert len(found) == 1, done.output
    assert found[0].read_text() == file.TEMPLATE
