"""
arc.inmemory
------------
`InMemoryCopy`: a plugin's copy, in memory, of something it reads from a slower place that can fail (a table, as a
rule: filer's storages, mail's accounts), so that a request uses what is in memory instead of asking the database.

    _storages = arc.inmemory.InMemoryCopy("filer storages", _read_all_storages, changed_event="filer.storages.changed")

    def register(kernel):
        arc.events.declare(_storages.changed_event, doc="...")
        _storages.subscribe()           # reload when another process says it changed

    configs = await _storages.get()               # an upload: waits for the first read, or one after a change
    configs = await _storages.get(wait=False)     # every page: never waits (see get)
    _storages.changed()                           # after a write: read again here, and tell the others

What keeps it current:

  * a write calls changed(): this process reads it again at once (a get() that waits sees the write), and
    arc.events.broadcast(changed_event) tells every other process on this server, which reads it again within
    about half a second, in the background;
  * a safety net for a change no code saw (SQL typed by hand, another server on the same database): a copy older
    than `refresh_seconds` is read again in the background on its next use, while that use gets the copy it has.

A read that fails leaves the copy there was in use (logged at most once a minute) and is tried again after
`retry_seconds`, never once per request. Domain-blind like the rest of the kernel: it knows nothing about what
`load` reads.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, Generic, TypeVar

T = TypeVar("T")

_logger = logging.getLogger("arc.inmemory")

_WARN_INTERVAL_SECONDS = 60.0


def _retrieve(task: asyncio.Task) -> None:
    """A background read that fails is reported by _read itself; retrieving its error here keeps asyncio from also
    logging "Task exception was never retrieved" for a read nobody waited on."""
    if not task.cancelled():
        task.exception()


class InMemoryCopy(Generic[T]):
    def __init__(
        self,
        name: str,
        load: Callable[[], Awaitable[T]],
        *,
        changed_event: str,
        refresh_seconds: float = 60.0,
        retry_seconds: float = 5.0,
    ) -> None:
        """`name` is what the log calls it; `load` reads the whole thing from its source (it may raise);
        `changed_event` is the broadcast that says it changed (namespaced: `<plugin>.<what>.changed`)."""
        self.name = name
        self.changed_event = changed_event
        self.refresh_seconds = refresh_seconds
        self.retry_seconds = retry_seconds
        self._load = load
        self.reset()

    def reset(self) -> None:
        """Forget everything: the next get() reads afresh. For tests."""
        self._value: Any = None
        self._read_at: float | None = None  # when the read that gave _value started (monotonic)
        self._value_generation = -1
        self._generation = 0  # goes up on every changed(): a copy read before it is out of date
        self._task: asyncio.Task | None = None
        self._task_generation = -1
        self._failed_at: float | None = None
        self._warned_at: float | None = None
        self._cold_until: float | None = None  # get(wait=False) waits for the first read until then, no later

    # ------------------------------------------------------------------ #
    async def get(self, *, wait: bool = True, cold_wait: float = 0.0) -> T | None:
        """The copy.

        `wait=True` (an upload, a send: something that needs the source anyway): a copy read before the latest
        changed() is not used: the read after it is waited for, as is the very first, and its error raised.

        `wait=False` (something that must never wait, a page's security headers): what was read last, even from
        before a change, while it is read again in the background. Before there is any copy it waits for the
        first read, but only within `cold_wait` seconds of the first such call: after that it gives None at once
        (a database that is down must not cost every request `cold_wait`). The caller decides what None means.

        Either way, a copy that is merely older than `refresh_seconds` is used as it is, and read again in the
        background."""
        now = time.monotonic()
        has_copy = self._read_at is not None
        up_to_date = has_copy and self._value_generation == self._generation
        may_try = self._failed_at is None or now - self._failed_at >= self.retry_seconds
        if up_to_date:
            if now - self._read_at >= self.refresh_seconds and may_try:
                self._start()
            return self._value
        if wait:
            return await asyncio.shield(self._start())
        task = self._start() if may_try else None
        if has_copy:
            return self._value
        if self._cold_until is None:
            self._cold_until = now + cold_wait
        remaining = self._cold_until - now
        if task is None or remaining <= 0:
            return None
        try:
            return await asyncio.wait_for(asyncio.shield(task), remaining)
        except Exception:  # noqa: BLE001 - too slow or failed (_read logged it): the caller gets what there is
            return self._value if self._read_at is not None else None

    async def get_fresh(self, max_age: float) -> T:
        """The copy, read at most `max_age` seconds ago: for a lookup that found nothing and must make sure (a
        storage made a moment ago in another process, before its broadcast arrived). A read already under way is
        joined, so many such lookups at once cost one read."""
        if (
            self._read_at is not None
            and self._value_generation == self._generation
            and time.monotonic() - self._read_at < max_age
        ):
            return self._value
        return await asyncio.shield(self._start())

    @property
    def loaded(self) -> bool:
        """Whether anything has been read yet."""
        return self._read_at is not None

    def changed(self, *, broadcast: bool = True) -> None:
        """What the copy holds has changed: read it again, starting now. With `broadcast`, every other process on
        this server is told too (arc.events.broadcast(changed_event)); a process with no kernel (a script, a test)
        has nobody to tell."""
        self._generation += 1
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass  # no loop: the next get() reads
        else:
            self._start()
        if broadcast:
            from . import events

            try:
                events.broadcast(self.changed_event)
            except events.EventsError:
                pass
            except Exception as exc:  # noqa: BLE001 - the write stands; the others catch up within refresh_seconds
                _logger.warning(
                    "%s changed, but the other processes could not be told (%s: %s); they read it again within %ss",
                    self.name, type(exc).__name__, exc, self.refresh_seconds,
                )

    async def on_changed(self, **_payload: Any) -> None:
        """The handler for `changed_event`: another process (or this one) wrote. Starts the read and returns, so
        the watcher delivering the event never waits on the source."""
        self.changed(broadcast=False)

    def subscribe(self) -> None:
        """Call from the owning plugin's register(): read again whenever `changed_event` arrives."""
        from . import events

        events.on(self.changed_event, self.on_changed)

    # ------------------------------------------------------------------ #
    def _start(self) -> asyncio.Task:
        """The read for the current generation: the one in flight, or a new one."""
        loop = asyncio.get_running_loop()
        task = self._task
        if task is not None and not task.done() and self._task_generation == self._generation and task.get_loop() is loop:
            return task
        generation = self._generation
        task = loop.create_task(self._read(generation))
        task.add_done_callback(_retrieve)
        self._task, self._task_generation = task, generation
        return task

    async def _read(self, generation: int) -> T:
        started = time.monotonic()
        try:
            value = await self._load()
        except Exception as exc:
            self._failed_at = time.monotonic()
            self._warn(exc)
            raise
        if generation >= self._value_generation:  # a slower read started earlier never replaces a newer one
            self._value, self._read_at, self._value_generation = value, started, generation
        self._failed_at = None
        return value

    def _warn(self, exc: Exception) -> None:
        now = time.monotonic()
        if self._warned_at is not None and now - self._warned_at < _WARN_INTERVAL_SECONDS:
            return
        self._warned_at = now
        if self._read_at is None:
            using = "nothing has been read yet"
        else:
            using = f"using the copy read {now - self._read_at:.0f}s ago"
        _logger.warning(
            "could not read %s (%s: %s); %s; trying again in %ss",
            self.name, type(exc).__name__, exc, using, self.retry_seconds,
        )
