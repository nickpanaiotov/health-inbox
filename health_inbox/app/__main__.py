"""Entry point: `python3 -m app` starts the web server and the ingestion task."""

from __future__ import annotations

import asyncio
import logging
import signal
import threading

from . import __version__, config as config_module, db
from .ingest import Ingestor, Status
from .sync import SyncApp, make_sync_server
from .web import WebApp, make_server

_LOG = logging.getLogger("app")


async def _run(config: config_module.Config) -> None:
    status = Status()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)

    servers = [make_server(WebApp(config, status))]
    _LOG.info("Web UI listening on %s:%s", config.host, config.port)
    if config.sync_port:
        # A second, separate listener: phones reach it directly on the home
        # network, without Home Assistant's login, and it serves nothing but
        # the token-protected sync calls.
        try:
            servers.append(make_sync_server(SyncApp(config, status)))
            _LOG.info("Phone sync listening on %s:%s", config.sync_host, config.sync_port)
        except OSError as err:
            # The rest of the app is worth more than this one port.
            _LOG.error("Phone sync is off: cannot listen on port %s: %s", config.sync_port, err)
    for index, server in enumerate(servers):
        threading.Thread(target=server.serve_forever, name=f"http-{index}", daemon=True).start()
    try:
        await Ingestor(config, status).run(stop)
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


def main() -> None:
    config = config_module.load()
    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    _LOG.info("Health Inbox %s starting; Home Assistant at %s", __version__, config.ha_display_url)
    conn = db.connect(config.db_path)
    try:
        version = db.migrate(conn)
    finally:
        conn.close()
    _LOG.info("Database %s at schema version %s", config.db_path, version)
    asyncio.run(_run(config))
    _LOG.info("Stopped")


if __name__ == "__main__":
    main()
