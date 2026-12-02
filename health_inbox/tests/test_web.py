"""The web UI, driven through WebApp.handle and once through a real socket."""

import asyncio
import csv
import io
import json
import os
import re
import sqlite3
import tempfile
import time
import threading
import unittest
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlencode, urlsplit

from app import config as config_module
from app import db
from app.db import MetricValue
from app.ingest import Status
from unittest import mock

from app import web as web_module
from app.web import PAGE_SIZE, Request, WebApp, make_server
from tests.fake_ha import DEFAULT_TOKEN, FakeHA

DEVICE_CONFIG = {
    "metrics": {"systolic": "sensor.cuff_systolic", "measured_at": "sensor.cuff_measured_at"},
    "related": ["sensor.cuff_pulse_pressure"],
    "ignored": {"sensor.cuff_pulse_pressure": "derived by the integration", "sensor.cuff_rssi": "diagnostic entity"},
    "unmapped": [],
    "problems": [],
}


UNSUPPORTED_REASON = "no blood pressure or weight sensor found"


def sensor(entity_id, name="", reading="", used="", note="", chosen=""):
    return {"entity_id": entity_id, "name": name, "reading": reading, "used": used, "note": note, "chosen": chosen}


def candidate(device_id, name, kind=None, *, maker="", model="", via="", config=None, entities=()):
    return {
        "id": device_id,
        "name": name,
        "manufacturer": maker,
        "model": model,
        "via": via,
        "kind": kind,
        "reason": "" if kind else UNSUPPORTED_REASON,
        "config": (config or {"metrics": {}}) if kind else None,
        "entities": list(entities),
    }


# What ingestion publishes after reading the Home Assistant registry.
CANDIDATES = [
    candidate("dev-cuff", "Cuff", "blood_pressure", maker="Omron", model="HEM-7600T-E", config=DEVICE_CONFIG),
    candidate("dev-user", "Ana", "blood_pressure", maker="Omron", model="HEM-7600T-E", via="Cuff"),
    candidate("dev-kitchen", "Kitchen scale", "body_composition", maker="Acme", model="K1",
              config={"metrics": {"weight": "sensor.kitchen_weight"}}),
    candidate(
        "dev-plug",
        "Kitchen plug <b>",
        maker="Acme",
        entities=[
            sensor("sensor.plug_load", "Plug load <i>", "71.9 kg"),
            sensor("sensor.plug_ohms", "", "480 Ω"),
            sensor("sensor.plug_rssi", "Signal", "-60 dBm", note="diagnostic entity"),
        ],
    ),
    candidate("dev-lamp", "Desk lamp"),
]


class WebTestCase(unittest.TestCase):
    ha_url = "http://ha.invalid:8123"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db_path = os.path.join(folder.name, "health.db")
        self.conn = db.connect(self.db_path)
        self.addCleanup(self.conn.close)
        db.migrate(self.conn)
        self.config = config_module.Config(
            ha_url=self.ha_url,
            ha_token=DEFAULT_TOKEN,
            db_path=self.db_path,
            host="127.0.0.1",
            port=0,
            allowed_clients=frozenset(),
            log_level="INFO",
            sync_port=8098,
        )
        self.status = Status()
        self.status.update(
            time_zone="Europe/Sofia",
            connected=True,
            since="2026-02-03T05:00:00+00:00",
            candidates=CANDIDATES,
            candidates_at="2026-02-03T05:00:01+00:00",
        )
        self.resyncs = []
        self.status.set_resync_hook(lambda: self.resyncs.append(1))
        self.app = WebApp(self.config, self.status)
        self.cuff = db.watch_device(self.conn, kind="blood_pressure", name="Cuff", ha_device_id="dev-cuff", config=DEVICE_CONFIG)
        self.scale = db.watch_device(self.conn, kind="body_composition", name="Old scale", ha_device_id="dev-gone", config={})

    def add_bp(self, measured_at, systolic=128, diastolic=82):
        return db.insert_measurement(
            self.conn,
            device_id=self.cuff,
            kind="blood_pressure",
            measured_at=measured_at,
            source_key=measured_at,
            values=[
                MetricValue("systolic", num=systolic, unit="mmHg"),
                MetricValue("diastolic", num=diastolic, unit="mmHg"),
                MetricValue("pulse", num=64, unit="bpm"),
                MetricValue("measurement_type", text="truread_average"),
                MetricValue("irregular_pulse", num=1),
            ],
        )

    def add_weight(self, measured_at, weight=72.4):
        return db.insert_measurement(
            self.conn,
            device_id=self.scale,
            kind="body_composition",
            measured_at=measured_at,
            source_key=measured_at,
            values=[MetricValue("weight", num=weight, unit="kg"), MetricValue("impedance", num=498, unit="Ω")],
        )

    def get(self, target, **headers):
        parts = urlsplit(target)
        return self.app.handle(Request("GET", parts.path, parse_qs(parts.query, keep_blank_values=True), {}, headers))

    def post(self, path, fields, **headers):
        form = parse_qs(urlencode(fields, doseq=True), keep_blank_values=True)
        return self.app.handle(Request("POST", path, {}, form, headers))

    def follow(self, response):
        """Follow a redirect the way a browser on the app's root would."""
        self.assertEqual(response.status, 303)
        location = dict(response.headers)["Location"]
        self.assertFalse(location.startswith("/"), location)
        self.assertNotIn("://", location)
        return self.get(location[2:] if location.startswith("./") else location)

    def text(self, response):
        return response.body.decode("utf-8")

    def row_ids(self, response):
        return [int(i) for i in re.findall(r'name="ids" value="(\d+)" form="bulk"', self.text(response))]


class MeasurementPageTests(WebTestCase):
    def setUp(self):
        super().setUp()
        self.bp_old = self.add_bp("2026-02-01T06:00:00+00:00")
        self.weight = self.add_weight("2026-02-02T21:30:00+00:00")  # 23:30 local, still 2 Feb
        self.bp_new = self.add_bp("2026-02-02T22:30:00+00:00", 141, 92)  # 00:30 local on 3 Feb
        self.ana = db.create_person(self.conn, "Ana")
        self.boris = db.create_person(self.conn, "Boris")

    def test_default_view_is_unassigned_newest_first_in_local_time(self):
        db.assign(self.conn, [self.bp_old], self.ana)
        page = self.get("")
        self.assertEqual(page.status, 200)
        self.assertEqual(self.row_ids(page), [self.bp_new, self.weight])
        html = self.text(page)
        self.assertIn("2026-02-03 00:30", html)
        self.assertIn("141/92 mmHg · pulse 64 · TruRead · irregular pulse", html)
        self.assertIn("72.4 kg · impedance 498 Ω", html)
        self.assertIn('<option value="unassigned" selected>', html)

    def test_filters(self):
        db.assign(self.conn, [self.bp_old], self.ana)
        self.assertEqual(self.row_ids(self.get(f"?person={self.ana}")), [self.bp_old])
        self.assertEqual(self.row_ids(self.get("?person=all")), [self.bp_new, self.weight, self.bp_old])
        self.assertEqual(self.row_ids(self.get("?person=all&kind=body_composition")), [self.weight])
        # Date filters use local days: 22:30 UTC on the 2nd is the 3rd in Sofia.
        self.assertEqual(self.row_ids(self.get("?person=all&from=2026-02-03&to=2026-02-03")), [self.bp_new])
        self.assertEqual(self.row_ids(self.get("?person=all&from=2026-02-02&to=2026-02-02")), [self.weight])
        self.assertEqual(self.row_ids(self.get("?person=all&to=2026-02-01")), [self.bp_old])
        self.assertIn("No measurements match", self.text(self.get(f"?person={self.boris}")))
        # Nonsense falls back to the default view instead of failing.
        self.assertEqual(self.get("?person=x&from=tomorrow&page=abc").status, 200)

    def test_assign_one_row_and_return_to_the_same_view(self):
        response = self.post("assign", {"ids": self.bp_new, "person_id": self.ana, "back": "person=all&kind=blood_pressure"})
        location = dict(response.headers)["Location"]
        self.assertTrue(location.startswith("./?person=all&kind=blood_pressure&msg="), location)
        page = self.follow(response)
        self.assertIn("Assigned 1 measurement to Ana.", self.text(page))
        self.assertEqual(db.get_measurement(self.conn, self.bp_new).person_id, self.ana)

    def test_bulk_assign_reassign_and_unassign(self):
        ids = [self.bp_new, self.weight, self.bp_old]
        page = self.follow(self.post("assign", {"ids": ids, "person_id": self.ana, "back": "person=unassigned"}))
        self.assertIn("Assigned 3 measurements to Ana.", self.text(page))
        self.assertEqual(self.row_ids(page), [])
        self.follow(self.post("assign", {"ids": [self.weight], "person_id": self.boris, "back": ""}))
        self.assertEqual(db.get_measurement(self.conn, self.weight).person_name, "Boris")
        page = self.follow(self.post("assign", {"ids": [self.bp_old, self.weight], "person_id": "none", "back": ""}))
        self.assertIn("Unassigned 2 measurements.", self.text(page))
        self.assertEqual(self.row_ids(page), [self.weight, self.bp_old])

    def test_assign_needs_a_selection_and_a_person(self):
        page = self.follow(self.post("assign", {"person_id": self.ana, "back": ""}))
        self.assertIn("Select at least one measurement first.", self.text(page))
        page = self.follow(self.post("assign", {"ids": self.bp_new, "back": ""}))
        self.assertIn("Choose a person first.", self.text(page))
        db.set_person_archived(self.conn, self.ana, True)
        page = self.follow(self.post("assign", {"ids": self.bp_new, "person_id": self.ana, "back": ""}))
        self.assertIn("Ana is archived and cannot be assigned.", self.text(page))
        self.assertIsNone(db.get_measurement(self.conn, self.bp_new).person_id)

    def test_archived_person_leaves_assign_menus_but_stays_a_filter(self):
        db.assign(self.conn, [self.bp_old], self.ana)
        db.set_person_archived(self.conn, self.ana, True)
        html = self.text(self.get("?person=all"))
        bulk = html[html.index('<form id="bulk"') : html.index("</form>", html.index('<form id="bulk"'))]
        self.assertNotIn("Ana", bulk)
        self.assertIn("Boris", bulk)
        filters = html[html.index('<form class="filters"') : html.index("</form>")]
        self.assertIn("Ana (archived)", filters)
        self.assertIn('selected disabled>Ana (archived)</option>', html)
        self.assertEqual(self.row_ids(self.get(f"?person={self.ana}")), [self.bp_old])

    def test_back_cannot_redirect_elsewhere(self):
        response = self.post("assign", {"ids": self.bp_new, "person_id": self.ana, "back": "https://evil.test/?person=all&x=1"})
        location = dict(response.headers)["Location"]
        self.assertTrue(location.startswith("./?person=unassigned&msg="), location)

    def test_detail_page_shows_values_derived_figures_and_ingestion_time(self):
        page = self.get(f"measurement?id={self.bp_new}&back=person%3Dall")
        html = self.text(page)
        self.assertEqual(page.status, 200)
        for expected in ("141 mmHg", "92 mmHg", "64 bpm", "TruRead average", "Irregular pulse", "Ingested at",
                         "Derived figures", "Not stored", "Pulse pressure", "49 mmHg", "108.3 mmHg",
                         "Grade 1 hypertension", 'href="./?person=all"'):
            self.assertIn(expected, html)
        self.assertNotIn("Delete measurement</button>", html)
        self.assertEqual(self.get("measurement?id=9999").status, 404)
        self.assertEqual(self.get("measurement").status, 404)
        # No derived block for a kind without derived figures.
        self.assertNotIn("Derived figures", self.text(self.get(f"measurement?id={self.weight}")))

    def test_assign_from_detail_page_returns_to_it(self):
        response = self.post("assign", {"ids": self.bp_new, "detail": self.bp_new, "person_id": self.ana, "back": "person=all"})
        location = dict(response.headers)["Location"]
        self.assertTrue(location.startswith(f"measurement?id={self.bp_new}&back=person%3Dall&msg="), location)
        self.assertIn("Assigned 1 measurement to Ana.", self.text(self.follow(response)))

    def test_delete_needs_confirmation(self):
        confirm = self.text(self.get(f"measurement?id={self.bp_new}&confirm=delete&back=person%3Dall"))
        self.assertIn("Delete this measurement?", confirm)
        self.assertIn('action="delete"', confirm)
        self.assertIsNotNone(db.get_measurement(self.conn, self.bp_new))  # a GET never deletes
        page = self.follow(self.post("delete", {"id": self.bp_new, "back": "person=all"}))
        self.assertIn("Measurement deleted.", self.text(page))
        self.assertEqual(self.row_ids(page), [self.weight, self.bp_old])
        page = self.follow(self.post("delete", {"id": self.bp_new, "back": ""}))
        self.assertIn("no longer exists", self.text(page))

    def test_pagination(self):
        for index in range(PAGE_SIZE + 5):
            self.add_bp(f"2025-01-01T00:{index // 60:02d}:{index % 60:02d}+00:00")
        first = self.get("?person=all")
        self.assertEqual(len(self.row_ids(first)), PAGE_SIZE)
        self.assertIn(f"Showing 1–{PAGE_SIZE} of {PAGE_SIZE + 8}", self.text(first))
        self.assertIn('href="./?person=all&amp;page=2"', self.text(first))
        second = self.get("?person=all&page=2")
        self.assertEqual(len(self.row_ids(second)), 8)
        self.assertIn('href="./?person=all"', self.text(second))
        self.assertEqual(len(self.row_ids(self.get("?person=all&page=99"))), 8)

    def test_cross_site_posts_are_refused(self):
        response = self.post("delete", {"id": self.bp_new}, **{"sec-fetch-site": "cross-site"})
        self.assertEqual(response.status, 403)
        self.assertIsNotNone(db.get_measurement(self.conn, self.bp_new))
        self.assertEqual(self.post("delete", {"id": self.bp_new}, **{"sec-fetch-site": "same-origin"}).status, 303)

    def test_csv_export_of_the_filtered_view(self):
        db.assign(self.conn, [self.bp_new], self.ana)
        response = self.get("export.csv?person=all&from=2026-02-02")
        self.assertEqual(response.content_type, "text/csv; charset=utf-8")
        self.assertIn("attachment", dict(response.headers)["Content-Disposition"])
        rows = list(csv.DictReader(io.StringIO(self.text(response).lstrip("﻿"))))
        self.assertEqual([int(r["id"]) for r in rows], [self.bp_new, self.weight])
        self.assertEqual(rows[0]["measured_at_utc"], "2026-02-02T22:30:00+00:00")
        self.assertEqual(rows[0]["measured_at_local"], "2026-02-03 00:30:00")
        self.assertEqual((rows[0]["person"], rows[0]["systolic"], rows[0]["systolic_unit"]), ("Ana", "141", "mmHg"))
        self.assertEqual((rows[0]["measurement_type"], rows[0]["irregular_pulse"], rows[0]["weight"]), ("truread_average", "1", ""))
        self.assertEqual((rows[1]["weight"], rows[1]["weight_unit"], rows[1]["impedance"], rows[1]["person"]), ("72.4", "kg", "498", ""))
        self.assertNotIn("pulse_pressure", rows[0])  # derived figures are not exported as stored data

    def test_database_download_is_a_usable_copy(self):
        response = self.get("health.db")
        self.assertTrue(response.body.startswith(b"SQLite format 3\x00"))
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "copy.db")
            with open(path, "wb") as fh:
                fh.write(response.body)
            copy = sqlite3.connect(path)
            self.assertEqual(copy.execute("SELECT COUNT(*) FROM measurement").fetchone()[0], 3)
            self.assertEqual(copy.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            copy.close()


class PeoplePageTests(WebTestCase):
    def people(self):
        return {p["name"]: p for p in db.list_people(self.conn)}

    def test_create_rename_archive_restore_delete(self):
        page = self.follow(self.post("people", {"action": "create", "name": " Ana "}))
        self.assertIn("Added Ana.", self.text(page))
        ana = self.people()["Ana"]["id"]
        self.follow(self.post("people", {"action": "rename", "id": ana, "name": "Anna"}))
        self.assertIn("Anna", self.people())
        self.follow(self.post("people", {"action": "archive", "id": ana}))
        self.assertEqual(self.people()["Anna"]["archived"], 1)
        self.assertIn("Restore", self.text(self.get("people")))
        self.follow(self.post("people", {"action": "unarchive", "id": ana}))
        self.assertEqual(self.people()["Anna"]["archived"], 0)
        page = self.follow(self.post("people", {"action": "delete", "id": ana}))
        self.assertIn("Person deleted.", self.text(page))
        self.assertEqual(self.people(), {})

    def test_errors_are_shown_not_raised(self):
        self.follow(self.post("people", {"action": "create", "name": "Ana"}))
        page = self.follow(self.post("people", {"action": "create", "name": "Ana"}))
        self.assertIn("There is already a person called Ana.", self.text(page))
        self.assertIn("A name is required.", self.text(self.follow(self.post("people", {"action": "create", "name": " "}))))
        self.assertIn("Unknown action.", self.text(self.follow(self.post("people", {"action": "explode"}))))

    def test_person_with_measurements_cannot_be_deleted(self):
        ana = db.create_person(self.conn, "Ana")
        db.assign(self.conn, [self.add_bp("2026-02-01T06:00:00+00:00")], ana)
        self.assertNotIn('value="delete"', self.text(self.get("people")))
        page = self.follow(self.post("people", {"action": "delete", "id": ana}))
        self.assertIn("cannot be deleted", self.text(page))
        self.assertIn("Ana", self.people())

    def test_names_are_escaped_everywhere(self):
        nasty = '<script>alert("x")</script>'
        person = db.create_person(self.conn, nasty)
        db.assign(self.conn, [self.add_bp("2026-02-01T06:00:00+00:00")], person)
        for target in ("people", "?person=all", f"?person={person}", "measurement?id=1", f"people?msg={nasty}", f"?err={nasty}"):
            html = self.text(self.get(target))
            self.assertNotIn("<script>alert", html, target)
            self.assertIn("&lt;script&gt;", html, target)


class SettingsPageTests(WebTestCase):
    def test_settings_shows_status_recorder_list_and_export(self):
        html = self.text(self.get("settings"))
        for expected in ("http://ha.invalid:8123", "Connected since 2026-02-03 07:00", "Europe/Sofia",
                         "2 watched devices", 'href="devices"',
                         "      - sensor.cuff_pulse_pressure\n", "      - sensor.cuff_measured_at\n",
                         'href="purge"', 'href="health.db"', 'href="export.csv?person=all"'):
            self.assertIn(expected, html)
        self.assertNotIn(DEFAULT_TOKEN, html)
        self.assertNotIn("      - sensor.cuff_rssi", html)  # diagnostics hold no health data

    def test_recorder_list_covers_watched_devices_only(self):
        db.unwatch_device(self.conn, "dev-cuff")
        html = self.text(self.get("settings"))
        self.assertIn("1 watched device.", html)
        self.assertNotIn("sensor.cuff_systolic", html)
        self.assertIn("Nothing to purge until a device is watched.", html)
        self.assertIn("No device is watched yet.", self.text(self.follow(self.get("purge"))))

    def test_disconnected_status_shows_the_last_error(self):
        self.status.update(connected=False, last_error="cannot connect: refused", time_zone=None)
        html = self.text(self.get("settings"))
        self.assertIn("Not connected", html)
        self.assertIn("cannot connect: refused", html)
        self.assertIn("Unknown (showing UTC)", html)

    def test_purge_page_names_the_instance_and_the_entities(self):
        html = self.text(self.get("purge"))
        self.assertIn("http://ha.invalid:8123", html)
        for entity in ("sensor.cuff_systolic", "sensor.cuff_measured_at", "sensor.cuff_pulse_pressure"):
            self.assertIn(f"<code>{entity}</code>", html)
        self.assertNotIn("sensor.cuff_rssi", html)

    def test_purge_requires_the_confirmation_box(self):
        page = self.follow(self.post("purge", {}))
        self.assertIn("Tick the box to confirm.", self.text(page))

    def test_purge_failure_is_reported(self):
        page = self.follow(self.post("purge", {"confirm": "yes"}))  # ha.invalid does not resolve
        self.assertIn("Purge failed: cannot reach Home Assistant", self.text(page))
        self.assertNotIn(DEFAULT_TOKEN, self.text(page))


class DevicesPageTests(WebTestCase):
    def devices(self):
        return {row["ha_device_id"]: row for row in db.list_devices(self.conn)}

    def test_watched_devices_show_their_mapping(self):
        self.status.update(device_notes={"dev-gone": "This device is no longer in Home Assistant."})
        html = self.text(self.get("devices"))
        watched = html[html.index("<h2>Watched</h2>") : html.index("<h2>Devices in Home Assistant</h2>")]
        for expected in ("Cuff", "Blood pressure monitor", "dev-cuff", "sensor.cuff_systolic",
                         "sensor.cuff_pulse_pressure: derived by the integration",
                         "Old scale", "Scale", "This device is no longer in Home Assistant.",
                         'value="unwatch">Stop watching</button>'):
            self.assertIn(expected, watched)
        self.assertNotIn("No longer watched", html)

    def test_home_assistant_devices_are_listed_with_their_detected_type(self):
        html = self.text(self.get("devices"))
        found = html[html.index("<h2>Devices in Home Assistant</h2>") :]
        supported, unsupported = found.split("<details", 1)
        # Supported devices first: blood pressure before scales, then by name.
        self.assertLess(supported.index("Ana"), supported.index("Cuff"))
        self.assertLess(supported.index("Cuff"), supported.index("Kitchen scale"))
        self.assertIn("Omron HEM-7600T-E · part of Cuff", supported)
        self.assertIn("<td>Scale</td>", supported)
        # One that is watched already says so instead of offering a button.
        self.assertEqual(supported.count('value="watch">Watch</button>'), 2)
        self.assertIn('<span class="state ok">Watched</span>', supported)
        self.assertNotIn('value="dev-cuff"', supported)
        self.assertIn("As of 2026-02-03 07:00.", html)
        # Unsupported devices are named as such, folded away, with no button.
        self.assertTrue(unsupported.startswith("><summary>2 devices the app does not support</summary>"))
        self.assertIn("Kitchen plug &lt;b&gt;", unsupported)
        self.assertEqual(unsupported.count(f"Unsupported <span class=\"hint\">({UNSUPPORTED_REASON})</span>"), 2)
        self.assertNotIn("<button", unsupported)
        self.assertNotIn("<b>", html)

    def test_filter_finds_a_device_and_says_when_it_is_unsupported(self):
        html = self.text(self.get("devices?q=PLUG"))
        self.assertIn("No supported device found for this filter.", html)
        self.assertIn("<details open><summary>1 device the app does not support</summary>", html)
        self.assertIn("Kitchen plug", html)
        self.assertNotIn("Desk lamp", html)
        self.assertIn('name="q" value="PLUG"', html)
        html = self.text(self.get("devices?q=acme"))  # the maker is searched too
        found = html[html.index("<h2>Devices in Home Assistant</h2>") :]
        self.assertIn("Kitchen scale", found.split("<details", 1)[0])
        self.assertNotIn("Ana", found)

    def test_before_the_first_connection(self):
        self.status.update(candidates=None, candidates_at=None, connected=False)
        html = self.text(self.get("devices"))
        self.assertIn("The list appears once the app has connected to Home Assistant.", html)
        self.assertIn("Cuff", html)  # the watch list itself comes from the database

    def test_nothing_watched_yet(self):
        db.unwatch_device(self.conn, "dev-cuff")
        db.unwatch_device(self.conn, "dev-gone")
        html = self.text(self.get("devices"))
        self.assertIn("No devices are watched yet. Choose them from the list below.", html)
        self.assertEqual(html.count('value="watch">Watch</button>'), 3)

    def test_watch_a_supported_device(self):
        response = self.post("devices", {"action": "watch", "id": "dev-kitchen", "q": "kitch"})
        self.assertTrue(dict(response.headers)["Location"].startswith("devices?q=kitch&msg="))
        page = self.follow(response)
        self.assertIn("Now watching Kitchen scale.", self.text(page))
        row = self.devices()["dev-kitchen"]
        self.assertEqual((row["name"], row["kind"], row["watched"]), ("Kitchen scale", "body_composition", 1))
        self.assertEqual(json.loads(row["config"])["metrics"], {"weight": "sensor.kitchen_weight"})
        self.assertEqual(len(self.resyncs), 1)  # ingestion is told to pick it up
        self.assertIn("sensor.kitchen_weight", self.text(self.get("devices")))

    def test_an_unsupported_device_is_refused_and_named_as_such(self):
        page = self.follow(self.post("devices", {"action": "watch", "id": "dev-plug"}))
        self.assertIn(f"Kitchen plug &lt;b&gt; is not supported: {UNSUPPORTED_REASON}.", self.text(page))
        self.assertNotIn("dev-plug", self.devices())
        page = self.follow(self.post("devices", {"action": "watch", "id": "dev-missing"}))
        self.assertIn("That device is not in Home Assistant", self.text(page))
        self.assertEqual(self.resyncs, [])

    def test_stop_watching_keeps_measurements(self):
        self.add_weight("2026-02-01T06:00:00+00:00")
        page = self.follow(self.post("devices", {"action": "unwatch", "id": "dev-gone"}))
        html = self.text(page)
        self.assertIn("Stopped watching Old scale. Its measurements are kept.", html)
        self.assertEqual(self.devices()["dev-gone"]["watched"], 0)
        earlier = html[html.index("<h2>No longer watched</h2>") : html.index("<h2>Devices in Home Assistant</h2>")]
        self.assertIn("Old scale", earlier)
        self.assertIn('value="watch">Watch again</button>', earlier)
        self.assertEqual(len(self.row_ids(self.get("?person=all"))), 1)
        self.assertEqual(len(self.resyncs), 1)

    def test_stop_watching_a_device_without_measurements_forgets_it(self):
        page = self.follow(self.post("devices", {"action": "unwatch", "id": "dev-cuff"}))
        self.assertIn("Stopped watching Cuff.", self.text(page))
        self.assertNotIn("measurements are kept", self.text(page))
        self.assertNotIn("dev-cuff", self.devices())
        page = self.follow(self.post("devices", {"action": "unwatch", "id": "dev-cuff"}))
        self.assertIn("That device is not being watched.", self.text(page))
        self.assertIn("Unknown action.", self.text(self.follow(self.post("devices", {"action": "explode"}))))

    def test_refresh_waits_for_a_new_list(self):
        self.status.set_resync_hook(lambda: self.status.publish_candidates(CANDIDATES, "2026-02-03T05:10:00+00:00"))
        page = self.follow(self.post("devices", {"action": "refresh"}))
        self.assertIn("Device list refreshed.", self.text(page))
        self.assertIn("As of 2026-02-03 07:10.", self.text(page))

    def test_two_refreshes_within_one_second_are_both_seen(self):
        """The list's timestamp has one-second resolution; a count tells lists apart."""
        same_moment = "2026-02-03T05:10:00+00:00"
        self.status.set_resync_hook(lambda: self.status.publish_candidates(CANDIDATES, same_moment))
        with mock.patch.object(web_module, "REFRESH_WAIT_SECONDS", 0.3):
            for _ in range(2):
                page = self.follow(self.post("devices", {"action": "refresh"}))
                self.assertIn("Device list refreshed.", self.text(page))

    def test_refresh_gives_up_when_home_assistant_does_not_answer(self):
        with mock.patch.object(web_module, "REFRESH_WAIT_SECONDS", 0.25):
            page = self.follow(self.post("devices", {"action": "refresh"}))
        self.assertIn("Home Assistant has not answered yet.", self.text(page))
        self.assertEqual(len(self.resyncs), 1)


class SensorsPageTests(WebTestCase):
    """One device's sensors, each with a menu instead of a typed entity ID."""

    def test_page_lists_the_sensors_with_a_menu_each(self):
        html = self.text(self.get("device?id=dev-plug"))
        self.assertIn(f"<strong>Unsupported</strong> ({UNSUPPORTED_REASON})", html)
        self.assertIn("Kitchen plug &lt;b&gt;", html)
        for expected in ("71.9 kg",
                         "Not used (diagnostic entity)", 'name="use:sensor.plug_load"',
                         '<option value="" selected>Automatic</option>', '<option value="ignore">Do not use</option>',
                         '<optgroup label="Blood pressure monitor">', '<optgroup label="Scale">',
                         '<option value="weight">Weight</option>', '<option value="systolic">Systolic</option>',
                         'href="devices"'):
            self.assertIn(expected, html)
        self.assertEqual(html.count("<select"), 3)
        self.assertNotIn("<i>", html)
        self.assertNotIn("emperature", html)  # not a kind any more, so not on the menu
        # A sensor without a friendly name is shown by its entity ID alone.
        self.assertIn("<td><code>sensor.plug_ohms</code></td>", html)
        self.assertIn("Plug load &lt;i&gt;<br><code>sensor.plug_load</code>", html)

    def test_supported_device_shows_what_each_sensor_is_used_for(self):
        self.status.update(candidates=[candidate(
            "dev-scale", "Scale", "body_composition",
            entities=[sensor("sensor.s_weight", "Weight", "70 kg", used="weight", chosen="weight"),
                      sensor("sensor.s_raw", "Raw", "70 kg", note="non-stabilized weight")],
        )])
        html = self.text(self.get("device?id=dev-scale"))
        self.assertIn("Read as: <strong>Scale</strong>", html)
        self.assertIn("<td>Weight</td>", html)
        self.assertLess(html.index("sensor.s_weight"), html.index("sensor.s_raw"))  # sensors in use come first
        self.assertIn("Not used (non-stabilized weight)", html)
        self.assertIn('<option value="weight" selected>Weight</option>', html)

    def test_unknown_device_goes_back_to_the_list(self):
        for response in (self.get("device?id=nope"), self.post("device", {"id": "nope"})):
            self.assertIn("That device is not in Home Assistant", self.text(self.follow(response)))

    def test_saving_choices_stores_them_and_reports_the_new_verdict(self):
        def resync():
            # Ingestion reads the choices and publishes what the device is now.
            chosen = db.overrides_by_device(self.conn).get("dev-plug", {})
            supported = chosen.get("sensor.plug_load") == "weight"
            self.status.publish_candidates(
                [candidate("dev-plug", "Kitchen plug", "body_composition" if supported else None)]
            )

        self.status.set_resync_hook(resync)
        response = self.post("device", {
            "id": "dev-plug",
            "use:sensor.plug_load": "weight",
            "use:sensor.plug_ohms": "impedance",
            "use:sensor.plug_rssi": "",
            "use:sensor.someone_elses": "systolic",  # not this device's sensor: dropped
        })
        self.assertTrue(dict(response.headers)["Location"].startswith("device?id=dev-plug&msg="))
        self.assertIn("Saved. Kitchen plug is read as a scale.", self.text(self.follow(response)))
        self.assertEqual(
            db.overrides_by_device(self.conn),
            {"dev-plug": {"sensor.plug_load": "weight", "sensor.plug_ohms": "impedance"}},
        )

    def test_saving_can_leave_a_device_unsupported(self):
        self.status.set_resync_hook(lambda: self.status.publish_candidates(CANDIDATES))
        page = self.follow(self.post("device", {"id": "dev-plug", "use:sensor.plug_load": "ignore"}))
        self.assertIn(f"Saved, but Kitchen plug &lt;b&gt; is still unsupported: {UNSUPPORTED_REASON}.", self.text(page))
        self.assertEqual(db.overrides_by_device(self.conn), {"dev-plug": {"sensor.plug_load": "ignore"}})

    def test_two_sensors_cannot_take_the_same_metric(self):
        page = self.follow(self.post("device", {
            "id": "dev-plug", "use:sensor.plug_load": "weight", "use:sensor.plug_ohms": "weight",
        }))
        self.assertIn("Two entities are set to Weight. Choose one of them.", self.text(page))
        self.assertEqual(db.overrides_by_device(self.conn), {})
        self.assertEqual(self.resyncs, [])
        # Ignoring several is fine, and so is nonsense in a field: it is dropped.
        with mock.patch.object(web_module, "REFRESH_WAIT_SECONDS", 0.2):
            page = self.follow(self.post("device", {
                "id": "dev-plug", "use:sensor.plug_load": "ignore", "use:sensor.plug_ohms": "ignore",
                "use:sensor.plug_rssi": "drop table",
            }))
        self.assertIn("Saved. The result shows here once Home Assistant answers.", self.text(page))
        self.assertEqual(
            db.overrides_by_device(self.conn),
            {"dev-plug": {"sensor.plug_load": "ignore", "sensor.plug_ohms": "ignore"}},
        )

    def test_device_lists_link_to_the_sensors_page(self):
        html = self.text(self.get("devices"))
        self.assertIn('href="device?id=dev-plug">Sensors</a>', html)
        self.assertIn('href="device?id=dev-kitchen">Sensors</a>', html)
        self.assertIn('href="device?id=dev-cuff">Sensors</a>', html)


class PhonesPageTests(WebTestCase):
    """Connecting a phone: a link per phone, paired by a code, never by typing."""

    def setUp(self):
        super().setUp()
        self.ana = db.create_person(self.conn, "Ana")
        self.boris = db.create_person(self.conn, "Boris")

    def connect(self, person=None, name="Ana's iPhone", history="yes", **headers):
        """Create a link and return (pairing page html, its address)."""
        response = self.post("phones", {"action": "create", "person": person or self.ana, "name": name, "history": history})
        location = dict(response.headers)["Location"]
        self.assertTrue(location.startswith("pair?link="), location)
        return self.text(self.get(location, **headers)), location

    def token_in(self, html):
        from urllib.parse import unquote

        link = re.search(r'href="(shortcuts://[^"]+)"', html).group(1).replace("&amp;", "&")
        self.assertTrue(link.startswith("shortcuts://run-shortcut?name=Health%20Inbox&input=text&text=http%3A%2F%2F"), link)
        return unquote(link.split("&text=", 1)[1]).rsplit("/s/", 1)[1]

    def test_people_page_links_to_each_persons_phones(self):
        db.create_link(self.conn, self.ana, "Ana's iPhone")
        html = self.text(self.get("people"))
        self.assertIn(f'<a href="phones?person={self.ana}">1</a>', html)
        self.assertIn(f'<a href="phones?person={self.boris}">0</a>', html)
        self.assertEqual(self.get("phones?person=999").status, 404)

    def test_the_phones_tab_lists_every_phone_and_connects_one(self):
        empty = self.text(self.get("phones"))
        self.assertIn('<a href="phones" aria-current="page">Phones</a>', empty)
        self.assertIn("No phone is connected yet.", empty)
        # Whoever is not archived can be chosen.
        archived = db.create_person(self.conn, "Zed")
        db.set_person_archived(self.conn, archived, True)
        empty = self.text(self.get("phones"))
        self.assertIn(f'<option value="{self.ana}">Ana</option>', empty)
        self.assertIn(f'<option value="{self.boris}">Boris</option>', empty)
        self.assertNotIn("Zed</option>", empty)
        db.create_link(self.conn, self.boris, "Boris's phone")
        _, token = db.create_link(self.conn, self.ana, "Ana's iPhone")
        html = self.text(self.get("phones"))
        self.assertLess(html.index("<td>Ana</td>"), html.index("<td>Boris</td>"))  # grouped by person
        self.assertIn("Ana&#x27;s iPhone", html)
        self.assertIn("Boris&#x27;s phone", html)
        self.assertEqual(html.count('value="delete" class="danger">Disconnect</button>'), 2)
        self.assertNotIn(token, html)
        # Connecting from the tab leads to the code. Without a name the phone is called after its person.
        response = self.post("phones", {"action": "create", "from": "all", "person": self.boris, "name": "", "history": "yes"})
        location = dict(response.headers)["Location"]
        self.assertTrue(location.startswith("pair?link="), location)
        page = self.text(self.get(location))
        self.assertIn("Connect Boris&#x27;s iPhone", page)
        self.assertIn('<a href="phones" aria-current="page">Phones</a>', page)
        # Disconnecting from the tab comes back to the tab.
        link_id = db.list_links(self.conn, self.ana)[0]["id"]
        response = self.post("phones", {"action": "delete", "from": "all", "person": self.ana, "id": link_id})
        self.assertTrue(dict(response.headers)["Location"].startswith("phones?msg="))
        after = self.text(self.follow(response))
        self.assertIn("Disconnected Ana&#x27;s iPhone.", after)
        self.assertNotIn("<td>Ana</td>", after)  # her row is gone; Boris keeps his two
        self.assertEqual(after.count('value="delete" class="danger">Disconnect</button>'), 2)
        # A mistake made on the tab is reported on the tab.
        response = self.post("phones", {"action": "create", "from": "all", "person": 999, "name": ""})
        self.assertTrue(dict(response.headers)["Location"].startswith("phones?err="))

    def test_the_phones_tab_without_people_points_to_the_people_page(self):
        for person in (self.ana, self.boris):
            db.delete_person(self.conn, person)
        html = self.text(self.get("phones"))
        self.assertIn('Add a person on the <a href="people">People</a> page first.', html)
        self.assertNotIn('name="history"', html)

    def test_phones_page(self):
        html = self.text(self.get(f"phones?person={self.ana}"))
        for expected in ("Phones of Ana", "No phone is connected yet.", 'value="Ana&#x27;s iPhone"',
                         'name="history" value="yes" checked', 'href="people"'):
            self.assertIn(expected, html)
        self.assertNotIn("turned off", html)
        _, token = db.create_link(self.conn, self.ana, "Ana's iPhone")
        db.create_link(self.conn, self.ana, "Tablet", include_history=False)
        db.create_link(self.conn, self.boris, "Boris's phone")
        html = self.text(self.get(f"phones?person={self.ana}"))
        self.assertEqual(html.count('value="delete" class="danger">Disconnect</button>'), 2)
        self.assertIn("Everything", html)
        self.assertIn("From 20", html)  # the link without history says from when
        self.assertNotIn("Boris&#x27;s phone", html)
        self.assertNotIn(token, html)  # a key is never shown again

    def test_connecting_shows_a_code_that_carries_address_and_key(self):
        html, _ = self.connect(**{"x-forwarded-host": "192.168.1.20:8123"})
        token = self.token_in(html)
        # The key in the code is the one that works, and it belongs to Ana.
        self.assertEqual(db.find_link(self.conn, token)["person_name"], "Ana")
        self.assertIn("<svg", html)
        self.assertIn("<code>http://192.168.1.20:8098</code>, the address this page was opened through.", html)
        self.assertIn("http%3A%2F%2F192.168.1.20%3A8098%2Fs%2F" + token, html)
        self.assertIn('target="_top"', html)
        self.assertIn("This code is valid for another 15 minutes.", html)
        # The code holds the plain address, for the shortcut's own scanner
        # to read. The button hands the shortcut the same address.
        from app import qr

        self.assertIn(qr.svg(f"http://192.168.1.20:8098/s/{token}", title="Pairing code"), html)
        self.assertIn("Open the Camera on the phone, point it at the code", html)
        self.assertIn('href="https://www.icloud.com/shortcuts/', html)  # where the phone gets the shortcut

    def test_the_page_says_how_long_the_code_stays_valid(self):
        _, location = self.connect()
        key = re.search(r"key=([^&]+)", location).group(1)
        for seconds_left, expected in ((14 * 60 + 1, "15 minutes"), (14 * 60, "14 minutes"), (61, "2 minutes"),
                                       (60, "1 minute."), (5, "1 minute.")):
            link_id, token, _ = self.app._pairings[key]
            self.app._pairings[key] = (link_id, token, time.monotonic() + seconds_left)
            self.assertIn(f"valid for another {expected}", self.text(self.get(location)))

    def test_the_code_uses_the_address_the_browser_reached_home_assistant_on(self):
        self.status.update(internal_url="http://ha.lan:8123")
        # Home Assistant passes the browser's address on; the app's own is of no use.
        html, location = self.connect(**{"x-forwarded-host": "homeassistant.local:8123", "host": "172.30.33.4:8099"})
        self.assertIn("<code>http://homeassistant.local:8098</code>, the address this page was opened through.", html)
        self.assertIn('data-seen-host="homeassistant.local" data-settled="no"', html)
        self.assertIn("<code>http://10.0.0.5:8098</code>", self.text(self.get(location, host="10.0.0.5:8099")))
        # What the page's script reports from the window wins over the headers.
        reported = self.text(self.get(location + "&browser=192.168.1.20", host="proxy:8099"))
        self.assertIn("<code>http://192.168.1.20:8098</code>, the address this page was opened through.", reported)
        self.assertIn('data-seen-host="proxy" data-settled="yes"', reported)
        self.assertIn("http%3A%2F%2F192.168.1.20%3A8098%2Fs%2F", reported)

    def test_an_address_from_the_internet_is_not_put_in_the_code(self):
        self.status.update(internal_url="http://ha.lan:8123")
        _, location = self.connect()
        for headers, query in (
            ({"x-forwarded-host": "abcdef.ui.nabu.casa"}, ""),
            ({"x-forwarded-host": "home.example.com"}, ""),
            ({"host": "8.8.4.4:8123"}, ""),
            ({"host": "172.30.33.4:8099"}, "&browser=home.example.com"),
            # The Supervisor's internal address is never offered to a phone.
            ({"host": "172.30.33.4:8099"}, ""),
            ({"host": "172.30.32.2"}, "&browser=172.30.32.2"),
            ({}, "&browser=a%20b%2F.."),
        ):
            with self.subTest(headers=headers, query=query):
                html = self.text(self.get(location + query, **headers))
                self.assertIn("<code>http://ha.lan:8098</code>, the internal address set in Home Assistant", html)
        self.status.update(internal_url=None)
        html = self.text(self.get(location, **{"x-forwarded-host": "abcdef.ui.nabu.casa"}))
        self.assertIn("<code>http://homeassistant.local:8098</code>, the usual name of Home Assistant", html)

    def save_address(self, location, address):
        """Submit the "Change the address" form of a pairing page."""
        link_id = re.search(r"link=(\d+)", location).group(1)
        key = re.search(r"key=([^&]+)", location).group(1)
        response = self.post("pair", {"link": link_id, "key": key, "address": address})
        self.assertEqual(response.status, 303)
        target = dict(response.headers)["Location"]
        self.assertTrue(target.startswith(f"pair?link={link_id}&key={key}"), target)
        return self.text(self.get(target))

    def test_an_https_address_can_be_saved_for_phones(self):
        self.status.update(internal_url="http://ha.lan:8123")
        html, location = self.connect(**{"x-forwarded-host": "192.168.1.20"})
        token = self.token_in(html)
        self.assertIn('name="address" value=""', html)
        # A reverse proxy with a certificate stands in front of the sync port.
        changed = self.save_address(location, " https://Health.Example.com/ ")
        self.assertIn("<code>https://health.example.com</code>, the address saved for phones.", changed)
        self.assertIn("https%3A%2F%2Fhealth.example.com%2Fs%2F" + token, changed)
        self.assertIn('name="address" value="https://health.example.com"', changed)
        self.assertIn('data-settled="yes"', changed)
        self.assertIn("Saved.", changed)
        from app import qr

        self.assertIn(qr.svg(f"https://health.example.com/s/{token}", title="Pairing code"), changed)
        # It is remembered: the next phone gets it without asking, wherever
        # the page is opened from.
        later, _ = self.connect(name="Second phone", **{"x-forwarded-host": "10.0.0.5"})
        self.assertIn("<code>https://health.example.com</code>", later)
        self.assertEqual(db.get_setting(self.conn, "sync_address"), "https://health.example.com")
        # A bare host means plain HTTP on the sync port.
        self.assertIn("<code>http://192.168.7.7:8098</code>", self.save_address(location, "192.168.7.7"))
        self.assertIn("<code>https://ha.example.com:8443</code>", self.save_address(location, "https://ha.example.com:8443"))

    def test_nonsense_is_not_saved_and_an_empty_address_means_automatic(self):
        self.status.update(internal_url="http://ha.lan:8123")
        _, location = self.connect()
        self.save_address(location, "https://health.example.com")
        for nonsense in ("a b/..", "ftp://health.example.com", "https://health.example.com/path", "https://u:p@x", "x:99999"):
            page = self.save_address(location, nonsense)
            self.assertIn("That is not an address.", page)
            self.assertIn("<code>https://health.example.com</code>", page)
        cleared = self.save_address(location, "")
        self.assertIn("<code>http://ha.lan:8098</code>, the internal address set in Home Assistant", cleared)
        self.assertIn("chosen automatically again", cleared)
        self.assertIsNone(db.get_setting(self.conn, "sync_address"))
        # The old way of passing a host in the page's address does nothing.
        self.assertIn("<code>http://ha.lan:8098</code>", self.text(self.get(location + "&host=evil.example.com&port=1")))

    def test_what_counts_as_the_home_network(self):
        for host in ("homeassistant.local", "HomeAssistant.Local.", "homeassistant", "ha.lan", "ha.home.arpa",
                     "192.168.1.20", "10.0.0.5", "172.16.4.4", "127.0.0.1", "100.64.0.7", "169.254.3.3"):
            self.assertTrue(WebApp._on_home_network(host), host)
        for host in ("abcdef.ui.nabu.casa", "home.example.com", "local.example.com", "8.8.8.8",
                     "172.30.32.2", "172.30.33.4"):
            self.assertFalse(WebApp._on_home_network(host), host)

    def test_the_code_is_shown_only_to_who_made_it_and_only_for_a_while(self):
        html, location = self.connect()
        token = self.token_in(html)
        link_id = re.search(r"link=(\d+)", location).group(1)
        for target in (f"pair?link={link_id}", f"pair?link={link_id}&key=guess"):
            page = self.text(self.get(target))
            self.assertIn("no longer shown", page)
            self.assertNotIn(token, page)
            self.assertNotIn("<svg", page)
        self.assertEqual(self.get("pair?link=999&key=x").status, 404)
        # A key made for one phone does not open another phone's code.
        _, other_location = self.connect(name="Second phone")
        other_id = re.search(r"link=(\d+)", other_location).group(1)
        key = re.search(r"key=([^&]+)", location).group(1)
        self.assertIn("no longer shown", self.text(self.get(f"pair?link={other_id}&key={key}")))
        with mock.patch.object(web_module.time, "monotonic", return_value=web_module.time.monotonic() + web_module.PAIRING_SECONDS + 1):
            self.assertIn("no longer shown", self.text(self.get(location)))

    def test_link_without_history_and_bad_names(self):
        self.connect(name="Tablet", history="")
        self.assertIsNotNone(db.list_links(self.conn, self.ana)[0]["since"])
        page = self.follow(self.post("phones", {"action": "create", "person": self.ana, "name": "  "}))
        self.assertIn("Give the phone a name.", self.text(page))
        page = self.follow(self.post("phones", {"action": "create", "person": 999, "name": "Phone"}))
        self.assertEqual(page.status, 404)  # back to a person who does not exist
        self.assertIn("Unknown action.", self.text(self.follow(self.post("phones", {"action": "x", "person": self.ana}))))

    def test_disconnecting_revokes_the_key(self):
        html, _ = self.connect()
        token = self.token_in(html)
        link_id = db.find_link(self.conn, token)["id"]
        page = self.follow(self.post("phones", {"action": "delete", "person": self.ana, "id": link_id}))
        self.assertIn("Disconnected Ana&#x27;s iPhone. It can no longer fetch measurements.", self.text(page))
        self.assertIsNone(db.find_link(self.conn, token))
        page = self.follow(self.post("phones", {"action": "delete", "person": self.ana, "id": link_id}))
        self.assertIn("That phone is no longer connected.", self.text(page))

    def test_sync_turned_off_is_said(self):
        import dataclasses

        app = WebApp(dataclasses.replace(self.config, sync_port=0), self.status)
        html = app.handle(Request("GET", "phones", {"person": [str(self.ana)]}, {}, {})).body.decode()
        self.assertIn("Phone sync is turned off", html)

    def test_sent_measurements_are_marked_and_changes_to_them_warned_about(self):
        first = self.add_bp("2026-02-01T06:00:00+00:00")
        second = self.add_bp("2026-02-02T06:00:00+00:00")
        third = self.add_weight("2026-02-03T06:00:00+00:00")
        db.assign(self.conn, [first, second, third], self.ana)
        link_id, token = db.create_link(self.conn, self.ana, "Ana's iPhone")
        link = db.get_link(self.conn, link_id)
        self.assertIn("<td>—</td>", self.text(self.get(f"measurement?id={first}")).split("Sent to")[1][:40])
        db.mark_delivered(self.conn, link, first, "blood_pressure")
        db.mark_delivered(self.conn, link, first, "heart_rate")
        db.mark_delivered(self.conn, link, third, "weight")
        detail = self.text(self.get(f"measurement?id={first}"))
        self.assertRegex(detail, r"Sent to</th><td>Ana&#x27;s iPhone \(20\d\d-")

        # Moving a sent measurement to someone else, or to nobody, is warned about.
        page = self.follow(self.post("assign", {"ids": [first, second], "person_id": self.boris, "back": "person=all"}))
        self.assertIn("Assigned 2 measurements to Boris. 1 of them was already sent to Ana&#x27;s iPhone.", self.text(page))
        self.assertIn("remove it there by hand, in the Health app.", self.text(page))
        # Assigning an unsent or an unassigned one is not.
        page = self.follow(self.post("assign", {"ids": [second], "person_id": self.ana, "back": "person=all"}))
        self.assertNotIn("already sent", self.text(page))
        page = self.follow(self.post("delete", {"id": third, "back": "person=all"}))
        self.assertIn("Measurement deleted. It was already sent to Ana&#x27;s iPhone.", self.text(page))
        page = self.follow(self.post("delete", {"id": second, "back": "person=all"}))
        self.assertNotIn("already sent", self.text(page))


class PurgeAgainstFakeHaTests(unittest.IsolatedAsyncioTestCase):
    """The purge removes both stores Home Assistant keeps: the state history
    and the long-term statistics."""

    ROW = {"start": 1767225600000, "mean": 120.0, "min": 118.0, "max": 124.0}

    async def asyncSetUp(self):
        self.fake = FakeHA()
        await self.fake.start()
        self.addAsyncCleanup(self.fake.stop)
        # Statistics as Home Assistant would hold them: for the cuff's
        # sensors, and for a sensor the app has nothing to do with.
        self.fake.statistics = {
            "sensor.cuff_systolic": [self.ROW],
            "sensor.cuff_pulse_pressure": [self.ROW],
            "sensor.unrelated_power": [self.ROW],
        }
        self.case = SettingsPageTests("test_purge_requires_the_confirmation_box")
        self.case.ha_url = self.fake.url
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        # A flag is a binary sensor: it has history to purge but no statistics.
        config = dict(DEVICE_CONFIG, metrics=dict(DEVICE_CONFIG["metrics"], irregular_pulse="binary_sensor.cuff_irregular_pulse"))
        db.update_device(self.case.conn, self.case.cuff, name="Cuff", config=config)
        self.entities = [
            "binary_sensor.cuff_irregular_pulse",
            "sensor.cuff_measured_at",
            "sensor.cuff_pulse_pressure",
            "sensor.cuff_systolic",
        ]

    async def purge(self) -> str:
        response = await asyncio.to_thread(self.case.post, "purge", {"confirm": "yes"})
        page = await asyncio.to_thread(self.case.follow, response)
        return self.case.text(page)

    async def test_purge_removes_history_and_long_term_statistics(self):
        html = await self.purge()
        self.assertIn("to purge the history of 4 entities; it does that in the background.", html)
        self.assertIn("Long-term statistics of 2 sensors were removed.", html)
        self.assertIn('class="flash ok"', html)
        self.assertEqual(
            self.fake.service_calls,
            [{"domain": "recorder", "service": "purge_entities", "data": {"entity_id": self.entities, "keep_days": 0}}],
        )
        # Only sensors are sent, and nothing else in Home Assistant is touched.
        self.assertEqual(self.fake.statistics_cleared, [[e for e in self.entities if e.startswith("sensor.")]])
        self.assertEqual(sorted(self.fake.statistics), ["sensor.unrelated_power"])

        # Purging again finds nothing left.
        html = await self.purge()
        self.assertIn("They had no long-term statistics.", html)

    async def test_statistics_failure_is_reported_and_history_is_still_purged(self):
        self.fake.fail_commands = {"recorder/clear_statistics"}
        html = await self.purge()
        self.assertIn('class="flash error"', html)
        self.assertIn("Clearing their long-term statistics failed: recorder/clear_statistics failed: clear_statistics timed out.", html)
        self.assertIn("Try again in a minute.", html)
        self.assertEqual(len(self.fake.service_calls), 1)
        self.assertIn("sensor.cuff_systolic", self.fake.statistics)

    async def test_statistics_are_cleared_even_when_they_cannot_be_counted(self):
        self.fake.fail_commands = {"recorder/statistics_during_period"}
        html = await self.purge()
        self.assertIn("Their long-term statistics were cleared.", html)
        self.assertEqual(sorted(self.fake.statistics), ["sensor.unrelated_power"])

    async def test_statistics_that_survive_are_reported(self):
        # A Home Assistant that says yes but keeps the rows.
        self.fake.statistics_cleared = _Discard(self.fake)
        html = await self.purge()
        self.assertIn('class="flash error"', html)
        self.assertIn("Long-term statistics of 2 sensors are still there.", html)

    async def test_clear_statistics_counts_before_and_after(self):
        from app import ha

        ids = ["sensor.cuff_systolic", "sensor.never_had_any"]
        ws_url = self.fake.url.replace("http://", "ws://") + "/api/websocket"
        self.assertEqual(await asyncio.to_thread(ha.clear_statistics, ws_url, DEFAULT_TOKEN, ids), (1, 0))
        self.assertEqual(await asyncio.to_thread(ha.clear_statistics, ws_url, DEFAULT_TOKEN, ids), (0, 0))
        self.assertEqual(await asyncio.to_thread(ha.clear_statistics, ws_url, DEFAULT_TOKEN, []), (0, 0))
        with self.assertRaises(ha.HaError):
            await asyncio.to_thread(ha.clear_statistics, ws_url, "wrong-token", ids)
        with self.assertRaisesRegex(ha.HaError, "cannot reach Home Assistant"):
            await asyncio.to_thread(ha.clear_statistics, "ws://127.0.0.1:9/api/websocket", DEFAULT_TOKEN, ids)


class _Discard(list):
    """Stands in for the fake's record of clear commands and puts back
    whatever a command removed, like a recorder that did not do the work."""

    def __init__(self, fake):
        super().__init__()
        self._fake = fake
        self._keep = dict(fake.statistics)

    def append(self, ids):
        super().append(ids)
        # The fake pops the ids right after recording them; restore them once
        # this handler has returned.
        asyncio.get_running_loop().call_soon(self._fake.statistics.update, self._keep)


class HttpServerTests(WebTestCase):
    def serve(self, **changes):
        import dataclasses

        app = WebApp(dataclasses.replace(self.config, **changes), self.status)
        server = make_server(app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(5)

        self.addCleanup(stop)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def test_pages_over_http_with_relative_links_only(self):
        self.add_bp("2026-02-01T06:00:00+00:00")
        base = self.serve()
        for path in ("/", "/?person=all", "/people", "/devices", "/device?id=dev-plug", "/settings", "/purge", "/measurement?id=1"):
            with urllib.request.urlopen(base + path) as response:
                html = response.read().decode("utf-8")
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
            targets = re.findall(r'(?:href|action|src)="([^"]*)"', html)
            self.assertTrue(targets, path)
            for target in targets:
                # Anything absolute would escape the ingress path prefix.
                self.assertFalse(target.startswith("/") or "://" in target, f"{path}: {target}")
        with urllib.request.urlopen(base + "/static/style.css") as response:
            self.assertIn("text/css", response.headers["Content-Type"])
        with urllib.request.urlopen(base + "/static/app.js") as response:
            self.assertIn("javascript", response.headers["Content-Type"])
        for missing in ("/static/../web.py", "/static/nope.css", "/nope"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(base + missing)
            self.assertEqual(caught.exception.code, 404)

    def test_post_redirect_over_http(self):
        base = self.serve()
        request = urllib.request.Request(base + "/people", data=urlencode({"action": "create", "name": "Ana"}).encode())
        with urllib.request.urlopen(request) as response:  # urllib follows the relative redirect
            self.assertTrue(response.url.startswith(base + "/people?msg="), response.url)
            self.assertIn("Added Ana.", response.read().decode("utf-8"))

    def test_chunked_form_body(self):
        import http.client

        base = self.serve()
        connection = http.client.HTTPConnection(urlsplit(base).netloc, timeout=5)
        self.addCleanup(connection.close)
        # A generator body makes http.client send Transfer-Encoding: chunked.
        connection.request(
            "POST",
            "/people",
            body=(part for part in (b"action=create&na", b"me=Chunky")),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        response = connection.getresponse()
        self.assertEqual(response.status, 303)
        self.assertEqual([p["name"] for p in db.list_people(self.conn)], ["Chunky"])

    def test_only_allowed_clients_are_served(self):
        base = self.serve(allowed_clients=frozenset({"172.30.32.2"}))
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(base + "/")
        self.assertEqual(caught.exception.code, 403)

    def test_wrong_method_and_oversized_form(self):
        base = self.serve()
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(urllib.request.Request(base + "/settings", data=b"a=1"))
        self.assertEqual(caught.exception.code, 405)
        # Announce a form one byte over the limit, but send only a little of
        # it: the server refuses on the announced size without reading, and
        # a megabyte still in flight could be cut off before the answer.
        import http.client

        connection = http.client.HTTPConnection(urlsplit(base).netloc, timeout=5)
        self.addCleanup(connection.close)
        connection.putrequest("POST", "/people")
        connection.putheader("Content-Length", str(1024 * 1024 + 1))
        connection.endheaders()
        connection.send(b"action=create")
        self.assertEqual(connection.getresponse().status, 413)
        self.assertEqual(db.list_people(self.conn), [])


if __name__ == "__main__":
    unittest.main()
