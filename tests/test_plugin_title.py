"""A plugin's title and description: made from the name by default, read from plugin.toml, written by new-plugin."""

from __future__ import annotations

import tomllib

import pytest

from arc import registry
from arc.cli import _plugin_template_files


@pytest.mark.parametrize("name, expected", [
    ("payroll_management", "Payroll Management"),
    ("filer", "Filer"),
    ("hr", "Hr"),
    ("my-cool_plugin", "My Cool Plugin"),
    ("ALREADY_UPPER", "Already Upper"),
    ("__odd__name__", "Odd Name"),
    ("v2_api", "V2 Api"),
    # over twenty characters: cut at a whole word, never in the middle of one
    ("payroll_management_system", "Payroll Management"),
    ("payroll_management_x_system", "Payroll Management X"),
    ("internationalization_service", "Internationalization"),
    ("supercalifragilisticexpialidocious", "Supercalifragilistic"),
])
def test_the_default_title_capitalises_each_word_and_fits_twenty_characters(name, expected):
    title = registry.default_title(name)
    assert title == expected and len(title) <= registry.TITLE_MAX_LENGTH


def test_an_explicit_title_wins_but_is_one_line_and_at_most_twenty_characters():
    assert registry.clean_title("Arc Inc", "filer") == "Arc Inc"
    assert registry.clean_title("  Two\n lines ", "filer") == "Two lines"
    assert len(registry.clean_title("x" * 50, "filer")) == registry.TITLE_MAX_LENGTH
    assert registry.clean_title("", "payroll_management") == "Payroll Management"
    assert registry.clean_title(None, "filer") == "Filer"


def _manifest(tmp_path, body):
    path = tmp_path / "plugin.toml"
    path.write_text("[plugin]\nname = \"payroll_management\"\nversion = \"1.0.0\"\n" + body)
    return registry.read_manifest(path)


def test_the_manifest_reads_title_and_description_and_falls_back_for_older_plugins(tmp_path):
    full = _manifest(tmp_path, 'title = "Payroll"\ndescription = "Pay runs\\nand slips"\n')
    assert (full.title, full.description) == ("Payroll", "Pay runs and slips")
    older = _manifest(tmp_path, "")
    assert (older.title, older.description) == ("Payroll Management", "")


@pytest.mark.parametrize("title, description", [
    (None, ""),
    ("Payroll", "Runs payroll for the \"whole\" company\\n and C:\\path"),
    ("It's \"quoted\"", "x"),
])
def test_the_scaffolded_plugin_toml_is_valid_and_carries_what_was_given(title, description):
    parsed = tomllib.loads(_plugin_template_files("payroll_management", title, description)["plugin.toml"])["plugin"]
    assert parsed["title"] == (title or "Payroll Management")
    assert parsed["description"] == description
    assert parsed["name"] == "payroll_management"
