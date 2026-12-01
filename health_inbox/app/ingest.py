"""Ingestion: follow Home Assistant state changes and store readings.

One long-running task. Per connection it maps the watched devices' entities,
catches up on their current state, then feeds state changes to the groupers
in `sources`. It reconnects with backoff and catches up again each time.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field

from . import db, sources
from .config import Config
from .ha import HaAuthError, HaError, HaSession
from .ws import WebSocketError

_LOG = logging.getLogger(__name__)

BACKOFF_SECONDS = (1, 2, 5, 10, 30, 60)
PING_INTERVAL = 30.0
# Registry changes arrive in bursts; wait for quiet before remapping.
RESYNC_DELAY = 5.0


class Status:
    """Ingestion status shared with the web thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data = {
            "connected": False,
            "since": None,
            "last_error": None,
            "ha_version": None,
            "time_zone": None,
            "device_notes": {},
        }

    def update(self, **changes) -> None:
        with self._lock:
            self._data.update(changes)

    def snapshot(self) -> dict:
        with self._lock:
            copy = dict(self._data)
            copy["device_notes"] = dict(copy["device_notes"])
            return copy

    @property
    def time_zone(self) -> str | None:
        with self._lock:
            return self._data["time_zone"]


class _Resync(Exception):
    """The registry changed: reconnect now and map entities again."""


@dataclass
class _Watched:
    device_row_id: int
    name: str
    grouper: sources.Grouper


@dataclass
class _Plan:
    """What one connection watches."""

    watched: list[_Watched] = field(default_factory=list)
    by_entity: dict[str, list[_Watched]] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)


class Ingestor:
    def __init__(self, config: Config, status: Status, *, clock=time.time) -> None:
        self._config = config
        self._status = status
        self._clock = clock
        self._conn = None
        self.ready = asyncio.Event()  # set once a connection has caught up

    async def run(self, stop: asyncio.Event) -> None:
        """Run until `stop` is set."""
        self._conn = db.connect(self._config.db_path)
        attempt = 0
        try:
            while not stop.is_set():
                try:
                    await self._session(stop)
                    attempt = 0
                except _Resync:
                    _LOG.info("Home Assistant registry changed; mapping entities again")
                    attempt = 0
                    continue
                except HaAuthError as err:
                    _LOG.error("Home Assistant authentication failed: %s", err)
                    self._status.update(connected=False, last_error=str(err))
                    attempt = len(BACKOFF_SECONDS) - 1
                except (HaError, WebSocketError, OSError) as err:
                    _LOG.warning("Home Assistant connection problem: %s", err)
                    self._status.update(connected=False, last_error=str(err))
                    if self.ready.is_set():
                        attempt = 0
                finally:
                    self.ready.clear()
                    self._status.update(connected=False)
                if stop.is_set():
                    break
                delay = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]
                attempt += 1
                _LOG.info("Reconnecting to Home Assistant in %s s", delay)
                try:
                    await asyncio.wait_for(stop.wait(), delay)
                except asyncio.TimeoutError:
                    pass
        finally:
            self._conn.close()
            self._conn = None

    async def _session(self, stop: asyncio.Event) -> None:
        session = await HaSession.open(self._config.ws_url, self._config.ha_token)
        try:
            _LOG.info(
                "Connected to Home Assistant %s at %s",
                session.ha_version or "",
                self._config.ha_display_url,
            )
            core_config = await session.call("get_config")
            self._status.update(
                ha_version=session.ha_version,
                time_zone=(core_config or {}).get("time_zone"),
            )
            # Subscribe before reading states so nothing falls in between;
            # dedupe absorbs anything seen twice.
            await session.call("subscribe_events", event_type="state_changed")
            await session.call("subscribe_events", event_type="entity_registry_updated")
            devices = await session.call("config/device_registry/list") or []
            entities = await session.call("config/entity_registry/list") or []
            states = {s["entity_id"]: s for s in await session.call("get_states") or []}

            plan = self._build_plan(devices, entities, states)
            self._status.update(
                connected=True,
                since=db.utcnow(),
                last_error=None,
                device_notes=plan.notes,
            )
            now = self._clock()
            for watched in plan.watched:
                self._store(watched, watched.grouper.catch_up(states, now))
            self.ready.set()
            await self._follow(session, plan, stop)
        finally:
            await session.close()

    def _build_plan(self, devices: list[dict], entities: list[dict], states: dict[str, dict]) -> _Plan:
        plan = _Plan()
        registry = {d.get("id"): d for d in devices}
        entity_by_id = {e["entity_id"]: e for e in entities if e.get("entity_id")}
        watched_ids = {d.ha_device_id for d in self._config.devices}

        for device in self._config.devices:
            entry = registry.get(device.ha_device_id)
            if entry is None:
                note = "device not found in the Home Assistant device registry"
                _LOG.error("Device %s (%s): %s", device.ha_device_id, device.kind, note)
                plan.notes[device.ha_device_id] = note
                continue
            name = device.name or entry.get("name_by_user") or entry.get("name") or device.ha_device_id

            overrides: dict[str, str] = {}
            members = {e["entity_id"]: e for e in entities if e.get("device_id") == device.ha_device_id}
            for override in self._config.overrides:
                target = override.ha_device_id or (entity_by_id.get(override.entity_id) or {}).get("device_id")
                if target is None and len(watched_ids) == 1:
                    target = device.ha_device_id
                if target != device.ha_device_id:
                    continue
                overrides[override.entity_id] = override.metric
                members.setdefault(
                    override.entity_id,
                    entity_by_id.get(override.entity_id) or {"entity_id": override.entity_id},
                )

            mapping = sources.resolve_mapping(device.kind, list(members.values()), states, overrides)
            row_id = db.upsert_device(
                self._conn,
                kind=device.kind,
                name=name,
                ha_device_id=device.ha_device_id,
                config=mapping.as_config(),
            )
            for metric, entity_id in sorted(mapping.metrics.items()):
                _LOG.info("%s: %s <- %s", name, metric, entity_id)
            for entity_id in mapping.unmapped:
                _LOG.warning("%s: could not map %s to a metric", name, entity_id)
            for problem in mapping.problems:
                _LOG.error("%s: %s", name, problem)
            if not mapping.usable:
                plan.notes[device.ha_device_id] = "; ".join(mapping.problems)
                continue
            watched = _Watched(row_id, name, sources.GROUPERS[device.kind](mapping.metrics))
            plan.watched.append(watched)
            for entity_id in watched.grouper.entity_ids:
                plan.by_entity.setdefault(entity_id, []).append(watched)

        for override in self._config.overrides:
            if not any(override.entity_id in w.grouper.entity_ids for w in plan.watched) and override.metric != "ignore":
                _LOG.warning(
                    "entity_overrides: %s does not belong to a watched device; add device_id",
                    override.entity_id,
                )
        if not self._config.devices:
            _LOG.warning("No devices configured; nothing will be ingested")
        return plan

    async def _follow(self, session: HaSession, plan: _Plan, stop: asyncio.Event) -> None:
        stopped = asyncio.create_task(stop.wait())
        next_ping = self._clock() + PING_INTERVAL
        resync_at: float | None = None
        try:
            while not stop.is_set():
                now = self._clock()
                for watched in plan.watched:
                    self._store(watched, watched.grouper.flush(now))
                if resync_at is not None and now >= resync_at:
                    raise _Resync
                if now >= next_ping:
                    await session.ping()
                    next_ping = self._clock() + PING_INTERVAL

                deadlines = [next_ping]
                if resync_at is not None:
                    deadlines.append(resync_at)
                deadlines += [d for w in plan.watched if (d := w.grouper.next_deadline()) is not None]
                timeout = max(0.0, min(deadlines) - self._clock())

                getter = asyncio.create_task(session.events.get())
                done, _ = await asyncio.wait({getter, stopped}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if getter not in done:
                    getter.cancel()
                    continue
                message = getter.result()
                if message is None:
                    raise HaError("connection closed by Home Assistant")
                event = message.get("event") or {}
                data = event.get("data") or {}
                if event.get("event_type") == "state_changed":
                    entity_id = data.get("entity_id")
                    if entity_id in plan.by_entity:
                        # Entity only, never the value: this is health data.
                        _LOG.debug("State change of %s", entity_id)
                    for watched in plan.by_entity.get(entity_id, ()):
                        readings = watched.grouper.on_state(
                            entity_id, data.get("old_state"), data.get("new_state"), self._clock()
                        )
                        self._store(watched, readings)
                elif event.get("event_type") == "entity_registry_updated":
                    touched = {data.get("entity_id"), data.get("old_entity_id")}
                    if data.get("action") == "create" or touched & plan.by_entity.keys():
                        resync_at = self._clock() + RESYNC_DELAY
        finally:
            stopped.cancel()

    def _store(self, watched: _Watched, readings: list[sources.Reading]) -> None:
        for reading in readings:
            try:
                measurement_id = db.store_reading(
                    self._conn,
                    device_id=watched.device_row_id,
                    kind=reading.kind,
                    measured_at=reading.measured_at,
                    source_key=reading.source_key,
                    values=reading.values,
                    primary_num=reading.primary_num,
                    uncertain=reading.uncertain,
                )
            except Exception:  # noqa: BLE001 - one bad reading must not stop ingestion
                _LOG.exception("%s: could not store the reading taken at %s", watched.name, reading.measured_at)
                continue
            if measurement_id is None:
                _LOG.debug("%s: reading at %s already known", watched.name, reading.measured_at)
            else:
                # Values are health data: log that a reading arrived, not what it was.
                _LOG.info("%s: stored %s reading taken at %s", watched.name, reading.kind, reading.measured_at)
