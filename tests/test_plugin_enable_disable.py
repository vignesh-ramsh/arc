"""`arc plugin enable NAME [NAME ...]` and `arc plugin disable NAME [NAME ...] [--wipe]`.

Several names in one call. Every name is checked before anything is written, so a typo changes nothing. With
`--wipe` the plugins' tables are dropped TOGETHER: one list, one confirmation, one call into pgdb, and nothing is
disabled unless that finished. pgdb is replaced by a recording fake here; the real drop (ordering across plugins,
patched fields) is pgdb's own integration test.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console
from typer.testing import CliRunner

import arc
from arc import cli, registry
from tests.conftest import write_lock

THREE = [{"name": "hrms"}, {"name": "finance"}, {"name": "mail"}]


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    stubs = []
    monkeypatch.setattr(cli, "_regenerate_stubs_best_effort", lambda root: stubs.append(root))
    monkeypatch.setattr(cli, "console", Console(width=400))
    return stubs


@pytest.fixture
def lock(project: Path, monkeypatch):
    monkeypatch.chdir(project)

    def enabled() -> dict[str, bool]:
        doc = registry.load_lock(project / ".arc" / "plugins.lock")
        return {name: bool(entry["enabled"]) for name, entry in registry.list_plugins(doc)}

    return SimpleNamespace(project=project, enabled=enabled)


def run(*args: str, input: str | None = None):
    result = CliRunner().invoke(cli.app, ["plugin", *args], input=input)
    return result, result.output


class TestEnable:
    def test_two_names_enable_both_and_leave_the_third(self, lock):
        write_lock(lock.project, [{"name": n, "enabled": False} for n in ("hrms", "finance", "mail")])
        result, output = run("enable", "hrms", "finance")
        assert result.exit_code == 0, output
        assert lock.enabled() == {"hrms": True, "finance": True, "mail": False}
        assert "Enabled plugin 'hrms'" in output and "Enabled plugin 'finance'" in output

    def test_one_name_still_works(self, lock):
        write_lock(lock.project, [{"name": "hrms", "enabled": False}])
        result, _ = run("enable", "hrms")
        assert result.exit_code == 0
        assert lock.enabled() == {"hrms": True}

    def test_an_unknown_name_refuses_everything_and_changes_nothing(self, lock):
        write_lock(lock.project, [{"name": n, "enabled": False} for n in ("hrms", "finance")])
        result, output = run("enable", "hrms", "nope", "finance")
        assert result.exit_code == 1
        flat = " ".join(output.split())
        assert "'nope'" in flat and "not in plugins.lock" in flat and "Nothing was changed" in flat
        assert lock.enabled() == {"hrms": False, "finance": False}

    def test_several_unknown_names_are_all_named(self, lock):
        write_lock(lock.project, THREE)
        result, output = run("enable", "ghost", "phantom")
        assert result.exit_code == 1
        flat = " ".join(output.split())
        assert "'ghost'" in flat and "'phantom'" in flat and "are not in plugins.lock" in flat

    def test_an_already_enabled_plugin_is_said_so_and_the_rest_still_change(self, lock):
        write_lock(lock.project, [{"name": "hrms", "enabled": True}, {"name": "finance", "enabled": False}])
        result, output = run("enable", "hrms", "finance")
        assert result.exit_code == 0, output
        assert "'hrms' was already enabled" in output and "Enabled plugin 'finance'" in output
        assert lock.enabled() == {"hrms": True, "finance": True}

    def test_a_repeated_name_counts_once(self, lock):
        write_lock(lock.project, [{"name": "hrms", "enabled": False}])
        result, output = run("enable", "hrms", "hrms")
        assert result.exit_code == 0
        assert output.count("Enabled plugin 'hrms'") == 1

    def test_stubs_are_refreshed_once_not_per_plugin(self, lock, _quiet):
        write_lock(lock.project, [{"name": n, "enabled": False} for n in ("hrms", "finance")])
        run("enable", "hrms", "finance")
        assert len(_quiet) == 1

    def test_no_name_is_a_usage_error(self, lock):
        write_lock(lock.project, THREE)
        result, _ = run("enable")
        assert result.exit_code == 2


class TestDisableWithoutWipe:
    def test_two_names_disable_both(self, lock):
        write_lock(lock.project, THREE)
        result, output = run("disable", "hrms", "finance")
        assert result.exit_code == 0, output
        assert lock.enabled() == {"hrms": False, "finance": False, "mail": True}

    def test_an_unknown_name_changes_nothing(self, lock):
        write_lock(lock.project, THREE)
        result, output = run("disable", "hrms", "nope")
        assert result.exit_code == 1 and "Nothing was changed" in " ".join(output.split())
        assert lock.enabled() == {"hrms": True, "finance": True, "mail": True}

    def test_an_already_disabled_plugin_is_said_so(self, lock):
        write_lock(lock.project, [{"name": "hrms", "enabled": False}, {"name": "finance"}])
        result, output = run("disable", "hrms", "finance")
        assert result.exit_code == 0
        assert "'hrms' was already disabled" in output
        assert lock.enabled() == {"hrms": False, "finance": False}


class FakePgdb:
    """Stands in for arc.pgdb: records what the CLI asks for and answers with a canned plan."""

    def __init__(self, tables: dict[str, list[str]], counts: dict[str, int], fail: Exception | None = None):
        self._schemas = [SimpleNamespace(table=t, plugin=p) for p, ts in tables.items() for t in ts]
        self.counts = counts
        self.fail = fail
        self.calls: list[dict] = []
        self.opened = self.closed = 0

    async def open(self):
        self.opened += 1

    async def close(self):
        self.closed += 1

    def schemas(self):
        return self._schemas

    async def wipe_plugins_tables(self, plugins, *, force=False, dry_run=False):
        self.calls.append({"plugins": list(plugins), "force": force, "dry_run": dry_run})
        if self.fail is not None:
            raise self.fail
        owned = [s.table for s in self._schemas if s.plugin in plugins]
        audit = [f"_audit_{p}" for p in plugins if any(s.plugin == p for s in self._schemas)]
        return {"tables": owned, "audit_tables": audit, "row_counts": {t: self.counts.get(t, 0) for t in owned + audit}}


@pytest.fixture
def fake_pgdb(monkeypatch):
    def install(**kwargs) -> FakePgdb:
        fake = FakePgdb(**kwargs)
        monkeypatch.setattr(arc, "boot", lambda *a, **k: None)
        monkeypatch.setattr(arc, "pgdb", fake, raising=False)
        return fake

    return install


TABLES = {"hrms": ["employee", "department"], "finance": ["invoice"], "mail": ["mailaccount"]}


class TestDisableWithWipe:
    def test_two_plugins_are_wiped_in_one_call_after_one_confirmation(self, lock, fake_pgdb):
        write_lock(lock.project, THREE)
        pgdb = fake_pgdb(tables=TABLES, counts={"employee": 7, "invoice": 3})
        result, output = run("disable", "hrms", "finance", "--wipe", input="y\n")
        assert result.exit_code == 0, output
        assert [c["dry_run"] for c in pgdb.calls] == [True, False]  # preview, then the real thing
        assert all(c["plugins"] == ["hrms", "finance"] for c in pgdb.calls)
        assert "PERMANENTLY DROP 5 table(s)" in output  # 3 tables + 2 audit tables, one list
        assert "employee (7 row(s)) — hrms" in output and "invoice (3 row(s)) — finance" in output
        assert "_audit_hrms" in output and "_audit_finance" in output
        assert lock.enabled() == {"hrms": False, "finance": False, "mail": True}
        assert pgdb.opened == pgdb.closed == 1

    def test_declining_drops_nothing_and_disables_nothing(self, lock, fake_pgdb):
        write_lock(lock.project, THREE)
        pgdb = fake_pgdb(tables=TABLES, counts={})
        result, output = run("disable", "hrms", "finance", "--wipe", input="n\n")
        assert result.exit_code == 1 and "no plugin disabled" in output
        assert [c["dry_run"] for c in pgdb.calls] == [True]
        assert lock.enabled() == {"hrms": True, "finance": True, "mail": True}

    def test_yes_skips_the_prompt(self, lock, fake_pgdb):
        write_lock(lock.project, THREE)
        pgdb = fake_pgdb(tables=TABLES, counts={})
        result, output = run("disable", "hrms", "finance", "--wipe", "--yes")
        assert result.exit_code == 0, output
        assert [c["dry_run"] for c in pgdb.calls] == [True, False]

    def test_force_reaches_pgdb_on_both_calls(self, lock, fake_pgdb):
        write_lock(lock.project, THREE)
        pgdb = fake_pgdb(tables=TABLES, counts={})
        run("disable", "hrms", "finance", "--wipe", "--force", "--yes")
        assert [c["force"] for c in pgdb.calls] == [True, True]

    def test_a_refusal_from_pgdb_disables_nothing(self, lock, fake_pgdb):
        write_lock(lock.project, THREE)
        fake_pgdb(tables=TABLES, counts={}, fail=RuntimeError("cannot wipe 'hrms', 'finance': 'employee' has fields owned by 'mail'"))
        result, output = run("disable", "hrms", "finance", "--wipe", "--yes")
        assert result.exit_code == 1 and "has fields owned by 'mail'" in output
        assert lock.enabled() == {"hrms": True, "finance": True, "mail": True}

    def test_plugins_without_tables_are_just_disabled(self, lock, fake_pgdb):
        write_lock(lock.project, THREE)
        pgdb = fake_pgdb(tables={}, counts={})
        result, output = run("disable", "hrms", "finance", "--wipe", "--yes")
        assert result.exit_code == 0, output
        assert "own no tables" in output
        assert [c["dry_run"] for c in pgdb.calls] == [True]
        assert lock.enabled() == {"hrms": False, "finance": False, "mail": True}

    def test_an_already_disabled_plugin_cannot_be_wiped_and_nothing_changes(self, lock, fake_pgdb):
        write_lock(lock.project, [{"name": "hrms", "enabled": False}, {"name": "finance"}])
        pgdb = fake_pgdb(tables=TABLES, counts={})
        result, output = run("disable", "hrms", "finance", "--wipe", "--yes")
        assert result.exit_code == 1
        flat = " ".join(output.split())  # the error console wraps at 80 columns
        assert "'hrms'" in flat and "arc plugin enable hrms" in flat and "Nothing was changed" in flat
        assert pgdb.calls == []
        assert lock.enabled() == {"hrms": False, "finance": True}

    def test_an_unknown_name_never_reaches_pgdb(self, lock, fake_pgdb):
        write_lock(lock.project, THREE)
        pgdb = fake_pgdb(tables=TABLES, counts={})
        result, _ = run("disable", "hrms", "ghost", "--wipe", "--yes")
        assert result.exit_code == 1
        assert pgdb.calls == []
        assert lock.enabled() == {"hrms": True, "finance": True, "mail": True}
