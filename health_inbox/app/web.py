"""Web UI: routes and page assembly.

Every page lives at the top level of the app (`./`, `people`, `settings`,
...), and every link, form action and redirect is relative, so the same
pages work at `http://localhost:8099/` and behind the ingress path prefix.
"""

from __future__ import annotations

import csv
import io
import ipaddress
import json
import math
import logging
import mimetypes
import os
import re
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Mapping
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from . import db, present, qr, sources
from .config import Config
from .ha import HaError, clear_statistics, rest_post
from .ingest import Status
from .render import Safe, esc, join, options, render
from .sync import ADDRESS_SETTING, SHORTCUT_LINK, SHORTCUT_NAME, connect_link, parse_address

_LOG = logging.getLogger(__name__)

PAGE_SIZE = 200
# How long "Refresh list" waits for Home Assistant before giving up.
REFRESH_WAIT_SECONDS = 3.0
# How long the pairing code of a new phone link can be shown.
PAIRING_SECONDS = 15 * 60
_HOSTNAME = re.compile(r"^[A-Za-z0-9.\-]{1,253}$")
# Names that only resolve on a home network.
_LOCAL_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".localdomain", ".fritz.box")
_SUPERVISOR_NETWORK = ipaddress.ip_network("172.30.32.0/23")
# How the pairing page explains the address it put in the code.
_ADDRESS_SOURCES = {
    "browser": "the address this page was opened through",
    "internal": "the internal address set in Home Assistant, since this page was not opened from the home network",
    "default": "the usual name of Home Assistant on a home network. Change it if that is not right here",
    "saved": "the address saved for phones",
}
MAX_FORM_BYTES = 1024 * 1024
_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
_NAV = (
    ("./", "Measurements"),
    ("people", "People"),
    ("phones", "Phones"),
    ("devices", "Devices"),
    ("settings", "Settings"),
)


@dataclass
class Request:
    method: str
    path: str  # no leading slash, no query string
    query: dict[str, list[str]] = field(default_factory=dict)
    form: dict[str, list[str]] = field(default_factory=dict)
    headers: Mapping[str, str] = field(default_factory=dict)

    def q(self, name: str, default: str = "") -> str:
        return (self.query.get(name) or [default])[0].strip()

    def f(self, name: str, default: str = "") -> str:
        return (self.form.get(name) or [default])[0].strip()


@dataclass
class Response:
    body: bytes = b""
    status: int = 200
    content_type: str = "text/html; charset=utf-8"
    headers: list[tuple[str, str]] = field(default_factory=list)


class _NotFound(Exception):
    pass


def _int(text: str) -> int | None:
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class ViewFilters:
    """Filters of the measurements table as they appear in the query string."""

    person: str = "unassigned"
    kind: str = ""
    date_from: str = ""
    date_to: str = ""

    @classmethod
    def from_query(cls, query: Mapping[str, list[str]]) -> "ViewFilters":
        def first(name: str) -> str:
            return (query.get(name) or [""])[0].strip()

        person = first("person") or "unassigned"
        if person not in ("unassigned", "all") and _int(person) is None:
            person = "unassigned"
        date_from = first("from") if present.parse_date(first("from")) else ""
        date_to = first("to") if present.parse_date(first("to")) else ""
        return cls(person, first("kind"), date_from, date_to)

    def query_string(self, **extra) -> str:
        pairs = [("person", self.person)]
        if self.kind:
            pairs.append(("kind", self.kind))
        if self.date_from:
            pairs.append(("from", self.date_from))
        if self.date_to:
            pairs.append(("to", self.date_to))
        pairs += [(key, str(value)) for key, value in extra.items() if value not in (None, "")]
        return urlencode(pairs)

    def to_db(self, tz) -> db.Filters:
        since, until = present.day_bounds(
            present.parse_date(self.date_from), present.parse_date(self.date_to), tz
        )
        return db.Filters(person=self.person, kind=self.kind, since=since, until=until)


class WebApp:
    """Request handling, independent of the HTTP server around it."""

    def __init__(self, config: Config, status: Status) -> None:
        self.config = config
        self.status = status
        # Tokens of phone links created a moment ago, by one-time key. A
        # token is never stored; this is how the pairing page can show it.
        self._pairings: dict[str, tuple[int, str, float]] = {}
        self._pairings_lock = threading.Lock()

    # --- plumbing ---------------------------------------------------------

    def handle(self, request: Request) -> Response:
        if request.path.startswith("static/"):
            return self._static(request.path[len("static/") :])
        routes = {
            ("GET", ""): self._measurements,
            ("GET", "measurement"): self._measurement,
            ("POST", "assign"): self._assign,
            ("POST", "delete"): self._delete,
            ("GET", "people"): self._people,
            ("POST", "people"): self._people_action,
            ("GET", "phones"): self._phones,
            ("POST", "phones"): self._phones_action,
            ("GET", "pair"): self._pair,
            ("POST", "pair"): self._pair_action,
            ("GET", "devices"): self._devices,
            ("POST", "devices"): self._devices_action,
            ("GET", "device"): self._device,
            ("POST", "device"): self._device_save,
            ("GET", "settings"): self._settings,
            ("GET", "purge"): self._purge_confirm,
            ("POST", "purge"): self._purge,
            ("GET", "export.csv"): self._export_csv,
            ("GET", "health.db"): self._export_db,
        }
        handler = routes.get((request.method, request.path))
        if handler is None:
            known = {path for _, path in routes}
            if request.path in known:
                return self._error(HTTPStatus.METHOD_NOT_ALLOWED, "Method not allowed")
            return self._error(HTTPStatus.NOT_FOUND, "Page not found")
        if request.method == "POST" and request.headers.get("sec-fetch-site") == "cross-site":
            return self._error(HTTPStatus.FORBIDDEN, "Cross-site requests are not accepted")
        conn = db.connect(self.config.db_path)
        try:
            return handler(request, conn)
        except _NotFound:
            return self._error(HTTPStatus.NOT_FOUND, "Not found")
        finally:
            conn.close()

    def _tz(self):
        return present.zone(self.status.time_zone)

    def _page(self, title: str, content: Safe, request: Request, *, current: str, status: int = 200) -> Response:
        nav = join(
            Safe(
                f'<a href="{esc(href)}"' + (' aria-current="page"' if href == current else "") + f">{esc(label)}</a>"
            )
            for href, label in _NAV
        )
        flash = Safe("")
        if request.q("err"):
            flash = Safe(f'<p class="flash error" role="alert">{esc(request.q("err"))}</p>')
        elif request.q("msg"):
            flash = Safe(f'<p class="flash ok" role="status">{esc(request.q("msg"))}</p>')
        html = render("base.html", title=title, nav=nav, flash=flash, content=content)
        return Response(html.encode("utf-8"), status=status)

    def _error(self, status: HTTPStatus, message: str) -> Response:
        content = Safe(f'<h1>{esc(message)}</h1><p><a href="./">Back to measurements</a></p>')
        html = render("base.html", title=message, nav="", flash="", content=content)
        return Response(html.encode("utf-8"), status=int(status))

    @staticmethod
    def _redirect(target: str, *, msg: str = "", err: str = "") -> Response:
        """Redirect after a POST. `target` is relative, e.g. "people" or "./?a=b"."""
        extra = urlencode([(k, v) for k, v in (("msg", msg), ("err", err)) if v])
        if extra:
            target += ("&" if "?" in target else "?") + extra
        return Response(status=int(HTTPStatus.SEE_OTHER), headers=[("Location", target)])

    @staticmethod
    def _back(raw: str) -> str:
        """Sanitise a "back" value: only the filter query string survives."""
        query = parse_qs(raw, keep_blank_values=False)
        page = _int((query.get("page") or [""])[0])
        return ViewFilters.from_query(query).query_string(page=page if page and page > 1 else None)

    def _static(self, name: str) -> Response:
        if not name or "/" in name or "\\" in name or name.startswith("."):
            return self._error(HTTPStatus.NOT_FOUND, "Not found")
        try:
            with open(os.path.join(_STATIC_DIR, name), "rb") as fh:
                body = fh.read()
        except OSError:
            return self._error(HTTPStatus.NOT_FOUND, "Not found")
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        return Response(body, content_type=ctype, headers=[("Cache-Control", "max-age=300")])

    # --- measurements -----------------------------------------------------

    def _person_choices(self, conn, *, archived: bool) -> list[tuple[str, str]]:
        return [
            (str(p["id"]), p["name"] + (" (archived)" if p["archived"] else ""))
            for p in db.list_people(conn, include_archived=archived)
        ]

    def _assign_select(self, active: list[tuple[str, str]], measurement: db.Measurement) -> Safe:
        """Options for the per-row person select of one measurement."""
        current = "" if measurement.person_id is None else str(measurement.person_id)
        choices = [("", "Unassigned"), *active]
        head = Safe("")
        if current and current not in {value for value, _ in active}:
            # Assigned to an archived person: show it, but it cannot be picked.
            head = Safe(
                f'<option value="" selected disabled>{esc(measurement.person_name)} (archived)</option>'
            )
            current = None
        return Safe(head + options(choices, current))

    def _measurements(self, request: Request, conn) -> Response:
        filters = ViewFilters.from_query(request.query)
        page = max(1, _int(request.q("page")) or 1)
        tz = self._tz()
        db_filters = filters.to_db(tz)
        total = db.count_measurements(conn, db_filters)
        pages = max(1, -(-total // PAGE_SIZE))
        page = min(page, pages)
        offset = (page - 1) * PAGE_SIZE
        measurements = db.list_measurements(conn, db_filters, limit=PAGE_SIZE, offset=offset)

        back = filters.query_string(page=page if page > 1 else None)
        active = self._person_choices(conn, archived=False)
        rows = join(
            render(
                "measurement_row.html",
                id=m.id,
                back=back,
                back_q=quote(back, safe=""),
                measured_at=present.local_time(m.measured_at, tz),
                kind=present.kind_label(m.kind),
                device=m.device_name,
                summary=present.summary(m),
                person_options=self._assign_select(active, m),
            )
            for m in measurements
        )
        if not measurements:
            rows = Safe('<tr><td colspan="6" class="empty">No measurements match these filters.</td></tr>')

        kinds = sorted(set(db.list_kinds(conn)) | set(present.KIND_LABELS))
        if total:
            count_text = f"Showing {offset + 1}–{offset + len(measurements)} of {total}"
        else:
            count_text = "Nothing to show"
        pager = Safe("")
        if pages > 1:
            links = []
            if page > 1:
                newer = filters.query_string(page=page - 1 if page > 2 else None)
                links.append(Safe(f'<a href="./?{esc(newer)}">← Newer</a>'))
            links.append(Safe(f"<span>Page {page} of {pages}</span>"))
            if page < pages:
                links.append(Safe(f'<a href="./?{esc(filters.query_string(page=page + 1))}">Older →</a>'))
            pager = Safe(f'<nav class="pager" aria-label="Pages">{join(links)}</nav>')

        content = render(
            "measurements.html",
            person_options=options(
                [("unassigned", "Unassigned"), ("all", "Everyone"), *self._person_choices(conn, archived=True)],
                filters.person,
            ),
            kind_options=options([("", "All kinds"), *((k, present.kind_label(k)) for k in kinds)], filters.kind),
            date_from=filters.date_from,
            date_to=filters.date_to,
            back=back,
            assign_options=Safe(
                '<option value="" selected disabled>Choose…</option>'
                + options([*active, ("none", "Unassigned")])
            ),
            count_text=count_text,
            rows=rows,
            pager=pager,
            export_query=filters.query_string(),
        )
        return self._page("Measurements", content, request, current="./")

    def _measurement(self, request: Request, conn) -> Response:
        measurement = db.get_measurement(conn, _int(request.q("id")) or 0)
        if measurement is None:
            raise _NotFound
        tz = self._tz()
        back = self._back(request.q("back"))
        value_rows = join(
            Safe(
                f"<tr><th scope=\"row\">{esc(present.metric_label(metric))}</th>"
                f"<td>{esc(present.value_text(measurement.values[metric]))}</td></tr>"
            )
            for metric in present.sort_metrics(measurement.values)
        )
        derived = present.derived(measurement)
        derived_block = Safe("")
        if derived:
            derived_rows = join(
                Safe(f'<tr><th scope="row">{esc(label)}</th><td>{esc(text)}</td></tr>')
                for label, text in derived
            )
            derived_block = Safe(
                "<h2>Derived figures</h2>"
                '<p class="hint">Derived: computed from the stored values each time this page is shown. Not stored.</p>'
                f'<table class="facts">{derived_rows}</table>'
            )
        self_q = f"id={measurement.id}&back={quote(back, safe='')}"
        if request.q("confirm") == "delete":
            delete_block = render(
                "delete_confirm.html", id=measurement.id, back=back, cancel_q=self_q
            )
        else:
            delete_block = Safe(
                f'<p><a class="danger-link" href="measurement?{esc(self_q)}&amp;confirm=delete">Delete this measurement…</a></p>'
            )
        content = render(
            "measurement.html",
            back=back,
            heading=f"{present.kind_label(measurement.kind)} · {present.local_time(measurement.measured_at, tz)}",
            summary=present.summary(measurement),
            measured_at=present.local_time_seconds(measurement.measured_at, tz),
            time_zone=str(tz),
            device=measurement.device_name,
            ingested_at=present.local_time_seconds(measurement.ingested_at, tz),
            assigned_at=present.local_time_seconds(measurement.assigned_at, tz) if measurement.assigned_at else "—",
            sent_to=", ".join(
                f"{row['phone']} ({present.local_time(row['delivered_at'], tz)})"
                for row in db.deliveries(conn, [measurement.id]).get(measurement.id, [])
            )
            or "—",
            id=measurement.id,
            person_options=self._assign_select(self._person_choices(conn, archived=False), measurement),
            value_rows=value_rows,
            derived_block=derived_block,
            delete_block=delete_block,
        )
        return self._page("Measurement", content, request, current="")

    def _assign(self, request: Request, conn) -> Response:
        # Assigning from the detail page returns there, otherwise to the table.
        back = self._back(request.f("back"))
        detail_id = _int(request.f("detail"))
        if detail_id is not None:
            target = f"measurement?id={detail_id}&back={quote(back, safe='')}"
        else:
            target = "./?" + back
        ids = [i for i in (_int(raw) for raw in request.form.get("ids", [])) if i is not None]
        if "person_id" not in request.form:
            return self._redirect(target, err="Choose a person first.")
        choice = request.f("person_id")
        person_id = None if choice in ("", "none") else _int(choice)
        if choice not in ("", "none") and person_id is None:
            return self._redirect(target, err="Choose a person first.")
        if not ids:
            return self._redirect(target, err="Select at least one measurement first.")
        # A phone cannot be told to take a measurement back. Say so when one
        # that was already sent moves away from the person it was sent for.
        moved = [m for m in (db.get_measurement(conn, i) for i in ids) if m and m.person_id not in (None, person_id)]
        stranded = self._sent_note(conn, [m.id for m in moved])
        try:
            changed = db.assign(conn, ids, person_id)
        except db.DbError as err:
            return self._redirect(target, err=str(err))
        noun = "measurement" if changed == 1 else "measurements"
        if person_id is None:
            return self._redirect(target, msg=f"Unassigned {changed} {noun}.{stranded}")
        name = db.get_person(conn, person_id)["name"]
        return self._redirect(target, msg=f"Assigned {changed} {noun} to {name}.{stranded}")

    def _delete(self, request: Request, conn) -> Response:
        target = "./?" + self._back(request.f("back"))
        measurement_id = _int(request.f("id")) or 0
        stranded = self._sent_note(conn, [measurement_id])
        if db.delete_measurement(conn, measurement_id):
            return self._redirect(target, msg=f"Measurement deleted.{stranded}")
        return self._redirect(target, err="That measurement no longer exists.")

    @staticmethod
    def _sent_note(conn, measurement_ids: list[int]) -> str:
        """A sentence about measurements a phone already stored, or nothing."""
        sent = db.deliveries(conn, measurement_ids)
        if not sent:
            return ""
        phones = sorted({row["phone"] for rows in sent.values() for row in rows})
        if len(measurement_ids) == 1:
            subject = "It was"
        else:
            subject = f"{len(sent)} of them " + ("was" if len(sent) == 1 else "were")
        return (
            f" {subject} already sent to {', '.join(phones)}. A phone cannot take a measurement back: "
            "remove it there by hand, in the Health app."
        )

    # --- people -----------------------------------------------------------

    def _people(self, request: Request, conn) -> Response:
        people = db.list_people(conn)
        phones = db.count_links(conn)
        rows = join(
            render(
                "person_row.html",
                id=p["id"],
                name=p["name"],
                measurements=p["measurements"],
                view_q=urlencode({"person": p["id"]}),
                state="Archived" if p["archived"] else "Active",
                row_class="archived" if p["archived"] else "",
                archive_action="unarchive" if p["archived"] else "archive",
                archive_label="Restore" if p["archived"] else "Archive",
                phones_q=urlencode({"person": p["id"]}),
                phones=phones.get(p["id"], 0),
                delete_button=Safe(
                    '<button type="submit" name="action" value="delete" class="danger">Delete</button>'
                    if p["measurements"] == 0
                    else ""
                ),
            )
            for p in people
        )
        if not people:
            rows = Safe('<tr><td colspan="5" class="empty">No people yet. Add the first one above.</td></tr>')
        return self._page("People", render("people.html", rows=rows), request, current="people")

    def _people_action(self, request: Request, conn) -> Response:
        action = request.f("action")
        person_id = _int(request.f("id")) or 0
        try:
            if action == "create":
                db.create_person(conn, request.f("name"))
                message = f"Added {' '.join(request.f('name').split())}."
            elif action == "rename":
                db.rename_person(conn, person_id, request.f("name"))
                message = "Name changed."
            elif action in ("archive", "unarchive"):
                db.set_person_archived(conn, person_id, action == "archive")
                message = "Person archived." if action == "archive" else "Person restored."
            elif action == "delete":
                db.delete_person(conn, person_id)
                message = "Person deleted."
            else:
                return self._redirect("people", err="Unknown action.")
        except db.DbError as err:
            return self._redirect("people", err=str(err))
        return self._redirect("people", msg=message)

    # --- phones -----------------------------------------------------------

    def _phone_rows(self, links, *, everyone: bool) -> Safe:
        tz = self._tz()
        rows = join(
            render(
                "phone_row.html",
                id=link["id"],
                person=link["person_id"],
                person_cell=Safe(f"<td>{esc(link['person_name'])}</td>") if everyone else "",
                origin="all" if everyone else "",
                name=link["name"],
                created=present.local_time(link["created_at"], tz),
                last_seen=present.local_time(link["last_seen_at"], tz) if link["last_seen_at"] else "Never",
                sent=link["measurements_sent"],
                scope="Everything" if not link["since"] else f"From {present.local_time(link['since'], tz)}",
            )
            for link in links
        )
        if not links:
            rows = Safe(f'<tr><td colspan="{7 if everyone else 6}" class="empty">No phone is connected yet.</td></tr>')
        return rows

    def _sync_off(self) -> Safe:
        if self.config.sync_port:
            return Safe("")
        return Safe('<p class="flash error">Phone sync is turned off (SYNC_PORT is 0), so a connected phone cannot fetch anything.</p>')

    def _phones(self, request: Request, conn) -> Response:
        if not request.q("person"):
            return self._all_phones(request, conn)
        person = db.get_person(conn, _int(request.q("person")) or 0)
        if person is None:
            raise _NotFound
        content = render(
            "phones.html",
            person_name=person["name"],
            person=person["id"],
            rows=self._phone_rows(db.list_links(conn, person["id"]), everyone=False),
            default_name=f"{person['name']}'s iPhone",
            off=self._sync_off(),
        )
        return self._page(f"Phones of {person['name']}", content, request, current="phones")

    def _all_phones(self, request: Request, conn) -> Response:
        """The Phones tab: every connected phone, and the way to connect one."""
        people = [(str(p["id"]), p["name"]) for p in db.list_people(conn, include_archived=False)]
        if people:
            connect = render("phone_connect.html", people=options(people))
        else:
            connect = Safe('<p>Add a person on the <a href="people">People</a> page first. A phone is connected to a person.</p>')
        content = render(
            "phones_all.html",
            rows=self._phone_rows(db.list_links(conn), everyone=True),
            connect=connect,
            off=self._sync_off(),
        )
        return self._page("Phones", content, request, current="phones")

    def _phones_action(self, request: Request, conn) -> Response:
        person_id = _int(request.f("person")) or 0
        target = "phones" if request.f("from") == "all" else "phones?" + urlencode({"person": person_id})
        action = request.f("action")
        if action == "create":
            name = request.f("name")
            if not name and request.f("from") == "all":
                # The Phones tab cannot suggest a name before a person is chosen.
                person = db.get_person(conn, person_id)
                name = f"{person['name']}'s iPhone" if person else ""
            try:
                link_id, token = db.create_link(conn, person_id, name, include_history=request.f("history") == "yes")
            except db.DbError as err:
                return self._redirect(target, err=str(err))
            key = secrets.token_urlsafe(16)
            with self._pairings_lock:
                now = time.monotonic()
                self._pairings = {k: v for k, v in self._pairings.items() if v[2] > now}
                self._pairings[key] = (link_id, token, now + PAIRING_SECONDS)
            return self._redirect("pair?" + urlencode({"link": link_id, "key": key}))
        if action == "delete":
            link = db.get_link(conn, _int(request.f("id")) or 0)
            if link is None or not db.delete_link(conn, link["id"]):
                return self._redirect(target, err="That phone is no longer connected.")
            return self._redirect(
                target,
                msg=f"Disconnected {link['name']}. It can no longer fetch measurements. "
                "What it already stored stays on the phone.",
            )
        return self._redirect(target, err="Unknown action.")

    @staticmethod
    def _on_home_network(host: str) -> bool:
        """Whether a host name looks like an address on the home network.

        The sync port is published there and nowhere else, so an address
        that leads in from the internet is of no use to a phone.
        """
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            name = host.lower().rstrip(".")
            return "." not in name or name.endswith(_LOCAL_SUFFIXES)
        # The Supervisor's internal network is how Home Assistant reaches
        # the app, never how a phone does.
        return not address.is_global and address not in _SUPERVISOR_NETWORK

    def _sync_address(self, request: Request, conn) -> tuple[str, str, str]:
        """The address a phone should use: (address, where it came from, seen).

        An address the owner saved wins: only they know of a reverse proxy
        in front of the sync port, and that is the way to an https address.

        Without one, the host is the one the browser itself uses to reach
        Home Assistant, which is known to work on this network, with plain
        HTTP on the sync port. The server reads it from the request headers,
        and the page's script reports it from `window.location` (the
        `browser` parameter) in case a proxy on the way hid it. `seen` is
        what the headers said, for that script to compare. If the browser
        came in by a name from the internet, Home Assistant's internal URL
        is used.
        """
        seen = (
            urlsplit("//" + (request.headers.get("x-forwarded-host") or "")).hostname
            or urlsplit("//" + (request.headers.get("host") or "")).hostname
            or ""
        )
        saved = db.get_setting(conn, ADDRESS_SETTING)
        if saved:
            return saved, "saved", seen
        candidates = [
            ("browser", request.q("browser")),
            ("browser", seen),
            ("internal", urlsplit(self.status.snapshot().get("internal_url") or "").hostname or ""),
        ]
        source, host = next(
            (c for c in candidates if _HOSTNAME.match(c[1]) and self._on_home_network(c[1])),
            ("default", "homeassistant.local"),
        )
        return f"http://{host}:{self.config.sync_port or 8098}", source, seen

    def _pair_action(self, request: Request, conn) -> Response:
        """Save, or clear, the address that pairing codes carry."""
        target = "pair?" + urlencode({"link": _int(request.f("link")) or 0, "key": request.f("key")})
        typed = request.f("address")
        if not typed:
            db.set_setting(conn, ADDRESS_SETTING, None)
            return self._redirect(target, msg="The address is chosen automatically again.")
        address = parse_address(typed, self.config.sync_port or 8098)
        if address is None:
            return self._redirect(
                target, err="That is not an address. Enter for example https://health.example.com or 192.168.1.20."
            )
        db.set_setting(conn, ADDRESS_SETTING, address)
        return self._redirect(target, msg=f"Saved. This code and the codes of phones connected later use {address}.")

    def _pair(self, request: Request, conn) -> Response:
        link = db.get_link(conn, _int(request.q("link")) or 0)
        if link is None:
            raise _NotFound
        back = "phones?" + urlencode({"person": link["person_id"]})
        with self._pairings_lock:
            entry = self._pairings.get(request.q("key"))
        if entry is None or entry[0] != link["id"] or entry[2] <= time.monotonic():
            content = render("pair_expired.html", phone=link["name"], back=back)
            return self._page("Connect a phone", content, request, current="phones")
        address, source, seen = self._sync_address(request, conn)
        sync_url = f"{address}/s/{entry[1]}"
        minutes = max(1, math.ceil((entry[2] - time.monotonic()) / 60))
        # The code holds the address itself: the shortcut scans it and keeps
        # it. The button is for a phone that shows this page and so cannot
        # scan it; it runs the shortcut with the address as its input.
        deep_link = connect_link(sync_url)
        content = render(
            "pair.html",
            phone=link["name"],
            person_name=link["person_name"],
            code=Safe(qr.svg(sync_url, title="Pairing code")),
            deep_link=deep_link,
            address=address,
            address_source=_ADDRESS_SOURCES[source],
            saved=address if source == "saved" else "",
            # For the page's script: what the server took the browser's
            # address to be, and whether the address was already settled.
            seen=seen,
            settled="yes" if source == "saved" or request.q("browser") else "no",
            link=link["id"],
            key=request.q("key"),
            back=back,
            shortcut=SHORTCUT_NAME,
            shortcut_link=SHORTCUT_LINK,
            validity=f"{minutes} minute" + ("" if minutes == 1 else "s"),
        )
        return self._page("Connect a phone", content, request, current="phones")

    # --- devices ----------------------------------------------------------

    def _watched_entities(self, conn) -> list[str]:
        """Entities that hold health values for the watched devices."""
        entities: set[str] = set()
        for row in db.list_devices(conn, watched=True):
            config = json.loads(row["config"])
            entities.update((config.get("metrics") or {}).values())
            entities.update(config.get("related") or [])
        return sorted(entities)

    def _device_block(self, row, tz, *, note: str = "", watched: bool = True) -> Safe:
        config = json.loads(row["config"])
        metrics = config.get("metrics") or {}
        mapping_rows = join(
            Safe(
                f'<tr><th scope="row">{esc(present.metric_label(metric))}</th>'
                f"<td><code>{esc(metrics[metric])}</code></td></tr>"
            )
            for metric in present.sort_metrics(metrics)
        )
        other = [
            *(f"{entity}: {reason}" for entity, reason in sorted((config.get("ignored") or {}).items())),
            *(f"{entity}: not mapped" for entity in config.get("unmapped") or []),
        ]
        last = row["last_ingested_at"]
        return render(
            "device_block.html",
            name=row["name"],
            kind=present.device_kind_label(row["kind"]),
            ha_device_id=row["ha_device_id"] or "",
            last_ingested=present.local_time(last, tz) if last else "Never",
            measurements=row["measurements"],
            note=Safe(f'<p class="flash error">{esc(note)}</p>') if note else "",
            mapping=Safe(f'<table class="facts">{mapping_rows}</table>') if mapping_rows else "",
            other=Safe(
                "<details><summary>Entities not ingested</summary><ul>"
                + join(Safe(f"<li><code>{esc(line)}</code></li>") for line in other)
                + "</ul></details>"
            )
            if other
            else "",
            action="unwatch" if watched else "watch",
            action_label="Stop watching" if watched else "Watch again",
            entities_q=urlencode({"id": row["ha_device_id"] or ""}),
        )

    def _devices(self, request: Request, conn) -> Response:
        status = self.status.snapshot()
        tz = self._tz()
        query = request.q("q")
        rows = db.list_devices(conn)
        watched_ids = {row["ha_device_id"] for row in rows if row["watched"]}

        watched_blocks = [
            self._device_block(row, tz, note=status["device_notes"].get(row["ha_device_id"], ""))
            for row in rows
            if row["watched"]
        ]
        if not watched_blocks:
            watched_blocks = [Safe('<p class="empty">No devices are watched yet. Choose them from the list below.</p>')]
        earlier = [self._device_block(row, tz, watched=False) for row in rows if not row["watched"]]
        earlier_block = Safe("")
        if earlier:
            earlier_block = Safe(
                "<h2>No longer watched</h2>"
                '<p class="hint">Their measurements are kept.</p>' + join(earlier)
            )

        candidates = status["candidates"]
        if candidates is None:
            found = Safe(
                '<p class="empty">The list appears once the app has connected to Home Assistant. '
                'The connection status is on the <a href="settings">Settings</a> page.</p>'
            )
        else:
            needle = query.lower()
            shown = [
                c
                for c in candidates
                if not needle or needle in f"{c['name']} {c['manufacturer']} {c['model']}".lower()
            ]
            order = {kind: index for index, kind in enumerate(sources.KINDS)}
            supported = sorted(
                (c for c in shown if c["kind"]), key=lambda c: (order.get(c["kind"], 99), c["name"].lower())
            )
            unsupported = sorted((c for c in shown if not c["kind"]), key=lambda c: c["name"].lower())

            def row(candidate: dict) -> Safe:
                detail = " ".join(part for part in (candidate["manufacturer"], candidate["model"]) if part)
                if candidate["via"]:
                    detail = f"{detail} · part of {candidate['via']}".strip(" ·")
                if not candidate["kind"]:
                    kind = Safe(f'Unsupported <span class="hint">({esc(candidate["reason"])})</span>')
                    action = Safe("")
                elif candidate["id"] in watched_ids:
                    kind = present.device_kind_label(candidate["kind"])
                    action = Safe('<span class="state ok">Watched</span>')
                else:
                    kind = present.device_kind_label(candidate["kind"])
                    action = render("candidate_action.html", id=candidate["id"], q=query)
                return render(
                    "candidate_row.html",
                    name=candidate["name"],
                    detail=detail,
                    kind=kind,
                    action=action,
                    entities_q=urlencode({"id": candidate["id"]}),
                )

            parts = []
            if supported:
                parts.append(render("candidate_table.html", rows=join(row(c) for c in supported)))
            else:
                parts.append(
                    Safe(
                        '<p class="empty">No supported device found'
                        + (" for this filter" if needle else "")
                        + ". The app supports blood pressure monitors and scales.</p>"
                    )
                )
            if unsupported:
                noun = "device" if len(unsupported) == 1 else "devices"
                parts.append(
                    Safe(
                        # Open when filtering, so a searched-for device is shown
                        # with the reason it is not supported.
                        f'<details{" open" if needle else ""}><summary>{len(unsupported)} {noun} '
                        "the app does not support</summary>"
                        + render("candidate_table.html", rows=join(row(c) for c in unsupported))
                        + "</details>"
                    )
                )
            found = join(parts)

        content = render(
            "devices.html",
            watched=join(watched_blocks),
            earlier=earlier_block,
            as_of=(
                f"As of {present.local_time(status['candidates_at'], tz)}."
                if status["candidates_at"]
                else ""
            ),
            q=query,
            found=found,
        )
        return self._page("Devices", content, request, current="devices")

    def _devices_action(self, request: Request, conn) -> Response:
        action = request.f("action")
        ha_device_id = request.f("id")
        target = "devices" + (f"?{urlencode({'q': request.f('q')})}" if request.f("q") else "")
        if action == "refresh":
            if self._resync_and_wait():
                return self._redirect(target, msg="Device list refreshed.")
            return self._redirect(target, err="Home Assistant has not answered yet. The list updates when it does.")
        if action == "watch":
            candidate = self.status.candidate(ha_device_id)
            if candidate is None:
                return self._redirect(target, err="That device is not in Home Assistant's list. Refresh the list and try again.")
            if not candidate["kind"]:
                return self._redirect(target, err=f"{candidate['name']} is not supported: {candidate['reason']}.")
            db.watch_device(
                conn,
                kind=candidate["kind"],
                name=candidate["name"],
                ha_device_id=ha_device_id,
                config=candidate["config"],
            )
            self.status.request_resync()
            return self._redirect(target, msg=f"Now watching {candidate['name']}.")
        if action == "unwatch":
            row = next((r for r in db.list_devices(conn, watched=True) if r["ha_device_id"] == ha_device_id), None)
            if row is None or not db.unwatch_device(conn, ha_device_id):
                return self._redirect(target, err="That device is not being watched.")
            self.status.request_resync()
            kept = " Its measurements are kept." if row["measurements"] else ""
            return self._redirect(target, msg=f"Stopped watching {row['name']}.{kept}")
        return self._redirect(target, err="Unknown action.")

    def _resync_and_wait(self) -> bool:
        """Ask ingestion for a fresh device list and wait briefly for it.

        Returns False when Home Assistant has not answered in time. The
        answer normally arrives within a second; the browser is not made to
        wait for a Home Assistant that is not there.
        """
        before = self.status.snapshot()["candidates_seq"]
        self.status.request_resync()
        deadline = time.monotonic() + REFRESH_WAIT_SECONDS
        while time.monotonic() < deadline:
            if self.status.snapshot()["candidates_seq"] != before:
                return True
            time.sleep(0.1)
        return False

    # --- one device's entities --------------------------------------------

    @staticmethod
    def _metric_choices(chosen: str) -> Safe:
        """Options of an entity's "Use as" menu, grouped by kind of device."""
        head = options([("", "Automatic"), ("ignore", "Do not use")], chosen)
        groups = join(
            Safe(
                f'<optgroup label="{esc(present.device_kind_label(kind))}">'
                + options([(metric, present.metric_label(metric)) for metric in metrics], chosen)
                + "</optgroup>"
            )
            for kind, metrics in sources.KIND_METRICS.items()
        )
        return Safe(head + groups)

    def _device(self, request: Request, conn) -> Response:
        candidate = self.status.candidate(request.q("id"))
        if candidate is None:
            return self._redirect("devices", err="That device is not in Home Assistant's list. Refresh the list and try again.")
        tz = self._tz()
        if candidate["kind"]:
            verdict = Safe(f"Read as: <strong>{esc(present.device_kind_label(candidate['kind']))}</strong>")
        else:
            verdict = Safe(f"<strong>Unsupported</strong> ({esc(candidate['reason'])})")

        def used(entity: dict) -> str:
            if entity["used"]:
                return present.metric_label(entity["used"])
            return f"Not used ({entity['note']})" if entity["note"] else "Not used"

        def label(entity: dict) -> Safe:
            code = Safe(f"<code>{esc(entity['entity_id'])}</code>")
            if entity["name"] and entity["name"] != entity["entity_id"]:
                return Safe(f"{esc(entity['name'])}<br>{code}")
            return code

        # Sensors in use first, in the order of their metrics, then the rest.
        order = {metric: index for index, metric in enumerate(present.METRIC_ORDER)}
        entities = sorted(
            candidate["entities"],
            key=lambda e: (0, order.get(e["used"], 99)) if e["used"] else (1, 0),
        )
        rows = join(
            render(
                "entity_row.html",
                label=label(entity),
                entity_id=entity["entity_id"],
                reading=entity["reading"] or "—",
                used=used(entity),
                choices=self._metric_choices(entity["chosen"]),
            )
            for entity in entities
        )
        if not candidate["entities"]:
            rows = Safe('<tr><td colspan="4" class="empty">This device has no sensors.</td></tr>')
        detail = " ".join(part for part in (candidate["manufacturer"], candidate["model"]) if part)
        content = render(
            "device.html",
            name=candidate["name"],
            detail=detail,
            verdict=verdict,
            as_of=present.local_time(self.status.snapshot()["candidates_at"], tz),
            id=candidate["id"],
            rows=rows,
        )
        return self._page(candidate["name"], content, request, current="")

    def _device_save(self, request: Request, conn) -> Response:
        ha_device_id = request.f("id")
        candidate = self.status.candidate(ha_device_id)
        if candidate is None:
            return self._redirect("devices", err="That device is not in Home Assistant's list. Refresh the list and try again.")
        target = "device?" + urlencode({"id": ha_device_id})
        allowed = {metric for metrics in sources.KIND_METRICS.values() for metric in metrics} | {"ignore"}
        choices: dict[str, str] = {}
        # Only this device's own entities can be set, whatever the form says.
        for entity in candidate["entities"]:
            choice = request.f("use:" + entity["entity_id"])
            if choice in allowed:
                choices[entity["entity_id"]] = choice
        taken: dict[str, str] = {}
        for entity_id, metric in choices.items():
            if metric != "ignore" and metric in taken:
                return self._redirect(
                    target,
                    err=f"Two entities are set to {present.metric_label(metric)}. Choose one of them.",
                )
            taken[metric] = entity_id
        db.set_overrides(conn, ha_device_id, choices)
        if not self._resync_and_wait():
            return self._redirect(target, msg="Saved. The result shows here once Home Assistant answers.")
        fresh = self.status.candidate(ha_device_id) or candidate
        if fresh["kind"]:
            label = present.device_kind_label(fresh["kind"]).lower()
            return self._redirect(target, msg=f"Saved. {fresh['name']} is read as a {label}.")
        return self._redirect(target, err=f"Saved, but {fresh['name']} is still unsupported: {fresh['reason']}.")

    # --- settings ---------------------------------------------------------

    def _settings(self, request: Request, conn) -> Response:
        status = self.status.snapshot()
        tz = self._tz()
        if status["connected"]:
            connection = f"Connected since {present.local_time(status['since'], tz)}"
        else:
            connection = "Not connected"
        watched = len(db.list_devices(conn, watched=True))
        entities = self._watched_entities(conn)
        exclude = "recorder:\n  exclude:\n    entities:\n" + "".join(f"      - {e}\n" for e in entities)
        content = render(
            "settings.html",
            ha_url=self.config.ha_display_url,
            connection=connection,
            connection_class="ok" if status["connected"] else "error",
            last_error=Safe(f"<dt>Last error</dt><dd>{esc(status['last_error'])}</dd>") if status["last_error"] else "",
            ha_version=status["ha_version"] or "—",
            time_zone=status["time_zone"] or "Unknown (showing UTC)",
            watched_text=f"{watched} watched device" + ("" if watched == 1 else "s"),
            entity_count=len(entities),
            exclude_block=Safe(f"<pre>{esc(exclude)}</pre>")
            if entities
            else Safe('<p class="empty">Nothing to exclude until a device is watched.</p>'),
            purge_block=Safe('<p><a class="button-link danger" href="purge">Purge HA history…</a></p>')
            if entities
            else Safe('<p class="empty">Nothing to purge until a device is watched.</p>'),
        )
        return self._page("Settings", content, request, current="settings")

    def _purge_confirm(self, request: Request, conn) -> Response:
        entities = self._watched_entities(conn)
        if not entities:
            return self._redirect("settings", err="No device is watched yet.")
        content = render(
            "purge.html",
            ha_url=self.config.ha_display_url,
            count=len(entities),
            entities=join(Safe(f"<li><code>{esc(e)}</code></li>") for e in entities),
        )
        return self._page("Purge HA history", content, request, current="")

    def _purge(self, request: Request, conn) -> Response:
        entities = self._watched_entities(conn)
        if not entities:
            return self._redirect("settings", err="No device is watched yet.")
        if request.f("confirm") != "yes":
            return self._redirect("purge", err="Tick the box to confirm.")
        url = self.config.ha_display_url
        count = f"{len(entities)} " + ("entity" if len(entities) == 1 else "entities")

        # Statistics first: Home Assistant only waits a few seconds for its
        # recorder, which the history purge would keep busy.
        sensors = [entity for entity in entities if entity.startswith("sensor.")]
        statistics_error = ""
        before = after = None
        try:
            before, after = clear_statistics(self.config.ws_url, self.config.ha_token, sensors)
        except HaError as err:
            statistics_error = str(err)
            _LOG.error("Clearing HA statistics failed: %s", err)

        try:
            rest_post(
                self.config.rest_url("services/recorder/purge_entities"),
                self.config.ha_token,
                {"entity_id": entities, "keep_days": 0},
            )
        except HaError as err:
            _LOG.error("Purge of HA history failed: %s", err)
            return self._redirect("settings", err=f"Purge failed: {err}")
        _LOG.info("Asked %s to purge history and statistics of %s", url, count)

        history = f"Asked {url} to purge the history of {count}; it does that in the background."
        if statistics_error:
            return self._redirect(
                "settings",
                err=f"{history} Clearing their long-term statistics failed: {statistics_error}. Try again in a minute.",
            )
        if after:
            noun = "sensor" if after == 1 else "sensors"
            return self._redirect(
                "settings",
                err=f"{history} Long-term statistics of {after} {noun} are still there. Try again in a minute.",
            )
        if before is None or after is None:
            statistics = "Their long-term statistics were cleared."
        elif before == 0:
            statistics = "They had no long-term statistics."
        else:
            noun = "sensor" if before == 1 else "sensors"
            statistics = f"Long-term statistics of {before} {noun} were removed."
        return self._redirect("settings", msg=f"{history} {statistics}")

    # --- export -----------------------------------------------------------

    def _export_csv(self, request: Request, conn) -> Response:
        filters = ViewFilters.from_query(request.query)
        tz = self._tz()
        measurements = db.list_measurements(conn, filters.to_db(tz))
        metrics = present.sort_metrics({metric for m in measurements for metric in m.values})
        with_unit = {
            metric for m in measurements for metric, value in m.values.items() if value.unit
        }
        header = ["id", "measured_at_utc", "measured_at_local", "kind", "device", "person"]
        for metric in metrics:
            header.append(metric)
            if metric in with_unit:
                header.append(f"{metric}_unit")
        out = io.StringIO(newline="")
        writer = csv.writer(out)
        writer.writerow(header)
        for m in measurements:
            row = [
                m.id,
                m.measured_at,
                present.local_time_seconds(m.measured_at, tz),
                m.kind,
                m.device_name,
                m.person_name or "",
            ]
            for metric in metrics:
                value = m.values.get(metric)
                if value is None:
                    cell = ""
                elif value.num is not None:
                    cell = present.number(value.num, max_decimals=6)
                else:
                    cell = value.text or ""
                row.append(cell)
                if metric in with_unit:
                    row.append(value.unit or "" if value else "")
            writer.writerow(row)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        # A BOM makes spreadsheet apps read the file as UTF-8.
        return Response(
            ("﻿" + out.getvalue()).encode("utf-8"),
            content_type="text/csv; charset=utf-8",
            headers=[("Content-Disposition", f'attachment; filename="health-inbox-{stamp}.csv"')],
        )

    def _export_db(self, request: Request, conn) -> Response:
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "health.db")
            db.snapshot(conn, path)
            with open(path, "rb") as fh:
                body = fh.read()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        return Response(
            body,
            content_type="application/vnd.sqlite3",
            headers=[("Content-Disposition", f'attachment; filename="health-{stamp}.db"')],
        )


class _Handler(BaseHTTPRequestHandler):
    app: WebApp
    server_version = "HealthInbox"
    sys_version = ""
    # Seconds a client may stay silent before its connection is dropped.
    timeout = 30

    def _serve(self, method: str) -> None:
        allowed = self.app.config.allowed_clients
        if allowed and self.client_address[0] not in allowed:
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        parts = urlsplit(self.path)
        form: dict[str, list[str]] = {}
        if method == "POST":
            try:
                body = self._read_body()
            except ValueError:
                self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return
            form = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
        request = Request(
            method="GET" if method == "HEAD" else method,
            path=parts.path.lstrip("/"),
            query=parse_qs(parts.query, keep_blank_values=True),
            form=form,
            headers={key.lower(): value for key, value in self.headers.items()},
        )
        try:
            response = self.app.handle(request)
        except Exception:  # noqa: BLE001
            _LOG.exception("Error while handling %s /%s", method, request.path)
            response = self.app._error(HTTPStatus.INTERNAL_SERVER_ERROR, "Something went wrong")
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; form-action 'self'; base-uri 'none'")
        if not any(name.lower() == "cache-control" for name, _ in response.headers):
            # Pages and exports hold health data: keep them out of caches.
            self.send_header("Cache-Control", "no-store")
        for name, value in response.headers:
            self.send_header(name, value)
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(response.body)

    def _read_body(self) -> bytes:
        """Read a form body, sent with Content-Length or chunked.

        Raises ValueError when it is larger than MAX_FORM_BYTES.
        """
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            body = b""
            while True:
                size = int(self.rfile.readline(64).split(b";", 1)[0].strip() or b"0", 16)
                if size == 0:
                    # Trailer lines, if any, end with an empty line.
                    while self.rfile.readline(1024) not in (b"\r\n", b"\n", b""):
                        pass
                    return body
                if len(body) + size > MAX_FORM_BYTES:
                    raise ValueError("form too large")
                body += self.rfile.read(size)
                self.rfile.readline(8)  # the CRLF after each chunk
        length = _int(self.headers.get("Content-Length") or "") or 0
        if length > MAX_FORM_BYTES:
            raise ValueError("form too large")
        return self.rfile.read(length)

    def do_GET(self) -> None:  # noqa: N802
        self._serve("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._serve("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._serve("POST")

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        # Paths only, at debug level: query strings can carry names.
        _LOG.debug("%s %s", self.command, urlsplit(self.path).path)


def make_server(app: WebApp) -> ThreadingHTTPServer:
    handler = type("Handler", (_Handler,), {"app": app})
    server = ThreadingHTTPServer((app.config.host, app.config.port), handler)
    server.daemon_threads = True
    return server
