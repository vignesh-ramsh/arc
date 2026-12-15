"""A plugins.lock that cannot be read is said in words, with how to rebuild it, and writing the lock cannot leave half a
file behind.

The lock is read at every start and by most commands. A bad one used to surface as a bare TOML parser error, a
traceback from every command, and `save_lock` truncated the file before writing it, so a crash in between made the
bad one."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import tomlkit
from rich.console import Console
from typer.testing import CliRunner

import arc
from arc import cli, registry
from tests.conftest import write_lock

BROKEN = "[plugins.admin\nenabled = tru"


@pytest.fixture
def broken(project: Path, monkeypatch) -> Path:
    monkeypatch.chdir(project)
    monkeypatch.setattr(cli, "console", Console(width=400))
    path = project / ".arc" / "plugins.lock"
    path.write_text(BROKEN)
    return path


@pytest.fixture(autouse=True)
def _no_kernel_left_booted():
    yield
    arc.shutdown()


# ------------------------------------------------------------------ reading


def test_a_missing_lock_is_an_empty_one(tmp_path: Path):
    assert dict(registry.load_lock(tmp_path / "plugins.lock")["plugins"]) == {}


def test_a_lock_that_is_not_toml_says_what_to_do(broken: Path):
    with pytest.raises(registry.RegistryError) as raised:
        registry.load_lock(broken)
    message = str(raised.value)
    assert str(broken) in message and "cannot be read" in message
    assert "arc build" in message and "arc plugin disable" in message and ".broken" in message


def test_a_lock_that_is_not_text_says_it_too(tmp_path: Path):
    path = tmp_path / "plugins.lock"
    path.write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(registry.RegistryError, match="cannot be read"):
        registry.load_lock(path)


def test_a_lock_whose_plugins_is_not_a_table_is_refused(tmp_path: Path):
    path = tmp_path / "plugins.lock"
    path.write_text("plugins = 3\n")
    with pytest.raises(registry.RegistryError, match="`plugins` is not a table"):
        registry.load_lock(path)


def test_a_good_lock_still_loads(project: Path):
    write_lock(project, [{"name": "mail"}])
    doc = registry.load_lock(project / ".arc" / "plugins.lock")
    assert [name for name, _ in registry.list_plugins(doc)] == ["mail"]


# ------------------------------------------------------------------ what each reader does with it


def test_boot_refuses_it_as_a_boot_error_not_a_parser_error(project: Path, broken: Path):
    with pytest.raises(arc.BootError, match="plugins.lock cannot be read"):
        arc.boot(project_root=project)


def test_a_command_says_it_and_exits_with_1_without_a_traceback(broken: Path):
    result = CliRunner().invoke(cli.app, ["plugin", "list"])
    out = " ".join(result.output.split())
    assert result.exit_code == 1
    assert "cannot be read" in out and "arc build" in out
    assert not isinstance(result.exception, tomlkit.exceptions.ParseError)


def test_doctor_reports_it_as_a_failed_check(broken: Path):
    result = CliRunner().invoke(cli.app, ["doctor"])
    assert result.exit_code != 0
    assert "cannot be read" in " ".join(result.output.split())


def test_the_extra_plugin_commands_loader_does_not_take_every_command_down(broken: Path):
    # `arc --help` and every unrelated command still run: the loader that adds plugins' own commands skips a lock it
    # cannot read, and the command that needs the lock says what is wrong with it.
    assert CliRunner().invoke(cli.app, ["--help"]).exit_code == 0


# ------------------------------------------------------------------ writing


def _doc(name: str = "mail") -> tomlkit.TOMLDocument:
    doc = tomlkit.document()
    doc["plugins"] = tomlkit.table()
    doc["plugins"][name] = tomlkit.table()
    doc["plugins"][name]["enabled"] = True
    return doc


def test_saving_writes_the_lock_and_leaves_no_temporary_file(tmp_path: Path):
    path = tmp_path / "plugins.lock"
    registry.save_lock(path, _doc())
    assert "mail" in registry.load_lock(path)["plugins"]
    assert os.listdir(tmp_path) == ["plugins.lock"]


def test_saving_keeps_the_files_permissions(tmp_path: Path):
    path = tmp_path / "plugins.lock"
    path.write_text("[plugins]\n")
    path.chmod(0o640)
    registry.save_lock(path, _doc())
    assert path.stat().st_mode & 0o777 == 0o640


def test_a_failure_while_writing_leaves_the_old_lock_whole(tmp_path: Path, monkeypatch):
    path = tmp_path / "plugins.lock"
    registry.save_lock(path, _doc("mail"))
    before = path.read_text()

    def explode(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(tomlkit, "dumps", explode)
    with pytest.raises(OSError, match="disk full"):
        registry.save_lock(path, _doc("admin"))
    assert path.read_text() == before
    assert os.listdir(tmp_path) == ["plugins.lock"]


def test_a_crash_between_writing_and_replacing_leaves_the_old_lock_whole(tmp_path: Path, monkeypatch):
    path = tmp_path / "plugins.lock"
    registry.save_lock(path, _doc("mail"))
    before = path.read_text()

    def crash(src, dst):
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(KeyboardInterrupt):
        registry.save_lock(path, _doc("admin"))
    assert path.read_text() == before
    assert os.listdir(tmp_path) == ["plugins.lock"]
