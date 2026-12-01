"""Grouping rules, fed with the state-change sequences in fixtures/sequences,
and entity mapping against the fake registry."""

import glob
import json
import os
import unittest
from datetime import datetime

from app import sources
from tests.fake_ha import FIXTURES, load_fixture

OMRON_DEVICE = "fake0omron0device0000000000000001"
SCALE_DEVICE = "fake0scale0device0000000000000002"
THERMO_DEVICE = "fake0thermo0device000000000000003"


def _as_dict(reading: sources.Reading) -> dict:
    values = {}
    for value in reading.values:
        values[value.metric] = value.text if value.text is not None else [value.num, value.unit]
    return {
        "measured_at": reading.measured_at,
        "source_key": reading.source_key,
        "uncertain": reading.uncertain,
        "primary_num": reading.primary_num,
        "values": values,
    }


def replay(sequence: dict, case: unittest.TestCase) -> list[dict]:
    """Drive a grouper the way the ingestion loop does: flush what is due,
    then handle the next event."""
    grouper = sources.GROUPERS[sequence["device_kind"]](sequence["metrics"])
    start = datetime.fromisoformat(sequence["start"]).timestamp()
    readings: list[sources.Reading] = []
    for step in sequence["steps"]:
        now = start + step["at"]
        readings += grouper.flush(now)
        if "event" in step:
            event = step["event"]
            if event["entity_id"] in grouper.entity_ids:
                readings += grouper.on_state(event["entity_id"], event["old_state"], event["new_state"], now)
        elif "snapshot" in step:
            readings += grouper.catch_up({s["entity_id"]: s for s in step["snapshot"]}, now)
        if "expect_so_far" in step:
            case.assertEqual(len(readings), step["expect_so_far"], f"after step at {step['at']}")
    deadline = grouper.next_deadline()
    if deadline is not None:
        readings += grouper.flush(deadline)
    case.assertIsNone(grouper.next_deadline())
    return [_as_dict(reading) for reading in readings]


class SequenceTests(unittest.TestCase):
    maxDiff = None

    def test_sequences(self):
        paths = sorted(glob.glob(os.path.join(FIXTURES, "sequences", "*.json")))
        self.assertGreaterEqual(len(paths), 10)
        for path in paths:
            with open(path, encoding="utf-8") as fh:
                sequence = json.load(fh)
            with self.subTest(os.path.basename(path)):
                self.assertEqual(replay(sequence, self), sequence["expect"])

    def test_second_cuff_reading_inside_settle_window_is_not_lost(self):
        metrics = {"measured_at": "sensor.c_at", "systolic": "sensor.c_sys", "diastolic": "sensor.c_dia"}
        grouper = sources.BloodPressureGrouper(metrics)

        def state(value):
            return {"state": value, "attributes": {}, "last_changed": "2026-02-03T06:00:00+00:00"}

        grouper.on_state("sensor.c_sys", None, state("120"), 0.0)
        grouper.on_state("sensor.c_dia", None, state("80"), 0.0)
        self.assertEqual(grouper.on_state("sensor.c_at", None, state("2026-02-03T06:00:00+00:00"), 0.0), [])
        with self.assertLogs("app.sources", level="WARNING"):
            first = grouper.on_state("sensor.c_at", None, state("2026-02-03T06:01:00+00:00"), 0.5)
        self.assertEqual([r.source_key for r in first], ["2026-02-03T06:00:00+00:00"])
        second = grouper.flush(2.5)
        self.assertEqual([r.source_key for r in second], ["2026-02-03T06:01:00+00:00"])

    def test_timestamp_without_time_zone_is_rejected(self):
        self.assertIsNone(sources.parse_timestamp("2026-02-03T06:00:00"))
        self.assertIsNone(sources.parse_timestamp("yesterday"))
        self.assertEqual(
            sources.iso_utc(sources.parse_timestamp("2026-02-03T08:00:00+02:00")),
            "2026-02-03T06:00:00+00:00",
        )

    def test_numbers(self):
        self.assertEqual(sources.parse_number({"state": "72.40"}), 72.4)
        for bad in ("unknown", "unavailable", "", "nan", "inf", "Lo"):
            self.assertIsNone(sources.parse_number({"state": bad}), bad)
        self.assertIsNone(sources.parse_number(None))


class RegistryCase(unittest.TestCase):
    """Gives tests the fake registry and states."""

    def setUp(self):
        registry = load_fixture("registry.json")
        self.entities = registry["entities"]
        self.states = {s["entity_id"]: s for s in load_fixture("states.json")}

    def _of(self, device_id):
        return [e for e in self.entities if e["device_id"] == device_id]

    def _twin(self):
        """A second weight sensor on the scale, competing with the first."""
        weight = next(e for e in self._of(SCALE_DEVICE) if e["entity_id"].endswith("_5ab3_weight"))
        return dict(weight, entity_id="sensor.mi_body_composition_scale_5ab3_spare_weight")


class MappingTests(RegistryCase):
    def test_omron(self):
        mapping = sources.resolve_mapping("blood_pressure", self._of(OMRON_DEVICE), self.states)
        self.assertTrue(mapping.usable, mapping.problems)
        prefix = "hem_7600t_e_21e8"
        self.assertEqual(
            mapping.metrics,
            {
                "measured_at": f"sensor.{prefix}_measured_at",
                "systolic": f"sensor.{prefix}_systolic",
                "diastolic": f"sensor.{prefix}_diastolic",
                "pulse": f"sensor.{prefix}_pulse",
                "irregular_pulse": f"binary_sensor.{prefix}_irregular_pulse",
                "body_movement": f"binary_sensor.{prefix}_body_movement",
                "cuff_fit": f"binary_sensor.{prefix}_cuff_fit",
            },
        )
        self.assertEqual(mapping.unmapped, [])
        # Derived sensors are not ingested but do hold health values in HA.
        self.assertEqual(
            sorted(mapping.related),
            sorted(
                f"sensor.{prefix}_{name}"
                for name in ("pulse_pressure", "estimated_map", "shock_index", "rate_pressure_product", "bp_category_acc_aha")
            ),
        )
        self.assertEqual(mapping.ignored[f"sensor.{prefix}_last_readout"], "diagnostic entity")
        self.assertEqual(mapping.ignored[f"binary_sensor.{prefix}_connection"], "diagnostic entity")
        self.assertIn(f"button.{prefix}_refresh_data", mapping.ignored)

    def test_omron_by_entity_id_alone(self):
        """Without translation keys or unique ids the entity names still map."""
        bare = [{"entity_id": e["entity_id"], "entity_category": e["entity_category"]} for e in self._of(OMRON_DEVICE)]
        mapping = sources.resolve_mapping("blood_pressure", bare, self.states)
        self.assertTrue(mapping.usable, mapping.problems)
        self.assertEqual(mapping.metrics["pulse"], "sensor.hem_7600t_e_21e8_pulse")
        self.assertEqual(mapping.metrics["measured_at"], "sensor.hem_7600t_e_21e8_measured_at")

    def test_scale(self):
        mapping = sources.resolve_mapping("body_composition", self._of(SCALE_DEVICE), self.states)
        self.assertTrue(mapping.usable, mapping.problems)
        prefix = "sensor.mi_body_composition_scale_5ab3"
        self.assertEqual(mapping.metrics, {"weight": f"{prefix}_weight", "impedance": f"{prefix}_impedance"})
        self.assertEqual(mapping.ignored[f"{prefix}_weight_non_stabilized"], "non-stabilized weight")
        self.assertEqual(mapping.related, [f"{prefix}_weight_non_stabilized"])
        self.assertEqual(mapping.ignored[f"{prefix}_signal_strength"], "disabled in Home Assistant")

    def test_missing_required_metric_is_a_problem(self):
        entities = [e for e in self._of(OMRON_DEVICE) if not e["entity_id"].endswith("_measured_at")]
        mapping = sources.resolve_mapping("blood_pressure", entities, self.states)
        self.assertFalse(mapping.usable)
        self.assertEqual(mapping.problems, ["no entity found for measured_at"])

    def test_override_wins_and_can_ignore(self):
        entities = self._of(SCALE_DEVICE) + [{"entity_id": "sensor.helper_weight"}]
        mapping = sources.resolve_mapping(
            "body_composition",
            entities,
            self.states,
            {"sensor.helper_weight": "weight", "sensor.mi_body_composition_scale_5ab3_impedance": "ignore"},
        )
        self.assertTrue(mapping.usable, mapping.problems)
        self.assertEqual(mapping.metrics, {"weight": "sensor.helper_weight"})
        self.assertIn("sensor.mi_body_composition_scale_5ab3_weight", mapping.ignored)

    def test_two_candidates_for_one_metric_is_a_problem(self):
        mapping = sources.resolve_mapping("body_composition", self._of(SCALE_DEVICE) + [self._twin()], self.states)
        self.assertFalse(mapping.usable)
        self.assertIn("choose one on the device's Sensors page", mapping.problems[0])


class DetectionTests(RegistryCase):
    """The kind of a device is worked out from its entities."""

    def test_each_fixture_device(self):
        expected = {
            OMRON_DEVICE: "blood_pressure",
            SCALE_DEVICE: "body_composition",
        }
        for device_id, kind in expected.items():
            detection = sources.detect(self._of(device_id), self.states)
            self.assertTrue(detection.supported, device_id)
            self.assertEqual(detection.kind, kind)
            self.assertEqual(detection.reason, "")
            self.assertTrue(detection.mapping.usable)
        # The detected mapping is the one the kind's own rules give.
        cuff = sources.detect(self._of(OMRON_DEVICE), self.states).mapping
        self.assertEqual(cuff.metrics, sources.resolve_mapping("blood_pressure", self._of(OMRON_DEVICE), self.states).metrics)

    def test_device_without_health_sensors_is_unsupported(self):
        detection = sources.detect(self._of("fake0other0device"), self.states)
        self.assertFalse(detection.supported)
        self.assertIsNone(detection.kind)
        self.assertIsNone(detection.mapping)
        self.assertEqual(detection.reason, "no blood pressure or weight sensor found")
        self.assertFalse(sources.detect([], {}).supported)

    def test_a_thermometer_is_not_supported(self):
        """Temperature was a kind until 0.3. It was removed: the app is for
        the Bluetooth cuff and scale."""
        self.assertEqual(self.states["sensor.thermometer_temperature"]["attributes"]["device_class"], "temperature")
        detection = sources.detect(self._of(THERMO_DEVICE), self.states)
        self.assertFalse(detection.supported)
        self.assertEqual(detection.reason, "no blood pressure or weight sensor found")
        self.assertEqual(sources.KINDS, ("blood_pressure", "body_composition"))
        self.assertNotIn("temperature", {m for metrics in sources.KIND_METRICS.values() for m in metrics})

    def test_two_candidates_make_a_device_unsupported_with_the_reason(self):
        twin = self._twin()
        detection = sources.detect(self._of(SCALE_DEVICE) + [twin], self.states)
        self.assertFalse(detection.supported)
        self.assertIn(
            "both sensor.mi_body_composition_scale_5ab3_spare_weight and "
            "sensor.mi_body_composition_scale_5ab3_weight match",
            detection.reason,
        )
        # Ignoring one of them by hand settles it.
        detection = sources.detect(self._of(SCALE_DEVICE) + [twin], self.states, {twin["entity_id"]: "ignore"})
        self.assertEqual(detection.kind, "body_composition")

    def test_an_override_can_make_a_device_supported(self):
        plug = self._of("fake0other0device")
        detection = sources.detect(plug, self.states, {"sensor.unrelated_power": "weight"})
        self.assertEqual(detection.kind, "body_composition")
        self.assertEqual(detection.mapping.metrics, {"weight": "sensor.unrelated_power"})

    def test_any_weight_sensor_makes_a_scale(self):
        """Another brand of scale is recognised by the weight device class."""
        entities = [{"entity_id": "sensor.acme_scale_body_mass_reading"}, {"entity_id": "sensor.acme_scale_battery", "entity_category": "diagnostic"}]
        states = {"sensor.acme_scale_body_mass_reading": {"state": "70.1", "attributes": {"device_class": "weight"}}}
        detection = sources.detect(entities, states)
        self.assertEqual(detection.kind, "body_composition")
        self.assertEqual(detection.mapping.metrics, {"weight": "sensor.acme_scale_body_mass_reading"})

    def test_blood_pressure_wins_over_other_kinds(self):
        """A monitor that also reports a weight is still a monitor."""
        extra = {"entity_id": "sensor.hem_7600t_e_21e8_cuff_weight"}
        states = dict(self.states, **{extra["entity_id"]: {"state": "0.3", "attributes": {"device_class": "weight"}}})
        detection = sources.detect(self._of(OMRON_DEVICE) + [extra], states)
        self.assertEqual(detection.kind, "blood_pressure")
        self.assertIn(extra["entity_id"], detection.mapping.unmapped)

if __name__ == "__main__":
    unittest.main()
