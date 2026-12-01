"""Per-kind rules: what kind of device a set of HA entities is, which entity
carries which metric, and how a burst of state changes becomes one reading.

A kind names what is measured (`blood_pressure`, `body_composition`,
`temperature`), not a brand. The same word is the kind of the device and of
the measurements it produces. What is brand-specific is only the table of
keys used to recognise entities.

Everything here is pure. A grouper is fed state changes and the current time
and returns finished readings; it does no I/O, so the rules can be tested
with recorded sequences.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .db import MetricValue

_LOG = logging.getLogger(__name__)

INVALID_STATES = frozenset({"unknown", "unavailable", "none", ""})

# Seconds to wait after the cuff's timestamp changes before reading the other
# sensors. hass-omron updates them from one coordinator refresh, but Home
# Assistant still delivers one state_changed event per entity.
OMRON_SETTLE_SECONDS = 2.0
# Seconds after a stabilized weight in which an impedance value belongs to
# the same weighing.
SCALE_WINDOW_SECONDS = 15.0
# After a Home Assistant restart every restored state gets nearly the same
# last_changed. An impedance that really followed a weighing is at least this
# much later than the weight.
SCALE_MIN_IMPEDANCE_LAG_SECONDS = 0.5


# --- state helpers ----------------------------------------------------------


def is_valid(state: dict | None) -> bool:
    """True when the entity has a real value, not unknown/unavailable."""
    if not state:
        return False
    value = state.get("state")
    return isinstance(value, str) and value.strip().lower() not in INVALID_STATES


def parse_number(state: dict | None) -> float | None:
    if not is_valid(state):
        return None
    try:
        number = float(state["state"])
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def parse_timestamp(text: str | None) -> datetime | None:
    """Parse an ISO 8601 timestamp into an aware UTC datetime."""
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def iso_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _state_time(state: dict | None) -> datetime | None:
    return parse_timestamp((state or {}).get("last_changed"))


def _unit(state: dict | None, default: str | None) -> str | None:
    unit = ((state or {}).get("attributes") or {}).get("unit_of_measurement")
    return unit if isinstance(unit, str) and unit else default


# --- entity mapping ---------------------------------------------------------


@dataclass(frozen=True)
class _Rule:
    """How to recognise the entity that carries one metric."""

    metric: str
    domain: str
    translation_keys: tuple[str, ...] = ()
    unique_id_parts: tuple[str, ...] = ()
    entity_id_suffixes: tuple[str, ...] = ()
    # Substrings that disqualify a unique_id or entity_id match.
    excludes: tuple[str, ...] = ()


# Blood pressure. Keys from hass-omron (custom_components/omron: strings.json
# and omron_ble/const.py). Another integration is supported by adding its
# keys here; entity IDs ending in the usual names already match.
_BLOOD_PRESSURE_RULES = (
    _Rule("measured_at", "sensor", ("measurement_timestamp",), ("_timestamp",), ("_measured_at",)),
    _Rule("systolic", "sensor", ("blood_pressure_systolic",), ("blood_pressure_systolic",), ("_systolic",)),
    _Rule("diastolic", "sensor", ("blood_pressure_diastolic",), ("blood_pressure_diastolic",), ("_diastolic",)),
    _Rule("pulse", "sensor", ("heart_rate",), ("heart_rate",), ("_pulse", "_heart_rate")),
    _Rule("irregular_pulse", "binary_sensor", ("irregular_pulse",), ("irregular_pulse",), ("_irregular_pulse",)),
    _Rule("body_movement", "binary_sensor", ("body_movement",), ("body_movement",), ("_body_movement",)),
    _Rule("cuff_fit", "binary_sensor", ("cuff_fit",), ("cuff_fit",), ("_cuff_fit",)),
    _Rule("improper_position", "binary_sensor", ("improper_position",), ("improper_position",), ("_improper_position",)),
    _Rule("low_battery", "binary_sensor", ("low_battery",), ("low_battery",), ("_low_battery",)),
)
# Computed by hass-omron from the values above. Never stored.
_BLOOD_PRESSURE_DERIVED = (
    "pulse_pressure",
    "mean_arterial_pressure_estimated",
    "blood_pressure_category",
    "shock_index",
    "rate_pressure_product",
)
# Body composition. Keys from the core xiaomi_ble sensor platform. Any sensor
# with the `weight` device class also counts as the weight.
_SCALE_RULES = (
    _Rule("weight", "sensor", (), ("mass_",), ("_weight", "_mass"), excludes=("non_stabilized",)),
    _Rule("impedance", "sensor", ("impedance",), ("impedance_",), ("_impedance",)),
)
_SCALE_IGNORED = ("weight_non_stabilized",)

# The kinds the app knows, in the order they are tried when a device's kind is
# detected: the first whose required metrics are all found wins.
KINDS = ("blood_pressure", "body_composition", "temperature")

# Every metric a kind can hold. An entity can be set to any of them by hand.
KIND_METRICS = {
    "blood_pressure": tuple(rule.metric for rule in _BLOOD_PRESSURE_RULES),
    "body_composition": tuple(rule.metric for rule in _SCALE_RULES),
    "temperature": ("temperature",),
}

REQUIRED_METRICS = {
    "blood_pressure": ("measured_at", "systolic", "diastolic"),
    "body_composition": ("weight",),
    "temperature": ("temperature",),
}


@dataclass
class Mapping:
    """Result of mapping one HA device's entities to metrics."""

    metrics: dict[str, str] = field(default_factory=dict)  # metric -> entity_id
    ignored: dict[str, str] = field(default_factory=dict)  # entity_id -> reason
    # Entities that are not ingested but still hold health values in HA
    # (derived figures, the non-stabilized weight). They are part of the
    # recorder exclusion and of "Purge HA history".
    related: list[str] = field(default_factory=list)
    unmapped: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def usable(self) -> bool:
        return not self.problems

    def as_config(self) -> dict:
        return {
            "metrics": dict(sorted(self.metrics.items())),
            "ignored": dict(sorted(self.ignored.items())),
            "related": sorted(self.related),
            "unmapped": sorted(self.unmapped),
            "problems": list(self.problems),
        }


def _matches(rule: _Rule, entity: dict) -> bool:
    entity_id = entity["entity_id"]
    domain, _, object_id = entity_id.partition(".")
    if domain != rule.domain:
        return False
    key = entity.get("translation_key")
    if key and key in rule.translation_keys:
        return True
    unique_id = str(entity.get("unique_id") or "").lower()
    if any(part in unique_id or part in object_id for part in rule.excludes):
        return False
    if any(part in unique_id for part in rule.unique_id_parts):
        return True
    return any(object_id.endswith(suffix) for suffix in rule.entity_id_suffixes)


def resolve_mapping(
    kind: str,
    entities: list[dict],
    states: dict[str, dict],
    overrides: dict[str, str] | None = None,
) -> Mapping:
    """Map the registry entities of one device to metrics.

    `entities` are entity-registry entries of the device. `overrides` are the
    choices made by hand on the device's Entities page: entity_id to a metric
    name, or to "ignore".
    """
    overrides = overrides or {}
    mapping = Mapping()

    def assign(metric: str, entity_id: str) -> None:
        if metric in mapping.metrics:
            mapping.problems.append(
                f"{metric}: both {mapping.metrics[metric]} and {entity_id} match; "
                "choose one on the device's Sensors page"
            )
            mapping.unmapped.append(entity_id)
        else:
            mapping.metrics[metric] = entity_id

    remaining: list[dict] = []
    for entity in sorted(entities, key=lambda e: e["entity_id"]):
        entity_id = entity["entity_id"]
        if entity_id in overrides:
            metric = overrides[entity_id]
            if metric == "ignore":
                mapping.ignored[entity_id] = "ignored by hand"
            else:
                assign(metric, entity_id)
        else:
            remaining.append(entity)

    for entity in remaining:
        entity_id = entity["entity_id"]
        domain = entity_id.partition(".")[0]
        key = entity.get("translation_key") or ""
        if domain not in ("sensor", "binary_sensor"):
            mapping.ignored[entity_id] = f"not a sensor ({domain})"
            continue
        if entity.get("disabled_by"):
            mapping.ignored[entity_id] = "disabled in Home Assistant"
            continue
        if kind == "body_composition" and (key in _SCALE_IGNORED or "non_stabilized" in entity_id):
            # A diagnostic entity in HA, but it still records body weight.
            mapping.ignored[entity_id] = "non-stabilized weight"
            mapping.related.append(entity_id)
            continue
        if entity.get("entity_category"):
            mapping.ignored[entity_id] = f"{entity['entity_category']} entity"
            continue

        attributes = (states.get(entity_id) or {}).get("attributes") or {}
        if kind == "blood_pressure":
            unique_id = str(entity.get("unique_id") or "").lower()
            if key in _BLOOD_PRESSURE_DERIVED or any(part in unique_id for part in _BLOOD_PRESSURE_DERIVED):
                mapping.ignored[entity_id] = "derived by the integration"
                mapping.related.append(entity_id)
                continue
            rules = _BLOOD_PRESSURE_RULES
        elif kind == "body_composition":
            rules = _SCALE_RULES
            if (
                domain == "sensor"
                and attributes.get("device_class") == "weight"
                and "weight" not in mapping.metrics
                and not any(_matches(rule, entity) for rule in rules)
            ):
                assign("weight", entity_id)
                continue
        else:
            rules = ()

        if kind == "temperature":
            if domain == "sensor" and (
                attributes.get("device_class") == "temperature"
                or entity_id.endswith("_temperature")
            ):
                assign("temperature", entity_id)
            else:
                mapping.unmapped.append(entity_id)
            continue

        for rule in rules:
            # A metric taken by an override is not available to auto-mapping.
            if _matches(rule, entity):
                if rule.metric in mapping.metrics and mapping.metrics[rule.metric] in overrides:
                    mapping.ignored[entity_id] = f"{rule.metric} is set by hand"
                else:
                    assign(rule.metric, entity_id)
                break
        else:
            mapping.unmapped.append(entity_id)

    for metric in REQUIRED_METRICS.get(kind, ()):
        if metric not in mapping.metrics:
            mapping.problems.append(f"no entity found for {metric}")
    return mapping


@dataclass
class Detection:
    """What kind of device a set of entities is, if the app supports it."""

    kind: str | None = None
    mapping: Mapping | None = None
    # Why the device is not supported; empty when it is.
    reason: str = ""

    @property
    def supported(self) -> bool:
        return self.kind is not None


def detect(
    entities: list[dict],
    states: dict[str, dict],
    overrides: dict[str, str] | None = None,
) -> Detection:
    """Work out the kind of a device from its entities.

    Each kind is tried in the order of `KINDS`; the first whose required
    metrics are all found, without two entities competing for one metric,
    is the device's kind.
    """
    ambiguous = ""
    for kind in KINDS:
        mapping = resolve_mapping(kind, entities, states, overrides)
        if mapping.usable:
            return Detection(kind, mapping)
        missing = [p for p in mapping.problems if p.startswith("no entity found")]
        if not missing and not ambiguous:
            # Everything needed is there, but more than once.
            ambiguous = "; ".join(mapping.problems)
    return Detection(reason=ambiguous or "no blood pressure, weight or temperature sensor found")


# --- readings ---------------------------------------------------------------


@dataclass
class Reading:
    """One measurement ready to be stored."""

    kind: str
    measured_at: str
    source_key: str
    values: list[MetricValue]
    # For devices without a timestamp of their own: the main value, used to
    # recognise a reading Home Assistant merely restored.
    primary_num: float | None = None
    # True when the reading may be an old value under a new HA timestamp
    # (catch-up, or a transition out of unknown/unavailable).
    uncertain: bool = False


class Grouper:
    """Base class: turns state changes of one device into readings."""

    kind = ""

    def __init__(self, metrics: dict[str, str]) -> None:
        self.metrics = dict(metrics)
        self._by_entity = {entity_id: metric for metric, entity_id in metrics.items()}
        self.states: dict[str, dict] = {}

    @property
    def entity_ids(self) -> frozenset[str]:
        return frozenset(self._by_entity)

    def _state(self, metric: str) -> dict | None:
        entity_id = self.metrics.get(metric)
        return self.states.get(entity_id) if entity_id else None

    def on_state(self, entity_id: str, old: dict | None, new: dict | None, now: float) -> list[Reading]:
        """Handle one state_changed event. `now` is epoch seconds."""
        raise NotImplementedError

    def catch_up(self, states: dict[str, dict], now: float) -> list[Reading]:
        """Handle a snapshot of current states after (re)connecting."""
        raise NotImplementedError

    def flush(self, now: float) -> list[Reading]:
        """Return readings whose waiting time has passed."""
        return []

    def next_deadline(self) -> float | None:
        return None

    def _remember(self, states: dict[str, dict]) -> None:
        for entity_id in self._by_entity:
            if entity_id in states:
                self.states[entity_id] = states[entity_id]


class BloodPressureGrouper(Grouper):
    """Blood pressure: the monitor's own timestamp is the trigger and the key."""

    kind = "blood_pressure"
    _numeric = (("systolic", "mmHg"), ("diastolic", "mmHg"), ("pulse", "bpm"))

    def __init__(self, metrics: dict[str, str], settle: float | None = None) -> None:
        super().__init__(metrics)
        self.settle = OMRON_SETTLE_SECONDS if settle is None else settle
        self._pending: tuple[str, float] | None = None  # (source key, deadline)
        self._last_key: str | None = None

    def _trigger_key(self) -> str | None:
        state = self._state("measured_at")
        if not is_valid(state):
            return None
        moment = parse_timestamp(state["state"])
        return iso_utc(moment) if moment else None

    def on_state(self, entity_id, old, new, now):
        if entity_id not in self._by_entity:
            return []
        if new is None:
            self.states.pop(entity_id, None)
            return []
        self.states[entity_id] = new
        if self._by_entity[entity_id] != "measured_at":
            return []
        key = self._trigger_key()
        if key is None or key == self._last_key:
            return []
        if self._pending and self._pending[0] == key:
            return []
        out: list[Reading] = []
        if self._pending:
            _LOG.warning(
                "A second blood pressure reading arrived within %.0f s of the first; "
                "the first may carry values of the second",
                self.settle,
            )
            out = self._emit()
        self._pending = (key, now + self.settle)
        if self.settle <= 0:
            out += self._emit()
        return out

    def catch_up(self, states, now):
        self._remember(states)
        key = self._trigger_key()
        if key is None or key == self._last_key or self._pending:
            return []
        # A snapshot holds all sensors at once, so there is nothing to wait for.
        self._pending = (key, now)
        return self._emit()

    def flush(self, now):
        if self._pending and now >= self._pending[1]:
            return self._emit()
        return []

    def next_deadline(self):
        return self._pending[1] if self._pending else None

    def _emit(self) -> list[Reading]:
        assert self._pending is not None
        key, _ = self._pending
        self._pending = None
        values: list[MetricValue] = []
        for metric, default_unit in self._numeric:
            state = self._state(metric)
            number = parse_number(state)
            if number is None:
                if metric in ("systolic", "diastolic"):
                    _LOG.warning(
                        "Blood pressure reading at %s skipped: %s has no value", key, metric
                    )
                    return []
                continue
            values.append(MetricValue(metric, num=number, unit=_unit(state, default_unit)))
        measurement_type = self._measurement_type()
        if measurement_type:
            values.append(MetricValue("measurement_type", text=measurement_type))
        for metric in self.metrics:
            if metric in ("measured_at", "systolic", "diastolic", "pulse"):
                continue
            state = self._state(metric)
            if not is_valid(state):
                continue
            flag = state["state"].strip().lower()
            if flag in ("on", "off"):
                values.append(MetricValue(metric, num=1.0 if flag == "on" else 0.0))
            else:
                number = parse_number(state)
                if number is not None:
                    values.append(MetricValue(metric, num=number, unit=_unit(state, None)))
        self._last_key = key
        return [Reading(self.kind, measured_at=key, source_key=key, values=values)]

    def _measurement_type(self) -> str | None:
        # hass-omron puts the same attribute on every measurement sensor.
        for metric in ("measured_at", "systolic", "diastolic", "pulse"):
            attributes = (self._state(metric) or {}).get("attributes") or {}
            value = attributes.get("measurement_type")
            if isinstance(value, str) and value.strip():
                # Older hass-omron versions used "Single" / "TruRead Average".
                return value.strip().lower().replace(" ", "_")
        return None


class ScaleGrouper(Grouper):
    """Body composition: a stabilized weight, plus impedance if it follows."""

    kind = "body_composition"

    def __init__(self, metrics: dict[str, str], window: float | None = None) -> None:
        super().__init__(metrics)
        self.window = SCALE_WINDOW_SECONDS if window is None else window
        self._pending: dict | None = None

    def on_state(self, entity_id, old, new, now):
        metric = self._by_entity.get(entity_id)
        if metric is None:
            return []
        if new is None:
            self.states.pop(entity_id, None)
            return []
        self.states[entity_id] = new
        if metric == "weight":
            if parse_number(new) is None:
                return []
            out = self._close()
            self._open(new, deadline=now + self.window, uncertain=not is_valid(old))
            if "impedance" not in self.metrics or self.window <= 0:
                out += self._close()
            return out
        if metric == "impedance" and self._pending and parse_number(new) is not None:
            self._pending["impedance"] = new
            return self._close()
        return []

    def catch_up(self, states, now):
        self._remember(states)
        if self._pending:
            return []
        weight = self._state("weight")
        if parse_number(weight) is None:
            return []
        weighed_at = _state_time(weight)
        self._open(weight, deadline=now, uncertain=True)
        impedance = self._state("impedance")
        if parse_number(impedance) is not None and weighed_at and _state_time(impedance):
            lag = (_state_time(impedance) - weighed_at).total_seconds()
            if SCALE_MIN_IMPEDANCE_LAG_SECONDS <= lag <= self.window:
                self._pending["impedance"] = impedance
        if weighed_at and "impedance" not in self._pending and "impedance" in self.metrics:
            # The weighing may still be in progress: keep the window open
            # for whatever is left of it.
            remaining = self.window - (now - weighed_at.timestamp())
            if 0 < remaining <= self.window:
                self._pending["deadline"] = now + remaining
                return []
        return self._close()

    def flush(self, now):
        if self._pending and now >= self._pending["deadline"]:
            return self._close()
        return []

    def next_deadline(self):
        return self._pending["deadline"] if self._pending else None

    def _open(self, weight: dict, *, deadline: float, uncertain: bool) -> None:
        self._pending = {"weight": weight, "deadline": deadline, "uncertain": uncertain}

    def _close(self) -> list[Reading]:
        pending, self._pending = self._pending, None
        if pending is None:
            return []
        weight = pending["weight"]
        moment = _state_time(weight)
        number = parse_number(weight)
        if moment is None or number is None:
            return []
        values = [MetricValue("weight", num=number, unit=_unit(weight, "kg"))]
        impedance = pending.get("impedance")
        if impedance is not None:
            values.append(
                MetricValue("impedance", num=parse_number(impedance), unit=_unit(impedance, "ohm"))
            )
        key = iso_utc(moment)
        return [
            Reading(
                self.kind,
                measured_at=key,
                source_key=key,
                values=values,
                primary_num=number,
                uncertain=pending["uncertain"],
            )
        ]


class TemperatureGrouper(Grouper):
    """Temperature: every change to a valid number is one reading."""

    kind = "temperature"

    def on_state(self, entity_id, old, new, now):
        if entity_id not in self._by_entity:
            return []
        if new is None:
            self.states.pop(entity_id, None)
            return []
        self.states[entity_id] = new
        return self._reading(new, uncertain=not is_valid(old))

    def catch_up(self, states, now):
        self._remember(states)
        return self._reading(self._state("temperature"), uncertain=True)

    def _reading(self, state: dict | None, *, uncertain: bool) -> list[Reading]:
        number = parse_number(state)
        moment = _state_time(state)
        if number is None or moment is None:
            return []
        key = iso_utc(moment)
        return [
            Reading(
                self.kind,
                measured_at=key,
                source_key=key,
                values=[MetricValue("temperature", num=number, unit=_unit(state, "°C"))],
                primary_num=number,
                uncertain=uncertain,
            )
        ]


GROUPERS: dict[str, type[Grouper]] = {
    "blood_pressure": BloodPressureGrouper,
    "body_composition": ScaleGrouper,
    "temperature": TemperatureGrouper,
}
