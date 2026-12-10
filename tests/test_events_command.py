"""`arc events`: arc.events.declare()/catalog()/pushed_signals(), the report filters, and the command itself.

The kernel half uses fake entry points like test_events.py. The relay half (`arc.relay.hooks()`) is covered by the
relay plugin's own integration tests; here the command is fed canned hook rows.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

import arc
from arc import cli, eventscmd
from arc.events import EventsError

from .conftest import FakeEntryPoint, write_lock

HOOKS = [
    {"table": "_users", "event": "validate", "handler": "check_username", "plugin": "authn", "file": "/p/hooks/_users.py", "line": 12, "position": 1},
    {"table": "_users", "event": "after_commit", "handler": "forget", "plugin": "authn", "file": "/p/hooks/_users.py", "line": 40, "position": 1},
    {"table": "filerfile", "event": "validate", "handler": "refuse", "plugin": "filer", "file": "/p/hooks/FilerFile.py", "line": 7, "position": 1},
]
EVENTS = [
    {"name": "pgdb.schema.changed", "declared": True, "plugin": "pgdb", "doc": "A schema changed.", "payload": ["table"], "subscribers": []},
    {"name": "system.reload", "declared": True, "plugin": "kernel", "doc": "Reload.", "payload": ["reason"], "subscribers": [{"plugin": "pgdb", "handler": "reconcile"}]},
    {"name": "shop.sold", "declared": False, "plugin": None, "doc": None, "payload": [], "subscribers": [{"plugin": "mail", "handler": "send"}]},
]
PUSHED = {"signal": "SIGUSR1", "event": "system.reload", "sent_by": "arc reload", "stamps": ["pgdb"]}


@pytest.fixture(autouse=True)
def _no_kernel_left_booted():
    yield
    arc.shutdown()


def boot_with(project: Path, *register_fns):
    """Boot with fake plugins listed in plugins.lock. Each plugin's register() runs, then the plugin exports a
    capability of its own name unless the function already did."""

    def wrapped(name, fn):
        def register(kernel):
            fn(kernel)
            if not kernel.has(name):
                kernel.export(name, object(), requires=[], optional_requires=[])

        return register

    write_lock(project, [{"name": name} for name, _ in register_fns])
    arc.boot(
        project_root=project,
        entry_points=[FakeEntryPoint(name, wrapped(name, fn)) for name, fn in register_fns],
    )


class TestDeclare:
    def test_the_kernels_own_event_is_always_declared(self, project):
        boot_with(project, ("noop", lambda kernel: None))
        assert arc.events.declared()["system.reload"]["plugin"] == "kernel"

    def test_a_plugin_declares_what_it_emits_and_is_named_as_the_emitter(self, project):
        def register(kernel):
            arc.events.declare("shop.sold", doc="An order was paid.", payload=["order", "total"])

        boot_with(project, ("shop", register))
        info = arc.events.declared()["shop.sold"]
        assert info == {"plugin": "shop", "doc": "An order was paid.", "payload": ("order", "total")}

    def test_the_same_plugin_may_declare_again_another_plugin_may_not(self, project):
        def first(kernel):
            arc.events.declare("shop.sold", doc="one")
            arc.events.declare("shop.sold", doc="two")  # same plugin: replaces

        def second(kernel):
            arc.events.declare("shop.sold", doc="stolen")

        with pytest.raises(Exception, match="already declared by '(shop|other)'"):
            boot_with(project, ("shop", first), ("other", second))

    def test_the_kernels_event_cannot_be_declared_by_a_plugin(self, project):
        def register(kernel):
            arc.events.declare("system.reload", doc="mine")

        with pytest.raises(Exception, match="already declared by 'kernel'"):
            boot_with(project, ("rogue", register))

    def test_a_declaration_needs_a_doc_line(self, project):
        boot_with(project, ("noop", lambda kernel: None))
        with pytest.raises(EventsError, match="doc line"):
            arc.events.declare("x.y", doc="  ")

    def test_declare_before_boot_raises(self):
        with pytest.raises(EventsError, match="boot"):
            arc.events.declare("x.y", doc="d")


class TestCatalog:
    def test_declared_and_subscribed_names_are_both_listed_sorted(self, project):
        async def on_sold(**kw):
            pass

        def register(kernel):
            arc.events.declare("shop.sold", doc="An order was paid.", payload=["order"])
            arc.events.on("shop.sold", on_sold)
            arc.events.on("undeclared.thing", on_sold)

        boot_with(project, ("shop", register))
        rows = {row["name"]: row for row in arc.events.catalog()}
        assert list(rows) == sorted(rows)
        assert rows["shop.sold"]["declared"] and rows["shop.sold"]["plugin"] == "shop"
        assert rows["shop.sold"]["subscribers"] == [{"plugin": "shop", "handler": "on_sold"}]
        assert rows["undeclared.thing"]["declared"] is False and rows["undeclared.thing"]["plugin"] is None
        assert "system.reload" in rows

    def test_emitting_an_undeclared_event_still_delivers_it(self, project):
        seen = []

        async def handler(**kw):
            seen.append(kw)

        boot_with(project, ("noop", lambda kernel: arc.events.on("not.declared", handler)))

        import asyncio

        asyncio.run(arc.events.emit("not.declared", a=1))
        assert seen == [{"a": 1}]


class TestPushedSignals:
    def test_it_names_the_signal_the_event_and_the_stamps(self, project):
        class WithStamp:
            async def reload_stamp(self):
                return 1

        def register(kernel):
            kernel.export("stamped", WithStamp(), requires=[], optional_requires=[])

        boot_with(project, ("stamped", register))
        pushed = arc.events.pushed_signals()
        assert pushed["event"] == "system.reload" and pushed["sent_by"] == "arc reload"
        assert pushed["signal"] in ("SIGUSR1", None)
        assert pushed["stamps"] == ["stamped"]


class TestBuildReport:
    def report(self, **kw):
        return eventscmd.build_report(HOOKS, EVENTS, PUSHED, **kw)

    def test_everything_by_default(self):
        report = self.report()
        assert len(report["hooks"]) == 3 and len(report["events"]) == 3 and report["pushed"] == PUSHED

    def test_kind_hooks_leaves_out_events_and_signals(self):
        report = self.report(kind="hooks")
        assert "events" not in report and "pushed" not in report and len(report["hooks"]) == 3

    def test_kind_events_leaves_out_hooks(self):
        assert "hooks" not in self.report(kind="events")

    def test_table_narrows_hooks_and_drops_the_event_sections(self):
        report = self.report(table="_users")
        assert [row["event"] for row in report["hooks"]] == ["validate", "after_commit"]
        assert "events" not in report

    def test_plugin_keeps_its_hooks_and_the_events_it_emits_or_subscribes_to(self):
        report = self.report(plugin="pgdb")
        assert report["hooks"] == []
        assert {row["name"] for row in report["events"]} == {"pgdb.schema.changed", "system.reload"}
        mail = self.report(plugin="mail")
        assert [row["name"] for row in mail["events"]] == ["shop.sold"]
        authn = self.report(plugin="authn")
        assert len(authn["hooks"]) == 2 and authn["events"] == []

    def test_file_paths_are_shown_relative_to_the_project(self):
        report = eventscmd.build_report(HOOKS, EVENTS, PUSHED, root=Path("/p"))
        assert report["hooks"][0]["file"] == "hooks/_users.py"

    def test_no_relay_is_reported_as_none_not_as_no_hooks(self):
        assert eventscmd.build_report(None, EVENTS, PUSHED)["hooks"] is None

    def test_the_input_rows_are_not_modified(self):
        eventscmd.build_report(HOOKS, EVENTS, PUSHED, root=Path("/p"))
        assert HOOKS[0]["file"] == "/p/hooks/_users.py"


class TestCommand:
    @pytest.fixture
    def run(self, project, monkeypatch):
        monkeypatch.chdir(project)
        monkeypatch.setattr(eventscmd, "console", Console(width=200))
        write_lock(project, [])

        def invoke(*args: str):
            result = CliRunner().invoke(cli.app, ["events", *args])
            return result, result.output

        return invoke

    def test_it_runs_on_a_project_without_relay_and_says_so(self, run):
        result, output = run()
        assert result.exit_code == 0, output
        assert "relay plugin is not enabled" in output
        assert "system.reload" in output and "emitted by kernel" in output
        assert "Pushed signals" in output

    def test_json_is_valid_and_has_the_three_parts(self, run):
        result, output = run("--json")
        assert result.exit_code == 0, output
        data = json.loads(output)
        assert data["hooks"] is None
        assert any(row["name"] == "system.reload" for row in data["events"])
        assert data["pushed"]["event"] == "system.reload"

    def test_kind_hooks_json_has_no_events(self, run):
        _, output = run("--kind", "hooks", "--json")
        assert list(json.loads(output)) == ["hooks"]

    def test_a_bad_kind_is_a_usage_error(self, run):
        result, _ = run("--kind", "everything")
        assert result.exit_code == 2

    def test_table_with_kind_events_is_a_usage_error(self, run):
        result, _ = run("--kind", "events", "--table", "_users")
        assert result.exit_code == 2

    def test_the_kernel_is_shut_down_afterwards(self, run):
        run()
        assert arc.events is not None
        with pytest.raises(EventsError):
            arc.events.catalog()
