"""Display-time formatting: labels, per-kind summaries and derived figures.

Derived figures are computed here, on the way to the screen, and are never
written to the database.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .db import Measurement, MetricValue
from .sources import iso_utc, parse_timestamp

KIND_LABELS = {
    "blood_pressure": "Blood pressure",
    "body_composition": "Body composition",
    "temperature": "Temperature",
}
# The same kinds, named as devices.
DEVICE_KIND_LABELS = {
    "blood_pressure": "Blood pressure monitor",
    "body_composition": "Scale",
    "temperature": "Temperature sensor",
}
METRIC_LABELS = {
    "measured_at": "Measured at",
    "systolic": "Systolic",
    "diastolic": "Diastolic",
    "pulse": "Pulse",
    "measurement_type": "Measurement type",
    "irregular_pulse": "Irregular pulse",
    "body_movement": "Body movement",
    "cuff_fit": "Cuff too loose",
    "improper_position": "Improper position",
    "low_battery": "Low battery",
    "weight": "Weight",
    "impedance": "Impedance",
    "temperature": "Temperature",
}
MEASUREMENT_TYPE_LABELS = {"single": "Single", "truread_average": "TruRead average"}
UNIT_LABELS = {"ohm": "Ω"}
# Order of the known metrics on the detail page and in the CSV export.
METRIC_ORDER = tuple(METRIC_LABELS)


def kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind, kind.replace("_", " ").capitalize())


def device_kind_label(kind: str) -> str:
    return DEVICE_KIND_LABELS.get(kind, kind_label(kind))


def metric_label(metric: str) -> str:
    return METRIC_LABELS.get(metric, metric.replace("_", " ").capitalize())


def unit_label(unit: str | None) -> str:
    return UNIT_LABELS.get(unit or "", unit or "")


def sort_metrics(metrics) -> list[str]:
    order = {name: index for index, name in enumerate(METRIC_ORDER)}
    return sorted(metrics, key=lambda name: (order.get(name, len(order)), name))


def number(value: float | None, *, min_decimals: int = 0, max_decimals: int = 2) -> str:
    """Format without trailing zeros beyond `min_decimals`."""
    if value is None:
        return ""
    text = f"{value:.{max_decimals}f}"
    if "." in text:
        whole, _, fraction = text.partition(".")
        fraction = fraction.rstrip("0").ljust(min_decimals, "0")
        text = f"{whole}.{fraction}" if fraction else whole
    return text


_DECIMALS = {"weight": 1, "temperature": 1}


def value_text(value: MetricValue) -> str:
    """One stored value as text, with its unit."""
    if value.metric == "measurement_type" and value.text:
        return MEASUREMENT_TYPE_LABELS.get(value.text, value.text)
    if value.num is None:
        return value.text or ""
    if value.unit is None and value.num in (0.0, 1.0) and value.metric not in ("systolic", "diastolic", "pulse"):
        return "Yes" if value.num else "No"
    text = number(value.num, min_decimals=_DECIMALS.get(value.metric, 0))
    return f"{text} {unit_label(value.unit)}".strip()


def _is_flag(value: MetricValue) -> bool:
    return value.unit is None and value.text is None and value.num in (0.0, 1.0)


def summary(measurement: Measurement) -> str:
    """The one-line summary shown in the measurements table."""
    values = measurement.values
    parts: list[str] = []
    if measurement.kind == "blood_pressure":
        systolic, diastolic = values.get("systolic"), values.get("diastolic")
        if systolic and diastolic:
            parts.append(
                f"{number(systolic.num)}/{number(diastolic.num)} {unit_label(systolic.unit) or 'mmHg'}"
            )
        if "pulse" in values:
            parts.append(f"pulse {number(values['pulse'].num)}")
        kind = values.get("measurement_type")
        if kind and kind.text == "truread_average":
            parts.append("TruRead")
        for metric in sort_metrics(values):
            value = values[metric]
            if metric not in ("systolic", "diastolic", "pulse") and _is_flag(value) and value.num:
                parts.append(metric_label(metric).lower())
    elif measurement.kind == "body_composition":
        if "weight" in values:
            parts.append(value_text(values["weight"]))
        if "impedance" in values:
            parts.append(f"impedance {value_text(values['impedance'])}")
    elif measurement.kind == "temperature":
        if "temperature" in values:
            parts.append(value_text(values["temperature"]))
    if not parts:
        parts = [f"{metric_label(m).lower()} {value_text(values[m])}" for m in sort_metrics(values)]
    return " · ".join(parts)


def _bp_category(systolic: float, diastolic: float) -> str:
    """Office blood pressure classification of the 2023 ESH guidelines.

    When systolic and diastolic fall in different categories the higher one
    applies.
    """
    bands = (
        (180, 110, "Grade 3 hypertension"),
        (160, 100, "Grade 2 hypertension"),
        (140, 90, "Grade 1 hypertension"),
        (130, 85, "High-normal"),
        (120, 80, "Normal"),
    )
    for sys_min, dia_min, label in bands:
        if systolic >= sys_min or diastolic >= dia_min:
            return label
    return "Optimal"


def derived(measurement: Measurement) -> list[tuple[str, str]]:
    """Figures computed from the stored values: (label, text) pairs."""
    values = measurement.values
    out: list[tuple[str, str]] = []
    if measurement.kind == "blood_pressure":
        systolic, diastolic = values.get("systolic"), values.get("diastolic")
        if systolic and diastolic and systolic.num is not None and diastolic.num is not None:
            unit = unit_label(systolic.unit) or "mmHg"
            pulse_pressure = systolic.num - diastolic.num
            out.append(("Pulse pressure", f"{number(pulse_pressure)} {unit}"))
            out.append(
                (
                    "Mean arterial pressure (estimate)",
                    f"{number(diastolic.num + pulse_pressure / 3, max_decimals=1)} {unit}",
                )
            )
            if unit == "mmHg":
                out.append(("Category (ESH 2023, office)", _bp_category(systolic.num, diastolic.num)))
    return out


# --- time -------------------------------------------------------------------


def zone(name: str | None) -> ZoneInfo | timezone:
    """The display time zone, falling back to UTC when unknown."""
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return timezone.utc


def local_time(iso: str | None, tz) -> str:
    moment = parse_timestamp(iso)
    if moment is None:
        return iso or ""
    return moment.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def local_time_seconds(iso: str | None, tz) -> str:
    moment = parse_timestamp(iso)
    if moment is None:
        return iso or ""
    return moment.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")


def parse_date(text: str | None) -> date | None:
    try:
        return date.fromisoformat((text or "").strip())
    except ValueError:
        return None


def day_bounds(first: date | None, last: date | None, tz) -> tuple[str | None, str | None]:
    """UTC bounds for an inclusive range of local dates: (since, until)."""
    since = until = None
    if first:
        since = iso_utc(datetime(first.year, first.month, first.day, tzinfo=tz))
    if last:
        after = last + timedelta(days=1)
        until = iso_utc(datetime(after.year, after.month, after.day, tzinfo=tz))
    return since, until
