"""Ingestion: follow Home Assistant state changes and store readings.

One long-running task. Per connection it lists the devices Home Assistant
has and works out which the app supports, maps the watched devices' entities,
catches up on their current state, then feeds state changes to the groupers
in `sources`. It reconnects with backoff and catches up again each time.

Which devices are watched is chosen on the app's Devices page and kept in the
database. The web thread asks for a resync after every such change.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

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
            # Home Assistant's address on the home network, if it is set there.
            "internal_url": None,
            "device_notes": {},
            # Every device in the HA registry with what the app makes of it,
            # as of `candidates_at`. None until the first connection.
            "candidates": None,
            "candidates_at": None,
            # Counts the lists published so far. The time above has a
            # resolution of one second, which is too coarse to tell two
            # lists apart.
            "candidates_seq": 0,
        }
        self._resync_hook: Callable[[], None] | None = None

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

    def publish_candidates(self, candidates: list[dict], at: str | None = None) -> None:
        """Replace the device list with a fresh one."""
        with self._lock:
            self._data["candidates"] = candidates
            self._data["candidates_at"] = at or db.utcnow()
            self._data["candidates_seq"] += 1

    def candidate(self, ha_device_id: str) -> dict | None:
        """The registry device with this ID as last seen, if any."""
        with self._lock:
            for candidate in self._data["candidates"] or ():
                if candidate["id"] == ha_device_id:
                    return candidate
        return None

    def set_resync_hook(self, hook: Callable[[], None] | None) -> None:
        with self._lock:
            self._resync_hook = hook

    def request_resync(self) -> None:
        """Ask ingestion to read the registry and the watch list again.

        Safe to call from any thread. Does nothing while ingestion is not
        running; it reads both on its next connection anyway.
        """
        with self._lock:
            hook = self._resync_hook
        if hook is not None:
            hook()


class _Resync(Exception):
    """Reconnect now and map entities again."""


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
    candidates: list[dict] = field(default_factory=list)


def _device_name(entry: dict) -> str:
    return entry.get("name_by_user") or entry.get("name") or entry.get("id") or "Unnamed device"


def _entity_rows(
    members: dict[str, dict], states: dict[str, dict], detection: sources.Detection, chosen: dict[str, str]
) -> list[dict]:
    """The sensors of one device as the Entities page shows them.

    Each row says what the entity is, what it reads right now (to tell
    similar entities apart), what was chosen for it by hand, and what the
    current mapping uses it for.
    """
    used = {}
    ignored = {}
    if detection.mapping is not None:
        used = {entity_id: metric for metric, entity_id in detection.mapping.metrics.items()}
        ignored = detection.mapping.ignored
    rows = []
    for entity_id, entity in sorted(members.items()):
        if entity_id.partition(".")[0] not in ("sensor", "binary_sensor") or entity.get("disabled_by"):
            continue
        state = states.get(entity_id) or {}
        attributes = state.get("attributes") or {}
        reading = ""
        if sources.is_valid(state):
            reading = f"{state['state']} {attributes.get('unit_of_measurement') or ''}".strip()
        rows.append(
            {
                "entity_id": entity_id,
                "name": attributes.get("friendly_name") or entity.get("name") or entity.get("original_name") or "",
                "reading": reading,
                "chosen": chosen.get(entity_id, ""),
                "used": used.get(entity_id, ""),
                "note": ignored.get(entity_id, ""),
            }
        )
    return rows


class Ingestor:
    def __init__(self, config: Config, status: Status, *, clock=time.time) -> None:
        self._config = config
        self._status = status
        self._clock = clock
        self._conn = None
        self._resync = asyncio.Event()
        self.ready = asyncio.Event()  # set once a connection has caught up

    async def run(self, stop: asyncio.Event) -> None:
        """Run until `stop` is set."""
        self._conn = db.connect(self._config.db_path)
        loop = asyncio.get_running_loop()
        self._status.set_resync_hook(lambda: loop.call_soon_threadsafe(self._resync.set))
        attempt = 0
        try:
            while not stop.is_set():
                try:
                    await self._session(stop)
                    attempt = 0
                except _Resync:
                    _LOG.info("Devices or entities changed; mapping again")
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
            self._status.set_resync_hook(None)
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
                internal_url=(core_config or {}).get("internal_url"),
            )
            # Subscribe before reading states so nothing falls in between;
            # dedupe absorbs anything seen twice.
            await session.call("subscribe_events", event_type="state_changed")
            await session.call("subscribe_events", event_type="entity_registry_updated")
            devices = await session.call("config/device_registry/list") or []
            entities = await session.call("config/entity_registry/list") or []
            states = {s["entity_id"]: s for s in await session.call("get_states") or []}

            # A change to the watch list made from here on is not in the plan
            # below unless its resync request is still pending afterwards.
            self._resync.clear()
            plan = self._build_plan(devices, entities, states)
            self._status.update(
                connected=True,
                since=db.utcnow(),
                last_error=None,
                device_notes=plan.notes,
            )
            self._status.publish_candidates(plan.candidates)
            now = self._clock()
            for watched in plan.watched:
                self._store(watched, watched.grouper.catch_up(states, now))
            self.ready.set()
            await self._follow(session, plan, stop)
        finally:
            await session.close()

    def _build_plan(self, devices: list[dict], entities: list[dict], states: dict[str, dict]) -> _Plan:
        plan = _Plan()
        registry = {d["id"]: d for d in devices if d.get("id")}
        entity_by_id = {e["entity_id"]: e for e in entities if e.get("entity_id")}
        members: dict[str, dict[str, dict]] = {device_id: {} for device_id in registry}
        for entity in entity_by_id.values():
            if entity.get("device_id") in members:
                members[entity["device_id"]][entity["entity_id"]] = entity

        overrides = db.overrides_by_device(self._conn)
        detections: dict[str, sources.Detection] = {}
        for device_id, entry in registry.items():
            chosen = overrides.get(device_id, {})
            detection = sources.detect(list(members[device_id].values()), states, chosen)
            detections[device_id] = detection
            parent = registry.get(entry.get("via_device_id") or "")
            plan.candidates.append(
                {
                    "id": device_id,
                    "name": _device_name(entry),
                    "manufacturer": entry.get("manufacturer") or "",
                    "model": entry.get("model") or "",
                    "via": _device_name(parent) if parent else "",
                    "kind": detection.kind,
                    "reason": detection.reason,
                    "config": detection.mapping.as_config() if detection.mapping else None,
                    "entities": _entity_rows(members[device_id], states, detection, chosen),
                }
            )

        for row in db.list_devices(self._conn, watched=True):
            device_id = row["ha_device_id"]
            entry = registry.get(device_id)
            if entry is None:
                note = "This device is no longer in Home Assistant."
                _LOG.error("%s (%s): %s", row["name"], device_id, note)
                plan.notes[device_id] = note
                continue
            name = _device_name(entry)
            detection = detections[device_id]
            if not detection.supported:
                note = f"Not supported any more: {detection.reason}."
                _LOG.error("%s: %s", name, note)
                plan.notes[device_id] = note
                db.update_device(self._conn, row["id"], name=name, config={"problems": [detection.reason]})
                continue
            mapping = detection.mapping
            db.update_device(self._conn, row["id"], name=name, config=mapping.as_config(), kind=detection.kind)
            for metric, entity_id in sorted(mapping.metrics.items()):
                _LOG.info("%s: %s <- %s", name, metric, entity_id)
            for entity_id in mapping.unmapped:
                _LOG.warning("%s: could not map %s to a metric", name, entity_id)
            watched = _Watched(row["id"], name, sources.GROUPERS[detection.kind](mapping.metrics))
            plan.watched.append(watched)
            for entity_id in watched.grouper.entity_ids:
                plan.by_entity.setdefault(entity_id, []).append(watched)

        if not plan.watched:
            _LOG.warning("No devices are watched; choose them on the app's Devices page")
        return plan

    async def _follow(self, session: HaSession, plan: _Plan, stop: asyncio.Event) -> None:
        stopped = asyncio.create_task(stop.wait())
        resync_requested = asyncio.create_task(self._resync.wait())
        next_ping = self._clock() + PING_INTERVAL
        resync_at: float | None = None
        try:
            while not stop.is_set():
                if resync_requested.done():
                    raise _Resync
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
                done, _ = await asyncio.wait(
                    {getter, stopped, resync_requested},
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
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
            resync_requested.cancel()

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
