"""Phone sync: what a linked phone is offered, and what it may acknowledge."""

import dataclasses
import json
import os
import tempfile
import threading
import unittest
import urllib.error
from unittest import mock

from app import config as config_module
from app import db, sync
from app.db import MetricValue
from app.ingest import Status
from app.sync import Page, SyncApp, connect_link, make_sync_server
from app.web import WebApp, make_server
from tests.fake_phone import FakePhone, fetch

HOST = "ha.test:8098"


class SyncTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db_path = os.path.join(folder.name, "health.db")
        self.conn = db.connect(self.db_path)
        self.addCleanup(self.conn.close)
        db.migrate(self.conn)
        self.config = config_module.Config(
            ha_url="http://ha.invalid:8123",
            ha_token="t",
            db_path=self.db_path,
            host="127.0.0.1",
            port=0,
            allowed_clients=frozenset(),
            log_level="INFO",
            sync_host="127.0.0.1",
            sync_port=0,
        )
        self.status = Status()
        self.status.update(time_zone="Europe/Sofia")
        self.app = SyncApp(self.config, self.status)
        self.cuff = db.watch_device(self.conn, kind="blood_pressure", name="Cuff", ha_device_id="c", config={})
        self.scale = db.watch_device(self.conn, kind="body_composition", name="Scale", ha_device_id="s", config={})
        self.ana = db.create_person(self.conn, "Ana")
        self.boris = db.create_person(self.conn, "Boris")
        self.pressure = self.add_bp("2026-02-03T06:09:00+00:00", person=self.ana)
        self.weight = self.add_weight("2026-02-04T06:30:00.250000+00:00", person=self.ana)
        self.other = self.add_weight("2026-02-04T07:00:00+00:00", 88.0, person=self.boris)
        self.unassigned = self.add_bp("2026-02-05T06:00:00+00:00")
        self.link, self.token = db.create_link(self.conn, self.ana, "Ana's iPhone")

    def add(self, device, kind, measured_at, values, person=None):
        measurement_id = db.insert_measurement(
            self.conn, device_id=device, kind=kind, measured_at=measured_at, source_key=measured_at, values=values
        )
        if person is not None:
            db.assign(self.conn, [measurement_id], person)
        return measurement_id

    def add_bp(self, measured_at, systolic=128, diastolic=82, pulse=64, person=None, unit="mmHg"):
        values = [MetricValue("systolic", num=systolic, unit=unit), MetricValue("diastolic", num=diastolic, unit=unit),
                  MetricValue("irregular_pulse", num=1)]
        if pulse is not None:
            values.append(MetricValue("pulse", num=pulse, unit="bpm"))
        return self.add(self.cuff, "blood_pressure", measured_at, values, person)

    def add_weight(self, measured_at, weight=72.4, person=None, unit="kg"):
        values = [MetricValue("weight", num=weight, unit=unit), MetricValue("impedance", num=498, unit="Ω")]
        return self.add(self.scale, "body_composition", measured_at, values, person)

    def listing(self, token=None):
        status, answer = self.app.handle("GET", f"/s/{token or self.token}", HOST)
        self.assertEqual(status, 200, answer)
        return answer

    def ack(self, measurement_id, sample, token=None, method="GET"):
        return self.app.handle(method, f"/s/{token or self.token}/ack/{measurement_id}/{sample}", HOST)


class ListingTests(SyncTestCase):
    def test_a_phone_is_offered_its_persons_measurements_as_samples(self):
        answer = self.listing()
        base = f"http://{HOST}/s/{self.token}/ack"
        self.assertEqual(
            answer,
            {
                "person": "Ana",
                "phone": "Ana's iPhone",
                # Times carry the offset of the Home Assistant time zone.
                "weight": [{"value": 72.4, "unit": "kg", "date": "2026-02-04T08:30:00+02:00", "ack": f"{base}/{self.weight}/weight"}],
                "blood_pressure": [{"systolic": 128, "diastolic": 82, "date": "2026-02-03T08:09:00+02:00", "ack": f"{base}/{self.pressure}/blood_pressure"}],
                "heart_rate": [{"value": 64, "unit": "bpm", "date": "2026-02-03T08:09:00+02:00", "ack": f"{base}/{self.pressure}/heart_rate"}],
                "count": 3,
                "more": False,
            },
        )
        # Whole numbers stay whole, and nothing of Boris or unassigned leaks in.
        self.assertIsInstance(answer["blood_pressure"][0]["systolic"], int)
        self.assertNotIn("88", json.dumps(answer))
        self.assertNotIn("impedance", json.dumps(answer))

    def test_acknowledged_samples_are_not_offered_again(self):
        self.assertEqual(self.ack(self.pressure, "blood_pressure"), (200, {"ok": True}))
        answer = self.listing()
        self.assertEqual((answer["blood_pressure"], answer["count"]), ([], 2))
        self.assertEqual(self.ack(self.pressure, "blood_pressure", method="POST"), (200, {"ok": True}))  # again: harmless
        self.ack(self.pressure, "heart_rate")
        self.ack(self.weight, "weight")
        self.assertEqual(self.listing()["count"], 0)
        self.assertEqual(db.list_links(self.conn, self.ana)[0]["measurements_sent"], 2)

    def test_a_phone_can_only_acknowledge_what_it_was_offered(self):
        for measurement_id, sample in ((self.other, "weight"), (self.unassigned, "blood_pressure"), (9999, "weight")):
            self.assertEqual(self.ack(measurement_id, sample)[0], 404)
        self.assertEqual(self.ack(self.weight, "steps")[0], 404)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM sync_delivery").fetchone()[0], 0)

    def test_unknown_tokens_and_paths_get_the_same_answer(self):
        for method, path in (("GET", "/s/not-a-token"), ("GET", f"/s/{self.token}x"), ("GET", "/"), ("GET", "/people"),
                             ("GET", f"/x/{self.token}"), ("PUT", f"/s/{self.token}"), ("POST", f"/s/{self.token}"),
                             ("GET", f"/s/{self.token}/ack/1"), ("GET", f"/s/{self.token}/other")):
            self.assertEqual(self.app.handle(method, path, HOST), (404, {"error": "not found"}), (method, path))
        self.assertEqual(self.app.handle("GET", f"/s/{self.token}", "evil host/")[0], 400)

    def test_newly_assigned_and_reassigned_measurements(self):
        db.assign(self.conn, [self.unassigned], self.ana)
        self.assertEqual(len(self.listing()["blood_pressure"]), 2)
        db.assign(self.conn, [self.unassigned, self.pressure], self.boris)
        answer = self.listing()
        self.assertEqual((answer["blood_pressure"], answer["heart_rate"], answer["count"]), ([], [], 1))

    def test_a_link_without_history_starts_now(self):
        _, token = db.create_link(self.conn, self.ana, "Tablet", include_history=False)
        self.assertEqual(self.listing(token)["count"], 0)
        later = self.add_weight("2099-01-01T06:00:00+00:00", 70.0, person=self.ana)
        answer = self.listing(token)
        self.assertEqual([entry["ack"].rsplit("/", 2)[1] for entry in answer["weight"]], [str(later)])
        # The other phone of the same person keeps its own record of what it has.
        self.assertEqual(self.listing()["count"], 4)

    def test_units_and_missing_values(self):
        pounds = self.add_weight("2026-03-01T06:00:00+00:00", 160.0, person=self.ana, unit="lb")
        self.add_bp("2026-03-02T06:00:00+00:00", 17.0, 11.0, person=self.ana, unit="kPa")  # not sent as mmHg
        no_pulse = self.add_bp("2026-03-03T06:00:00+00:00", 120, 80, pulse=None, person=self.ana)
        self.add(self.scale, "body_composition", "2026-03-04T06:00:00+00:00", [MetricValue("impedance", num=500)], self.ana)
        self.add(self.cuff, "temperature", "2026-03-05T06:00:00+00:00", [MetricValue("temperature", num=36.8)], self.ana)
        answer = self.listing()
        by_id = {entry["ack"].rsplit("/", 2)[1]: entry for entry in answer["weight"]}
        self.assertEqual(by_id[str(pounds)]["value"], 72.57)
        self.assertEqual(by_id[str(pounds)]["unit"], "kg")
        self.assertEqual([e["ack"].rsplit("/", 2)[1] for e in answer["blood_pressure"]], [str(self.pressure), str(no_pulse)])
        # The kPa reading has a pulse, which is still a valid heart rate.
        self.assertEqual(len(answer["heart_rate"]), 2)
        self.assertEqual(answer["count"], 6)

    def test_a_phone_far_behind_catches_up_in_portions(self):
        with mock.patch.object(sync, "MAX_SAMPLES", 2):
            first = self.listing()
            self.assertEqual((first["count"], first["more"]), (2, True))
            # Oldest first: the blood pressure reading and its heart rate.
            self.assertEqual((len(first["blood_pressure"]), len(first["heart_rate"]), len(first["weight"])), (1, 1, 0))
            self.ack(self.pressure, "blood_pressure")
            self.ack(self.pressure, "heart_rate")
            second = self.listing()
            self.assertEqual((second["count"], second["more"], len(second["weight"])), (1, False, 1))

    def test_last_fetch_is_recorded_and_removal_revokes(self):
        self.assertIsNone(db.get_link(self.conn, self.link)["last_seen_at"])
        self.listing()
        self.assertIsNotNone(db.get_link(self.conn, self.link)["last_seen_at"])
        self.assertTrue(db.delete_link(self.conn, self.link))
        self.assertEqual(self.app.handle("GET", f"/s/{self.token}", HOST)[0], 404)
        self.assertEqual(self.ack(self.weight, "weight")[0], 404)

    def test_only_a_hash_of_the_token_is_stored(self):
        self.conn.commit()
        with open(self.db_path, "rb") as fh:
            self.assertNotIn(self.token.encode(), fh.read())
        self.assertEqual(len(db.get_link(self.conn, self.link)["token_hash"]), 64)
        self.assertGreaterEqual(len(self.token), 43)
        other_link, other_token = db.create_link(self.conn, self.ana, "Second phone")
        self.assertNotEqual(self.token, other_token)

    def test_link_rules(self):
        for bad in ("", "   ", "x" * 81):
            with self.assertRaises(db.DbError):
                db.create_link(self.conn, self.ana, bad)
        with self.assertRaises(db.DbError):
            db.create_link(self.conn, 999, "Phone")
        self.assertEqual(db.count_links(self.conn), {self.ana: 1})
        # Deleting a measurement or a person takes the delivery records and links along.
        self.ack(self.weight, "weight")
        db.delete_measurement(self.conn, self.weight)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM sync_delivery").fetchone()[0], 0)
        carol = db.create_person(self.conn, "Carol")
        db.create_link(self.conn, carol, "Carol's iPhone")
        db.delete_person(self.conn, carol)
        self.assertEqual(db.count_links(self.conn), {self.ana: 1})


class SyncServerTests(SyncTestCase):
    """The same calls over HTTP, made the way the shortcut makes them."""

    def serve(self, factory, app):
        server = factory(app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(5)

        self.addCleanup(stop)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def test_a_phone_stores_everything_once(self):
        base = self.serve(make_sync_server, self.app)
        phone = FakePhone(f"{base}/s/{self.token}")
        self.assertEqual(phone.run(), 3)
        self.assertEqual(
            phone.health,
            [
                ("weight", {"value": 72.4, "unit": "kg", "date": "2026-02-04T08:30:00+02:00"}),
                ("blood_pressure", {"systolic": 128, "diastolic": 82, "date": "2026-02-03T08:09:00+02:00"}),
                ("heart_rate", {"value": 64, "unit": "bpm", "date": "2026-02-03T08:09:00+02:00"}),
            ],
        )
        self.assertEqual(phone.run(), 0)  # nothing twice
        db.assign(self.conn, [self.unassigned], self.ana)
        self.assertEqual(phone.run(), 2)
        self.assertEqual(len(phone.health), 5)

    def test_an_interrupted_run_resumes_without_duplicates(self):
        base = self.serve(make_sync_server, self.app)
        phone = FakePhone(f"{base}/s/{self.token}")
        self.assertEqual(phone.run(fail_after=1), 1)  # the phone left the Wi-Fi
        self.assertEqual(phone.run(), 2)
        self.assertEqual(sorted(name for name, _ in phone.health), ["blood_pressure", "heart_rate", "weight"])

    def test_the_sync_port_serves_nothing_else_and_the_ui_port_no_sync(self):
        sync_base = self.serve(make_sync_server, self.app)
        ui_base = self.serve(make_server, WebApp(dataclasses.replace(self.config), self.status))
        for path in ("/", "/people", "/settings", "/health.db", "/export.csv?person=all", "/static/style.css"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                fetch(sync_base + path)
            self.assertEqual(caught.exception.code, 404)
            self.assertEqual(json.loads(caught.exception.read()), {"error": "not found"})
            caught.exception.close()
        with self.assertRaises(urllib.error.HTTPError) as caught:
            fetch(f"{ui_base}/s/{self.token}")
        self.assertEqual(caught.exception.code, 404)
        caught.exception.close()

    def test_a_browser_that_opens_the_code_gets_a_page_for_the_shortcut(self):
        # Scanning the pairing code with the Camera opens it in a browser.
        status, page = self.app.handle("GET", f"/s/{self.token}", HOST, browser=True)
        self.assertEqual(status, 200)
        self.assertIsInstance(page, Page)
        link = connect_link(f"http://{HOST}/s/{self.token}")
        self.assertEqual(
            link, "shortcuts://run-shortcut?name=Health%20Inbox&input=text&text=http%3A%2F%2Fha.test%3A8098%2Fs%2F" + self.token
        )
        self.assertIn(f'href="{link.replace("&", "&amp;")}"', page)
        self.assertIn("<strong>Ana&#x27;s iPhone</strong>", page)
        # The page first offers the shortcut itself, then to connect.
        self.assertLess(page.index(f'href="{sync.SHORTCUT_LINK}"'), page.index("Connect this phone"))
        self.assertNotIn("72.4", page)  # no measurement is shown
        # Looking at the page is not a fetch.
        self.assertIsNone(db.get_link(self.conn, self.link)["last_seen_at"])
        self.assertEqual(len(self.listing()["weight"]), 1)
        # A browser learns no more than the shortcut about anything else.
        self.assertEqual(self.app.handle("GET", "/s/nope", HOST, browser=True), (404, {"error": "not found"}))
        self.assertEqual(self.app.handle("GET", "/", HOST, browser=True), (404, {"error": "not found"}))
        self.assertEqual(self.ack(self.weight, "weight"), (200, {"ok": True}))

    def test_links_follow_the_scheme_the_phone_came_in_by(self):
        ack = lambda answer: answer["weight"][0]["ack"]  # noqa: E731
        self.assertTrue(ack(self.listing()).startswith(f"http://{HOST}/s/{self.token}/ack/"))
        # A reverse proxy that says it took the request over https.
        status, answer = self.app.handle("GET", f"/s/{self.token}", "health.example.com", scheme="https")
        self.assertTrue(ack(answer).startswith(f"https://health.example.com/s/{self.token}/ack/"), ack(answer))
        _, page = self.app.handle("GET", f"/s/{self.token}", "health.example.com", browser=True, scheme="https")
        self.assertIn("text=https%3A%2F%2Fhealth.example.com%2Fs%2F" + self.token, page)
        # A proxy that says nothing: the address the owner saved settles it,
        # for that address only.
        db.set_setting(self.conn, sync.ADDRESS_SETTING, "https://ha.example.com:8443")
        _, answer = self.app.handle("GET", f"/s/{self.token}", "HA.example.com:8443")
        self.assertTrue(ack(answer).startswith("https://HA.example.com:8443/s/"), ack(answer))
        _, answer = self.app.handle("GET", f"/s/{self.token}", "192.168.1.20:8098")
        self.assertTrue(ack(answer).startswith("http://192.168.1.20:8098/s/"), ack(answer))

    def test_forwarded_headers_of_a_reverse_proxy(self):
        import http.client
        from urllib.parse import urlsplit

        base = self.serve(make_sync_server, self.app)
        local = urlsplit(base).netloc
        cases = (
            ({"X-Forwarded-Proto": "https", "Host": "health.example.com"}, "https://health.example.com/s/"),
            ({"X-Forwarded-Proto": "https, http", "X-Forwarded-Host": "health.example.com, inner", "Host": "10.0.0.9:8098"},
             "https://health.example.com/s/"),
            ({"X-Forwarded-Proto": "HTTPS", "Host": "ha.example.com:8443"}, "https://ha.example.com:8443/s/"),
            ({"X-Forwarded-Proto": "javascript", "X-Forwarded-Host": "evil host/", "Host": local}, f"http://{local}/s/"),
            ({"Host": local}, f"http://{local}/s/"),
        )
        for headers, expected in cases:
            with self.subTest(headers=headers):
                connection = http.client.HTTPConnection(local, timeout=5)
                connection.putrequest("GET", f"/s/{self.token}", skip_host=True)
                for name, value in headers.items():
                    connection.putheader(name, value)
                connection.endheaders()
                response = connection.getresponse()
                answer = json.loads(response.read())
                connection.close()
                self.assertTrue(answer["weight"][0]["ack"].startswith(expected), answer["weight"][0]["ack"])

    def test_addresses_an_owner_may_type(self):
        for typed, expected in (
            ("https://health.example.com", "https://health.example.com"),
            (" HTTPS://Ha.Example.com:8443/ ", "https://ha.example.com:8443"),
            ("http://192.168.1.20", "http://192.168.1.20"),
            ("192.168.1.20", "http://192.168.1.20:8098"),
            ("homeassistant.local:9100", "http://homeassistant.local:9100"),
        ):
            self.assertEqual(sync.parse_address(typed, 8098), expected, typed)
        for typed in ("", "https://", "ftp://x", "https://a b", "https://x/path", "https://x?y=1", "https://u:p@x",
                      "x:99999", "https://x:0", "http://[::1]:8098", "javascript:alert(1)"):
            self.assertIsNone(sync.parse_address(typed, 8098), typed)

    def test_only_a_browser_is_given_the_page(self):
        import http.client
        from urllib.parse import urlsplit

        base = self.serve(make_sync_server, self.app)
        safari = "Mozilla/5.0 (iPhone; CPU iPhone OS 27_0 like Mac OS X) AppleWebKit/605.1.15 Version/27.0 Mobile Safari/604.1"
        cases = (
            ({"Accept": "text/html,application/xhtml+xml,*/*;q=0.8", "User-Agent": safari}, "text/html"),
            # What the shortcut sends, and anything short of a browser.
            ({"Accept": "*/*", "User-Agent": "Shortcuts/3607 CFNetwork/3860 Darwin/27.0"}, "application/json"),
            ({"Accept": "text/html", "User-Agent": "BackgroundShortcutRunner/3607 CFNetwork/3860"}, "application/json"),
            ({"Accept": "*/*", "User-Agent": safari}, "application/json"),
            ({}, "application/json"),
        )
        for headers, expected in cases:
            with self.subTest(headers=headers):
                connection = http.client.HTTPConnection(urlsplit(base).netloc, timeout=5)
                connection.request("GET", f"/s/{self.token}", headers=headers)
                response = connection.getresponse()
                body = response.read().decode("utf-8")
                connection.close()
                self.assertEqual(response.status, 200)
                self.assertIn(expected, response.headers["Content-Type"])
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                if expected == "text/html":
                    self.assertIn("default-src 'none'", response.headers["Content-Security-Policy"])
                    self.assertIn("Connect this phone", body)
                else:
                    self.assertEqual(json.loads(body)["phone"], "Ana's iPhone")

    def test_the_token_is_never_logged(self):
        base = self.serve(make_sync_server, self.app)
        with self.assertLogs("app", level="DEBUG") as logs:
            FakePhone(f"{base}/s/{self.token}").run()
        self.assertTrue(logs.output)
        self.assertNotIn(self.token, "\n".join(logs.output))

    def test_headers_and_oversized_bodies(self):
        import http.client
        from urllib.parse import urlsplit

        base = self.serve(make_sync_server, self.app)
        connection = http.client.HTTPConnection(urlsplit(base).netloc, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", f"/s/{self.token}")
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn("application/json", response.headers["Content-Type"])
        response.read()
        connection.close()
        connection.putrequest("POST", f"/s/{self.token}/ack/{self.weight}/weight")
        connection.putheader("Content-Length", "70000")
        connection.endheaders()
        self.assertEqual(connection.getresponse().status, 413)


if __name__ == "__main__":
    unittest.main()
