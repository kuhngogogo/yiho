import copy
import hashlib
import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker, ValidationError

from fixtures.render_sample import v2_sample_recommendations, weather_sample
from yihou_weather.cache import CachedWeather, CacheStatus
from yihou_weather.recommendation_contract import display_garment_ids
from yihou_weather.recommendation_history import validate_historical_v3_day
from yihou_weather.recommendation_v4 import REASON_CODES, validate_v4_day, validate_v4_window

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "docs/schemas/recommendation-v4.schema.json").read_text())


class RecommendationV4Test(unittest.TestCase):
    def setUp(self):
        self.bundle = weather_sample()
        cache = CachedWeather(CacheStatus.FRESH, self.bundle)
        self.legacy = tuple(v2_sample_recommendations("two")(cache))
        self.records = tuple(record | {
            "schema_version": 4,
            "reasons": [],
            "weather_needs": None if record["day_role"] == "history" else {
                "wind_protection": "unknown", "rain_protection": "unknown",
            },
        } for record in self.legacy)
        self.today = self.records[2]
        self.validator = Draft202012Validator(SCHEMA, format_checker=FormatChecker())

    def assert_parity(self, record, valid):
        self.assertEqual(self.validator.is_valid(record), valid)
        if valid:
            validate_v4_day(record)
        else:
            with self.assertRaises(ValueError):
                validate_v4_day(record)

    def test_history_snapshot_and_read_only_compatibility(self):
        schema_path = ROOT / "src/yihou_weather/assets/recommendation-v3-history.schema.json"
        self.assertEqual(hashlib.sha256(schema_path.read_bytes()).hexdigest(),
                         "8fedd5493f5c861dad665c4fc13f61003bc1309576eccead3dd7de2fa15366c5")
        legacy = copy.deepcopy(self.legacy[2])
        legacy["outfit"]["bottom"] = ["long_johns", "shorts"]
        original = copy.deepcopy(legacy)
        validate_historical_v3_day(legacy)
        self.assertEqual(legacy, original)
        self.assert_parity(legacy | {"schema_version": 4}, False)
        with self.assertRaises(ValueError):
            display_garment_ids(legacy)
        with self.assertRaises(ValidationError):
            validate_historical_v3_day(self.today)
        self.assertTrue(display_garment_ids(self.legacy[2]))

    def test_fields_and_dates(self):
        Draft202012Validator.check_schema(SCHEMA)
        self.assert_parity(self.today, True)
        for field in self.today:
            self.assert_parity({key: value for key, value in self.today.items() if key != field}, False)
        self.assert_parity(self.today | {"extra": False}, False)
        for value in ("2026-02-29", "2026-W49-5", "2026-01-01\n", None):
            self.assert_parity(self.today | {"date": value}, False)

    def test_availability_and_weather_states(self):
        history = self.records[0]
        self.assert_parity(history, True)
        for field, invalid in (("reasons", ["temperature"]), ("thermal_level", "T1"),
                               ("day_role", "today"), ("outfit", {}), ("weather_needs", {})):
            self.assert_parity(history | {field: invalid}, False)
        self.assert_parity(self.today | {"outfit": None, "availability": "unavailable",
                                       "thermal_level": None}, True)
        self.assert_parity(self.today | {"availability": "unavailable"}, False)
        self.assert_parity(self.today | {"thermal_level": None}, False)
        for weather in ({}, None, {"wind_protection": "unknown"},
                        {"wind_protection": "unknown", "rain_protection": "unexpected"}):
            self.assert_parity(self.today | {"weather_needs": weather}, False)

    def test_reasons_and_quality_notes(self):
        for code in REASON_CODES:
            self.assert_parity(self.today | {"reasons": [code]}, True)
        for reasons in ([], list(REASON_CODES)):
            self.assert_parity(self.today | {"reasons": reasons}, True)
        for reasons in (["gust", "temperature"], ["wind", "wind"], ["data_unavailable"], [None]):
            self.assert_parity(self.today | {"reasons": reasons}, False)
        missing = {"code": "observation_missing", "signal": "wind"}
        conflict = {"code": "evidence_conflict", "signal": "precipitation"}
        self.assert_parity(self.today | {"data_quality_notes": [conflict, missing]}, True)
        for notes in ([missing, missing], [missing | {"message": "unknown"}], [missing | {"signal": "temperature"}]):
            self.assert_parity(self.today | {"data_quality_notes": notes}, False)

    def test_public_contract_allows_confirmed_gaps_in_order(self):
        record = self.today | {"weather_needs": {"wind_protection": "required", "rain_protection": "required"}}
        for codes in ([], ["wind_protection"], ["rain_protection", "wind_protection"]):
            self.assert_parity(record | {"unmet_needs": codes}, False)
        self.assert_parity(record | {"unmet_needs": ["wind_protection", "rain_protection"]}, True)
        self.assert_parity(record | {"outfit": None, "availability": "unavailable", "unmet_needs": []}, True)
        full = {"base": ["thermal_underwear", "sweatshirt"], "mid": ["down_jacket"], "shell": ["shell_jacket"],
                "bottom": ["long_johns", "trousers"], "accessories": ["umbrella"]}
        self.assert_parity(record | {"outfit": full, "unmet_needs": []}, False)
        self.assert_parity(record | {"outfit": full | {"base": ["sweatshirt"]}, "unmet_needs": []}, True)

    def test_six_day_window_and_version_isolation(self):
        validate_v4_window(self.bundle.days, self.records)
        for records in (self.records[:-1], self.records[::-1], self.records[:2] + self.legacy[2:]):
            with self.assertRaises(ValueError):
                validate_v4_window(self.bundle.days, records)
        for version in (2, 3, "4", True, None):
            self.assert_parity(self.today | {"schema_version": version}, False)
