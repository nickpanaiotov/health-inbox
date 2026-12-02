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

SUPERVISOR_CORE_URL = "http://supervisor/core"


@dataclass(frozen=True)
class Config:
    ha_url: str
    # repr=False keeps the token out of any accidental log or traceback.
    ha_token: str = field(repr=False)
    db_path: str
    host: str
    port: int
    allowed_clients: frozenset[str]
    log_level: str
    # Where phones fetch their measurements. Port 0 turns phone sync off.
    sync_host: str = "0.0.0.0"
    sync_port: int = 0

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
        _LOG.warning("Options file %s not found; using defaults", path)
        return {}
    except (OSError, ValueError) as err:
        _LOG.error("Cannot read options file %s: %s", path, err)
        return {}
    return data if isinstance(data, dict) else {}


def load(env: dict[str, str] | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    ha_url = (env.get("HA_URL") or SUPERVISOR_CORE_URL).rstrip("/")
    ha_token = env.get("HA_TOKEN") or env.get("SUPERVISOR_TOKEN") or ""
    db_path = env.get("DB_PATH") or "/data/health.db"
    options_path = env.get("OPTIONS_PATH") or "/data/options.json"
    options = _load_options(options_path)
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
        log_level=str(env.get("LOG_LEVEL") or options.get("log_level") or "info").upper(),
        sync_host=env.get("SYNC_HOST") or env.get("HOST") or "0.0.0.0",
        sync_port=int(env.get("SYNC_PORT") if env.get("SYNC_PORT") not in (None, "") else 8098),
    )
