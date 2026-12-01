"""Home Assistant API access: a WebSocket session and one REST helper.

Neither ever puts the access token in a log line or an exception message.
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.request
from typing import Any

from . import ws

_LOG = logging.getLogger(__name__)

COMMAND_TIMEOUT = 60.0


class HaError(Exception):
    """Home Assistant refused or failed a request."""


class HaAuthError(HaError):
    """The access token was rejected."""


class HaSession:
    """One authenticated WebSocket API connection.

    A single reader task routes incoming messages: results go to the command
    that is waiting for them, events go to `events`.
    """

    def __init__(self, socket: ws.WebSocket) -> None:
        self._socket = socket
        self._next_id = 0
        self._waiting: dict[int, asyncio.Future] = {}
        self._reader: asyncio.Task | None = None
        # None is queued when the connection ends.
        self.events: asyncio.Queue[dict | None] = asyncio.Queue()
        self.ha_version: str | None = None

    @classmethod
    async def open(cls, url: str, token: str) -> "HaSession":
        socket = await ws.connect(url)
        session = cls(socket)
        try:
            await session._authenticate(token)
        except BaseException:
            await socket.close()
            raise
        session._reader = asyncio.create_task(session._read_loop())
        return session

    async def _authenticate(self, token: str) -> None:
        if not token:
            raise HaAuthError("no access token configured (HA_TOKEN or SUPERVISOR_TOKEN)")
        try:
            hello = json.loads(await asyncio.wait_for(self._socket.recv(), COMMAND_TIMEOUT))
            if hello.get("type") == "auth_required":
                await self._socket.send(json.dumps({"type": "auth", "access_token": token}))
                hello = json.loads(await asyncio.wait_for(self._socket.recv(), COMMAND_TIMEOUT))
        except asyncio.TimeoutError as err:
            raise HaError("timed out during authentication") from err
        except ValueError as err:
            raise HaError("unexpected reply during authentication") from err
        if hello.get("type") == "auth_invalid":
            raise HaAuthError("Home Assistant rejected the access token")
        if hello.get("type") != "auth_ok":
            raise HaError(f"unexpected reply during authentication: {hello.get('type')!r}")
        self.ha_version = hello.get("ha_version")

    async def _read_loop(self) -> None:
        error: Exception = ws.ConnectionClosed("connection closed")
        try:
            while True:
                message = json.loads(await self._socket.recv())
                if not isinstance(message, dict):
                    continue
                kind = message.get("type")
                if kind == "event":
                    self.events.put_nowait(message)
                elif kind in ("result", "pong"):
                    future = self._waiting.pop(message.get("id"), None)
                    if future is not None and not future.done():
                        future.set_result(message)
        except (ws.WebSocketError, ValueError) as err:
            error = err
        finally:
            for future in self._waiting.values():
                if not future.done():
                    future.set_exception(HaError(f"connection lost: {error}"))
            self._waiting.clear()
            self.events.put_nowait(None)

    async def _request(self, payload: dict) -> dict:
        if self._reader is None or self._reader.done():
            raise HaError("connection is closed")
        self._next_id += 1
        message_id = self._next_id
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._waiting[message_id] = future
        try:
            await self._socket.send(json.dumps({"id": message_id, **payload}))
            return await asyncio.wait_for(future, COMMAND_TIMEOUT)
        except asyncio.TimeoutError as err:
            raise HaError(f"timed out waiting for {payload.get('type')}") from err
        except ws.WebSocketError as err:
            raise HaError(f"connection lost: {err}") from err
        finally:
            self._waiting.pop(message_id, None)

    async def call(self, command: str, **fields: Any) -> Any:
        """Send a command and return its result."""
        reply = await self._request({"type": command, **fields})
        if not reply.get("success"):
            error = reply.get("error") or {}
            raise HaError(f"{command} failed: {error.get('message') or error.get('code') or 'unknown error'}")
        return reply.get("result")

    async def ping(self) -> None:
        await self._request({"type": "ping"})

    async def close(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
            try:
                await self._reader
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        await self._socket.close()


def clear_statistics(ws_url: str, token: str, statistic_ids: list[str]) -> tuple[int | None, int | None]:
    """Delete the statistics Home Assistant keeps for the given sensors.

    Purging an entity's history leaves its long-term statistics (an hourly
    minimum, mean and maximum) in place, and Home Assistant never deletes
    those by itself. This removes them, together with the short-term ones.

    Runs its own short WebSocket session, so it is called from outside the
    event loop. Returns how many of the ids had statistics before and how
    many still have them afterwards, or None for a count that could not be
    taken. Raises HaError when the deletion itself fails.
    """

    async def run() -> tuple[int | None, int | None]:
        session = await HaSession.open(ws_url, token)
        try:

            async def count() -> int | None:
                try:
                    found = await session.call(
                        "recorder/statistics_during_period",
                        start_time="1970-01-01T00:00:00+00:00",
                        period="year",
                        statistic_ids=statistic_ids,
                    )
                except HaError:
                    return None
                return sum(1 for rows in (found or {}).values() if rows)

            before = await count()
            # Home Assistant answers once the recorder has done the work.
            await session.call("recorder/clear_statistics", statistic_ids=statistic_ids)
            return before, await count()
        finally:
            await session.close()

    if not statistic_ids:
        return 0, 0
    try:
        return asyncio.run(run())
    except ws.WebSocketError as err:
        raise HaError(f"cannot reach Home Assistant: {err}") from None


# Home Assistant is reached directly. Ignoring proxy settings from the
# environment keeps the access token from being sent to a proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def rest_post(url: str, token: str, payload: dict, *, timeout: float = 30.0) -> Any:
    """POST JSON to the Home Assistant REST API and return the decoded reply."""
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as err:
        detail = ""
        try:
            detail = err.read(500).decode("utf-8", "replace").strip()
        except OSError:
            pass
        raise HaError(f"Home Assistant answered HTTP {err.code}" + (f": {detail}" if detail else "")) from None
    except (urllib.error.URLError, OSError) as err:
        reason = getattr(err, "reason", err)
        raise HaError(f"cannot reach Home Assistant: {reason}") from None
    try:
        return json.loads(body) if body else None
    except ValueError:
        return None
