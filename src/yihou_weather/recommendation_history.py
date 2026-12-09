"""Read-only validation of the original, pre-A1 Recommendation Contract V3."""

import json
from functools import cache
from importlib.resources import files


@cache
def _historical_validator():
    from jsonschema import Draft202012Validator, FormatChecker

    schema = files(__package__).joinpath("assets", "recommendation-v3-history.schema.json")
    return Draft202012Validator(json.loads(schema.read_text(encoding="utf-8")), format_checker=FormatChecker())


def validate_historical_v3_day(record: object) -> None:
    """Validate in place without changing, relabeling, or forwarding the historical record."""
    _historical_validator().validate(record)
