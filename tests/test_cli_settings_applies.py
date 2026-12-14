"""`arc settings set/delete` say when a change is used, by the label the last boot copied into the store (no boot
needed); `arc settings list` shows the label and what waits; `arc settings pending` lists what waits, and where."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

import arc
from arc import cli
from arc.settings import SettingsManager


@pytest.fixture(autouse=True)
def _no_kernel_left_booted():
    yield
    arc.shutdown()


@pytest.fixture
def run(project: Path, monkeypatch):
    monkeypatch.chdir(project)

    def invoke(*args: str):
        result = CliRunner().invoke(cli.app, ["settings", *args])
        return result, " ".join(result.output.split())

    return invoke


@pytest.fixture
def labelled(project: Path) -> SettingsManager:
    """A store as a boot leaves it: the labels of three declared keys copied in."""
    m = SettingsManager(project / ".arc")
    m.declare("shop_pool", type=int, default=3, doc="Pool size.", applies="restart")
    m.declare("shop_url", type=str, doc="Where it is.", applies="deploy")
    m.declare("shop_banner", type=str, doc="Text on top.")
    m.sync_descriptions()
    m.sync_applies()
    return m


@pytest.fixture
def a_running_worker(project: Path, labelled: SettingsManager):
    """This test process, registered as a gateway that started with the values saved now."""
    labelled.serve_from_memory()
    arc.events.register_process(project, role="gateway", settings_at_start=labelled.boot_fingerprints())
    yield
    arc.events.unregister_process(project)


class TestSetAndDelete:
    def test_a_restart_setting_says_so_and_who_still_uses_the_old_value(self, run, a_running_worker):
        result, out = run("set", "shop_pool", "8")
        assert result.exit_code == 0
        assert "Applies after a restart (`arc restart`): until then 1 running process (1 gateway) keeps the value it " \
            "started with." in out

    def test_with_nothing_running_it_says_when_it_is_read(self, run, labelled):
        _, out = run("set", "shop_pool", "8")
        assert "Applies after a restart (`arc restart`): ARC reads it once, when it starts." in out

    def test_a_deploy_setting_and_a_live_one(self, run, labelled):
        _, out = run("set", "shop_url", "https://shop.example")
        assert "Used at the next `arc deploy`" in out
        _, out = run("set", "shop_banner", "hi")
        assert "In use within a second" in out

    def test_a_key_nobody_declares_gets_no_promise(self, run, labelled):
        _, out = run("set", "shop_unknown", "1", "--type", "int")
        assert "Set shop_unknown = 1" in out and "restart" not in out and "within a second" not in out

    def test_delete_says_it_too(self, run, labelled):
        run("set", "shop_pool", "8")
        result, out = run("delete", "shop_pool")
        assert result.exit_code == 0 and "Applies after a restart" in out


class TestListAndPending:
    def test_pending_says_nothing_waits_then_names_the_key_and_the_process(self, run, a_running_worker):
        _, out = run("pending")
        assert "Nothing waiting" in out
        run("set", "shop_pool", "8")
        result, out = run("pending")
        assert result.exit_code == 0
        assert "shop_pool" in out and f"gateway {__import__('os').getpid()}" in out and "arc restart" in out

    def test_list_shows_the_label_and_marks_what_waits(self, run, a_running_worker, monkeypatch, labelled):
        monkeypatch.setattr(cli, "_settings_manager_that_knows_declared_keys", lambda root: (labelled, None))
        monkeypatch.setenv("COLUMNS", "250")
        run("set", "shop_pool", "8")
        result, out = run("list")
        assert result.exit_code == 0
        assert "applies" in out and "restart: waiting" in out and "deploy" in out
        assert "Saved, not in use until a restart (`arc restart`): shop_pool" in out
