"""
`arc events` - everything that can run when something happens, in one place.

Three things are listed, because ARC has three separate mechanisms and no single registry of them:

  1. TABLE HOOKS      what runs when a row of a table is saved or deleted (`validate`, `before_save`, `after_save`,
                      `before_delete`, `after_delete`, `after_commit`, `on_rollback`), from every plugin's
                      hooks/<Table>.py. Reported by `arc.relay.hooks()`.
  2. EVENTS           the process-local event bus (`arc.events`): every event a plugin declared it emits, and every
                      name somebody subscribed to, with the handlers. A name that is subscribed to but declared by
                      nobody is marked "undeclared".
  3. PUSHED SIGNALS   what delivers `system.reload` into a long-running process besides code: the SIGUSR1 that
                      `arc reload` sends, and the capabilities whose reload stamp the process bridge polls.

It boots the kernel read-only (nothing is opened, nothing is written), like `arc doctor --deep`, so no server has to
be running. What it shows is what is REGISTERED. How often a handler ran or failed lives only inside a running
process (`arc.events.stats()`), so it is not shown here.
"""

from __future__ import annotations

import json
import warnings
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

console = Console()
err_console = Console(stderr=True, style="bold red")

KINDS = ("all", "hooks", "events")


def build_report(
    hooks: list[dict[str, Any]] | None,
    events: list[dict[str, Any]],
    pushed: dict[str, Any],
    *,
    kind: str = "all",
    table: str | None = None,
    plugin: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """The report, filtered. `hooks` is None when relay is not enabled (reported as such, never as "no hooks").
    `table` narrows the hooks to one table; `plugin` keeps the hooks a plugin registered and the events it emits or
    subscribes to. File paths inside `root` are shown relative to it."""
    wanted_hooks = kind in ("all", "hooks")
    wanted_events = kind in ("all", "events") and table is None
    report: dict[str, Any] = {}

    if wanted_hooks:
        if hooks is None:
            report["hooks"] = None
        else:
            rows = [dict(row) for row in hooks]
            if table is not None:
                rows = [row for row in rows if row["table"] == table.lower()]
            if plugin is not None:
                rows = [row for row in rows if row["plugin"] == plugin]
            for row in rows:
                row["file"] = _relative(row.get("file"), root)
            report["hooks"] = rows

    if wanted_events:
        rows = events
        if plugin is not None:
            rows = [
                row
                for row in events
                if row["plugin"] == plugin or any(sub["plugin"] == plugin for sub in row["subscribers"])
            ]
        report["events"] = rows
        report["pushed"] = pushed
    return report


def _relative(path: str | None, root: Path | None) -> str | None:
    if not path or root is None:
        return path
    try:
        return str(Path(path).resolve().relative_to(root.resolve()))
    except ValueError:
        return path


def events(
    kind: str = typer.Option("all", "--kind", help="What to list: hooks, events or all."),
    table: str = typer.Option(None, "--table", help="Only the hooks on this table (implies --kind hooks)."),
    plugin: str = typer.Option(
        None,
        "--plugin",
        help="Only what this plugin registered: its hooks, the events it emits and the ones it subscribes to.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON instead of tables."),
) -> None:
    """Everything registered that runs when something happens: table hooks, event-bus events with their
    subscribers, and the signals that push system.reload into running processes.

    Boots the kernel read-only; no server needs to be running. It shows what is registered, not how often a handler
    ran (that exists only inside a running process)."""
    import arc
    from arc.runtime import find_project_root

    if kind not in KINDS:
        err_console.print(f"--kind must be one of: {', '.join(KINDS)}.")
        raise typer.Exit(code=2)
    if table is not None and kind == "events":
        err_console.print("--table only applies to hooks; drop --kind events or --table.")
        raise typer.Exit(code=2)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", arc.ArcAdvisory)
        try:
            arc.boot()
        except arc.BootError as exc:
            err_console.print(str(exc))
            raise typer.Exit(code=1)
    try:
        relay = getattr(arc, "relay", None)
        hooks = relay.hooks() if relay is not None and hasattr(relay, "hooks") else None
        report = build_report(
            hooks,
            arc.events.catalog(),
            arc.events.pushed_signals(),
            kind=kind,
            table=table,
            plugin=plugin,
            root=find_project_root(),
        )
    finally:
        arc.shutdown()

    if as_json:
        typer.echo(json.dumps(report, indent=2, default=str))
        return
    _render(report, plugin=plugin)


def _render(report: dict[str, Any], *, plugin: str | None) -> None:
    if "hooks" in report:
        _render_hooks(report["hooks"])
    if "events" in report:
        _render_events(report["events"])
        _render_pushed(report["pushed"])


def _render_hooks(rows: list[dict[str, Any]] | None) -> None:
    if rows is None:
        console.print("[yellow]Table hooks: the relay plugin is not enabled (or too old to list them).[/yellow]\n")
        return
    if not rows:
        console.print("[dim]Table hooks: none match.[/dim]\n")
        return
    table = Table(title=f"Table hooks ({len(rows)})", title_justify="left")
    for column in ("table", "event", "#", "handler", "plugin", "source"):
        # Long names are folded onto the next line, never cut: a truncated file path is useless.
        table.add_column(column, overflow="fold" if column in ("handler", "source") else "ellipsis")
    for row in rows:
        source = f"{row['file']}:{row['line']}" if row.get("file") else "-"
        table.add_row(row["table"], row["event"], str(row["position"]), row["handler"], row["plugin"], source)
    console.print(table)
    console.print(
        "[dim]# is the order a table's hooks of one event run in. validate, before_save, after_save, before_delete "
        "and after_delete run inside the transaction and can veto it; after_commit and on_rollback run after it "
        "and cannot.[/dim]\n"
    )


def _render_events(rows: list[dict[str, Any]]) -> None:
    if not rows:
        console.print("[dim]Events: none match.[/dim]\n")
        return
    console.print(f"[bold]Events ({len(rows)})[/bold]")
    for row in rows:
        emitter = f"emitted by {row['plugin']}" if row["declared"] else "[yellow]undeclared[/yellow]: nobody said who emits it"
        console.print(f"\n  [bold cyan]{row['name']}[/bold cyan]  [dim]{emitter}[/dim]")
        if row["doc"]:
            console.print(f"    {row['doc']}")
        if row["payload"]:
            console.print(f"    payload:     {', '.join(row['payload'])}")
        subscribers = [f"{sub['plugin']}.{sub['handler']}" for sub in row["subscribers"]]
        console.print(f"    subscribers: {', '.join(subscribers) if subscribers else 'none'}")
    console.print()


def _render_pushed(pushed: dict[str, Any]) -> None:
    signal = pushed["signal"]
    console.print("[bold]Pushed signals[/bold]")
    if signal:
        console.print(
            f"  {signal} sent by `{pushed['sent_by']}` is turned into {pushed['event']} in every gateway and "
            "lineup process."
        )
    else:
        console.print("  No OS signal on this platform: processes reload by polling only.")
    stamps = ", ".join(pushed["stamps"]) or "none"
    console.print(
        f"  Reload stamps polled every few seconds (a change fires {pushed['event']}): {stamps}"
    )
