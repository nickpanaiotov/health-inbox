import unittest
from datetime import date

from app import config as config_module
from app import present
from app.db import Measurement, MetricValue


def measurement(kind, **values):
    return Measurement(
        id=1,
        kind=kind,
        measured_at="2026-02-03T06:09:00+00:00",
        ingested_at="2026-02-03T06:09:05+00:00",
        assigned_at=None,
        source_key="k",
        device_id=1,
        device_name="Device",
        person_id=None,
        person_name=None,
        values={name: MetricValue(name, *spec) for name, spec in values.items()},
    )


class SummaryTests(unittest.TestCase):
    def test_blood_pressure(self):
        m = measurement(
            "blood_pressure",
            systolic=(128.0, None, "mmHg"),
            diastolic=(82.0, None, "mmHg"),
            pulse=(64.0, None, "bpm"),
            measurement_type=(None, "truread_average", None),
            irregular_pulse=(1.0, None, None),
            body_movement=(0.0, None, None),
        )
        self.assertEqual(present.summary(m), "128/82 mmHg · pulse 64 · TruRead · irregular pulse")

    def test_single_reading_without_flags(self):
        m = measurement(
            "blood_pressure",
            systolic=(121.0, None, "mmHg"),
            diastolic=(79.0, None, "mmHg"),
            pulse=(66.0, None, "bpm"),
            measurement_type=(None, "single", None),
            cuff_fit=(0.0, None, None),
        )
        self.assertEqual(present.summary(m), "121/79 mmHg · pulse 66")

    def test_cuff_fit_flag_reads_as_the_problem_it_reports(self):
        m = measurement(
            "blood_pressure",
            systolic=(121.0, None, "mmHg"),
            diastolic=(79.0, None, "mmHg"),
            cuff_fit=(1.0, None, None),
        )
        self.assertEqual(present.summary(m), "121/79 mmHg · cuff too loose")

    def test_body_composition(self):
        self.assertEqual(
            present.summary(measurement("body_composition", weight=(72.4, None, "kg"), impedance=(498.0, None, "ohm"))),
            "72.4 kg · impedance 498 Ω",
        )
        self.assertEqual(present.summary(measurement("body_composition", weight=(72.0, None, "kg"))), "72.0 kg")
        self.assertEqual(present.summary(measurement("body_composition", weight=(70.25, None, "kg"))), "70.25 kg")

    def test_temperature_stored_by_an_earlier_version_is_still_readable(self):
        """Temperature is no longer collected, but nothing stored is hidden."""
        m = measurement("temperature", temperature=(36.8, None, "°C"))
        self.assertEqual(present.summary(m), "temperature 36.8 °C")
        self.assertEqual(present.kind_label("temperature"), "Temperature")
        self.assertEqual(present.derived(m), [])

    def test_unknown_kind_lists_its_values(self):
        self.assertEqual(present.summary(measurement("glucose", glucose=(5.4, None, "mmol/L"))), "glucose 5.4 mmol/L")


class DerivedTests(unittest.TestCase):
    def test_blood_pressure_figures(self):
        m = measurement("blood_pressure", systolic=(128.0, None, "mmHg"), diastolic=(82.0, None, "mmHg"))
        self.assertEqual(
            present.derived(m),
            [
                ("Pulse pressure", "46 mmHg"),
                ("Mean arterial pressure (estimate)", "97.3 mmHg"),
                ("Category (ESH 2023, office)", "Normal"),
            ],
        )

    def test_categories_take_the_higher_of_the_two(self):
        cases = {
            (118, 78): "Optimal",
            (120, 70): "Normal",
            (118, 86): "High-normal",
            (135, 70): "High-normal",
            (141, 80): "Grade 1 hypertension",
            (130, 104): "Grade 2 hypertension",
            (185, 95): "Grade 3 hypertension",
        }
        for (systolic, diastolic), label in cases.items():
            self.assertEqual(present._bp_category(systolic, diastolic), label, (systolic, diastolic))

    def test_other_kinds_have_no_derived_figures(self):
        self.assertEqual(present.derived(measurement("body_composition", weight=(72.4, None, "kg"))), [])


class TimeTests(unittest.TestCase):
    def test_local_time(self):
        sofia = present.zone("Europe/Sofia")
        self.assertEqual(present.local_time("2026-02-03T06:09:00+00:00", sofia), "2026-02-03 08:09")
        self.assertEqual(present.local_time("2026-07-03T06:09:00+00:00", sofia), "2026-07-03 09:09")
        self.assertEqual(present.local_time("2026-02-03T06:09:00+00:00", present.zone(None)), "2026-02-03 06:09")
        self.assertEqual(present.local_time("2026-02-03T06:09:00+00:00", present.zone("Not/AZone")), "2026-02-03 06:09")

    def test_day_bounds_follow_the_local_day(self):
        sofia = present.zone("Europe/Sofia")
        since, until = present.day_bounds(date(2026, 2, 3), date(2026, 2, 3), sofia)
        self.assertEqual((since, until), ("2026-02-02T22:00:00+00:00", "2026-02-03T22:00:00+00:00"))
        # The day the clocks go forward is 23 hours long.
        since, until = present.day_bounds(date(2026, 3, 29), date(2026, 3, 29), sofia)
        self.assertEqual((since, until), ("2026-03-28T22:00:00+00:00", "2026-03-29T21:00:00+00:00"))
        self.assertEqual(present.day_bounds(None, None, sofia), (None, None))


class ConfigTests(unittest.TestCase):
    def test_supervisor_defaults(self):
        config = config_module.load({"SUPERVISOR_TOKEN": "sup", "OPTIONS_PATH": "/nonexistent/options.json"})
        self.assertEqual(config.ha_url, "http://supervisor/core")
        self.assertEqual(config.ws_url, "ws://supervisor/core/api/websocket")
        self.assertEqual(config.rest_url("services/recorder/purge_entities"),
                         "http://supervisor/core/api/services/recorder/purge_entities")
        self.assertEqual(config.ha_token, "sup")
        self.assertEqual(config.db_path, "/data/health.db")
        self.assertEqual((config.host, config.port), ("0.0.0.0", 8099))
        self.assertEqual(config.log_level, "INFO")

    def test_local_settings(self):
        config = config_module.load(
            {
                "HA_URL": "https://ha.example.test:8123/",
                "HA_TOKEN": "long-lived",
                "SUPERVISOR_TOKEN": "ignored",
                "DB_PATH": ".local/health.db",
                "OPTIONS_PATH": "/nonexistent/options.json",
                "ALLOWED_CLIENTS": "172.30.32.2, 127.0.0.1",
            }
        )
        self.assertEqual(config.ws_url, "wss://ha.example.test:8123/api/websocket")
        self.assertEqual(config.ha_token, "long-lived")
        self.assertEqual(config.allowed_clients, frozenset({"172.30.32.2", "127.0.0.1"}))
        self.assertNotIn("long-lived", repr(config))

    def test_credentials_in_the_url_are_not_shown(self):
        config = config_module.load({"HA_URL": "http://user:pw@ha.test:8123", "OPTIONS_PATH": "/nonexistent"})
        self.assertEqual(config.ha_display_url, "http://ha.test:8123")

    def test_log_level_comes_from_the_options_unless_the_environment_sets_it(self):
        import json, tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".json") as fh:
            # Options left over from earlier versions are ignored.
            json.dump({"log_level": "debug", "devices": [], "entity_overrides": []}, fh)
            fh.flush()
            self.assertEqual(config_module.load({"OPTIONS_PATH": fh.name}).log_level, "DEBUG")
            self.assertEqual(config_module.load({"OPTIONS_PATH": fh.name, "LOG_LEVEL": "error"}).log_level, "ERROR")


if __name__ == "__main__":
    unittest.main()
