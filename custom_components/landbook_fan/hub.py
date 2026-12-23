"""Connection manager: keeps one local session to the fan alive and fans out state."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import logging
import time

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .const import (
    CONFIRM_TIMEOUT_S,
    RECONNECT_DELAY_S,
    REPORT_WAIT_S,
    SESSION_SETTLE_S,
    STALE_SESSION_S,
    UNAVAILABLE_GRACE_S,
    WRITE_ATTEMPTS,
)
from .protocol import FanAuthError, FanConnection, FanError

_LOGGER = logging.getLogger(__name__)

# How long a command waits for a (re)connect before giving up.
_CONNECT_WAIT_S = 20


class FanHub:
    """Owns the TCP session, reconnects on failure, and holds the latest state."""

    def __init__(self, hass: HomeAssistant, host: str, auth_key: str) -> None:
        self.hass = hass
        self.host = host
        self._auth_key = auth_key
        self.state: dict[int, object] = {}
        self.available = False
        self.auth_failed = False
        self._conn: FanConnection | None = None
        self._task: asyncio.Task | None = None
        self._listeners: list[Callable[[], None]] = []
        self._first_state = asyncio.Event()
        self._connected = asyncio.Event()
        self._kick = asyncio.Event()
        self._write_lock = asyncio.Lock()
        self._grace_handle: asyncio.TimerHandle | None = None

    # --- listeners ---
    @callback
    def add_listener(self, cb: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.append(cb)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(cb)

        return remove

    @callback
    def _notify(self) -> None:
        for cb in list(self._listeners):
            cb()

    @callback
    def _on_report(self, report: dict[int, object]) -> None:
        self.state.update(report)
        self._first_state.set()
        self._notify()

    def _set_available(self, value: bool) -> None:
        """Track the session; show the fan unavailable only after the grace period.

        The fan regularly goes quiet on a session and is back on a fresh one within
        seconds. Flipping the entities to unavailable on each of those makes state
        flap and breaks automations that read the fan, so a drop only turns into
        "unavailable" when no new session is up after UNAVAILABLE_GRACE_S.
        """
        if value:
            self._connected.set()
            if self._grace_handle is not None:
                self._grace_handle.cancel()
                self._grace_handle = None
            if not self.available:
                self.available = True
                self.hass.loop.call_soon_threadsafe(self._notify)
            return
        self._connected.clear()
        if self.available and self._grace_handle is None:
            self._grace_handle = self.hass.loop.call_later(
                UNAVAILABLE_GRACE_S, self._grace_expired
            )

    @callback
    def _grace_expired(self) -> None:
        self._grace_handle = None
        if not self._connected.is_set() and self.available:
            _LOGGER.warning(
                "Fan at %s has been unreachable for %s s; showing it as unavailable",
                self.host,
                UNAVAILABLE_GRACE_S,
            )
            self.available = False
            self._notify()

    # --- lifecycle ---
    async def async_start(self) -> None:
        """Connect once (so setup can fail fast), then keep the session alive in the background."""
        conn = FanConnection(self.host, self._auth_key, on_report=self._on_report)
        await conn.connect()  # raises FanError / FanAuthError
        self._conn = conn
        self._set_available(True)
        # Start the read loop first so the snapshot reply below is actually consumed.
        self._task = self.hass.async_create_background_task(
            self._run(), name=f"landbook_fan {self.host}"
        )
        await conn.subscribe_and_read()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._first_state.wait(), 5)

    async def _run(self) -> None:
        while True:
            try:
                if self._conn is None:
                    conn = FanConnection(self.host, self._auth_key, on_report=self._on_report)
                    await conn.connect()
                    self._conn = conn
                    await conn.subscribe_and_read()
                    self.auth_failed = False
                    self._set_available(True)
                    _LOGGER.debug("Reconnected to fan at %s", self.host)
                await self._conn.listen()
            except asyncio.CancelledError:
                raise
            except FanAuthError as err:
                self.auth_failed = True
                _LOGGER.error(
                    "Fan at %s rejected the auth key (%s). If you re-paired the fan in "
                    "Landbook, its key changed: reconfigure the integration with the new one",
                    self.host,
                    err,
                )
            except (FanError, OSError) as err:
                # Routine: the fan drops quiet sessions. Only a drop that outlasts the
                # grace period is logged as a warning (see _grace_expired).
                _LOGGER.debug("Session with fan at %s ended (%s); reconnecting", self.host, err)
            self._set_available(False)
            if self._conn is not None:
                with contextlib.suppress(Exception):
                    await self._conn.close()
                self._conn = None
            # Wait before retrying, but retry at once if a command needs the fan.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._kick.wait(), RECONNECT_DELAY_S * (6 if self.auth_failed else 1)
                )
            self._kick.clear()

    async def async_stop(self) -> None:
        if self._grace_handle is not None:
            self._grace_handle.cancel()
            self._grace_handle = None
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        if self._conn is not None:
            with contextlib.suppress(Exception):
                await self._conn.close()
            self._conn = None

    # --- commands ---
    async def _drop_connection(self) -> None:
        """Kill a socket we know is dead so the run loop reconnects right away."""
        self._set_available(False)
        conn = self._conn
        if conn is not None:
            with contextlib.suppress(Exception):
                await conn.close()  # makes listen() fail -> _run reconnects
        self._kick.set()

    async def _fresh_connection(self) -> FanConnection:
        """Return a session the fan is answering on, reconnecting first if needed."""
        conn = self._conn
        if conn is not None and self._connected.is_set():
            if conn.quiet_for() < STALE_SESSION_S:
                return conn
            _LOGGER.debug(
                "Session quiet for %.0f s; reconnecting before the command",
                conn.quiet_for(),
            )
            await self._drop_connection()
        self._kick.set()
        try:
            await asyncio.wait_for(self._connected.wait(), _CONNECT_WAIT_S)
        except TimeoutError as err:
            raise HomeAssistantError("The fan is not reachable right now") from err
        conn = self._conn
        if conn is None:
            raise HomeAssistantError("The fan is not reachable right now")
        return conn

    async def _settled_connection(self) -> FanConnection:
        """A live session that is old enough for the fan to act on commands."""
        conn = await self._fresh_connection()
        wait = SESSION_SETTLE_S - conn.session_age()
        if wait > 0:
            await asyncio.sleep(wait)
        return conn

    async def async_write(self, tag: int, value: object, *, is_bool: bool) -> None:
        """Send a command and make sure the fan actually took it.

        Each attempt writes on a session the fan is answering on, then waits for the
        fan to report the new value. If no report comes, a read asks for the value.
        If the fan still has the old value, or stays silent, the session is dropped
        and the command is sent again on a fresh one.
        """
        expected: object = bool(value) if is_bool else int(value)

        def matches(reported: object) -> bool:
            if reported is None:
                return False
            if is_bool:
                return bool(reported) == expected
            try:
                return int(reported) == expected
            except (TypeError, ValueError):
                return False

        async with self._write_lock:
            last_err = "no reply"
            for attempt in range(1, WRITE_ATTEMPTS + 1):
                conn = await self._settled_connection()
                fut = conn.register_tag(tag, matches)
                sent_at = time.monotonic()
                try:
                    await conn.async_set(tag, value, is_bool=is_bool)
                    reported = await conn.wait_tag(fut, REPORT_WAIT_S)
                    if reported is None:
                        # No report of the new value yet (or it was already set): ask
                        # for a snapshot, which carries the value either way.
                        await conn.async_read_all()
                        reported = await conn.wait_tag(fut, CONFIRM_TIMEOUT_S)
                except FanError as err:
                    reported = None
                    last_err = str(err)
                else:
                    last_err = "no reply"
                finally:
                    conn.drop_waiter(tag, fut)
                if reported is not None:
                    if attempt > 1:
                        _LOGGER.info(
                            "Fan at %s took the command on attempt %s", self.host, attempt
                        )
                    self.state[tag] = expected
                    self._notify()
                    return
                if conn.last_rx > sent_at and conn is self._conn:
                    # The fan is answering on this session but ignored the command.
                    last_err = f"fan answered but did not apply it (now {self.state.get(tag)})"
                    _LOGGER.debug(
                        "Fan at %s ignored tag %s=%s (attempt %s); resending",
                        self.host, tag, expected, attempt,
                    )
                    continue
                _LOGGER.debug(
                    "Fan at %s did not confirm tag %s=%s (attempt %s: %s); resending on a "
                    "fresh session",
                    self.host, tag, expected, attempt, last_err,
                )
                await self._drop_connection()
        raise HomeAssistantError(
            f"The fan did not confirm the command after {WRITE_ATTEMPTS} tries ({last_err})"
        )
