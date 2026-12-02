import os
import sqlite3
import tempfile
import unittest

from app import db
from app.db import MetricValue


def bp_values(systolic=128, diastolic=82):
    return [
        MetricValue("systolic", num=systolic, unit="mmHg"),
        MetricValue("diastolic", num=diastolic, unit="mmHg"),
        MetricValue("measurement_type", text="single"),
    ]


class DbTestCase(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        db.migrate(self.conn)
        self.addCleanup(self.conn.close)
        self.device = db.watch_device(
            self.conn, kind="blood_pressure", name="Cuff", ha_device_id="dev1", config={"metrics": {}}
        )

    def add(self, key="2026-02-03T06:09:00+00:00", device=None, kind="blood_pressure", values=None):
        return db.insert_measurement(
            self.conn,
            device_id=device or self.device,
            kind=kind,
            measured_at=key,
            source_key=key,
            values=bp_values() if values is None else values,
        )


class MigrationTests(unittest.TestCase):
    def test_from_empty(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
        self.assertEqual(db.migrate(conn), len(db.MIGRATIONS))
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], len(db.MIGRATIONS))
        self.assertEqual(len(db.MIGRATIONS), 5)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertLessEqual(
            {"person", "device", "measurement", "value", "ingest_cursor", "entity_override", "sync_link", "sync_delivery"},
            tables,
        )
        self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_running_again_changes_nothing(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        db.migrate(conn)
        db.create_person(conn, "Ana")
        self.assertEqual(db.migrate(conn), len(db.MIGRATIONS))
        self.assertEqual([p["name"] for p in db.list_people(conn)], ["Ana"])

    def test_version_1_database_is_upgraded(self):
        """Version 1 stored brand names as device kinds and had no watch flag."""
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript(f"BEGIN;{db.MIGRATIONS[0]}PRAGMA user_version = 1;COMMIT;")
        for index, kind in enumerate(("omron_bp", "xiaomi_scale", "temperature")):
            conn.execute(
                "INSERT INTO device (kind, name, ha_device_id, config) VALUES (?, ?, ?, '{}')",
                (kind, kind, f"dev{index}"),
            )
        conn.execute(
            "INSERT INTO measurement (device_id, kind, measured_at, ingested_at, source_key) "
            "VALUES (1, 'blood_pressure', 'a', 'b', 'c')"
        )
        conn.commit()
        self.assertEqual(db.migrate(conn), len(db.MIGRATIONS))
        devices = {row["ha_device_id"]: row for row in db.list_devices(conn)}
        self.assertEqual(
            [devices[f"dev{i}"]["kind"] for i in range(3)],
            ["blood_pressure", "body_composition", "temperature"],
        )
        # Devices that were watched through the options stay watched.
        self.assertEqual({row["watched"] for row in devices.values()}, {1})
        self.assertEqual(devices["dev0"]["measurements"], 1)

    def test_database_from_a_newer_app_is_refused(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute(f"PRAGMA user_version = {len(db.MIGRATIONS) + 1}")
        with self.assertRaises(db.DbError):
            db.migrate(conn)

    def test_creates_the_folder_and_persists(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "nested", "health.db")
            conn = db.connect(path)
            db.migrate(conn)
            db.create_person(conn, "Ana")
            conn.close()
            conn = db.connect(path)
            self.assertEqual(db.migrate(conn), len(db.MIGRATIONS))
            self.assertEqual(len(db.list_people(conn)), 1)
            conn.close()


class DedupeTests(DbTestCase):
    def test_same_source_key_is_a_no_op(self):
        first = self.add()
        self.assertIsNotNone(first)
        self.assertIsNone(self.add(values=bp_values(999, 999)))
        stored = db.list_measurements(self.conn, db.Filters(person="all"))
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0].values["systolic"].num, 128)

    def test_constraint_is_enforced_by_the_schema(self):
        self.add()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO measurement (device_id, kind, measured_at, ingested_at, source_key) "
                "VALUES (?, 'blood_pressure', 'x', 'x', '2026-02-03T06:09:00+00:00')",
                (self.device,),
            )

    def test_same_key_on_another_device_is_a_different_measurement(self):
        other = db.watch_device(self.conn, kind="blood_pressure", name="Second", ha_device_id="dev2", config={})
        self.assertIsNotNone(self.add())
        self.assertIsNotNone(self.add(device=other))

    def test_watching_a_known_device_again_keeps_its_id(self):
        again = db.watch_device(self.conn, kind="blood_pressure", name="Renamed", ha_device_id="dev1", config={"a": 1})
        self.assertEqual(again, self.device)
        self.assertEqual(db.list_devices(self.conn)[0]["name"], "Renamed")

    def test_unwatching_keeps_a_device_that_has_measurements(self):
        self.add()
        self.assertTrue(db.unwatch_device(self.conn, "dev1"))
        self.assertEqual(db.list_devices(self.conn, watched=True), [])
        kept = db.list_devices(self.conn, watched=False)
        self.assertEqual([(row["name"], row["measurements"]) for row in kept], [("Cuff", 1)])
        self.assertEqual(db.count_measurements(self.conn, db.Filters(person="all")), 1)
        self.assertFalse(db.unwatch_device(self.conn, "dev1"))  # already unwatched
        # Watching it again reuses the row, so old and new measurements share a device.
        self.assertEqual(
            db.watch_device(self.conn, kind="blood_pressure", name="Cuff", ha_device_id="dev1", config={}),
            self.device,
        )
        self.assertEqual(len(db.list_devices(self.conn, watched=True)), 1)

    def test_unwatching_removes_a_device_without_measurements(self):
        db.store_reading(
            self.conn, device_id=self.device, kind="blood_pressure", measured_at="t", source_key="t", values=bp_values()
        )
        db.delete_measurement(self.conn, 1)
        self.assertTrue(db.unwatch_device(self.conn, "dev1"))
        self.assertEqual(db.list_devices(self.conn), [])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM ingest_cursor").fetchone()[0], 0)
        self.assertFalse(db.unwatch_device(self.conn, "never-seen"))

    def test_entity_choices_are_kept_per_device(self):
        self.assertEqual(db.overrides_by_device(self.conn), {})
        db.set_overrides(self.conn, "dev1", {"sensor.a": "weight", "sensor.b": "ignore"})
        db.set_overrides(self.conn, "dev2", {"sensor.c": "systolic"})
        self.assertEqual(
            db.overrides_by_device(self.conn),
            {"dev1": {"sensor.a": "weight", "sensor.b": "ignore"}, "dev2": {"sensor.c": "systolic"}},
        )
        # Saving a device replaces its choices; the other device is untouched.
        db.set_overrides(self.conn, "dev1", {"sensor.b": "impedance"})
        self.assertEqual(db.overrides_by_device(self.conn)["dev1"], {"sensor.b": "impedance"})
        db.set_overrides(self.conn, "dev1", {})
        self.assertEqual(db.overrides_by_device(self.conn), {"dev2": {"sensor.c": "systolic"}})

    def test_update_device_keeps_the_kind_when_none_is_given(self):
        db.update_device(self.conn, self.device, name="Cuff 2", config={"problems": ["gone"]})
        row = db.list_devices(self.conn)[0]
        self.assertEqual((row["name"], row["kind"], row["config"]), ("Cuff 2", "blood_pressure", '{"problems": ["gone"]}'))
        db.update_device(self.conn, self.device, name="Cuff 2", config={}, kind="body_composition")
        self.assertEqual(db.list_devices(self.conn)[0]["kind"], "body_composition")

    def test_deleting_a_measurement_removes_its_values(self):
        measurement_id = self.add()
        self.assertTrue(db.delete_measurement(self.conn, measurement_id))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM value").fetchone()[0], 0)
        self.assertFalse(db.delete_measurement(self.conn, measurement_id))


class StoreReadingTests(DbTestCase):
    def store(self, key, weight=None, uncertain=False):
        values = bp_values() if weight is None else [MetricValue("weight", num=weight, unit="kg")]
        return db.store_reading(
            self.conn,
            device_id=self.device,
            kind="body_composition" if weight is not None else "blood_pressure",
            measured_at=key,
            source_key=key,
            values=values,
            primary_num=weight,
            uncertain=uncertain,
        )

    def test_deleted_latest_reading_does_not_come_back(self):
        measurement_id = self.store("2026-02-03T06:09:00+00:00")
        db.delete_measurement(self.conn, measurement_id)
        # Catch-up offers HA's current state again after the next restart.
        self.assertIsNone(self.store("2026-02-03T06:09:00+00:00"))
        self.assertEqual(db.count_measurements(self.conn, db.Filters(person="all")), 0)
        self.assertIsNotNone(self.store("2026-02-03T06:20:00+00:00"))

    def test_restored_value_under_a_new_timestamp_is_skipped(self):
        self.assertIsNotNone(self.store("2026-02-03T06:00:02+00:00", weight=72.4))
        # Home Assistant restarted: same weight, new last_changed.
        self.assertIsNone(self.store("2026-02-03T09:00:00+00:00", weight=72.4, uncertain=True))
        # A different weight is a real weighing even when it is uncertain.
        self.assertIsNotNone(self.store("2026-02-03T09:30:00+00:00", weight=71.9, uncertain=True))
        # The same weight again from a live event is a real weighing too.
        self.assertIsNotNone(self.store("2026-02-04T06:00:00+00:00", weight=71.9))
        self.assertEqual(db.count_measurements(self.conn, db.Filters(person="all")), 3)

    def test_first_uncertain_reading_is_stored(self):
        self.assertIsNotNone(self.store("2026-02-03T06:00:02+00:00", weight=72.4, uncertain=True))


class PeopleTests(DbTestCase):
    def test_names_are_unique_and_trimmed(self):
        db.create_person(self.conn, "  Ana   Maria ")
        self.assertEqual(db.list_people(self.conn)[0]["name"], "Ana Maria")
        with self.assertRaises(db.DbError):
            db.create_person(self.conn, "Ana Maria")
        with self.assertRaises(db.DbError):
            db.create_person(self.conn, "   ")

    def test_rename(self):
        ana = db.create_person(self.conn, "Ana")
        db.create_person(self.conn, "Boris")
        db.rename_person(self.conn, ana, "Anna")
        with self.assertRaises(db.DbError):
            db.rename_person(self.conn, ana, "Boris")
        with self.assertRaises(db.DbError):
            db.rename_person(self.conn, 999, "Nobody")

    def test_delete_only_without_measurements(self):
        ana = db.create_person(self.conn, "Ana")
        measurement_id = self.add()
        db.assign(self.conn, [measurement_id], ana)
        with self.assertRaises(db.DbError):
            db.delete_person(self.conn, ana)
        db.assign(self.conn, [measurement_id], None)
        db.delete_person(self.conn, ana)
        self.assertEqual(db.list_people(self.conn), [])

    def test_archived_people_keep_measurements_but_cannot_be_assigned(self):
        ana = db.create_person(self.conn, "Ana")
        first, second = self.add("2026-02-03T06:09:00+00:00"), self.add("2026-02-04T06:09:00+00:00")
        db.assign(self.conn, [first], ana)
        db.set_person_archived(self.conn, ana, True)
        self.assertEqual(db.list_people(self.conn, include_archived=False), [])
        self.assertEqual(db.list_people(self.conn)[0]["measurements"], 1)
        with self.assertRaises(db.DbError):
            db.assign(self.conn, [second], ana)
        self.assertEqual(len(db.list_measurements(self.conn, db.Filters(person=str(ana)))), 1)


class AssignAndFilterTests(DbTestCase):
    def setUp(self):
        super().setUp()
        scale = db.watch_device(self.conn, kind="body_composition", name="Scale", ha_device_id="dev2", config={})
        self.bp_old = self.add("2026-02-01T06:00:00+00:00")
        self.bp_new = self.add("2026-02-03T06:00:00+00:00")
        self.weight = self.add(
            "2026-02-02T06:00:00.250000+00:00",
            device=scale,
            kind="body_composition",
            values=[MetricValue("weight", num=72.4, unit="kg")],
        )
        self.ana = db.create_person(self.conn, "Ana")

    def ids(self, **filters):
        return [m.id for m in db.list_measurements(self.conn, db.Filters(**filters))]

    def test_newest_first(self):
        self.assertEqual(self.ids(person="all"), [self.bp_new, self.weight, self.bp_old])

    def test_assign_unassign_and_person_filter(self):
        self.assertEqual(db.assign(self.conn, [self.bp_old, self.weight], self.ana), 2)
        self.assertEqual(self.ids(), [self.bp_new])  # default view: unassigned
        self.assertEqual(self.ids(person=str(self.ana)), [self.weight, self.bp_old])
        measurement = db.get_measurement(self.conn, self.weight)
        self.assertEqual(measurement.person_name, "Ana")
        self.assertIsNotNone(measurement.assigned_at)
        self.assertEqual(db.assign(self.conn, [self.weight], None), 1)
        measurement = db.get_measurement(self.conn, self.weight)
        self.assertIsNone(measurement.person_id)
        self.assertIsNone(measurement.assigned_at)

    def test_assign_to_missing_person_fails(self):
        with self.assertRaises(db.DbError):
            db.assign(self.conn, [self.bp_new], 999)

    def test_kind_and_date_filters(self):
        self.assertEqual(self.ids(person="all", kind="body_composition"), [self.weight])
        self.assertEqual(
            self.ids(person="all", since="2026-02-02T00:00:00+00:00", until="2026-02-03T00:00:00+00:00"),
            [self.weight],
        )
        self.assertEqual(self.ids(person="all", since="2026-02-03T06:00:00+00:00"), [self.bp_new])
        self.assertEqual(self.ids(person="all", until="2026-02-03T06:00:00+00:00"), [self.weight, self.bp_old])

    def test_paging_and_count(self):
        filters = db.Filters(person="all")
        self.assertEqual(db.count_measurements(self.conn, filters), 3)
        page = db.list_measurements(self.conn, filters, limit=2, offset=2)
        self.assertEqual([m.id for m in page], [self.bp_old])

    def test_snapshot_is_a_complete_database(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "copy.db")
            db.snapshot(self.conn, path)
            copy = db.connect(path)
            self.assertEqual(db.count_measurements(copy, db.Filters(person="all")), 3)
            copy.close()


class SettingTests(unittest.TestCase):
    def test_a_setting_is_stored_replaced_and_removed(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        db.migrate(conn)
        self.assertIsNone(db.get_setting(conn, "sync_address"))
        db.set_setting(conn, "sync_address", "http://192.168.1.20:8098")
        db.set_setting(conn, "sync_address", "https://health.example.com")
        self.assertEqual(db.get_setting(conn, "sync_address"), "https://health.example.com")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM setting").fetchone()[0], 1)
        db.set_setting(conn, "sync_address", None)
        self.assertIsNone(db.get_setting(conn, "sync_address"))


if __name__ == "__main__":
    unittest.main()
