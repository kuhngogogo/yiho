import json
import traceback
import unittest
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from fixtures.weather import city_payload, forecast_payload, history_payload
from yihou_weather.config import Config
from yihou_weather.models import V2WeatherBundle, WeatherBundle, WeatherDataError
from yihou_weather.runtime_v2 import isolated_v2_dry_run
from yihou_weather.qweather import (
    AccessDeniedError,
    AuthenticationError,
    NetworkError,
    ProtocolError,
    QuotaError,
    RequestBudgetError,
    ServerError,
    WindowChangedError,
    fetch_weather,
)

ANCHOR = date(2026, 12, 1)
UTC_CLOCK = datetime(2026, 11, 30, 16, 30, tzinfo=UTC)
FAKE_TOKEN = "UnitTestBearerValue"
CONFIG = Config(
    api_host="unit-test.qweatherapi.com", developer_id="DemoDeveloper", project_id="DemoProject",
    credential_id="DemoCredential", private_key_path=Path("/synthetic/key.pem"),
)


def response(data=None, *, status=200, body=None):
    reply = requests.Response()
    reply.status_code = status
    reply._content = json.dumps(data).encode() if body is None else body
    reply._content_consumed = True
    return reply


class QWeatherTest(unittest.TestCase):
    def setUp(self):
        self.network = self.enterContext(patch(
            "requests.sessions.Session.send", side_effect=AssertionError("Unexpected network access"),
        ))
        self.sign = self.enterContext(patch("yihou_weather.qweather.create_token", return_value=FAKE_TOKEN))
        make_session = self.enterContext(patch("yihou_weather.qweather.requests.Session"))
        self.session = make_session.return_value.__enter__.return_value
        self.addCleanup(self.network.assert_not_called)

    def payloads(self, anchor=ANCHOR):
        return [city_payload(), history_payload(anchor - timedelta(days=2)),
                history_payload(anchor - timedelta(days=1)), forecast_payload(anchor)]

    def run_window(self, payloads=None, *, clock=None, max_requests=4):
        self.session.get.side_effect = [response(item) for item in (payloads or self.payloads())]
        return fetch_weather(CONFIG, clock=clock or (lambda: UTC_CLOCK), max_requests=max_requests)

    def test_v2_raw_json_decimal_survives_cache_and_changes_f1_f2_at_boundary(self):
        for literal, grade, base_top in (("19.999999999999999", "T4", "sweatshirt"),
                                        ("20.0", "T3", "tshirt_long"),
                                        ("20.000000000000001", "T3", "tshirt_long")):
            with self.subTest(literal=literal):
                payloads = self.payloads()
                today = payloads[-1]["days"][0]
                today["temperatureMax"]["value"] = "EXACT_HIGH"
                today["temperatureMin"]["value"] = 10
                wire = json.dumps(payloads[-1], ensure_ascii=False).replace('"EXACT_HIGH"', literal).encode()
                self.session.get.side_effect = [response(item) for item in payloads[:-1]] + [response(body=wire)]
                snapshot = fetch_weather(CONFIG, clock=lambda: UTC_CLOCK, bundle_type=V2WeatherBundle)
                self.assertEqual(snapshot.days[2].temp_max_c, Decimal(literal))
                with isolated_v2_dry_run(Mock(return_value=snapshot)) as runtime:
                    result = runtime.cycle(UTC_CLOCK)
                    cached = runtime._cache.read(now=UTC_CLOCK).bundle
                self.assertEqual(cached.days[2].temp_max_c.as_tuple(), Decimal(literal).as_tuple())
                self.assertEqual(result.records[2]["thermal_level"], grade)
                self.assertEqual(result.records[2]["outfit"]["base"], [base_top])

    def test_four_https_requests_use_only_fixed_host_and_no_redirects(self):
        bundle = self.run_window()
        self.assertEqual(len(bundle.days), 6)
        self.assertFalse(self.session.trust_env)
        self.sign.assert_called_once_with(CONFIG, now=UTC_CLOCK)
        calls = self.session.get.call_args_list
        self.assertEqual([call.args[0] for call in calls], [
            "https://unit-test.qweatherapi.com/geo/v2/city/lookup",
            "https://unit-test.qweatherapi.com/v7/historical/weather",
            "https://unit-test.qweatherapi.com/v7/historical/weather",
            "https://unit-test.qweatherapi.com/weather/v1/daily/12.35/123.46",
        ])
        for call in calls:
            self.assertEqual(call.kwargs["headers"]["Authorization"], f"Bearer {FAKE_TOKEN}")
            self.assertIs(call.kwargs["allow_redirects"], False)
            self.assertIs(call.kwargs["verify"], True)
            self.assertEqual(call.kwargs["timeout"], (5, 15))
            self.assertNotIn(FAKE_TOKEN, str(call.kwargs["params"]))
        self.assertEqual(calls[0].kwargs["params"],
                         {"location": "杭州", "adm": "浙江", "range": "cn", "lang": "zh"})
        self.assertEqual(calls[1].kwargs["params"],
                         {"location": "999000001", "date": "20261129", "lang": "zh", "unit": "m"})
        self.assertEqual(calls[2].kwargs["params"]["date"], "20261130")
        self.assertEqual(calls[3].kwargs["params"], {"days": 4, "localTime": "true", "lang": "zh"})

    def test_rejects_ambiguous_city(self):
        payloads = self.payloads()
        payloads[0]["location"].append(payloads[0]["location"][-1])
        with self.assertRaisesRegex(WeatherDataError, "uniquely identify"):
            self.run_window(payloads)
        self.assertEqual(self.session.get.call_count, 1)

    def test_http_status_errors_are_classified_and_never_retried(self):
        for status, error in (
            (302, ProtocolError), (401, AuthenticationError), (403, AccessDeniedError),
            (402, QuotaError), (429, QuotaError), (408, NetworkError), (503, ServerError),
            (404, ProtocolError),
        ):
            with self.subTest(status=status):
                self.session.get.reset_mock()
                reply = response({"detail": FAKE_TOKEN}, status=status)
                reply.headers["Location"] = "https://third-party.invalid"
                self.session.get.return_value = reply
                with self.assertNoLogs(), self.assertRaises(error) as failure:
                    fetch_weather(CONFIG, clock=lambda: UTC_CLOCK)
                self.assertNotIn(FAKE_TOKEN, str(failure.exception))
                self.session.get.assert_called_once()

    def test_business_codes_and_problem_status_are_classified(self):
        for data, error in (
            ({"code": "401"}, AuthenticationError),
            ({"error": {"status": 403}}, AccessDeniedError),
            ({"status": 429}, QuotaError),
            ({"code": "invalid"}, ProtocolError),
            ({}, ProtocolError),
        ):
            with self.subTest(error=error, data=data):
                self.session.get.return_value = response(data)
                with self.assertRaises(error):
                    fetch_weather(CONFIG, clock=lambda: UTC_CLOCK)

    def test_network_tls_and_json_errors_are_redacted(self):
        for failure in (requests.exceptions.Timeout, requests.exceptions.SSLError,
                        requests.exceptions.ConnectionError):
            with self.subTest(failure=failure):
                self.session.get.side_effect = failure(FAKE_TOKEN)
                with self.assertNoLogs(), self.assertRaises(NetworkError) as raised:
                    fetch_weather(CONFIG, clock=lambda: UTC_CLOCK)
                error_text = "".join(traceback.format_exception(raised.exception))
                self.assertNotIn(FAKE_TOKEN, error_text)
                self.assertNotIn(CONFIG.api_host, error_text)
        self.session.get.side_effect = None
        self.session.get.return_value = response(body=FAKE_TOKEN.encode())
        with self.assertRaisesRegex(ProtocolError, "invalid JSON"):
            fetch_weather(CONFIG, clock=lambda: UTC_CLOCK)

    def test_request_budget_stops_before_sending_an_extra_request(self):
        with self.assertRaises(RequestBudgetError):
            self.run_window(max_requests=3)
        self.assertEqual(self.session.get.call_count, 3)

    def test_history_preserves_hour_samples_and_converts_wind(self):
        detail = self.run_window().days[0].history_detail
        self.assertEqual(len(detail.hours), 24)
        self.assertEqual([hour.time.hour for hour in detail.hours], list(range(24)))
        self.assertEqual(detail.hours[-1].wind_speed_kmh, 24)
        self.assertAlmostEqual(detail.hours[-1].wind_speed_ms, 24 / 3.6)
        self.assertAlmostEqual(detail.wind_min_ms, 1 / 3.6)
        self.assertAlmostEqual(detail.wind_max_ms, 24 / 3.6)
        self.assertEqual(detail.wind_sample_count, 24)
        self.assertEqual(detail.source_wind_unit, "km/h")
        self.assertEqual(detail.hours[0].wind_direction, "北风")
        self.assertEqual(detail.hours[0].wind_degree, 0)
        self.assertEqual(detail.hours[0].pressure_hpa, 1015)
        self.assertEqual(detail.precip_mm, 0)
        self.assertIsNone(detail.precip_probability)
        self.assertIsNone(detail.wind_gust_ms)

    def test_history_frequency_and_chronological_tie_break(self):
        payloads = self.payloads()
        hours = payloads[2]["weatherHourly"]
        for index, hour in enumerate(hours):
            hour["text"] = "多云" if index % 2 == 0 else "晴"
        hours.reverse()
        first, second, *_ = self.run_window(payloads).days
        self.assertEqual(first.condition.text, "晴")
        self.assertEqual(dict(first.history_detail.condition_counts), {"晴": 16, "多云": 8})
        self.assertEqual(second.condition.text, "多云")
        self.assertEqual(dict(second.history_detail.condition_counts), {"多云": 12, "晴": 12})

    def test_rejects_missing_repeated_and_wrong_date_history(self):
        for problem in ("missing", "repeated", "wrong_date"):
            with self.subTest(problem=problem):
                payloads = self.payloads()
                daily = payloads[1]["weatherDaily"]
                hours = payloads[1]["weatherHourly"]
                if problem == "missing":
                    hours.pop()
                elif problem == "repeated":
                    hours[-1] = hours[0].copy()
                else:
                    daily["date"] = "2000-01-01"
                with self.assertRaises(WeatherDataError):
                    self.run_window(payloads)

    def test_history_distinguishes_missing_wind_and_calm(self):
        payloads = self.payloads()
        hours = payloads[1]["weatherHourly"]
        hours[0].pop("windSpeed")
        hours[1]["windSpeed"] = "0"
        detail = self.run_window(payloads).days[0].history_detail
        self.assertIsNone(detail.hours[0].wind_speed_ms)
        self.assertEqual(detail.hours[1].wind_speed_ms, 0)
        self.assertEqual(detail.wind_sample_count, 23)
        self.assertEqual(detail.wind_min_ms, 0)

    def test_forecast_keeps_day_night_precision_and_missing_values(self):
        day = self.run_window().days[2]
        forecast = day.forecast_detail
        self.assertEqual(day.temp_max_c, 21.125)
        self.assertEqual(day.temp_min_c, 9.375)
        self.assertEqual(forecast.start.date(), ANCHOR)
        self.assertEqual(forecast.daytime.start.hour, 7)
        self.assertEqual(forecast.daytime.end, forecast.nighttime.start)
        self.assertEqual(forecast.nighttime.end.date(), ANCHOR + timedelta(days=1))
        self.assertEqual(forecast.nighttime.end.hour, 7)
        self.assertGreater(forecast.nighttime.end, forecast.end)
        self.assertEqual(forecast.daytime.condition.code, "101")
        self.assertEqual(forecast.daytime.precip_mm, 0)
        self.assertEqual(forecast.daytime.precip_probability, 0.5)
        self.assertEqual(forecast.daytime.wind_speed_ms, 1.25)
        self.assertEqual(forecast.daytime.wind_gust_ms, 4.75)
        self.assertEqual(forecast.nighttime.wind_speed_ms, 0)
        self.assertEqual(forecast.nighttime.wind_scale, 0)
        self.assertEqual(forecast.nighttime.precip_probability, 0)
        self.assertEqual(forecast.nighttime.wind_compass, "vrb")
        self.assertIsNone(forecast.nighttime.wind_degree)
        self.assertIsNone(forecast.nighttime.wind_gust_ms)

    def test_forecast_rejects_wrong_units_missing_fields_and_bad_probabilities(self):
        for problem in ("unit", "condition", "probability", "time"):
            with self.subTest(problem=problem):
                payloads = self.payloads()
                row = payloads[-1]["days"][0]
                if problem == "unit":
                    row["temperatureMax"]["unit"] = "°F"
                elif problem == "condition":
                    row["daytime"]["condition"].pop("code")
                elif problem == "probability":
                    row["daytime"]["precipitation"]["probability"] = 50
                else:
                    row["nighttime"]["forecastEndTime"] = row["forecastEndTime"]
                with self.assertRaises(WeatherDataError):
                    self.run_window(payloads)

    def test_invalid_temperature_is_rejected_in_either_source(self):
        for source in ("history", "forecast", "non_finite"):
            with self.subTest(source=source):
                payloads = self.payloads()
                if source == "history":
                    payloads[1]["weatherDaily"]["tempMax"] = "6"
                elif source == "forecast":
                    payloads[-1]["days"][1]["temperatureMin"]["value"] = 40
                else:
                    payloads[1]["weatherDaily"]["tempMax"] = "nan"
                with self.assertRaisesRegex(WeatherDataError, "temperature|tempMax"):
                    self.run_window(payloads)

    def test_forecast_duplicate_or_missing_days_are_rejected(self):
        for problem in ("duplicate", "missing"):
            with self.subTest(problem=problem):
                payloads = self.payloads()
                days = payloads[-1]["days"]
                if problem == "duplicate":
                    days[-1] = days[-2]
                else:
                    days.pop()
                with self.assertRaises(WeatherDataError):
                    self.run_window(payloads)

    def test_local_window_crosses_month_and_uses_shanghai_not_utc(self):
        bundle = self.run_window()
        self.assertEqual(bundle.window_anchor_date, ANCHOR)
        self.assertNotEqual(bundle.window_anchor_date, UTC_CLOCK.date())
        self.assertEqual(tuple(day.date.isoformat() for day in bundle.days), (
            "2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04",
        ))
        self.assertEqual(tuple(day.day_role for day in bundle.days),
                         ("history", "history", "today", "future", "future", "future"))

    def test_window_crosses_year_and_retains_correct_night_date(self):
        anchor = date(2026, 12, 31)
        clock = lambda: datetime(2026, 12, 31, 8, tzinfo=UTC)
        bundle = self.run_window(self.payloads(anchor), clock=clock)
        self.assertEqual(bundle.days[3].date, date(2027, 1, 1))
        self.assertEqual(bundle.days[2].forecast_detail.nighttime.end.date(), date(2027, 1, 1))

    def test_local_midnight_during_http_stops_before_window_is_combined(self):
        before = datetime(2026, 11, 30, 15, 59, 59, tzinfo=UTC)
        after = before + timedelta(seconds=1)
        clock = iter((before, before, after))
        with self.assertRaises(WindowChangedError):
            self.run_window(self.payloads(date(2026, 11, 30)), clock=lambda: next(clock))
        self.session.get.assert_called_once()

    def test_bundle_rejects_duplicate_missing_and_wrong_role(self):
        bundle = self.run_window()
        for invalid in (bundle.days[:-1], bundle.days[:-1] + (bundle.days[-2],),
                        bundle.days[:2] + (replace(bundle.days[2], day_role="future"),) + bundle.days[3:]):
            with self.assertRaises(WeatherDataError):
                replace(bundle, days=invalid)

    def test_json_roundtrip_preserves_weather_values_timestamps_and_attribution(self):
        bundle = self.run_window()
        encoded = bundle.to_json()
        restored = WeatherBundle.from_json(encoded)
        self.assertEqual(restored, bundle)
        self.assertEqual(json.loads(restored.to_json()), json.loads(encoded))
        self.assertEqual(restored.days[0].history_detail.hours[0].time.tzinfo.key, "Asia/Shanghai")
        self.assertEqual(restored.days[2].forecast_detail.nighttime.end.tzinfo.key, "Asia/Shanghai")
        self.assertEqual(bundle.attribution.history_sources, ("QWeather",))
        self.assertEqual(bundle.attribution.history_licenses, ("Synthetic license",))
        self.assertEqual(bundle.attribution.forecast_attributions, ("https://example.invalid/weather",))
        self.assertEqual(bundle.attribution.forecast_tag, "synthetic-tag")
        self.assertNotIn(FAKE_TOKEN, encoded)
        self.assertNotIn(CONFIG.api_host, encoded)

    def test_json_rejects_unknown_schema_missing_days_and_naive_timestamps(self):
        data = json.loads(self.run_window().to_json())
        for patch_data in ({"schema_version": 3}, {"days": data["days"][:-1]},
                           {"generated_at": "2026-11-30T00:00:00"}):
            with self.assertRaises(WeatherDataError):
                WeatherBundle.from_json(json.dumps(data | patch_data))

    def test_v1_read_migrates_time_machine_label_only_and_writes_v2(self):
        bundle = self.run_window()
        old = json.loads(bundle.to_json())
        old["schema_version"] = 1
        for day in old["days"][:2]:
            day["data_kind"] = "reanalysis"
        original = json.dumps(old)
        migrated = WeatherBundle.from_json(original)
        self.assertEqual(migrated, bundle)
        self.assertEqual(json.loads(original)["days"][0]["data_kind"], "reanalysis")
        self.assertEqual(json.loads(migrated.to_json())["schema_version"], 2)
        for version, label in ((1, "historical"), (2, "reanalysis")):
            with self.subTest(version=version, label=label):
                old["schema_version"] = version
                old["days"][0]["data_kind"] = label
                with self.assertRaises(WeatherDataError):
                    WeatherBundle.from_json(json.dumps(old))
