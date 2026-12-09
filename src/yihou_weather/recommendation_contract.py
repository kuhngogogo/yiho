"""Recommendation Contract checks used at the display boundary."""

from collections.abc import Mapping, Sequence

from .models import DailyWeather


RECOMMENDATION_SCHEMA_VERSION = 3
OUTER_BOTTOM_IDS = frozenset(("shorts", "trousers"))
OUTFIT_SLOTS = ("base", "mid", "shell", "bottom", "accessories")


def validate_outfit_count_and_uniqueness(outfit: Mapping[str, Sequence[str]]) -> None:
    """Check totals and repeated IDs across all slots of a schema-validated outfit."""
    items = [garment_id for slot in OUTFIT_SLOTS for garment_id in outfit[slot]]
    if not 2 <= len(items) <= 6:
        raise ValueError("Available outfit must contain 2–6 garments.")
    if len(set(items)) != len(items):
        raise ValueError("A garment ID may appear only once per outfit.")


SLOT_IDS = {
    "base": frozenset(("tshirt_short", "tshirt_long", "sweatshirt", "thermal_underwear")),
    "mid": frozenset(("fleece", "down_jacket")),
    "shell": frozenset(("thin_jacket", "shell_jacket")),
    "bottom": OUTER_BOTTOM_IDS | {"long_johns"},
    "accessories": frozenset(("umbrella",)),
}
GARMENT_IDS = frozenset().union(*SLOT_IDS.values())


def unmet_protection_codes(
    weather_needs: Mapping[str, object] | None,
    outfit: Mapping[str, Sequence[str]] | None,
) -> list[str]:
    """Project confirmed protection gaps in the final outfit, in Contract order."""
    if weather_needs is not None and not isinstance(weather_needs, Mapping):
        raise ValueError("weather_needs must be an object or null.")
    codes = []
    for code, slot, garment_id in (
        ("wind_protection", "shell", "shell_jacket"),
        ("rain_protection", "accessories", "umbrella"),
    ):
        if weather_needs is not None and code in weather_needs:
            need = weather_needs[code]
            if need not in ("required", "not_required", "unknown"):
                raise ValueError(f"Invalid weather_needs value for {code}.")
            if need == "required" and outfit is not None and garment_id not in outfit[slot]:
                codes.append(code)
    return codes


def _validate_unmet_needs(recommendation: Mapping) -> None:
    expected = unmet_protection_codes(recommendation["weather_needs"], recommendation["outfit"])
    actual = recommendation["unmet_needs"]
    if not isinstance(actual, list) or actual != expected:
        raise ValueError(f"unmet_needs must match the final protection gaps in order: {expected!r}.")


def display_garment_ids(recommendation: Mapping) -> tuple[str, ...]:
    """Validate the presentation fields and preserve Contract slot and item order."""
    required = {"availability", "outfit", "weather_needs", "unmet_needs"}
    if not isinstance(recommendation, Mapping) or not required <= recommendation.keys():
        raise ValueError("Recommendation requires availability, outfit, weather_needs and unmet_needs.")
    version = recommendation.get("schema_version")
    if type(version) not in (int, float) or version != RECOMMENDATION_SCHEMA_VERSION:
        raise ValueError(f"Unsupported recommendation schema_version: {version!r}")
    availability, outfit = recommendation["availability"], recommendation["outfit"]
    if availability in ("unavailable", "not_applicable"):
        if outfit is not None:
            raise ValueError("Unavailable or inapplicable outfit must be null.")
        _validate_unmet_needs(recommendation)
        return ()
    if availability != "available":
        raise ValueError("Invalid availability.")
    garments = _validate_outfit(outfit)
    _validate_unmet_needs(recommendation)
    return garments


def _validate_outfit(outfit: object) -> tuple[str, ...]:
    if not isinstance(outfit, Mapping) or outfit.keys() != SLOT_IDS.keys():
        raise ValueError("Available recommendation requires the five outfit slots.")

    for slot in OUTFIT_SLOTS:
        items = outfit[slot]
        if not isinstance(items, list):
            raise ValueError(f"Outfit slot {slot} must be an array.")
        for garment_id in items:
            if not isinstance(garment_id, str) or garment_id not in GARMENT_IDS:
                raise ValueError(f"Unknown garment_id: {garment_id!r}")
            if garment_id not in SLOT_IDS[slot]:
                raise ValueError(f"Invalid garment_id {garment_id!r} in slot {slot}.")
    validate_outfit_count_and_uniqueness(outfit)

    base = outfit["base"]
    if not (len(base) == 1 and base[0] != "thermal_underwear"
            or len(base) == 2 and base[0] == "thermal_underwear"):
        raise ValueError("Base requires one regular garment after any thermal_underwear.")
    if len(outfit["mid"]) > 1 or len(outfit["shell"]) > 1:
        raise ValueError("Mid and Shell each allow at most one garment.")
    bottom = outfit["bottom"]
    if not (len(bottom) == 1 and bottom[0] in OUTER_BOTTOM_IDS
            or bottom == ["long_johns", "trousers"]):
        raise ValueError("Bottom requires one outer garment. Long johns must precede trousers.")
    return tuple(garment_id for slot in OUTFIT_SLOTS for garment_id in outfit[slot])


RECOMMENDATION_FIELDS = frozenset((
    "schema_version", "date", "day_role", "availability", "thermal_level",
    "outfit", "weather_needs", "reasons", "unmet_needs", "data_quality_notes",
))


def validate_recommendation_window(
    days: Sequence[DailyWeather], recommendations: Sequence[Mapping[str, object]],
) -> None:
    """Check the display handoff for a schema-validated recommendation window."""
    if not isinstance(recommendations, Sequence) or len(recommendations) != len(days):
        raise ValueError("Expected one V2 recommendation for each weather day.")
    for day, recommendation in zip(days, recommendations, strict=True):
        if not isinstance(recommendation, Mapping) or recommendation.keys() != RECOMMENDATION_FIELDS:
            raise ValueError(f"Invalid V2 recommendation fields for {day.date}.")
        if recommendation["date"] != day.date.isoformat() or recommendation["day_role"] != day.day_role:
            raise ValueError(f"Recommendation date and day_role must match weather day {day.date}.")
        if (recommendation["availability"] == "not_applicable") != (day.day_role == "history"):
            raise ValueError(f"Recommendation availability conflicts with day_role for {day.date}.")
        display_garment_ids(recommendation)
