"""Compose V3 recommendations from F1 needs and explicitly supplied garment choices."""

from collections.abc import Callable
from dataclasses import dataclass

from .cache import CachedWeather
from .recommendation_contract import (
    OUTER_BOTTOM_IDS,
    SLOT_IDS,
    display_garment_ids,
    unmet_protection_codes,
    validate_recommendation_window,
)
from .recommendation_v4 import V4_SCHEMA_VERSION, validate_v4_day, validate_v4_window
from .requirement_engine import (
    DailyRequirements, Need, RequirementRules, decimal_temperature, evaluate_production_day,
    evaluate_requirements, weather_quality_notes, weather_reason_codes,
)

_MAX_ITEMS = 6
_REGULAR_TOP_IDS = SLOT_IDS["base"] - {"thermal_underwear"}


@dataclass(frozen=True, slots=True)
class GarmentChoices:
    """Applicable thermal choices in policy order. Each Mid is a separate alternative."""

    base_top: str
    outer_bottom: str
    mid_candidates: tuple[str, ...] = ()
    thin_jacket: bool = False
    long_johns: bool = False
    thermal_underwear: bool = False

    def __post_init__(self) -> None:
        if self.base_top not in _REGULAR_TOP_IDS or self.outer_bottom not in OUTER_BOTTOM_IDS:
            raise ValueError("Choices require a regular base top and one outer bottom from the Catalog.")
        if self.long_johns and self.outer_bottom != "trousers":
            raise ValueError("Catalog requires trousers with long_johns.")
        if (len(set(self.mid_candidates)) != len(self.mid_candidates)
                or not SLOT_IDS["mid"].issuperset(self.mid_candidates)):
            raise ValueError("Mid alternatives must be distinct Catalog Mid garments.")


# Return None when the available evidence cannot support reliable basic clothing.
GarmentPolicy = Callable[[DailyRequirements], GarmentChoices | None]


def _compose_outfit(needs: DailyRequirements, choices: GarmentChoices) -> dict[str, list[str]]:
    wind_required = needs.wind_protection is Need.REQUIRED
    shell = "shell_jacket" if wind_required else ("thin_jacket" if choices.thin_jacket else None)
    mid = next((garment for garment in choices.mid_candidates if
                garment != "down_jacket" or not wind_required or needs.special_layering_allowed), None)
    outfit = {
        "base": [choices.base_top],
        "mid": [mid] if mid else [],
        "shell": [shell] if shell else [],
        "bottom": [choices.outer_bottom],
        "accessories": ["umbrella"] if needs.rain_protection is Need.REQUIRED else [],
    }

    remaining = _MAX_ITEMS - sum(map(len, outfit.values()))
    # Protect the selected core and weather protection before allocating optional inner layers.
    for slot, garment, applicable in (
        ("bottom", "long_johns", choices.long_johns),
        ("base", "thermal_underwear", choices.thermal_underwear),
    ):
        if applicable and remaining > 0:
            outfit[slot].insert(0, garment)
            remaining -= 1
    return outfit


def compose_day(needs: DailyRequirements, *, select: GarmentPolicy) -> dict[str, object]:
    """Publish one complete V3 record. Weather states come directly from F1."""
    outfit = None
    if needs.day_role == "history":
        availability = "not_applicable"
    elif needs.thermal_level is None:
        availability = "unavailable"
    else:
        choices = select(needs)
        if choices is None:
            availability = "unavailable"
        else:
            outfit = _compose_outfit(needs, choices)
            availability = "available"

    weather_fields = needs.contract_fields()
    record = weather_fields | {
        "availability": availability,
        "outfit": outfit,
        "reasons": [] if needs.day_role == "history" else weather_reason_codes(needs),
        "unmet_needs": unmet_protection_codes(weather_fields["weather_needs"], outfit),
        "data_quality_notes": [],
    }
    display_garment_ids(record)
    return record


def recommend_v2(weather: CachedWeather, *, rules: RequirementRules,
                 select: GarmentPolicy) -> tuple[dict[str, object], ...]:
    """Create records for the renderer from the same usable weather snapshot."""
    needs = evaluate_requirements(weather, rules)
    if not needs:
        return ()
    records = tuple(compose_day(day, select=select) for day in needs)
    validate_recommendation_window(weather.bundle.days, records)
    return records


def production_choices(needs: DailyRequirements) -> GarmentChoices | None:
    """Select only items with established first-release applicability."""
    if needs.temp_max_c is None or needs.temp_min_c is None or needs.thermal_level is None:
        return None
    high, low = decimal_temperature(needs.temp_max_c), decimal_temperature(needs.temp_min_c)
    level = needs.thermal_level
    if level == "T1":
        return GarmentChoices("tshirt_short", "shorts")
    if level == "T2":
        return GarmentChoices("tshirt_short", "trousers")
    if level == "T3":
        return GarmentChoices("tshirt_long", "trousers", thin_jacket=low <= 15 and high <= 26)
    if level == "T4" and low >= 10:
        return GarmentChoices("sweatshirt", "trousers")
    base = "tshirt_long" if high >= 20 else "sweatshirt"
    mid = ("down_jacket",) if level == "T6" else ("fleece",)
    return GarmentChoices(base, "trousers", mid_candidates=mid,
                          long_johns=level in ("T5", "T6") and low <= 3 and high <= 13)


def compose_v4_day(needs: DailyRequirements) -> dict[str, object]:
    """Publish a V4 record under C07, which is stricter than the public contract."""
    history = needs.day_role == "history"
    weather = None if history else {
        "wind_protection": needs.wind_protection.value,
        "rain_protection": needs.rain_protection.value,
    }
    choices = None if history else production_choices(needs)
    outfit = _compose_outfit(needs, choices) if choices is not None else None
    if unmet_protection_codes(weather, outfit):
        outfit = None
    record = {
        "schema_version": V4_SCHEMA_VERSION,
        "date": needs.date.isoformat(),
        "day_role": needs.day_role,
        "availability": "not_applicable" if history else ("available" if outfit is not None else "unavailable"),
        "thermal_level": None if history else needs.thermal_level,
        "outfit": outfit,
        "weather_needs": weather,
        "reasons": [] if history else weather_reason_codes(needs),
        "unmet_needs": [],
        "data_quality_notes": [] if history else weather_quality_notes(needs),
    }
    validate_v4_day(record)
    return record


def recommend_production_window(weather: CachedWeather) -> tuple[dict[str, object], ...]:
    """Use one usable six-day weather snapshot for F1, F2 and window validation."""
    if weather.bundle is None or not weather.allows_advice:
        return ()
    days = weather.bundle.days
    records = tuple(compose_v4_day(evaluate_production_day(day)) for day in days)
    validate_v4_window(days, records)
    return records
