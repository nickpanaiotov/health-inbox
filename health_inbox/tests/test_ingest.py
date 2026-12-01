"""End-to-end ingestion against the fake Home Assistant."""

import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from app import config as config_module
from app import db, ingest, sources
from tests.fake_ha import DEFAULT_TOKEN, FakeHA

CUFF = "hem_7600t_e_21e8"
SCALE = "sensor.mi_body_composition_scale_5ab3"
THERMO = "sensor.thermometer_temperature"
CUFF_DEVICE = "fake0omron0device0000000000000001"
SCALE_DEVICE = "fake0scale0device0000000000000002"
THERMO_DEVICE = "fake0thermo0device000000000000003"
ALL_DEVICES = (CUFF_DEVICE, SCALE_DEVICE, THERMO_DEVICE)
KG = {"unit_of_measurement": "kg", "device_class": "weight"}


class IngestTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Short windows keep the test fast; the rules themselves are covered
        # with real timings in test_sources.
        for name, value in (("OMRON_SETTLE_SECONDS", 0.15), ("SCALE_WINDOW_SECONDS", 0.4)):
            patcher = mock.patch.object(sources, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(ingest, "BACKOFF_SECONDS", (0.05,))
        patcher.start()
        self.addCleanup(patcher.stop)

        self.fake = FakeHA()
        await self.fake.start()
        self.addAsyncCleanup(self.fake.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db_path = os.path.join(folder.name, "health.db")
        conn = db.connect(self.db_path)
        db.migrate(conn)
        conn.close()
        self.conn = db.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.stop = asyncio.Event()
        self.task = None

    def watch(self, *ha_device_ids):
        """Put devices on the watch list, as the Devices page does."""
        for ha_device_id in ha_device_ids:
            # Name and kind are placeholders: ingestion fills in what it finds.
            db.watch_device(self.conn, kind="temperature", name="?", ha_device_id=ha_device_id, config={})

    def make_config(self, token=DEFAULT_TOKEN):
        return config_module.Config(
            ha_url=self.fake.url,
            ha_token=token,
            db_path=self.db_path,
            host="127.0.0.1",
            port=0,
            allowed_clients=frozenset(),
            log_level="INFO",
        )

    async def start_ingestor(self, watch=ALL_DEVICES, **kwargs):
        self.watch(*watch)
        self.status = ingest.Status()
        self.ingestor = ingest.Ingestor(self.make_config(**kwargs), self.status)
        self.task = asyncio.create_task(self.ingestor.run(self.stop))
        self.addAsyncCleanup(self.stop_ingestor)

    async def stop_ingestor(self):
        self.stop.set()
        if self.task is not None:
            await asyncio.wait_for(self.task, 5)
            self.task = None

    async def ready(self):
        await asyncio.wait_for(self.ingestor.ready.wait(), 5)

    def stored(self, kind=None):
        filters = db.Filters(person="all", kind=kind or "")
        return list(reversed(db.list_measurements(self.conn, filters)))

    async def until(self, condition, timeout=5.0):
        deadline = asyncio.get_running_loop().time() + timeout
        while not condition():
            if asyncio.get_running_loop().time() > deadline:
                self.fail("condition not met in time")
            await asyncio.sleep(0.02)

    async def take_bp(self, measured_at, systolic, diastolic, pulse, mtype="single", irregular="off"):
        attributes = {"measurement_type": mtype}
        await self.fake.set_state(f"sensor.{CUFF}_systolic", systolic, {**attributes, "unit_of_measurement": "mmHg"})
        await self.fake.set_state(f"sensor.{CUFF}_diastolic", diastolic, {**attributes, "unit_of_measurement": "mmHg"})
        await self.fake.set_state(f"sensor.{CUFF}_pulse", pulse, {**attributes, "unit_of_measurement": "bpm"})
        await self.fake.set_state(f"sensor.{CUFF}_pulse_pressure", systolic - diastolic, attributes)
        await self.fake.set_state(f"sensor.{CUFF}_measured_at", measured_at, {**attributes, "device_class": "timestamp"})
        await self.fake.set_state(f"binary_sensor.{CUFF}_irregular_pulse", irregular, {"device_class": "problem"})

    # --- tests ------------------------------------------------------------

    async def test_catch_up_stores_the_current_state_of_each_device(self):
        # The fixture's impedance followed the weight by 4.75 s, so this test
        # needs the real window.
        with mock.patch.object(sources, "SCALE_WINDOW_SECONDS", 15.0):
            await self.start_ingestor()
            await self.ready()
        stored = self.stored()
        self.assertEqual([m.kind for m in stored], ["body_composition", "blood_pressure"])
        scale, cuff = stored
        self.assertEqual(cuff.measured_at, "2026-01-10T06:28:00+00:00")
        self.assertEqual(cuff.device_name, "HEM-7600T-E 21E8")
        self.assertEqual({m: v.num for m, v in cuff.values.items() if v.num is not None},
                         {"systolic": 121, "diastolic": 79, "pulse": 66, "irregular_pulse": 0, "body_movement": 0, "cuff_fit": 0})
        self.assertEqual(cuff.values["measurement_type"].text, "single")
        # Derived sensors (pulse pressure, MAP, category) are never stored.
        self.assertNotIn("pulse_pressure", cuff.values)
        self.assertEqual(scale.device_name, "Bathroom scale")  # name_by_user wins
        self.assertEqual((scale.values["weight"].num, scale.values["weight"].unit), (70.25, "kg"))
        self.assertEqual((scale.values["impedance"].num, scale.values["impedance"].unit), (512, "Ω"))
        # The thermometer is unavailable: nothing to catch up on.
        self.assertEqual(self.stored("temperature"), [])
        snapshot = self.status.snapshot()
        self.assertTrue(snapshot["connected"])
        self.assertEqual(snapshot["time_zone"], "Europe/Sofia")
        self.assertEqual(snapshot["device_notes"], {})
        # Ingestion replaced the placeholders with what Home Assistant has.
        self.assertEqual(
            {row["ha_device_id"]: (row["name"], row["kind"]) for row in db.list_devices(self.conn)},
            {
                CUFF_DEVICE: ("HEM-7600T-E 21E8", "blood_pressure"),
                SCALE_DEVICE: ("Bathroom scale", "body_composition"),
                THERMO_DEVICE: ("Thermometer", "temperature"),
            },
        )

    async def test_every_home_assistant_device_is_listed_with_its_detected_kind(self):
        await self.start_ingestor(watch=())
        await self.ready()
        self.assertEqual(self.stored(), [])  # nothing is watched, so nothing is ingested
        snapshot = self.status.snapshot()
        self.assertIsNotNone(snapshot["candidates_at"])
        found = {c["id"]: c for c in snapshot["candidates"]}
        self.assertEqual(
            {device_id: (c["name"], c["kind"]) for device_id, c in found.items()},
            {
                CUFF_DEVICE: ("HEM-7600T-E 21E8", "blood_pressure"),
                SCALE_DEVICE: ("Bathroom scale", "body_composition"),
                THERMO_DEVICE: ("Thermometer", "temperature"),
                "fake0other0device": ("Unrelated plug", None),
            },
        )
        self.assertEqual((found[CUFF_DEVICE]["manufacturer"], found[CUFF_DEVICE]["model"]), ("Omron", "HEM-7600T-E"))
        self.assertEqual(found[CUFF_DEVICE]["config"]["metrics"]["systolic"], f"sensor.{CUFF}_systolic")
        self.assertEqual(found["fake0other0device"]["reason"], "no blood pressure, weight or temperature sensor found")
        self.assertIsNone(found["fake0other0device"]["config"])
        self.assertEqual(self.status.candidate(SCALE_DEVICE)["name"], "Bathroom scale")
        self.assertIsNone(self.status.candidate("nope"))
        # Each device carries its sensors, for the page where they are set by hand.
        sensors = {e["entity_id"]: e for e in found[SCALE_DEVICE]["entities"]}
        self.assertEqual(
            {entity_id: (e["used"], e["note"], e["reading"], e["chosen"]) for entity_id, e in sensors.items()},
            {
                f"{SCALE}_weight": ("weight", "", "70.25 kg", ""),
                f"{SCALE}_impedance": ("impedance", "", "512 Ω", ""),
                f"{SCALE}_weight_non_stabilized": ("", "non-stabilized weight", "70.25 kg", ""),
            },
        )
        self.assertEqual([e["entity_id"] for e in found["fake0other0device"]["entities"]], ["sensor.unrelated_power"])

    async def test_a_choice_made_by_hand_makes_an_unsupported_device_supported(self):
        await self.start_ingestor(watch=())
        await self.ready()
        self.assertIsNone(self.status.candidate("fake0other0device")["kind"])
        # What the Sensors page does: save the choice, then ask for a resync.
        self.ingestor.ready.clear()
        db.set_overrides(self.conn, "fake0other0device", {"sensor.unrelated_power": "weight"})
        self.status.request_resync()
        await self.ready()
        plug = self.status.candidate("fake0other0device")
        self.assertEqual(plug["kind"], "body_composition")
        self.assertEqual(plug["entities"][0]["chosen"], "weight")
        self.assertEqual(plug["entities"][0]["used"], "weight")

    async def test_a_device_watched_while_running_is_picked_up_at_once(self):
        await self.start_ingestor(watch=())
        await self.ready()
        connections = self.fake.connections
        # What the Devices page does: write the watch list, then ask for a resync.
        self.ingestor.ready.clear()
        self.watch(CUFF_DEVICE)
        self.status.request_resync()
        await self.ready()
        self.assertEqual(self.fake.connections, connections + 1)
        self.assertEqual([m.kind for m in self.stored()], ["blood_pressure"])  # caught up
        await self.take_bp("2026-02-03T06:09:00+00:00", 128, 82, 64)
        await self.until(lambda: len(self.stored()) == 2)

        # And the other way: after "stop watching", readings are no longer taken.
        self.ingestor.ready.clear()
        db.unwatch_device(self.conn, CUFF_DEVICE)
        self.status.request_resync()
        await self.ready()
        await self.take_bp("2026-02-03T06:30:00+00:00", 120, 80, 60)
        await asyncio.sleep(0.4)
        self.assertEqual(len(self.stored()), 2)

    async def test_sub_device_names_its_parent(self):
        self.fake.devices.append(
            {"id": "fake0user0subdevice", "name": "Ana", "name_by_user": None, "manufacturer": "Omron",
             "model": "HEM-7600T-E", "via_device_id": CUFF_DEVICE}
        )
        await self.start_ingestor(watch=())
        await self.ready()
        self.assertEqual(self.status.candidate("fake0user0subdevice")["via"], "HEM-7600T-E 21E8")
        self.assertEqual(self.status.candidate(CUFF_DEVICE)["via"], "")

    async def test_live_cuff_reading_is_stored_once(self):
        await self.start_ingestor()
        await self.ready()
        await self.take_bp("2026-02-03T08:09:00+02:00", 128, 82, 64, "truread_average", "on")
        await self.until(lambda: len(self.stored("blood_pressure")) == 2)
        reading = self.stored("blood_pressure")[-1]
        self.assertEqual(reading.measured_at, "2026-02-03T06:09:00+00:00")
        self.assertEqual(reading.source_key, "2026-02-03T06:09:00+00:00")
        self.assertEqual((reading.values["systolic"].num, reading.values["diastolic"].num, reading.values["pulse"].num), (128, 82, 64))
        self.assertEqual(reading.values["measurement_type"].text, "truread_average")
        self.assertEqual(reading.values["irregular_pulse"].num, 1)
        self.assertIsNone(reading.person_id)

        # The next poll reports the same record again: nothing new.
        await self.fake.set_state(f"sensor.{CUFF}_measured_at", "2026-02-03T08:09:00+02:00",
                                  {"measurement_type": "truread_average", "device_class": "timestamp", "poll": 2})
        await asyncio.sleep(0.4)
        self.assertEqual(len(self.stored("blood_pressure")), 2)

    async def test_reconnect_catches_up_without_duplicates(self):
        await self.start_ingestor()
        await self.ready()
        await self.take_bp("2026-02-03T06:09:00+00:00", 128, 82, 64)
        await self.until(lambda: len(self.stored()) == 3)

        self.ingestor.ready.clear()
        await self.fake.drop_clients()
        # A reading taken while the app is disconnected is picked up by catch-up.
        await self.take_bp("2026-02-03T06:20:00+00:00", 124, 80, 66)
        await self.ready()
        self.assertEqual(self.fake.connections, 2)
        self.assertEqual([m.measured_at for m in self.stored("blood_pressure")],
                         ["2026-01-10T06:28:00+00:00", "2026-02-03T06:09:00+00:00", "2026-02-03T06:20:00+00:00"])
        self.assertEqual(len(self.stored("body_composition")), 1)

    async def test_deleted_measurement_stays_deleted_after_reconnect(self):
        await self.start_ingestor()
        await self.ready()
        for measurement in self.stored():
            db.delete_measurement(self.conn, measurement.id)
        self.ingestor.ready.clear()
        await self.fake.drop_clients()
        await self.ready()
        self.assertEqual(self.stored(), [])

    async def test_scale_with_and_without_impedance(self):
        await self.start_ingestor()
        await self.ready()
        await self.fake.set_state(f"{SCALE}_weight_non_stabilized", 55.1, KG)
        await self.fake.set_state(f"{SCALE}_weight", 72.4, KG)
        await asyncio.sleep(0.1)
        await self.fake.set_state(f"{SCALE}_impedance", 498, {"unit_of_measurement": "Ω"})
        await self.until(lambda: len(self.stored("body_composition")) == 2)
        with_impedance = self.stored("body_composition")[-1]
        self.assertEqual(with_impedance.values["weight"].num, 72.4)
        self.assertEqual(with_impedance.values["impedance"].num, 498)
        self.assertEqual(with_impedance.measured_at, self.fake.states[f"{SCALE}_weight"]["last_changed"])

        await self.fake.set_state(f"{SCALE}_weight", 58.15, KG)
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.stored("body_composition")), 2)  # window still open
        await self.until(lambda: len(self.stored("body_composition")) == 3)
        self.assertEqual(set(self.stored("body_composition")[-1].values), {"weight"})

    async def test_restored_scale_value_after_ha_restart_is_not_a_new_weighing(self):
        await self.start_ingestor()
        await self.ready()
        self.assertEqual(len(self.stored("body_composition")), 1)
        # Home Assistant restarts: same values, new last_changed everywhere.
        self.ingestor.ready.clear()
        await self.fake.drop_clients()
        restarted = datetime.now(timezone.utc).isoformat()
        for state in self.fake.states.values():
            state["last_changed"] = state["last_updated"] = restarted
        await self.ready()
        self.assertEqual(len(self.stored("body_composition")), 1)
        self.assertEqual(len(self.stored("blood_pressure")), 1)
        # The weight also drops out and returns while connected.
        await self.fake.set_state(f"{SCALE}_weight", "unavailable", KG)
        await self.fake.set_state(f"{SCALE}_weight", 70.25, KG)
        await asyncio.sleep(0.7)
        self.assertEqual(len(self.stored("body_composition")), 1)

    async def test_temperature(self):
        await self.start_ingestor()
        await self.ready()
        attributes = {"unit_of_measurement": "°C", "device_class": "temperature"}
        await self.fake.set_state(THERMO, 36.8, attributes)
        await self.fake.set_state(THERMO, "unavailable", attributes)
        await self.fake.set_state(THERMO, 36.8, attributes)  # back with the old value
        await self.fake.set_state(THERMO, 37.9, attributes)
        await self.until(lambda: len(self.stored("temperature")) == 2)
        await asyncio.sleep(0.1)
        self.assertEqual([m.values["temperature"].num for m in self.stored("temperature")], [36.8, 37.9])

    async def test_unrelated_entities_are_ignored(self):
        await self.start_ingestor()
        await self.ready()
        before = len(self.stored())
        await self.fake.set_state("sensor.unrelated_power", 99.9, {"unit_of_measurement": "W"})
        await self.fake.set_state("sensor.thermometer_battery", 87, {"unit_of_measurement": "%"})
        await self.fake.set_state(f"sensor.{CUFF}_last_readout", "2026-02-03T06:09:30+00:00", {"device_class": "timestamp"})
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.stored()), before)

    async def test_bad_token_is_reported_and_never_logged(self):
        with self.assertLogs("app", level="DEBUG") as logs:
            await self.start_ingestor(token="s3cret-wrong-token")
            await self.until(lambda: self.status.snapshot()["last_error"] is not None)
            await self.stop_ingestor()
        snapshot = self.status.snapshot()
        self.assertFalse(snapshot["connected"])
        self.assertIn("rejected the access token", snapshot["last_error"])
        self.assertNotIn("s3cret-wrong-token", "\n".join(logs.output))
        self.assertNotIn("s3cret-wrong-token", repr(self.make_config(token="s3cret-wrong-token")))
        self.assertEqual(self.stored(), [])

    async def test_missing_device_unsupported_device_and_choices_made_by_hand(self):
        # Wrong on purpose: treat the battery sensor as the temperature.
        db.set_overrides(self.conn, THERMO_DEVICE, {"sensor.thermometer_battery": "temperature", THERMO: "ignore"})
        await self.start_ingestor(watch=("does-not-exist", "fake0other0device", THERMO_DEVICE))
        await self.ready()
        notes = self.status.snapshot()["device_notes"]
        self.assertEqual(notes["does-not-exist"], "This device is no longer in Home Assistant.")
        self.assertIn("Not supported any more: no blood pressure", notes["fake0other0device"])
        self.assertNotIn(THERMO_DEVICE, notes)
        reading = self.stored("temperature")[-1]  # the battery state, by override
        self.assertEqual(reading.values["temperature"].num, 88)
        self.assertEqual(len(self.stored()), 1)

    async def test_registry_change_remaps_entities(self):
        with mock.patch.object(ingest, "RESYNC_DELAY", 0.05):
            await self.start_ingestor()
            await self.ready()
            renamed = "sensor.cuff_sys"
            for entity in self.fake.entities:
                if entity["entity_id"] == f"sensor.{CUFF}_systolic":
                    entity["entity_id"] = renamed
            self.fake.states[renamed] = dict(self.fake.states.pop(f"sensor.{CUFF}_systolic"), entity_id=renamed)
            self.ingestor.ready.clear()
            await self.fake.fire_event(
                "entity_registry_updated",
                {"action": "update", "entity_id": renamed, "old_entity_id": f"sensor.{CUFF}_systolic"},
            )
            await self.ready()
        cuff = next(row for row in db.list_devices(self.conn) if row["ha_device_id"] == CUFF_DEVICE)
        self.assertEqual(json.loads(cuff["config"])["metrics"]["systolic"], renamed)


if __name__ == "__main__":
    unittest.main()
