"""A long-running process (gateway, lineup) reads every setting and secret from memory, and the process bridge keeps
that copy current: a change from any process is in use within about half a second, announced by
`system.settings_changed` with the changed keys. See arc.settings ("How a value is read") and arc.events'
_settings_loop. The CLI, scripts and tests keep reading the store on every call."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import tomlkit

import arc
from arc import _state
from arc.secrets import SecretsError
from arc.settings import REDACTED, SettingsError, SettingsManager

from .conftest import FakeEntryPoint, write_lock


def in_another_process(arc_dir: Path, code: str) -> None:
    """Run `code` in a separate Python process, with `m` a SettingsManager on the same store: a real other process,
    so the change reaches this one the way `arc settings set` or another worker's would."""
    script = f"import sys\nfrom pathlib import Path\nfrom arc.settings import SettingsManager\nm = SettingsManager(Path(sys.argv[1]))\n{code}\n"
    subprocess.run([sys.executable, "-c", script, str(arc_dir)], check=True, cwd=arc_dir.parent, timeout=60)


class NoStore:
    """Stands in for the store's connection: any use of it fails the test."""

    def execute(self, *args, **kwargs):
        raise AssertionError("the store was read")


@pytest.fixture
def arc_dir(project: Path) -> Path:
    return project / ".arc"


@pytest.fixture
def manager(arc_dir: Path) -> SettingsManager:
    return SettingsManager(arc_dir)


class TestServingFromMemory:
    def test_a_read_touches_no_file_for_a_plain_setting_or_a_secret(self, manager):
        manager.set("shop_banner", "hello")
        manager.set("shop_api_key", "k-123", secret=True)
        manager.serve_from_memory()
        real_conn, manager._conn = manager._conn, NoStore()
        try:
            assert manager.get("shop_banner") == "hello"
            assert manager.get("shop_api_key") == REDACTED
            assert manager.get("shop_api_key", reveal=True) == "k-123"
            assert manager.get("never_set") is None
            assert "k-123" in manager.secret_values_for_redaction()
        finally:
            manager._conn = real_conn

    def test_a_change_from_another_process_is_in_use_after_refresh_and_named_once(self, manager, arc_dir):
        manager.set("shop_banner", "old")
        manager.set("shop_api_key", "old-key", secret=True)
        manager.serve_from_memory()
        in_another_process(arc_dir, "m.set('shop_banner', 'new'); m.set('shop_api_key', 'new-key', secret=True)")

        assert manager.get("shop_banner") == "old"  # nothing is read until the watcher looks
        assert manager.refresh() == ["shop_api_key", "shop_banner"]
        assert manager.get("shop_banner") == "new"
        assert manager.get("shop_api_key", reveal=True) == "new-key"
        assert manager.refresh() == []

    def test_a_write_in_this_process_is_in_use_at_once_and_reported_once(self, manager):
        manager.serve_from_memory()
        manager.set("shop_banner", "now")
        assert manager.get("shop_banner") == "now"
        assert manager.refresh() == ["shop_banner"]
        assert manager.refresh() == []

    def test_a_write_by_another_manager_in_this_process_is_picked_up(self, manager, arc_dir):
        manager.serve_from_memory()
        SettingsManager(arc_dir).set("shop_banner", "sibling")  # shares the connection: data_version stays put
        assert manager.refresh() == ["shop_banner"]
        assert manager.get("shop_banner") == "sibling"

    def test_a_deleted_setting_falls_back_to_its_default(self, manager):
        manager.declare("shop_limit", type=int, default=3)
        manager.set("shop_limit", "9")
        manager.serve_from_memory()
        assert manager.get("shop_limit") == 9
        manager.delete("shop_limit")
        assert manager.get("shop_limit") == 3
        assert manager.refresh() == ["shop_limit"]

    def test_types_defaults_and_bad_values_behave_as_they_do_on_the_store(self, manager, arc_dir):
        manager.declare("shop_limit", type=int, default=3)
        manager.serve_from_memory()
        assert manager.get("shop_limit") == 3
        in_another_process(arc_dir, "m.set('shop_limit', 'lots')")  # that process doesn't declare it: not checked
        assert manager.refresh() == ["shop_limit"]
        with pytest.raises(SettingsError, match="not a valid int"):
            manager.get("shop_limit")
        manager.declare("shop_ratio", type=float, default=0.5)  # declared after loading: still applies
        assert manager.get("shop_ratio") == 0.5

    def test_a_description_change_is_not_reported_as_a_value_change(self, manager, arc_dir):
        manager.set("shop_banner", "hello")
        manager.serve_from_memory()
        in_another_process(arc_dir, "m.set_description('shop_banner', 'What the banner says.')")
        assert manager.refresh() == []
        assert manager.get("shop_banner") == "hello"

    def test_if_the_store_cannot_be_read_the_loaded_values_stay_and_it_is_logged_once(self, manager, caplog):
        manager.set("shop_banner", "hello")
        manager.serve_from_memory()

        class Broken:
            def execute(self, *args, **kwargs):
                raise sqlite3.OperationalError("disk I/O error")

        real_conn, manager._conn = manager._conn, Broken()
        try:
            with caplog.at_level(logging.WARNING, logger="arc.settings"):
                assert manager.refresh() == []
                assert manager.refresh() == []
            assert manager.get("shop_banner") == "hello"
            assert caplog.text.count("could not check the settings store for changes") == 1
        finally:
            manager._conn = real_conn

    def test_a_secret_that_cannot_be_decrypted_fails_only_its_own_read(self, manager, arc_dir):
        manager.set("good_key", "g", secret=True)
        manager.set("bad_key", "b", secret=True)
        conn = sqlite3.connect(arc_dir / "arc.store.db")
        conn.execute("UPDATE secret SET ciphertext = ? WHERE key = 'bad_key'", (b"not-a-fernet-token",))
        conn.commit()
        conn.close()

        manager.serve_from_memory()
        assert manager.get("bad_key") == REDACTED
        with pytest.raises(SecretsError, match="Could not decrypt secret 'bad_key'"):
            manager.get("bad_key", reveal=True)
        with pytest.raises(SecretsError):  # the same error every time, not a used-up one
            manager.get("bad_key", reveal=True)
        assert manager.get("good_key", reveal=True) == "g"

    def test_the_env_provider_still_reads_its_secrets_from_the_environment(self, tmp_path, monkeypatch):
        arc_dir = tmp_path / ".arc"
        arc_dir.mkdir()
        doc = tomlkit.document()
        doc["project"] = {"name": "t"}
        doc["secrets"] = {"provider": "env"}
        (arc_dir / "arc.toml").write_text(tomlkit.dumps(doc))
        manager = SettingsManager(arc_dir)
        manager.declare("shop_api_key", type=str, secret=True)
        monkeypatch.setenv("ARC_SECRET_SHOP_API_KEY", "from-env")
        manager.serve_from_memory()
        assert manager.get("shop_api_key") == REDACTED
        assert manager.get("shop_api_key", reveal=True) == "from-env"

    def test_back_on_the_store_a_change_is_seen_on_the_next_read(self, manager, arc_dir):
        manager.set("shop_banner", "old")
        manager.serve_from_memory()
        manager.serve_from_store()
        in_another_process(arc_dir, "m.set('shop_banner', 'new')")
        assert manager.get("shop_banner") == "new"


def boot(project: Path, *capabilities: tuple[str, object]) -> None:
    def exporter(name, instance):
        def register(kernel):
            kernel.export(name, instance, requires=[], optional_requires=[])

        return register

    write_lock(project, [{"name": name} for name, _ in capabilities] or [])
    arc.boot(
        project_root=project,
        entry_points=[FakeEntryPoint(name, exporter(name, inst)) for name, inst in capabilities]
        or [FakeEntryPoint("noop", lambda kernel: None)],
    )


def subscribe() -> tuple[list, asyncio.Queue]:
    seen: list = []
    queue: asyncio.Queue = asyncio.Queue()

    async def on_settings_changed(keys):
        seen.append(keys)
        queue.put_nowait(keys)

    arc.events.on(arc.events.SETTINGS_CHANGED_EVENT, on_settings_changed)
    return seen, queue


class TestTheProcessBridge:
    async def test_it_serves_from_memory_and_announces_changes_from_any_process(self, project):
        boot(project)
        seen, queue = subscribe()
        arc.settings.set("shop_banner", "old")
        arc.events.install_process_bridge(role="test-worker")
        manager = _state.get_kernel().settings
        try:
            assert manager.serving_from_memory

            await asyncio.to_thread(in_another_process, project / ".arc", "m.set('shop_banner', 'new')")
            async with asyncio.timeout(5):
                assert await queue.get() == ["shop_banner"]
            assert arc.settings.get("shop_banner") == "new"

            arc.settings.set("shop_banner", "mine")  # a write here: in use at once, announced too
            assert arc.settings.get("shop_banner") == "mine"
            async with asyncio.timeout(5):
                assert await queue.get() == ["shop_banner"]
            assert seen == [["shop_banner"], ["shop_banner"]]
        finally:
            await arc.events.uninstall_process_bridge()
        assert not manager.serving_from_memory

    async def test_a_frozen_reload_stamp_does_not_hold_up_a_settings_change(self, project):
        class FrozenStamp:  # what pgdb's stamp does while PostgreSQL is frozen: never answers
            async def reload_stamp(self):
                await asyncio.Event().wait()

        boot(project, ("frozen", FrozenStamp()))
        _, queue = subscribe()
        arc.events.install_process_bridge(role="test-worker")
        try:
            await asyncio.to_thread(in_another_process, project / ".arc", "m.set('gateway_maintenance_mode', 'true')")
            async with asyncio.timeout(5):
                assert await queue.get() == ["gateway_maintenance_mode"]
        finally:
            await arc.events.uninstall_process_bridge()

    async def test_the_event_is_declared_by_the_kernel(self, project):
        boot(project)
        info = arc.events.declared()[arc.events.SETTINGS_CHANGED_EVENT]
        assert info["plugin"] == "kernel" and list(info["payload"]) == ["keys"]
