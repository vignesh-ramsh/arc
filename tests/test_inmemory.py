"""arc.inmemory.InMemoryCopy (a plugin's copy of a table, kept in memory) and arc.events.broadcast (how a write in one
process tells the others to read it again)."""

from __future__ import annotations

import asyncio
import logging

import pytest

import arc
from arc import _state
from arc.inmemory import InMemoryCopy

from .test_settings_in_memory import boot, in_another_process


class Source:
    """What a copy reads: counts the reads, can fail or hang until let go."""

    def __init__(self, value="v1"):
        self.value = value
        self.reads = 0
        self.error: Exception | None = None
        self.gate: asyncio.Event | None = None  # set: reads wait until it is

    async def load(self):
        self.reads += 1
        value, error = self.value, self.error
        if self.gate is not None:
            await self.gate.wait()
        if error is not None:
            raise error
        return value

    def hang(self) -> None:
        self.gate = asyncio.Event()

    def let_go(self) -> None:
        if self.gate is not None:
            self.gate.set()
        self.gate = None


def copy_of(source: Source, **kwargs) -> InMemoryCopy:
    return InMemoryCopy("things", source.load, changed_event="test.things.changed", **kwargs)


async def settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


class TestInMemoryCopy:
    async def test_read_once_then_from_memory_and_many_first_callers_share_one_read(self):
        source = Source()
        copy = copy_of(source)
        assert await asyncio.gather(*(copy.get() for _ in range(20))) == ["v1"] * 20
        assert await copy.get() == "v1" and await copy.get(wait=False) == "v1"
        assert source.reads == 1

    async def test_after_a_change_a_waiting_caller_gets_the_new_value_a_page_gets_the_old_one_meanwhile(self):
        source = Source()
        copy = copy_of(source)
        await copy.get()
        source.value = "v2"
        source.hang()
        copy.changed(broadcast=False)
        waiting = asyncio.ensure_future(copy.get())
        await settle()
        assert not waiting.done()
        assert await copy.get(wait=False) == "v1"  # never waits
        source.let_go()
        assert await waiting == "v2"
        assert await copy.get(wait=False) == "v2"
        assert source.reads == 2  # the waiting caller and the page shared the one read

    async def test_a_failed_read_keeps_the_copy_is_retried_after_a_pause_and_logged_once(self, caplog):
        source = Source()
        copy = copy_of(source, retry_seconds=0.2)
        await copy.get()
        source.error = ConnectionError("database down")
        copy.changed(broadcast=False)
        with caplog.at_level(logging.WARNING, logger="arc.inmemory"):
            for _ in range(50):  # a page on every response
                assert await copy.get(wait=False) == "v1"
                await settle()
            assert source.reads == 2  # one try, not one per response
            await asyncio.sleep(0.25)
            assert await copy.get(wait=False) == "v1"
            await settle()
            assert source.reads == 3  # tried again after the pause
            with pytest.raises(ConnectionError):
                await copy.get()  # a caller that needs it gets the error
        warnings = [r for r in caplog.records if "could not read things" in r.getMessage()]
        assert len(warnings) == 1 and "database down" in warnings[0].getMessage()

        source.error = None
        source.value = "v2"
        assert await copy.get() == "v2"

    async def test_an_old_copy_is_read_again_in_the_background_while_it_is_still_used(self):
        source = Source()
        copy = copy_of(source, refresh_seconds=0.1)
        await copy.get()
        await asyncio.sleep(0.15)
        source.value = "v2"
        source.hang()
        assert await copy.get() == "v1"  # even a waiting caller: old is not changed
        await settle()
        assert source.reads == 2
        source.let_go()
        await settle()
        assert await copy.get() == "v2"

    async def test_with_nothing_read_a_page_waits_once_then_never(self):
        source = Source()
        source.hang()  # the database is frozen at start
        copy = copy_of(source)
        loop = asyncio.get_running_loop()
        started = loop.time()
        assert await copy.get(wait=False, cold_wait=0.2) is None
        assert 0.15 < loop.time() - started < 1.0
        started = loop.time()
        for _ in range(20):
            assert await copy.get(wait=False, cold_wait=0.2) is None
        assert loop.time() - started < 0.05  # the later ones do not wait at all
        assert source.reads == 1
        source.let_go()
        await settle()
        assert await copy.get(wait=False) == "v1"

    async def test_get_fresh_uses_a_young_copy_and_shares_one_read_for_many_misses(self):
        source = Source()
        copy = copy_of(source)
        await copy.get()
        assert await copy.get_fresh(10.0) == "v1" and source.reads == 1
        source.value = "v2"
        assert await asyncio.gather(*(copy.get_fresh(0.0) for _ in range(10))) == ["v2"] * 10
        assert source.reads == 2

    async def test_a_slow_read_started_earlier_never_replaces_a_newer_one(self):
        source = Source()
        copy = copy_of(source)
        source.hang()
        first = asyncio.ensure_future(copy.get())
        await settle()
        slow_gate = source.gate
        source.gate = None
        source.value = "v2"
        copy.changed(broadcast=False)
        assert await copy.get() == "v2"
        slow_gate.set()
        assert await first == "v1"  # its own caller asked before the change
        assert await copy.get() == "v2"

    async def test_changed_with_no_kernel_or_no_loop_does_not_fail(self):
        assert _state.get_kernel() is None  # the autouse fixture shut any kernel down
        source = Source()
        copy = copy_of(source)
        await copy.get()
        source.value = "v2"
        copy.changed()  # no kernel: nobody to tell, no error
        assert await copy.get() == "v2"
        await asyncio.to_thread(copy.changed, broadcast=False)  # no loop in that thread: the next get reads
        source.value = "v3"
        assert await copy.get() == "v3"


class TestBroadcast:
    def test_the_manager_reports_each_name_once_from_this_process_or_another(self, project):
        from arc.settings import SettingsManager

        manager = SettingsManager(project / ".arc")
        manager.broadcast("old.news")
        assert manager.broadcasts_received() == []  # the first look only takes note
        assert manager.broadcasts_received() == []
        manager.broadcast("shop.things.changed")
        manager.broadcast("shop.things.changed")  # two sends between two looks: one delivery
        assert manager.broadcasts_received() == ["shop.things.changed"]
        in_another_process(project / ".arc", "m.broadcast('shop.things.changed'); m.broadcast('mail.accounts.changed')")
        assert manager.broadcasts_received() == ["mail.accounts.changed", "shop.things.changed"]
        assert manager.broadcasts_received() == []

    def test_a_settings_write_is_not_a_broadcast_and_a_broadcast_is_not_a_settings_change(self, project):
        from arc.settings import SettingsManager

        manager = SettingsManager(project / ".arc")
        manager.serve_from_memory()
        manager.set("shop_banner", "x")
        manager.refresh()
        assert manager.broadcasts_received() == []
        manager.broadcast("shop.things.changed")
        assert manager.refresh() == []
        assert manager.broadcasts_received() == ["shop.things.changed"]

    async def test_the_bridge_delivers_a_broadcast_from_another_process_and_from_this_one(self, project):
        boot(project)
        received: asyncio.Queue = asyncio.Queue()

        async def on_things_changed():
            received.put_nowait("changed")

        arc.events.on("shop.things.changed", on_things_changed)
        arc.events.install_process_bridge(role="test-worker")
        try:
            await asyncio.to_thread(in_another_process, project / ".arc", "m.broadcast('shop.things.changed')")
            async with asyncio.timeout(5):
                assert await received.get() == "changed"
            arc.events.broadcast("shop.things.changed")
            async with asyncio.timeout(5):
                assert await received.get() == "changed"
        finally:
            await arc.events.uninstall_process_bridge()

    async def test_a_handler_that_waits_does_not_hold_up_the_watcher(self, project):
        boot(project)
        stuck = asyncio.Event()
        settings_seen: asyncio.Queue = asyncio.Queue()

        async def on_things_changed():
            await stuck.wait()  # a handler waiting on a frozen database

        async def on_settings_changed(keys):
            settings_seen.put_nowait(keys)

        arc.events.on("shop.things.changed", on_things_changed)
        arc.events.on(arc.events.SETTINGS_CHANGED_EVENT, on_settings_changed)
        arc.events.install_process_bridge(role="test-worker")
        try:
            arc.events.broadcast("shop.things.changed")
            await asyncio.sleep(1.2)
            await asyncio.to_thread(in_another_process, project / ".arc", "m.set('shop_banner', 'new')")
            async with asyncio.timeout(5):
                assert await settings_seen.get() == ["shop_banner"]
        finally:
            await arc.events.uninstall_process_bridge()  # also cancels the stuck delivery

    async def test_an_in_memory_copy_is_read_again_when_another_process_says_it_changed(self, project):
        boot(project)
        source = Source()
        copy = copy_of(source)
        copy.subscribe()
        arc.events.install_process_bridge(role="test-worker")
        try:
            assert await copy.get() == "v1"
            source.value = "v2"
            await asyncio.to_thread(in_another_process, project / ".arc", "m.broadcast('test.things.changed')")
            async with asyncio.timeout(5):
                while await copy.get(wait=False) != "v2":
                    await asyncio.sleep(0.05)
            assert source.reads == 2
        finally:
            await arc.events.uninstall_process_bridge()

    def test_a_kernel_name_or_an_empty_one_is_refused(self, project):
        boot(project)
        for name in ("", "system.reload"):
            with pytest.raises(ValueError):
                arc.events.broadcast(name)
