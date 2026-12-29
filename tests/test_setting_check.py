"""A setting with a format `type` cannot say (a list of networks, a JSON object) can declare a `check`: set() runs it, so
a value its reader would refuse at the next start is refused when it is written, and nothing is stored."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

import arc
from arc import cli
from arc.settings import SettingsError, SettingsManager, at_least


@pytest.fixture(autouse=True)
def _no_kernel_left_booted():
    yield
    arc.shutdown()


def _networks(text: str) -> None:
    for item in text.split(","):
        if item.strip() and not item.strip()[0].isdigit():
            raise ValueError(f"{item.strip()!r} is not an address")


@pytest.fixture
def manager(project: Path) -> SettingsManager:
    m = SettingsManager(project / ".arc")
    m.declare("shop_exempt", type=str, doc="Addresses not counted.", applies="restart", check=_networks)
    m.declare("shop_plain", type=str, doc="No check.")
    return m


def test_a_value_that_fails_its_check_is_refused_and_not_stored(manager: SettingsManager):
    with pytest.raises(SettingsError, match="'shop_exempt': 'office' is not an address"):
        manager.set("shop_exempt", "10.0.0.1,office")
    assert manager.get("shop_exempt") is None


def test_a_value_that_passes_is_stored(manager: SettingsManager):
    manager.set("shop_exempt", "10.0.0.1, 192.168.0.0/24")
    assert manager.get("shop_exempt") == "10.0.0.1, 192.168.0.0/24"


def test_the_message_is_not_prefixed_twice_when_it_already_names_the_key(project: Path):
    m = SettingsManager(project / ".arc")

    def check(text: str) -> None:
        raise ValueError("shop_exempt: nope")

    m.declare("shop_exempt", type=str, doc=".", check=check)
    with pytest.raises(SettingsError) as raised:
        m.set("shop_exempt", "x")
    assert str(raised.value) == "shop_exempt: nope"


def test_a_key_without_a_check_takes_any_value(manager: SettingsManager):
    manager.set("shop_plain", "anything at all")
    assert manager.get("shop_plain") == "anything at all"


def test_declaring_again_without_a_check_keeps_the_one_already_declared(manager: SettingsManager):
    manager.declare("shop_exempt", type=str, doc="Addresses not counted.")
    with pytest.raises(SettingsError):
        manager.set("shop_exempt", "office")


@pytest.mark.parametrize("text", ["0", "5", " 7 ", "0.5", "lots", ""])
def test_at_least_takes_what_is_high_enough_and_leaves_text_to_the_type(text: str):
    at_least(0)(text)


@pytest.mark.parametrize("text", ["-1", "-0.1", "nan", "inf", "-inf", "1e999"])
def test_at_least_refuses_the_rest_and_says_what_the_lowest_means(text: str):
    with pytest.raises(ValueError, match=r"is not allowed, it must be 0 or more \(0 means never\)"):
        at_least(0, "0 means never")(text)


def test_a_value_is_not_deleted_when_the_default_it_puts_back_is_refused(project: Path):
    m = SettingsManager(project / ".arc")
    m.declare("shop_low", type=int, default=20, doc=".")
    m.declare("shop_high", type=int, default=1000, doc=".", check=lambda text: at_least(m.get("shop_low"))(text))
    m.set("shop_high", "5000")
    m.set("shop_low", "2000")
    with pytest.raises(SettingsError, match="1000 is not allowed, it must be 2000 or more"):
        m.delete("shop_high")
    assert m.get("shop_high") == 5000
    m.delete("shop_low")
    assert m.delete("shop_high") and m.get("shop_high") == 1000


@pytest.mark.parametrize(
    ("key", "bad", "good"),
    [
        ("arc_server_timezone", ["Mars/Olympus", "Asia", "../etc/passwd", "IST+5"], ["UTC", "Asia/Kolkata", ""]),
        ("log_level", ["LOUD", "", "10"], ["debug", "INFO", "WARNING"]),
        ("log_max_bytes", ["-1"], ["1000"]),
        ("log_backup_count", ["-1"], ["0", "3"]),
        ("log_flush_ms", ["-5"], ["0", "50"]),
    ],
)
def test_the_kernels_own_settings_refuse_what_would_stop_the_next_start(project: Path, key: str, bad: list, good: list):
    settings = arc.boot(project_root=project, entry_points=()).settings
    for value in bad:
        with pytest.raises(SettingsError, match=key):
            settings.set(key, value)
    for value in good:
        settings.set(key, value)
        arc.shutdown()
        settings = arc.boot(project_root=project, entry_points=()).settings  # and ARC starts with it


def test_a_secret_is_checked_before_it_is_stored(project: Path):
    m = SettingsManager(project / ".arc")
    m.declare("shop_token", type=str, secret=True, doc="Token.", check=_networks)
    with pytest.raises(SettingsError, match="not an address"):
        m.set("shop_token", "bad", secret=True)


def test_arc_settings_set_refuses_it_and_stores_nothing(project: Path, monkeypatch):
    monkeypatch.chdir(project)
    booted = SettingsManager(project / ".arc")
    booted.declare("shop_exempt", type=str, doc="Addresses not counted.", applies="restart", check=_networks)
    # what a booted project hands the command: a manager that knows what its plugins declared
    monkeypatch.setattr(cli, "_settings_manager_that_knows_declared_keys", lambda root: (booted, None))
    result = CliRunner().invoke(cli.app, ["settings", "set", "shop_exempt", "10.0.0.1,office"])
    assert result.exit_code == 1
    assert "'office' is not an address" in " ".join(result.output.split())
    assert booted.get("shop_exempt") is None

    result = CliRunner().invoke(cli.app, ["settings", "set", "shop_exempt", "10.0.0.1"])
    assert result.exit_code == 0
    assert booted.get("shop_exempt") == "10.0.0.1"


def test_a_project_that_cannot_boot_still_takes_a_value_so_a_bad_one_can_be_put_right(project: Path, monkeypatch):
    monkeypatch.chdir(project)
    plain = SettingsManager(project / ".arc")
    monkeypatch.setattr(cli, "_settings_manager_that_knows_declared_keys", lambda root: (plain, "boom"))
    result = CliRunner().invoke(cli.app, ["settings", "set", "shop_exempt", "10.0.0.1"])
    assert result.exit_code == 0
    assert plain.get("shop_exempt") == "10.0.0.1"
