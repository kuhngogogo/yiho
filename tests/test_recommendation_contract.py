import json
import os
import re
import unittest
from pathlib import Path

from yihou_weather.recommendation_contract import (
    OUTFIT_SLOTS,
    RECOMMENDATION_SCHEMA_VERSION,
    RECOMMENDATION_FIELDS,
    SLOT_IDS,
    display_garment_ids,
    validate_outfit_count_and_uniqueness,
)

try:
    from jsonschema import Draft202012Validator, FormatChecker
except ModuleNotFoundError as error:
    if error.name != "jsonschema":
        raise
    if os.getenv("YIHOU_REQUIRE_JSONSCHEMA") == "1":
        raise RuntimeError("jsonschema is required for the strict contract test run.") from error
    Draft202012Validator = None


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
SCHEMA = json.loads((ROOT / "docs" / "schemas" / "recommendation-contract.schema.json").read_text())
VALID = json.loads((FIXTURES / "recommendation_contract_valid.json").read_text())
INVALID = json.loads((FIXTURES / "recommendation_contract_invalid.json").read_text())


def enum_values(schema):
    """Collect garment-valued enums and consts from a single slot schema."""
    if not isinstance(schema, dict):
        return set()
    values = set(schema.get("enum", ()))
    if "const" in schema:
        values.add(schema["const"])
    return values.union(*(enum_values(child) for child in schema.get("oneOf", ())),
                        *(enum_values(child) for child in schema.get("prefixItems", ())),
                        enum_values(schema.get("items")))


class OutfitStructureTest(unittest.TestCase):
    def test_required_handoff_fields_match_schema(self):
        self.assertEqual(set(SCHEMA["required"]), RECOMMENDATION_FIELDS)

    def test_slot_id_sets_match_catalog_roles(self):
        doc = (ROOT / "docs" / "garment-system.md").read_text().split("### 4.2")[0]
        records = re.findall(r"^\| [^|]+ \| [^|]+ \| " + chr(96) + r"([a-z_]+)" + chr(96) + r" \| ([^|]+?) \|", doc, re.M)
        role_slot = {
            "Base": "base", "Base，额外贴身层": "base", "Mid": "mid", "Shell": "shell",
            "Mid（`mid_top`）": "mid", "Shell（`shell_top`）": "shell",
            "Bottom": "bottom", "Bottom 类": "bottom", "Accessory": "accessories",
        }
        from_catalog = {slot: set() for slot in OUTFIT_SLOTS}
        for garment_id, role in records:
            from_catalog[role_slot[role]].add(garment_id)
        properties = SCHEMA["$defs"]["outfit"]["properties"]
        self.assertEqual(tuple(properties), OUTFIT_SLOTS)
        self.assertEqual(SLOT_IDS, from_catalog)
        self.assertEqual(len(records), 12)
        self.assertEqual(len({garment_id for garment_id, _ in records}), 12)
        self.assertEqual({slot: enum_values(properties[slot]) for slot in OUTFIT_SLOTS}, from_catalog)

    def test_fixture_counts_cover_two_through_six(self):
        for name, expected in zip(("two", "three", "four", "five", "six"), range(2, 7), strict=True):
            with self.subTest(name=name):
                outfit = VALID[name]["outfit"]
                self.assertEqual(sum(len(outfit[slot]) for slot in OUTFIT_SLOTS), expected)
                validate_outfit_count_and_uniqueness(outfit)

    def test_cross_slot_duplicate_guard(self):
        outfit = VALID["two"]["outfit"] | {"mid": ["tshirt_short"]}
        with self.assertRaisesRegex(ValueError, "only once"):
            validate_outfit_count_and_uniqueness(outfit)

    def test_count_guard(self):
        for key in ("zero_items", "one_item", "seven_items", "seven_across_slots"):
            with self.subTest(name=key), self.assertRaisesRegex(ValueError, "2–6"):
                validate_outfit_count_and_uniqueness(INVALID[key]["outfit"])


    def test_runtime_accepts_all_valid_fixtures(self):
        for key, recommendation in VALID.items():
            with self.subTest(name=key):
                outfit = recommendation["outfit"]
                expected = tuple(item for slot in OUTFIT_SLOTS for item in outfit[slot]) if outfit else ()
                self.assertEqual(display_garment_ids(recommendation), expected)

    def test_runtime_bottom_rules_and_cross_slot_limit(self):
        checks = {
            "bottom_inner_only": "Bottom requires",
            "bottom_inner_with_shorts": "Bottom requires",
            "bottom_two_outer": "Bottom requires",
            "bottom_reversed": "Bottom requires",
            "bottom_duplicate_inner": "only once",
            "bottom_three": "Bottom requires",
            "seven_across_slots": "2–6",
        }
        for key, message in checks.items():
            with self.subTest(name=key), self.assertRaisesRegex(ValueError, message):
                display_garment_ids(INVALID[key])

    def test_runtime_preserves_v2_data(self):
        legacy = INVALID["historical_v2_single_bottom"]
        before = json.dumps(legacy)
        with self.assertRaisesRegex(ValueError, "schema_version"):
            display_garment_ids(legacy)
        self.assertEqual(json.dumps(legacy), before)


@unittest.skipUnless(Draft202012Validator, "Draft 2020-12 validator unavailable in this interpreter")
class RecommendationSchemaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Draft202012Validator.check_schema(SCHEMA)
        cls.validator = Draft202012Validator(SCHEMA, format_checker=FormatChecker())

    def test_reason_code_definition_matches_approved_values(self):
        approved = (
            "temperature", "low_temperature", "high_temperature", "wind",
            "gust", "precipitation", "temperature_range", "data_unavailable",
        )
        definition = SCHEMA["$defs"]["reason_code"]
        self.assertCountEqual(definition["enum"], approved)
        fixture = VALID["all_approved_reasons"]
        self.assertCountEqual(fixture["reasons"], approved)
        self.validator.validate(fixture)
        for code in approved:
            with self.subTest(code=code):
                self.validator.validate(fixture | {"reasons": [code]})
        checker = Draft202012Validator(definition)
        for value in (*approved, "unknown", "humidity_adjustment", 1, None, ["wind"]):
            with self.subTest(value=value):
                self.assertEqual(checker.is_valid(value), value in approved)

    def test_structurally_valid_fixtures(self):
        for key, recommendation in VALID.items():
            with self.subTest(name=key):
                self.validator.validate(recommendation)
                outfit = recommendation["outfit"]
                if outfit is not None:
                    validate_outfit_count_and_uniqueness(outfit)

    def test_invalid_fixtures(self):
        expected_fields = {
            "available_null": "outfit",
            "history_with_outfit": "outfit",
            "history_available": "availability",
            "string_schema_version": "schema_version",
            "wrong_integer_schema_version": "schema_version",
            "boolean_schema_version": "schema_version",
            "fractional_schema_version": "schema_version",
            "bottom_inner_only": "outfit",
            "bottom_inner_with_shorts": "outfit",
            "bottom_two_outer": "outfit",
            "bottom_reversed": "outfit",
            "bottom_duplicate_inner": "outfit",
            "bottom_three": "outfit",
            "seven_across_slots": "outfit",
            "reasons_scalar": "reasons",
            "unregistered_reason": "reasons",
            "nonstring_reason": "reasons",
            "history_null_reasons": "reasons",
            "history_null_unmet_needs": "unmet_needs",
            "nonstring_unmet_need": "unmet_needs",
            "quality_note_free_text": "data_quality_notes",
        }
        for key, recommendation in INVALID.items():
            with self.subTest(name=key):
                errors = list(self.validator.iter_errors(recommendation))
                self.assertTrue(errors)
                if key in expected_fields:
                    self.assertTrue(all(
                        list(error.absolute_path)[:1] == [expected_fields[key]] for error in errors
                    ))

    def test_approved_pair_occupies_mid_and_shell(self):
        rec = VALID["six"]
        self.assertEqual(rec["outfit"]["mid"], ["down_jacket"])
        self.assertEqual(rec["outfit"]["shell"], ["shell_jacket"])
        self.validator.validate(rec)
        self.validator.validate(VALID["mid_and_shell_structure_only"])
        self.assertFalse(self.validator.is_valid(INVALID["unapproved_double_shell"]))

    def test_day_role_states_and_unknown_weather(self):
        for fixture, role, availability in (
            ("two", "today", "available"),
            ("future_unavailable", "future", "unavailable"),
            ("history_not_applicable", "history", "not_applicable"),
        ):
            with self.subTest(role=role):
                rec = VALID[fixture]
                self.assertEqual(rec["day_role"], role)
                self.assertEqual(rec["availability"], availability)
                self.assertEqual(rec["outfit"] is None, availability != "available")
                self.validator.validate(rec)
        rec = VALID["two"] | {"weather_needs": {"wind_protection": "unknown", "rain_protection": "unknown"}}
        self.validator.validate(rec)

    def test_schema_and_runtime_agree_on_protection_gaps(self):
        wind, rain = "wind_protection", "rain_protection"
        required = dict.fromkeys((wind, rain), "required")
        both_protections = VALID["two"]["outfit"] | {
            "shell": ["shell_jacket"],
            "accessories": ["umbrella"],
        }
        two = VALID["two"]
        both_gaps = two | {"weather_needs": required}
        cases = (
            ("wind gap", two | {"weather_needs": {wind: "required"}, "unmet_needs": [wind]}, True),
            ("rain gap", two | {"weather_needs": {rain: "required"}, "unmet_needs": [rain]}, True),
            ("both gaps", both_gaps | {"unmet_needs": [wind, rain]}, True),
            ("both covered", both_gaps | {"outfit": both_protections}, True),
            ("only wind uncovered", both_gaps | {
                "outfit": both_protections | {"shell": ["thin_jacket"]}, "unmet_needs": [wind],
            }, True),
            ("only rain uncovered", both_gaps | {
                "outfit": both_protections | {"accessories": []}, "unmet_needs": [rain],
            }, True),
            ("unknown", two | {"weather_needs": dict.fromkeys(required, "unknown")}, True),
            ("not required", two | {"weather_needs": dict.fromkeys(required, "not_required")}, True),
            ("weather null", two | {"weather_needs": None}, True),
            ("weather fields missing", two | {"weather_needs": {}}, True),
            ("duplicate", both_gaps | {"unmet_needs": [wind, wind, rain]}, False),
            ("wrong order", both_gaps | {"unmet_needs": [rain, wind]}, False),
            ("unregistered", both_gaps | {"unmet_needs": [wind, rain, "insulation"]}, False),
            ("missing wind code", both_gaps | {"unmet_needs": [rain]}, False),
            ("missing rain code", both_gaps | {"unmet_needs": [wind]}, False),
            ("spurious when covered", both_gaps | {
                "outfit": both_protections, "unmet_needs": [wind],
            }, False),
            ("spurious when null", two | {"weather_needs": None, "unmet_needs": [wind]}, False),
            ("spurious when missing", two | {"weather_needs": {}, "unmet_needs": [rain]}, False),
            ("spurious when unknown", two | {
                "weather_needs": {wind: "unknown"}, "unmet_needs": [wind],
            }, False),
            ("spurious when not required", two | {
                "weather_needs": {rain: "not_required"}, "unmet_needs": [rain],
            }, False),
        )
        for name, record, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(self.validator.is_valid(record), expected)
                if expected:
                    display_garment_ids(record)
                else:
                    with self.assertRaisesRegex(ValueError, "unmet_needs"):
                        display_garment_ids(record)

    def test_schema_and_runtime_reject_missing_top_level_protection_fields(self):
        for field in ("weather_needs", "unmet_needs"):
            with self.subTest(field=field):
                record = VALID["two"].copy()
                del record[field]
                self.assertFalse(self.validator.is_valid(record))
                with self.assertRaisesRegex(ValueError, field):
                    display_garment_ids(record)

    def test_schema_and_runtime_require_empty_unmet_needs_without_outfit(self):
        future = VALID["future_unavailable"] | {
            "weather_needs": {"wind_protection": "required", "rain_protection": "required"},
        }
        for record in (future, VALID["history_not_applicable"]):
            with self.subTest(role=record["day_role"]):
                self.validator.validate(record)
                self.assertEqual(display_garment_ids(record), ())
                with_code = record | {"unmet_needs": ["wind_protection"]}
                self.assertFalse(self.validator.is_valid(with_code))
                with self.assertRaisesRegex(ValueError, "unmet_needs"):
                    display_garment_ids(with_code)

    def test_shell_limit_rejects_seven_items(self):
        rec = INVALID["seven_items"]
        outfit = rec["outfit"]
        self.assertEqual(sum(len(items) for items in outfit.values()), 7)
        errors = list(self.validator.iter_errors(rec))
        self.assertEqual([(list(error.absolute_path), error.validator) for error in errors],
                         [(["outfit", "shell"], "maxItems")])


    def test_schema_and_runtime_agree_on_version_values(self):
        self.assertEqual(SCHEMA["properties"]["schema_version"]["const"], RECOMMENDATION_SCHEMA_VERSION)
        self.assertEqual(RECOMMENDATION_SCHEMA_VERSION, 3)
        for json_version, accepted in (
            ("3", True), ("3.0", True), ("3e0", True),
            ("2", False), ("4", False), ("3.1", False), ('"3"', False),
            ("true", False), ("false", False), ("null", False),
        ):
            with self.subTest(json_version=json_version):
                record = VALID["two"] | {"schema_version": json.loads(json_version)}
                self.assertEqual(self.validator.is_valid(record), accepted)
                if accepted:
                    self.assertEqual(display_garment_ids(record), ("tshirt_short", "shorts"))
                else:
                    with self.assertRaisesRegex(ValueError, "schema_version"):
                        display_garment_ids(record)

    def test_legacy_version_is_rejected_even_with_valid_bottom(self):
        errors = list(self.validator.iter_errors(VALID["two"] | {"schema_version": 2}))
        self.assertEqual([list(error.absolute_path) for error in errors], [["schema_version"]])

    def test_cross_slot_count_rejects_seven_individually_valid_items(self):
        rec = INVALID["seven_across_slots"]
        outfit = rec["outfit"]
        self.assertEqual(tuple(len(outfit[slot]) for slot in OUTFIT_SLOTS), (2, 1, 1, 2, 1))
        errors = list(self.validator.iter_errors(rec))
        self.assertEqual([(list(error.absolute_path), error.validator) for error in errors],
                         [(["outfit"], "not")])


if __name__ == "__main__":
    unittest.main()
