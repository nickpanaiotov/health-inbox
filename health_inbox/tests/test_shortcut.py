"""The "Health Inbox" shortcut in the repository, run against the app."""

from __future__ import annotations

import plistlib
import unittest
from pathlib import Path

from app import db
from app.sync import SHORTCUT_LINK, SHORTCUT_NAME, connect_link, make_sync_server
from tests import test_sync
from tests.fake_phone import FakePhone, sync_url
from tests.shortcut_runner import PREFIX, ShortcutRunner

FILE = Path(__file__).resolve().parents[2] / "shortcut" / "Health Inbox.unsigned.shortcut"


def walk(value):
    """Every dictionary inside a nested structure."""
    if isinstance(value, dict):
        yield value
        for inner in value.values():
            yield from walk(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from walk(inner)


@unittest.skipUnless(FILE.exists(), "the shortcut folder is not part of this checkout")
class ShortcutTests(test_sync.SyncTestCase):
    """Runs the real list of actions; only the iPhone itself is stood in for."""

    serve = test_sync.SyncServerTests.serve

    def setUp(self):
        super().setUp()
        self.workflow = plistlib.loads(FILE.read_bytes())
        self.base = self.serve(make_sync_server, self.app)
        self.address = f"{self.base}/s/{self.token}"

    def phone(self, scan=True):
        return ShortcutRunner(self.workflow, scan=(lambda: self.address) if scan else None)

    def test_first_run_scans_the_code_keeps_it_and_stores_everything_once(self):
        phone = self.phone()
        self.assertEqual(phone.run(), 3)
        self.assertEqual(phone.scans, 1)
        self.assertEqual(phone.storage, {"address": self.address})
        by_type = {sample["type"]: sample for sample in phone.health}
        self.assertEqual(by_type["Weight"]["quantity"], {"value": 72.4, "unit": "kg"})
        self.assertEqual(by_type["Weight"]["date"], "2026-02-04T08:30:00+02:00")
        self.assertEqual(by_type["Heart Rate"]["quantity"], {"value": 64, "unit": "count/min"})
        pressure = next(sample for kind, sample in by_type.items() if "Blood Pressure" in kind)
        self.assertEqual((pressure["quantity"]["value"], pressure["second"]["value"]), (128, 82))
        # Both in mmHg. A first version had Pa for the systolic value, and
        # Apple Health stored 128 as 1.
        self.assertEqual((pressure["quantity"]["unit"], pressure["second"]["unit"]), ("mmHg", "mmHg"))
        self.assertEqual(pressure["date"], "2026-02-03T08:09:00+02:00")
        # One fetch, then one acknowledgement per sample, and the app has them all.
        self.assertEqual(len(phone.requests), 4)
        self.assertEqual(len(db.delivered_samples(self.conn, self.link)), 3)
        # Later runs, as from an automation, read what was kept: no camera, nothing twice.
        self.assertEqual(phone.run(), 0)
        self.assertEqual(phone.scans, 1)
        db.assign(self.conn, [self.unassigned], self.ana)
        self.assertEqual(phone.run(), 2)
        self.assertEqual(phone.scans, 1)

    def test_it_stores_what_the_scripted_phone_stores(self):
        expected = FakePhone(self.address)
        expected.run()
        for link_id in (self.link,):
            self.conn.execute("DELETE FROM sync_delivery WHERE link_id = ?", (link_id,))
            self.conn.commit()
        phone = self.phone()
        phone.run()
        seen = sorted(
            (sample["quantity"]["value"], sample.get("second", {}).get("value"), sample["date"]) for sample in phone.health
        )
        wanted = sorted(
            (sample.get("value", sample.get("systolic")), sample.get("diastolic"), sample["date"])
            for _, sample in expected.health
        )
        self.assertEqual(seen, wanted)

    def test_the_connect_button_hands_it_the_address(self):
        phone = self.phone(scan=False)  # the camera must not be needed
        self.assertEqual(phone.run(sync_url(connect_link(self.address))), 3)
        self.assertEqual(phone.storage, {"address": self.address})
        self.assertEqual(phone.run(), 0)
        # A new address handed in later replaces the kept one.
        _, other = db.create_link(self.conn, self.boris, "Boris's phone")
        self.assertEqual(phone.run(f"{self.base}/s/{other}"), 1)
        self.assertEqual(phone.storage, {"address": f"{self.base}/s/{other}"})

    def test_a_disconnected_phone_drops_its_code_and_asks_for_a_new_one(self):
        phone = self.phone()
        phone.run()
        db.delete_link(self.conn, self.link)
        self.assertEqual(phone.run(), 0)
        self.assertEqual(phone.storage, {})  # dropped, and it stopped there
        self.assertEqual(phone.scans, 1)
        self.assertEqual(len(phone.requests), 5)
        # Connected again: the next run opens the camera for the new code.
        _, token = db.create_link(self.conn, self.ana, "Ana's iPhone again")
        self.address = f"{self.base}/s/{token}"
        self.assertEqual(phone.run(), 3)
        self.assertEqual(phone.scans, 2)

    def test_an_interrupted_run_resumes_without_duplicates(self):
        phone = self.phone()
        real_fetch, calls = phone._fetch, []

        def flaky(url):
            calls.append(url)
            if len(calls) == 3:
                raise ConnectionError("the phone left the Wi-Fi")
            return real_fetch(url)

        phone._fetch = flaky
        with self.assertRaises(ConnectionError):
            phone.run()
        phone._fetch = real_fetch
        phone.health.clear()
        # The sample whose acknowledgement was lost comes once more; the rest once.
        self.assertEqual(phone.run(), 2)
        self.assertEqual(len(db.delivered_samples(self.conn, self.link)), 3)

    def test_the_file_is_sound_and_holds_nothing_of_one_household(self):
        actions = self.workflow["WFWorkflowActions"]
        made, open_groups = set(), []
        for action in actions:
            self.assertTrue(action["WFWorkflowActionIdentifier"].startswith(PREFIX))
            parameters = action["WFWorkflowActionParameters"]
            for inner in walk(parameters):
                if "OutputUUID" in inner:
                    self.assertIn(inner["OutputUUID"], made)  # only what an earlier step made
            if "UUID" in parameters:
                made.add(parameters["UUID"])
            if "GroupingIdentifier" in parameters:
                if parameters["WFControlFlowMode"] == 0:
                    open_groups.append(parameters["GroupingIdentifier"])
                else:
                    self.assertEqual(open_groups.pop(), parameters["GroupingIdentifier"])
        self.assertEqual(open_groups, [])
        text = FILE.read_text(encoding="utf-8").split("<plist", 1)[1]
        for telltale in ("http", "://", "192.168", ".local", "/s/"):
            self.assertNotIn(telltale, text)
        self.assertEqual(self.workflow["WFWorkflowImportQuestions"], [])
        self.assertEqual(SHORTCUT_NAME, "Health Inbox")
        self.assertRegex(SHORTCUT_LINK, r"^https://www\.icloud\.com/shortcuts/[0-9a-f]{32}$")


if __name__ == "__main__":
    unittest.main()
