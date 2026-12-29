"""A write to the settings store that fails leaves nothing behind, and a change of the master key is never in the way of
a read or a save. The other side is always a second connection, as another process has one."""

import os
import sqlite3
import threading
from pathlib import Path

import pytest
from arc import masterkeycmd, store
from arc.secrets import SecretsError, fernet_for_key, read_master_key
from arc.settings import REDACTED, SettingsManager

KEY = "b" * 64


@pytest.fixture
def arc_dir(project):
    return project / ".arc"


@pytest.fixture
def manager(arc_dir):
    manager = SettingsManager(arc_dir)
    manager.set("token", "first", secret=True)
    manager.set("plain", "first")
    manager.set("described", "x")
    manager._conn.execute("PRAGMA busy_timeout = 50")
    return manager


@pytest.fixture
def other(arc_dir, manager):
    conn = sqlite3.connect(arc_dir / "arc.store.db", isolation_level=None)
    yield conn
    conn.close()


WRITES = {
    "a value": lambda m: m.set("plain", "second"),
    "a secret": lambda m: m.set("token", "second", secret=True),
    "a removal": lambda m: m.delete("plain"),
    "a broadcast": lambda m: m.broadcast("x"),
    "a declared secret": lambda m: store.declare_secret_key(m._conn, "new_secret"),
    "a description": lambda m: store.set_description(m._conn, "plain", "text", "me"),
    "a description put back": lambda m: store.reset_description(m._conn, "described", "text"),
    "the code's descriptions": lambda m: store.sync_descriptions(m._conn, {"plain": "text", "fresh": "text"}),
    "the code's types": lambda m: store.sync_types(m._conn, {"plain": "int"}),
    "the code's labels": lambda m: store.sync_applies(m._conn, {"plain": "restart"}),
    "what has a check": lambda m: store.sync_checked(m._conn, {"plain": True}),
    "who looked at a secret": lambda m: store.record_access(m._conn, "token", "me"),
}


@pytest.mark.parametrize("name", WRITES)
def test_after_a_write_that_found_the_store_locked_all_goes_on(manager, other, name):
    manager.serve_from_memory()
    other.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        WRITES[name](manager)
    assert not manager._conn.in_transaction
    other.execute("UPDATE setting SET value = 'theirs' WHERE key = 'plain'")
    other.execute("COMMIT")

    # what the other process saved is noticed, and can be followed by a write of our own
    manager.refresh()
    assert manager.get("plain") == "theirs"
    WRITES[name](manager)
    other.execute("BEGIN IMMEDIATE")  # and nothing of ours keeps them out
    other.execute("ROLLBACK")


def test_a_write_is_saved_whole_or_not_at_all(manager):
    manager._conn.execute("CREATE TRIGGER no BEFORE INSERT ON secret BEGIN SELECT RAISE(ABORT, 'no room'); END")
    with pytest.raises(sqlite3.Error, match="no room"):
        manager.set("another", "value", secret=True)
    manager.set("plain", "second")  # a later write must not bring the failed one's first half along
    assert store.all_values(manager._conn).keys() == {"token", "plain", "described"}


def test_a_failed_write_takes_nothing_of_another_threads_along(manager):
    """All threads of a process share one connection."""
    wrong = []

    def good():
        for n in range(200):
            manager.set(f"good_{n}", str(n))

    def bad():
        for _ in range(200):
            try:
                with store._writing(manager._conn):
                    manager._conn.execute("INSERT INTO setting(key, is_secret, updated_at) VALUES ('bad', 0, '')")
                    raise ValueError
            except ValueError:
                pass
            except Exception as exc:  # noqa: BLE001
                wrong.append(exc)

    threads = [threading.Thread(target=good), threading.Thread(target=bad)]
    [t.start() for t in threads], [t.join() for t in threads]
    keys = store.all_values(manager._conn)
    assert wrong == [] and "bad" not in keys
    assert len([k for k in keys if k.startswith("good_")]) == 200


# ------------------------------------------------------------------ the master key is changed meanwhile


def rotate(arc_dir: Path) -> int:
    """As `arc master-key rotate` does it: in another process, so on a connection of its own."""
    conn = sqlite3.connect(arc_dir / "arc.store.db")
    try:
        return masterkeycmd.perform_rotation(conn, arc_dir, read_master_key(arc_dir / "arc.mkey").hex(), KEY)
    finally:
        conn.close()


def in_the_moment_between(monkeypatch, arc_dir, act):
    """Runs `act` after the secrets have the new key and before its file is in place."""
    replace = os.replace

    def slowly(source, target):
        if str(target).endswith("arc.mkey"):
            act()
        replace(source, target)

    monkeypatch.setattr(masterkeycmd.os, "replace", slowly)
    return rotate(arc_dir)


def test_every_way_to_read_a_secret_works_during_the_change(manager, arc_dir, monkeypatch):
    manager.serve_from_memory()
    seen = []

    def read():
        manager.refresh()
        fresh = SettingsManager(arc_dir)
        seen.append(manager.get("token", reveal=True))
        seen.append(fresh.get("token", reveal=True))
        seen.append(store.all_secret_values(manager._conn, manager.mkey_path))
        seen.append(store.all_secrets(manager._conn, manager.mkey_path))

    in_the_moment_between(monkeypatch, arc_dir, read)
    assert seen == ["first", "first", ["first"], {"token": "first"}]
    manager.refresh()
    assert manager.get("token", reveal=True) == "first" and manager.get("token") == REDACTED
    assert (arc_dir / "arc.mkey").read_text() == KEY and not (arc_dir / "arc.mkey.new").exists()


def test_a_secret_saved_during_the_change_is_kept(manager, arc_dir, monkeypatch):
    in_the_moment_between(monkeypatch, arc_dir, lambda: manager.set("token", "second", secret=True))
    assert store.secrets_open_with(manager._conn, fernet_for_key(KEY))
    assert store.reveal_secret(manager._conn, manager.mkey_path, "token") == "second"


def test_a_save_that_waited_for_the_change_uses_the_new_key(manager, arc_dir, other, monkeypatch):
    """The key is read when it is this write's turn, not before the wait."""
    manager._conn.execute("PRAGMA busy_timeout = 5000")
    other.execute("BEGIN IMMEDIATE")
    saving = threading.Thread(target=lambda: manager.set("token", "second", secret=True))
    saving.start()
    saving.join(0.3)
    assert saving.is_alive()
    old, new = fernet_for_key(read_master_key(arc_dir / "arc.mkey").hex()), fernet_for_key(KEY)
    for key, text in other.execute("SELECT key, ciphertext FROM secret").fetchall():
        other.execute("UPDATE secret SET ciphertext = ? WHERE key = ?", (new.encrypt(old.decrypt(text)), key))
    (arc_dir / "arc.mkey").write_text(KEY)
    other.execute("COMMIT")
    saving.join(10)
    assert store.reveal_secret(manager._conn, manager.mkey_path, "token") == "second"


def test_an_interrupted_change_with_a_secret_saved_since_is_finished(manager, arc_dir, monkeypatch):
    def crash():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        in_the_moment_between(monkeypatch, arc_dir, crash)
    monkeypatch.undo()
    manager.set("later", "x", secret=True)  # with the key that is still in arc.mkey
    assert store.all_secrets(manager._conn, manager.mkey_path) == {"token": "first", "later": "x"}
    assert "finished" in masterkeycmd.finish_interrupted_rotation(arc_dir)
    assert store.all_secrets(manager._conn, manager.mkey_path) == {"token": "first", "later": "x"}
    assert store.secrets_open_with(manager._conn, fernet_for_key(KEY))


def test_a_locked_store_says_that_the_key_was_not_changed(manager, arc_dir, other):
    before = (arc_dir / "arc.mkey").read_text()
    other.execute("BEGIN IMMEDIATE")
    with pytest.raises(SecretsError, match="NOT rotated: database is locked"):
        masterkeycmd.perform_rotation(manager._conn, arc_dir, before, KEY)
    other.execute("ROLLBACK")
    assert (arc_dir / "arc.mkey").read_text() == before and not (arc_dir / "arc.mkey.new").exists()
    assert manager.get("token", reveal=True) == "first"
