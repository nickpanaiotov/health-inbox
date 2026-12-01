"""Runtime configuration, read once from the environment and the options file.

The same code runs under the Supervisor and on a developer machine. The only
difference is the values: under the Supervisor `HA_URL` and `HA_TOKEN` are not
set, so they default to the Supervisor's Core proxy and `SUPERVISOR_TOKEN`.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit

_LOG = logging.getLogger(__name__)

KINDS = ("omron_bp", "xiaomi_scale", "temperature")

SUPERVISOR_CORE_URL = "http://supervisor/core"


@dataclass(frozen=True)
class WatchedDevice:
    """One entry of the `devices` option."""

    ha_device_id: str
    kind: str
    name: str | None = None


@dataclass(frozen=True)
class EntityOverride:
    """One entry of the `entity_overrides` option: force an entity to a metric.

    `ha_device_id` is only needed when the entity is not attached to a watched
    device in the HA registry. A metric of "ignore" drops the entity.
    """

    entity_id: str
    metric: str
    ha_device_id: str | None = None


@dataclass(frozen=True)
class Config:
    ha_url: str
    # repr=False keeps the token out of any accidental log or traceback.
    ha_token: str = field(repr=False)
    db_path: str
    host: str
    port: int
    allowed_clients: frozenset[str]
    devices: tuple[WatchedDevice, ...]
    overrides: tuple[EntityOverride, ...]
    log_level: str

    @property
    def ws_url(self) -> str:
        """WebSocket URL derived from the base URL.

        `/api/websocket` exists both on Home Assistant itself and on the
        Supervisor's Core proxy (`http://supervisor/core/api/websocket`), so
        one rule covers both modes.
        """
        parts = urlsplit(self.ha_url)
        scheme = "wss" if parts.scheme == "https" else "ws"
        return f"{scheme}://{parts.netloc}{parts.path.rstrip('/')}/api/websocket"

    @property
    def ha_display_url(self) -> str:
        """The configured base URL without any credentials, safe to show."""
        parts = urlsplit(self.ha_url)
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        return f"{parts.scheme}://{host}{parts.path.rstrip('/')}"

    def rest_url(self, path: str) -> str:
        return f"{self.ha_url.rstrip('/')}/api/{path.lstrip('/')}"


def _load_options(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        _LOG.warning("Options file %s not found; no devices are watched", path)
        return {}
    except (OSError, ValueError) as err:
        _LOG.error("Cannot read options file %s: %s", path, err)
        return {}
    return data if isinstance(data, dict) else {}


def parse_options(options: dict) -> tuple[tuple[WatchedDevice, ...], tuple[EntityOverride, ...]]:
    """Validate the `devices` and `entity_overrides` options.

    Bad entries are logged and skipped so one typo does not stop ingestion
    for the other devices.
    """
    devices: list[WatchedDevice] = []
    seen: set[str] = set()
    for raw in options.get("devices") or []:
        if not isinstance(raw, dict):
            continue
        device_id = str(raw.get("device_id") or "").strip()
        kind = str(raw.get("kind") or "").strip()
        if not device_id or kind not in KINDS:
            _LOG.error("Ignoring device option %r: need device_id and kind in %s", raw, KINDS)
            continue
        if device_id in seen:
            _LOG.error("Ignoring duplicate device option for %s", device_id)
            continue
        seen.add(device_id)
        name = str(raw.get("name") or "").strip() or None
        devices.append(WatchedDevice(device_id, kind, name))

    overrides: list[EntityOverride] = []
    for raw in options.get("entity_overrides") or []:
        if not isinstance(raw, dict):
            continue
        entity_id = str(raw.get("entity_id") or "").strip()
        metric = str(raw.get("metric") or "").strip()
        if not entity_id or not metric:
            _LOG.error("Ignoring entity override %r: need entity_id and metric", raw)
            continue
        device_id = str(raw.get("device_id") or "").strip() or None
        overrides.append(EntityOverride(entity_id, metric, device_id))
    return tuple(devices), tuple(overrides)


def load(env: dict[str, str] | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    ha_url = (env.get("HA_URL") or SUPERVISOR_CORE_URL).rstrip("/")
    ha_token = env.get("HA_TOKEN") or env.get("SUPERVISOR_TOKEN") or ""
    db_path = env.get("DB_PATH") or "/data/health.db"
    options_path = env.get("OPTIONS_PATH") or "/data/options.json"
    options = _load_options(options_path)
    devices, overrides = parse_options(options)
    allowed = frozenset(
        part.strip() for part in (env.get("ALLOWED_CLIENTS") or "").split(",") if part.strip()
    )
    return Config(
        ha_url=ha_url,
        ha_token=ha_token,
        db_path=db_path,
        host=env.get("HOST") or "0.0.0.0",
        port=int(env.get("PORT") or 8099),
        allowed_clients=allowed,
        devices=devices,
        overrides=overrides,
        log_level=str(env.get("LOG_LEVEL") or options.get("log_level") or "info").upper(),
    )
