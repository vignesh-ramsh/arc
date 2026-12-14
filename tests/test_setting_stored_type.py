"""A declared key's type is copied into the settings store at boot, so a process that has not booted the plugins
(`arc settings set` from a shell) refuses a value of the wrong type; a key must be declared with a type."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from arc import store
from arc.settings import SettingsError, SettingsManager


def _row(project: Path, key: str) -> tuple:
    conn = sqlite3.connect(project / ".arc" / "arc.store.db")
    try:
        return conn.execute("SELECT type, checked, value, updated_at FROM setting WHERE key = ?", (key,)).fetchone()
    finally:
        conn.close()


@pytest.fixture
def booted(project: Path) -> SettingsManager:
    """What a boot leaves: every key declared, its description, type and check copied into the store."""
    m = SettingsManager(project / ".arc")
    m.declare("shop_pool", type=int, default=3, doc="Pool size.")
    m.declare("shop_ratio", type=float, default=1.0, doc="A ratio.")
    m.declare("shop_on", type=bool, default=False, doc="A switch.")
    m.declare("shop_url", type=str, doc="Where it is.", check=lambda text: None)
    m.sync_descriptions()
    m.sync_types()
    return m


def test_boot_copies_each_declared_type_and_check_into_its_row(project: Path, booted: SettingsManager):
    assert _row(project, "shop_pool")[:2] == ("int", 0)
    assert _row(project, "shop_ratio")[0] == "float"
    assert _row(project, "shop_on")[0] == "bool"
    assert _row(project, "shop_url")[:2] == ("str", 1)


def test_copying_changes_no_value_and_no_timestamp(project: Path, booted: SettingsManager):
    booted.set("shop_pool", "5")
    before = _row(project, "shop_pool")
    booted.sync_types()
    assert _row(project, "shop_pool") == before


def test_a_second_copy_writes_nothing(booted: SettingsManager):
    assert booted.sync_types() == 0


def test_a_changed_declared_type_replaces_the_stored_one(project: Path, booted: SettingsManager):
    other = SettingsManager(project / ".arc")
    other.declare("shop_pool", type=float, default=3.0, doc="Pool size.")
    assert other.sync_types() == 1
    assert _row(project, "shop_pool")[0] == "float"


def test_a_process_that_never_booted_the_plugins_refuses_a_value_of_the_wrong_type(project: Path, booted: SettingsManager):
    plain = SettingsManager(project / ".arc")  # declares nothing, as `arc settings set` does without a boot
    with pytest.raises(SettingsError, match="'shop_pool' is a int setting: 'nine' is not a valid int"):
        plain.set("shop_pool", "nine")
    with pytest.raises(SettingsError, match="shop_on' is a bool setting"):
        plain.set("shop_on", "maybe")
    with pytest.raises(SettingsError, match="shop_ratio' is a float setting"):
        plain.set("shop_ratio", "x")
    assert _row(project, "shop_pool")[2] is None  # nothing was stored
    plain.set("shop_pool", "9")
    assert _row(project, "shop_pool")[2] == "9"


def test_a_booted_manager_refuses_it_too(booted: SettingsManager):
    with pytest.raises(SettingsError, match="'shop_pool' is a int setting"):
        booted.set("shop_pool", "nine")


def test_a_key_never_synced_is_not_checked_by_a_plain_manager(project: Path):
    plain = SettingsManager(project / ".arc")
    plain.set("never_seen", "anything")  # no row, no type: the plain manager knows nothing about it
    assert _row(project, "never_seen")[0] is None


def test_the_plain_manager_knows_whether_a_key_has_a_check(project: Path, booted: SettingsManager):
    plain = SettingsManager(project / ".arc")
    assert plain.has_stored_check("shop_url") is True
    assert plain.has_stored_check("shop_pool") is False
    assert plain.has_stored_check("never_seen") is False


def test_knows_means_declared_or_stored(project: Path, booted: SettingsManager):
    plain = SettingsManager(project / ".arc")
    assert plain.knows("shop_pool") and booted.knows("shop_pool") and not plain.knows("never_seen")


def test_a_declare_without_a_type_is_refused(project: Path):
    m = SettingsManager(project / ".arc")
    with pytest.raises(SettingsError, match=r"declare\('shop_url'\): a type is required"):
        m.declare("shop_url", doc="Where it is.")


def test_a_secret_declares_a_type_too(project: Path):
    m = SettingsManager(project / ".arc")
    with pytest.raises(SettingsError, match="a type is required"):
        m.declare("shop_token", secret=True)
    m.declare("shop_token", secret=True, type=str)


def test_store_sync_functions_ignore_keys_with_no_row(project: Path, booted: SettingsManager):
    assert store.sync_types(booted._conn, {"no_such_key": "int"}) == 0
    assert store.sync_checked(booted._conn, {"no_such_key": True}) == 0
