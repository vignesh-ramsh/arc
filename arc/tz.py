"""
arc.tz
-----------------
The ONE setting that decides what timezone Postgres timestamps are stored/
displayed in, and what timezone a naive (no explicit UTC offset) date/time
value arriving over HTTP is interpreted in. Declared once, here, at boot —
every plugin that touches a date/time (pgdb's connection setup, relay's
kwarg coercion) reads the SAME value through server_timezone(), so they can
never quietly disagree with each other.

Deliberately not a hardcoded UTC-only story: a deployment whose users/data
all live in one real-world timezone can set arc_server_timezone once and
have every date/time value naturally read/write in THAT zone. Postgres's
own TIMESTAMPTZ handling already does correct UTC<->local conversion once a
session's own `timezone` setting matches (see pgdb's connection-init
hook, PgDbProvider.open) — nothing here reinvents that math by hand.

Entirely local: Python's stdlib `zoneinfo` reads timezone definitions from
the operating system's own tzdata — never the network, at any point.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import settings as _settings
from .settings import SettingsError

SERVER_TIMEZONE_KEY = "arc_server_timezone"
DEFAULT_SERVER_TIMEZONE = "UTC"


def _zone(name: str) -> ZoneInfo:
    """The zone of that name (none given: the default). ValueError when there is none."""
    try:
        return ZoneInfo(name or DEFAULT_SERVER_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:  # OSError: "Asia" is a folder of zones
        raise ValueError(
            f"{name!r} is not a recognized IANA timezone name (e.g. 'UTC', 'Asia/Kolkata', 'America/New_York')"
        ) from exc


def declare(kernel: Any) -> None:
    """Called once from arc.runtime.boot(), before any plugin's own
    register() runs — so every plugin, whatever order it loads in, can
    already call server_timezone() from inside its own register()."""
    kernel.settings.declare(
        SERVER_TIMEZONE_KEY,
        type=str,
        default=DEFAULT_SERVER_TIMEZONE,
        doc=(
            "The time zone ARC uses for every date and time it stores or shows. Give an IANA name such as `UTC`, "
        "`Asia/Kolkata` or `America/New_York`. It is also used to read a date and time that arrives without a "
        "time zone. Read when ARC starts, by the code and by every database connection alike, so a change "
        "applies after a restart and the two never disagree."
        ),
        applies="restart",
        check=_zone,
    )


def server_timezone() -> ZoneInfo:
    """The configured arc_server_timezone as a real tzinfo object. Declared
    `restart` (arc.settings APPLIES): a running gateway or lineup worker gets
    the zone it started with, the same one its database sessions were given
    when they opened, even after the setting is saved. Before, a change was
    used at once here but not by the sessions, and the two disagreed on what
    "today" was until the next restart. Raises
    SettingsError (naming the bad value, with a fix command) if it isn't a
    real IANA zone name."""
    try:
        return _zone(_settings.get(SERVER_TIMEZONE_KEY))
    except ValueError as exc:
        raise SettingsError(
            f"'{SERVER_TIMEZONE_KEY}': {exc} — fix it with `arc settings set {SERVER_TIMEZONE_KEY} <name>`."
        ) from exc


# ---------------------------------------------------------------------- #
# UTC delta helpers — deliberately NOT server_timezone()-aware. That
# setting is for DISPLAY/interpretation of user-facing values (this
# module's own opening docstring); an internal bookkeeping timestamp
# (lease expiry, session/access-key TTLs, a lockout window, a retention
# cutoff) has to stay an absolute instant regardless of what timezone the
# project happens to display dates in — mixing the two would make a
# timeout's real duration depend on a display preference, a real bug.
# Added because this exact "now +/- a delta, in UTC" math was independently
# hand-rolled in a dozen-plus places across the codebase (background job
# leases, session/access-key expiry, auth lockout windows, purge cutoffs),
# each with its own tiny local `utcnow()`/`_utcnow()` wrapper.
# ---------------------------------------------------------------------- #


def utcnow() -> datetime:
    """The current instant, UTC, timezone-aware. Equivalent to
    `datetime.now(timezone.utc)` — exists so every call site imports one
    thing (`arc.tz`) instead of each hand-rolling the same one-liner."""
    return datetime.now(timezone.utc)


def add(
    *,
    weeks: float = 0,
    days: float = 0,
    hours: float = 0,
    minutes: float = 0,
    seconds: float = 0,
    milliseconds: float = 0,
    base: datetime | None = None,
) -> datetime:
    """`base` (default `utcnow()`) plus this delta — the "N seconds/days
    from now" pattern an expiry/lease timestamp always needs.

        expires_at = arc.tz.add(days=30)
        lease_until = arc.tz.add(seconds=60)
    """
    reference = base if base is not None else utcnow()
    return reference + timedelta(
        weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds, milliseconds=milliseconds
    )


def ago(
    *,
    weeks: float = 0,
    days: float = 0,
    hours: float = 0,
    minutes: float = 0,
    seconds: float = 0,
    milliseconds: float = 0,
    base: datetime | None = None,
) -> datetime:
    """`base` (default `utcnow()`) minus this delta — the "cutoff N days
    ago" pattern a retention/purge job always needs.

        cutoff = arc.tz.ago(days=retention_days)
        rows = await arc.relay.list(table, filters={"created_at": {"lt": cutoff}})
    """
    reference = base if base is not None else utcnow()
    return reference - timedelta(
        weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds, milliseconds=milliseconds
    )
