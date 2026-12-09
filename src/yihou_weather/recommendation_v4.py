"""V4 contract validation, independent of the temporary V3 offline renderer."""

from collections.abc import Mapping, Sequence
from datetime import date, timedelta

from .models import DailyWeather
from .recommendation_contract import (
    RECOMMENDATION_FIELDS,
    _validate_outfit,
    unmet_protection_codes,
)

V4_SCHEMA_VERSION = 4
REASON_CODES = ("temperature", "wind", "gust", "precipitation", "temperature_range")
WEATHER_NEEDS = ("wind_protection", "rain_protection")
NEED_STATES = ("required", "not_required", "unknown")
QUALITY_CODES = ("observation_missing", "evidence_conflict")
QUALITY_SIGNALS = ("wind", "gust", "precipitation")
THERMAL_LEVELS = ("T1", "T2", "T3", "T4", "T5", "T6")
DAY_ROLES = ("history", "history", "today", "future", "future", "future")


def validate_v4_day(record: Mapping[str, object]) -> None:
    """Validate V4 JSON data without inferring upstream evidence."""
    if not isinstance(record, Mapping) or record.keys() != RECOMMENDATION_FIELDS:
        raise ValueError("V4 requires exactly ten fields.")
    version = record["schema_version"]
    if type(version) not in (int, float) or version != V4_SCHEMA_VERSION:
        raise ValueError("Expected Recommendation Contract V4.")
    label = record["date"]
    if not isinstance(label, str) or len(label) != 10 or date.fromisoformat(label).isoformat() != label:
        raise ValueError("Expected a real date in YYYY-MM-DD form.")

    role, availability = record["day_role"], record["availability"]
    thermal, outfit, weather = record["thermal_level"], record["outfit"], record["weather_needs"]
    reasons, unmet, quality = record["reasons"], record["unmet_needs"], record["data_quality_notes"]
    if role == "history":
        if (availability != "not_applicable" or any(value is not None for value in (thermal, outfit, weather))
                or reasons != [] or unmet != [] or quality != []):
            raise ValueError("History must be not_applicable with empty recommendation fields.")
        return
    if role not in ("today", "future") or availability not in ("available", "unavailable"):
        raise ValueError("Invalid forecast day role or availability.")
    if not isinstance(weather, Mapping) or weather.keys() != set(WEATHER_NEEDS):
        raise ValueError("V4 requires explicit wind and rain needs.")
    if any(state not in NEED_STATES for state in weather.values()):
        raise ValueError("Invalid protection need state.")
    if thermal is not None and thermal not in THERMAL_LEVELS:
        raise ValueError("Invalid thermal level.")
    if not isinstance(reasons, list) or reasons != [code for code in REASON_CODES if code in reasons]:
        raise ValueError("Invalid, repeated or out-of-order reasons.")
    if not isinstance(quality, list):
        raise ValueError("Expected a quality notes array.")
    seen = set()
    for note in quality:
        if not isinstance(note, Mapping) or note.keys() != {"code", "signal"}:
            raise ValueError("Quality notes require code and signal only.")
        pair = note["code"], note["signal"]
        if pair[0] not in QUALITY_CODES or pair[1] not in QUALITY_SIGNALS or pair in seen:
            raise ValueError("Invalid or repeated quality note.")
        seen.add(pair)

    if availability == "available":
        if thermal is None:
            raise ValueError("An available recommendation requires a thermal level.")
        _validate_outfit(outfit)
    elif outfit is not None:
        raise ValueError("An unavailable recommendation cannot carry an outfit.")
    if unmet != unmet_protection_codes(weather, outfit):
        raise ValueError("unmet_needs must match the final protection gaps in order.")


def validate_v4_window(days: Sequence[DailyWeather], records: Sequence[Mapping[str, object]]) -> None:
    if len(days) != len(DAY_ROLES) or len(records) != len(DAY_ROLES):
        raise ValueError("Expected a complete six-day V4 window.")
    for index, (day, record, role) in enumerate(zip(days, records, DAY_ROLES, strict=True)):
        validate_v4_day(record)
        if (day.date - days[0].date != timedelta(days=index) or day.day_role != role
                or record["date"] != day.date.isoformat() or record["day_role"] != role):
            raise ValueError("V4 dates and roles must match the consecutive weather window.")
