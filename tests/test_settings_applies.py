"""When a change to a setting is used (arc.settings APPLIES): a `live` one within half a second; a `restart` one after
a restart, since a process serving from memory keeps the value it started with; a `deploy` one at the next
`arc deploy`. Which saved values the running processes do not use yet is read from the process registry
(waiting_for_restart), from any process."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

import pytest

import arc
from arc import _state
from arc.settings import SettingsError, SettingsManager

from .conftest import FakeEntryPoint, write_lock
from .test_settings_in_memory import in_another_process, subscribe


@pytest.fixture
def arc_dir(project: Path) -> Path:
    return project / ".arc"


@pytest.fixture
def manager(arc_dir: Path) -> SettingsManager:
    return SettingsManager(arc_dir)


@pytest.fixture
def registered(project: Path):
    """Register this test process the way the bridge does; take the entry away afterwards."""
    yield lambda manager, role="gateway": arc.events.register_process(
        project, role=role, settings_at_start=manager.boot_fingerprints()
    )
    arc.events.unregister_process(project)


class TestDeclaring:
    def test_live_is_the_default_and_a_label_stays_when_declared_again_without_one(self, manager):
        manager.declare("shop_limit", type=int, default=3)
        assert manager.applies("shop_limit") == "live"
        manager.declare("shop_pool", type=int, default=3, applies="restart")
        manager.declare("shop_pool", type=int, default=3)
        assert manager.applies("shop_pool") == "restart"

    def test_an_unknown_label_and_two_that_disagree_are_refused(self, manager):
        with pytest.raises(SettingsError, match="one of live, restart, deploy"):
            manager.declare("shop_pool", type=str, applies="later")
        manager.declare("shop_pool", type=str, applies="restart")
        manager.declare("shop_pool", type=str, applies="restart")  # the same again is fine
        with pytest.raises(SettingsError, match="already declared with applies='restart'"):
            manager.declare("shop_pool", type=str, applies="live")

    def test_the_listing_says_when_a_change_is_used(self, manager):
        manager.declare("shop_pool", type=int, default=3, applies="restart")
        manager.declare("shop_url", type=str, applies="deploy")
        manager.set("shop_note", "a key nobody declares")
        listing = manager.list_all()
        assert listing["shop_pool"]["applies"] == "restart"
        assert listing["shop_url"]["applies"] == "deploy"
        assert listing["shop_note"]["applies"] is None

    def test_the_labels_reach_a_process_that_did_not_boot_and_move_no_updated_at(self, manager, arc_dir):
        manager.declare("shop_pool", type=int, default=3, doc="Pool size.", applies="restart")
        manager.declare("shop_url", type=str, doc="Where it is.", applies="deploy")
        manager.declare("shop_banner", type=str, doc="Text on top.")
        manager.sync_descriptions()
        stamps = arc.store.all_stamps(manager._conn)
        assert manager.sync_applies() == 3
        assert manager.sync_applies() == 0  # nothing changed: nothing written
        assert arc.store.all_stamps(manager._conn) == stamps
        cli = SettingsManager(arc_dir)  # `arc settings set`: no plugin declared anything here
        assert (cli.applies("shop_pool"), cli.applies("shop_url"), cli.applies("shop_banner")) == ("restart", "deploy", "live")
        assert cli.list_all()["shop_pool"]["applies"] == "restart"
        assert cli.applies("never_declared") is None


class TestServingFromMemory:
    def test_a_restart_setting_keeps_the_value_the_process_started_with(self, manager, arc_dir):
        manager.declare("shop_pool", type=int, default=3, applies="restart")
        manager.set("shop_pool", "5")
        manager.serve_from_memory()
        in_another_process(arc_dir, "m.set('shop_pool', '8')")

        assert manager.refresh() == []  # its value in use did not change
        assert manager.get("shop_pool") == 5
        assert manager.saved_for_restart() == ["shop_pool"]
        assert manager.saved_for_restart() == []  # said once
        assert manager.list_all()["shop_pool"]["value"] == "8"  # the Settings page shows what is saved
        manager.serve_from_memory()  # what a restart does
        assert manager.get("shop_pool") == 8

    def test_a_write_in_this_process_does_not_change_it_either(self, manager):
        manager.declare("shop_pool", type=int, default=3, applies="restart")
        manager.serve_from_memory()
        manager.set("shop_pool", "9")
        assert manager.get("shop_pool") == 3
        assert manager.refresh() == [] and manager.saved_for_restart() == ["shop_pool"]

    def test_a_restart_secret_keeps_its_value_too(self, manager, arc_dir):
        manager.declare("shop_dsn", type=str, secret=True, applies="restart")
        manager.set("shop_dsn", "postgres://old", secret=True)
        manager.serve_from_memory()
        in_another_process(arc_dir, "m.set('shop_dsn', 'postgres://new', secret=True)")
        assert manager.refresh() == []
        assert manager.get("shop_dsn", reveal=True) == "postgres://old"
        assert manager.saved_for_restart() == ["shop_dsn"]

    def test_live_and_deploy_settings_are_in_use_at_once(self, manager, arc_dir):
        manager.declare("shop_url", type=str, applies="deploy")
        manager.declare("shop_banner", type=str)
        manager.serve_from_memory()
        in_another_process(arc_dir, "m.set('shop_url', 'a'); m.set('shop_banner', 'b')")
        assert manager.refresh() == ["shop_banner", "shop_url"]
        assert manager.get("shop_url") == "a" and manager.get("shop_banner") == "b"
        assert manager.saved_for_restart() == []

    def test_a_process_reading_the_store_reads_what_is_saved(self, manager):
        """The CLI, scripts and tests: nothing is held, so nothing waits."""
        manager.declare("shop_pool", type=int, default=3, applies="restart")
        manager.set("shop_pool", "4")
        assert manager.get("shop_pool") == 4
        assert manager.boot_fingerprints() == {}


class TestWaitingForRestart:
    def test_only_a_changed_restart_setting_waits_and_an_undo_ends_it(self, manager, arc_dir, project, registered):
        manager.declare("shop_pool", type=int, default=3, applies="restart")
        manager.declare("shop_banner", type=str)
        manager.serve_from_memory()
        registered(manager)
        cli = SettingsManager(arc_dir)
        assert cli.waiting_for_restart(project) == {}

        cli.set("shop_banner", "x")
        assert cli.waiting_for_restart(project) == {}
        cli.set("shop_pool", "7")
        assert cli.waiting_for_restart(project) == {"shop_pool": [{"pid": os.getpid(), "role": "gateway"}]}
        cli.delete("shop_pool")  # back to what the process started with
        assert cli.waiting_for_restart(project) == {}
        cli.set("shop_pool", "")  # empty is not the same as unset
        assert list(cli.waiting_for_restart(project)) == ["shop_pool"]

    def test_a_secret_saved_again_waits_as_it_is_told_apart_only_by_when(self, manager, arc_dir, project, registered):
        manager.declare("shop_dsn", type=str, secret=True, applies="restart")
        manager.set("shop_dsn", "postgres://a", secret=True)
        manager.serve_from_memory()
        registered(manager)
        cli = SettingsManager(arc_dir)
        assert cli.waiting_for_restart(project) == {}
        cli.set("shop_dsn", "postgres://b", secret=True)
        assert list(cli.waiting_for_restart(project)) == ["shop_dsn"]

    def test_the_registry_holds_no_value(self, manager, project, registered):
        manager.declare("shop_pool", type=str, applies="restart")
        manager.declare("shop_dsn", type=str, secret=True, applies="restart")
        manager.set("shop_pool", "value-in-the-store")
        manager.set("shop_dsn", "postgres://user:hunter2@db", secret=True)
        manager.serve_from_memory()
        text = registered(manager).read_text()
        assert set(json.loads(text)["settings_at_start"]) == {"shop_pool", "shop_dsn"}
        assert "value-in-the-store" not in text and "hunter2" not in text

    def test_a_process_that_recorded_nothing_is_left_out(self, manager, arc_dir, project):
        manager.declare("shop_pool", type=str, applies="restart")
        arc.events.register_process(project, role="old-worker")  # started before processes recorded this
        try:
            SettingsManager(arc_dir).set("shop_pool", "1")
            assert SettingsManager(arc_dir).waiting_for_restart(project) == {}
        finally:
            arc.events.unregister_process(project)


@pytest.fixture
def logged():
    """What arc.events logs (its logger does not reach caplog)."""
    records: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = Keep(logging.INFO)
    logger = logging.getLogger("arc.events")
    logger.addHandler(handler)
    yield records
    logger.removeHandler(handler)


def boot_with_a_restart_setting(project: Path) -> None:
    def register(kernel):
        kernel.settings.declare("shop_pool", type=int, default=3, doc="Pool size.", applies="restart")
        kernel.export("shop", object(), requires=[], optional_requires=[])

    write_lock(project, [{"name": "shop"}])
    arc.boot(project_root=project, entry_points=[FakeEntryPoint("shop", register)])


async def wait_for(check, seconds: float = 5.0):
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.05)


class TestTheProcessBridge:
    async def test_a_save_is_not_announced_as_in_use_but_logged_and_recorded_as_waiting(self, project, logged):
        boot_with_a_restart_setting(project)
        _, queue = subscribe()
        arc.events.install_process_bridge(role="test-worker")
        try:
            entry = arc.events.list_processes(project)[0]
            assert {"shop_pool", "arc_server_timezone", "log_level"} <= set(entry["settings_at_start"])
            assert _state.get_kernel().settings.applies("shop_pool") == "restart"

            await asyncio.to_thread(
                in_another_process, project / ".arc", "m.set('shop_pool', '6'); m.set('shop_banner', 'b')"
            )
            async with asyncio.timeout(5):
                assert await queue.get() == ["shop_banner"]  # the restart setting is not in the event
            await wait_for(lambda: any("apply after a restart" in r.getMessage() for r in logged))
            assert arc.settings.get("shop_pool") == 3
            assert arc.settings.waiting_for_restart() == {"shop_pool": [{"pid": os.getpid(), "role": "test-worker"}]}
        finally:
            await arc.events.uninstall_process_bridge()
        assert arc.settings.get("shop_pool") == 6  # reading the store again: what is saved

    async def test_the_time_zone_stays_the_one_the_database_sessions_were_given(self, project):
        """arc_server_timezone is read by the code on every call and by pgdb once per connection: under the bridge
        both see the value the process started with, so they never disagree on what "today" is."""
        boot_with_a_restart_setting(project)
        arc.settings.set("arc_server_timezone", "Asia/Kolkata")
        _, queue = subscribe()
        arc.events.install_process_bridge(role="test-worker")
        try:
            assert arc.tz.server_timezone().key == "Asia/Kolkata"
            await asyncio.to_thread(
                in_another_process, project / ".arc",
                "m.set('arc_server_timezone', 'America/New_York'); m.set('shop_banner', 'b')",
            )
            async with asyncio.timeout(5):
                assert await queue.get() == ["shop_banner"]  # loaded: the zone change is in the same snapshot
            assert arc.tz.server_timezone().key == "Asia/Kolkata"
            assert list(arc.settings.waiting_for_restart()) == ["arc_server_timezone"]
        finally:
            await arc.events.uninstall_process_bridge()
