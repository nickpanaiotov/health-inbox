"""Phone sync: a small JSON door for one person's phone, on its own port.

An iPhone cannot reach the web UI, which sits behind Home Assistant's login,
and Apple Health can only be written from the phone itself. So a phone
fetches its person's measurements here and stores them, for example with
Apple's Shortcuts app, then acknowledges each one.

    GET  /s/<token>                             what this phone has not stored yet
    GET  /s/<token>/ack/<measurement>/<sample>  "I stored that one" (POST works too)

The token in the path is the only credential: it names one phone of one
person, grants nothing but these two calls, and can be revoked in the UI.
Nothing else is served on this port.

The first address is also what the pairing code holds, for the shortcut to
scan and keep. A person who opens it in a browser instead, by scanning the
code with the Camera, gets a page with a button that hands the address to
the shortcut.

The port speaks plain HTTP. For https, a reverse proxy that holds a
certificate is put in front of it, and the owner saves the proxy's address
in the UI. Answers then carry https links, see `SyncApp.handle`.
"""

from __future__ import annotations

import json
import logging
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlsplit

from . import db, present
from .config import Config
from .ingest import Status
from .render import render
from .sources import parse_timestamp

_LOG = logging.getLogger(__name__)

# What a measurement becomes on the phone. A blood pressure reading yields
# two samples, because the phone stores pulse as a heart rate of its own.
SAMPLES = ("weight", "blood_pressure", "heart_rate")
# Samples per answer. A phone that is far behind catches up over several runs.
MAX_SAMPLES = 200

# The shortcut on the phone. Its name is part of the link that runs it.
SHORTCUT_NAME = "Health Inbox"
# Where a phone gets the shortcut: Apple's page for it, which offers to add
# it. The repository's `shortcut` folder holds a readable copy of what the
# link serves, and the tests run that copy against this module.
SHORTCUT_LINK = "https://www.icloud.com/shortcuts/b1f6312c3fb040cd852d74fb3aa4c1a2"

_TO_KG = {"kg": 1.0, "g": 0.001, "lb": 0.45359237, "lbs": 0.45359237, "st": 6.35029318}
_HOST = re.compile(r"^[A-Za-z0-9.\-]+(:\d{1,5})?$|^\[[0-9A-Fa-f:]+\](:\d{1,5})?$")
_HOSTNAME = re.compile(r"^[A-Za-z0-9.\-]{1,253}$")
# The setting that holds the address phones are given, when the owner fixed it.
ADDRESS_SETTING = "sync_address"


class Page(str):
    """An answer for a person's browser rather than for the shortcut."""


def connect_link(sync_url: str) -> str:
    """A link that runs the shortcut on an iPhone with the phone's address
    as its input, for the shortcut to keep."""
    return f"shortcuts://run-shortcut?name={quote(SHORTCUT_NAME)}&input=text&text={quote(sync_url, safe='')}"


def parse_address(text: str, default_port: int) -> str | None:
    """Tidy an address the owner typed: "https://name", "http://name:port",
    or a bare host, which means plain HTTP on the sync port. None if it is
    not an address a phone could be given."""
    text = text.strip()
    bare = "://" not in text
    parts = urlsplit(f"http://{text}" if bare else text)
    try:
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme not in ("http", "https")
        or not _HOSTNAME.match(parts.hostname or "")
        or parts.path not in ("", "/")
        or parts.query or parts.fragment or parts.username or parts.password
        or port == 0
    ):
        return None
    if port is None and bare:
        port = default_port
    return f"{parts.scheme}://{parts.hostname}" + (f":{port}" if port else "")


def _plain(number: float) -> int | float:
    """128 rather than 128.0: phones show what they are given."""
    rounded = round(number, 2)
    return int(rounded) if rounded == int(rounded) else rounded


def samples_for(measurement: db.Measurement, tz) -> list[dict]:
    """The samples a phone should store for one measurement."""
    moment = parse_timestamp(measurement.measured_at)
    if moment is None:
        return []
    date = moment.astimezone(tz).isoformat(timespec="seconds")
    values = measurement.values
    out: list[dict] = []
    if measurement.kind == "body_composition":
        weight = values.get("weight")
        factor = _TO_KG.get((weight.unit or "kg").lower()) if weight else None
        if weight and weight.num is not None and factor:
            out.append({"sample": "weight", "value": _plain(weight.num * factor), "unit": "kg", "date": date})
    elif measurement.kind == "blood_pressure":
        systolic, diastolic, pulse = values.get("systolic"), values.get("diastolic"), values.get("pulse")
        in_mmhg = all(v is None or (v.unit or "mmHg") == "mmHg" for v in (systolic, diastolic))
        if systolic and diastolic and systolic.num is not None and diastolic.num is not None and in_mmhg:
            out.append(
                {
                    "sample": "blood_pressure",
                    "systolic": _plain(systolic.num),
                    "diastolic": _plain(diastolic.num),
                    "date": date,
                }
            )
        if pulse and pulse.num is not None:
            out.append({"sample": "heart_rate", "value": _plain(pulse.num), "unit": "bpm", "date": date})
    return out


def pending(conn, link, tz) -> tuple[list[tuple[int, dict]], bool]:
    """Samples this phone has not acknowledged, oldest first, as
    (measurement id, sample) pairs, and whether more are waiting."""
    delivered = db.delivered_samples(conn, link["id"])
    found: list[tuple[int, dict]] = []
    for measurement in db.link_measurements(conn, link):
        for sample in samples_for(measurement, tz):
            if (measurement.id, sample["sample"]) in delivered:
                continue
            if len(found) >= MAX_SAMPLES:
                return found, True
            found.append((measurement.id, sample))
    return found, False


class SyncApp:
    """Request handling for the sync port, independent of the HTTP server."""

    def __init__(self, config: Config, status: Status) -> None:
        self.config = config
        self.status = status

    def handle(
        self, method: str, path: str, host: str, browser: bool = False, scheme: str = "http"
    ) -> tuple[int, dict | Page]:
        """Answer one request. `host` and `scheme` are how the phone reached
        the app, as far as the request says: they shape the links in the
        answer, so that a phone that came through an https proxy is sent
        back through it."""
        parts = path.split("?", 1)[0].strip("/").split("/")
        if len(parts) < 2 or parts[0] != "s" or method not in ("GET", "POST"):
            return 404, {"error": "not found"}
        conn = db.connect(self.config.db_path)
        try:
            link = db.find_link(conn, parts[1])
            if link is None:
                # The same answer as for any unknown path: nothing to probe.
                return 404, {"error": "not found"}
            if len(parts) == 2 and method == "GET":
                if not _HOST.match(host or ""):
                    return 400, {"error": "bad host"}
                if scheme != "https":
                    # A proxy that does not say it took the request over
                    # https: the address the owner saved settles it.
                    saved = urlsplit(db.get_setting(conn, ADDRESS_SETTING) or "")
                    if saved.scheme == "https" and saved.netloc == host.lower():
                        scheme = "https"
                address = f"{scheme}://{host}/s/{parts[1]}"
                if browser:
                    # The pairing code was opened with the Camera. Nothing is
                    # fetched or recorded: offer to hand it to the shortcut.
                    page = render(
                        "sync_landing.html",
                        phone=link["name"],
                        person=link["person_name"],
                        shortcut=SHORTCUT_NAME,
                        get=SHORTCUT_LINK,
                        connect=connect_link(address),
                    )
                    return 200, Page(page)
                return 200, self._listing(conn, link, address)
            if len(parts) == 5 and parts[2] == "ack" and parts[3].isdigit() and parts[4] in SAMPLES:
                if db.mark_delivered(conn, link, int(parts[3]), parts[4]):
                    db.touch_link(conn, link["id"])
                    return 200, {"ok": True}
            return 404, {"error": "not found"}
        finally:
            conn.close()

    def _listing(self, conn, link, base: str) -> dict:
        tz = present.zone(self.status.time_zone)
        samples, more = pending(conn, link, tz)
        db.touch_link(conn, link["id"])
        answer: dict = {"person": link["person_name"], "phone": link["name"]}
        for name in SAMPLES:
            answer[name] = []
        for measurement_id, sample in samples:
            entry = {key: value for key, value in sample.items() if key != "sample"}
            entry["ack"] = f"{base}/ack/{measurement_id}/{sample['sample']}"
            answer[sample["sample"]].append(entry)
        answer["count"] = len(samples)
        answer["more"] = more
        return answer


class _Handler(BaseHTTPRequestHandler):
    app: SyncApp
    server_version = "HealthInboxSync"
    sys_version = ""
    timeout = 30

    def _serve(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0) if (self.headers.get("Content-Length") or "0").isdigit() else 0
        if length > 65536:
            self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return
        if length:
            self.rfile.read(length)  # nothing in a body is used
        # A browser asks for a page and names itself as one. The shortcut
        # does neither, and must never be given the page by mistake.
        browser = "text/html" in (self.headers.get("Accept") or "") and (
            self.headers.get("User-Agent") or ""
        ).startswith("Mozilla/")
        # Behind a reverse proxy, the address the phone used is in the
        # forwarded headers. They only shape links sent back to this caller.
        forwarded = (self.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
        host = forwarded if _HOST.match(forwarded) else (self.headers.get("Host") or "")
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        try:
            status, answer = self.app.handle(method, self.path, host, browser, "https" if proto == "https" else "http")
        except Exception:  # noqa: BLE001
            _LOG.exception("Error while handling a sync request")
            status, answer = 500, {"error": "server error"}
        self.send_response(status)
        if isinstance(answer, Page):
            body = answer.encode("utf-8")
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header(
                "Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
            )
            self.send_header("Referrer-Policy", "no-referrer")
        else:
            body = json.dumps(answer, ensure_ascii=False).encode("utf-8")
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        self._serve("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._serve("POST")

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        # Never the path: it carries the phone's token.
        _LOG.debug("Sync request from %s", self.client_address[0])


def make_sync_server(app: SyncApp) -> ThreadingHTTPServer:
    handler = type("SyncHandler", (_Handler,), {"app": app})
    server = ThreadingHTTPServer((app.config.sync_host, app.config.sync_port), handler)
    server.daemon_threads = True
    return server
