import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from struct import unpack_from
from unittest.mock import Mock, patch

from fixtures.render_sample import weather_sample
from fixtures.weather import ZONE, synthetic_bundle
from yihou_weather.cache import CacheStatus
from yihou_weather.models import V2WeatherBundle, WeatherDataError
from yihou_weather.runtime_v2 import DryRunProviderUnavailable, isolated_v2_dry_run


class IsolatedV2RuntimeTest(unittest.TestCase):
    def setUp(self):
        self.bundle = weather_sample()
        self.now = self.bundle.generated_at
        self.network = self.enterContext(patch("requests.sessions.Session.send",
                                               side_effect=AssertionError("Network is forbidden.")))
        self.device = self.enterContext(patch("yihou_weather.v2_cli.CloudDelivery",
                                              side_effect=AssertionError("Device use is forbidden.")))
        self.addCleanup(self.network.assert_not_called)
        self.addCleanup(self.device.assert_not_called)

    def partial(self, generated_at):
        serialized = json.loads(self.bundle.to_json())
        serialized["days"][2]["temp_max_c"] = None
        data = V2WeatherBundle.from_json(json.dumps(serialized))
        self.assertIsNone(data.days[2].temp_max_c)
        return replace(data, generated_at=generated_at)

    def test_complete_snapshot_preferred_without_merging_or_relabeling(self):
        later = self.now + timedelta(hours=4)
        second = later + timedelta(hours=4)
        provider = Mock(side_effect=[self.bundle, self.partial(later), self.partial(second)])
        with isolated_v2_dry_run(provider) as runtime:
            original = runtime.cycle(self.now)
            skipped = runtime.cycle(self.now + timedelta(hours=1))
            selected = runtime.cycle(later)
            still_selected = runtime.cycle(later + timedelta(hours=1))
            rotated = runtime.cycle(second)
        self.assertEqual(provider.call_count, 3)
        self.assertEqual(original, skipped)
        for result in (selected, still_selected, rotated):
            self.assertEqual(result.cache_status, CacheStatus.DELAYED)
            self.assertEqual(result.records, original.records)
            self.assertEqual((result.source, result.generated_at, result.written_at),
                             ("previous", original.generated_at, original.written_at))

    def test_partial_snapshot_when_no_usable_complete_snapshot_exists(self):
        for age in (0, 13):
            now = self.now + timedelta(hours=age)
            provider = Mock(side_effect=([self.bundle] if age else []) + [self.partial(now)])
            with isolated_v2_dry_run(provider) as runtime:
                if age:
                    runtime.cycle(self.now)
                result = runtime.cycle(now)
            self.assertEqual((result.source, result.generated_at, result.cache_status), ("primary", now, CacheStatus.FRESH))
            self.assertEqual(result.records[2]["availability"], "unavailable")
            self.assertIsNotNone(result.records[2]["weather_needs"])

    def test_local_midnight_cannot_keep_complete_prior_window_over_partial_new_day(self):
        before = datetime(2026, 12, 1, 23, 59, tzinfo=ZONE)
        after = before + timedelta(minutes=2)
        old = synthetic_bundle(before)
        payload = json.loads(synthetic_bundle(after).to_json())
        payload["days"][2]["temp_min_c"] = None
        payload["days"][4]["temp_max_c"] = None
        partial = V2WeatherBundle.from_json(json.dumps(payload))
        provider = Mock(side_effect=[old, DryRunProviderUnavailable("offline"), partial])
        with isolated_v2_dry_run(provider) as runtime:
            previous = runtime.cycle(before)
            stale = runtime.cycle(after)
            new = runtime.cycle(after)
        self.assertEqual(previous.records[2]["availability"], "available")
        self.assertEqual((stale.cache_status, stale.records), (CacheStatus.WINDOW_STALE, ()))
        self.assertEqual(new.generated_at, after)
        self.assertEqual(new.records[2]["date"], after.date().isoformat())
        self.assertEqual([new.records[index]["availability"] for index in (0, 1, 2, 4)],
                         ["not_applicable", "not_applicable", "unavailable", "unavailable"])
        self.assertTrue(all(new.records[index]["weather_needs"] for index in (2, 4)))

    def test_fixture_only_six_day_png_and_fresh_cache(self):
        provider = Mock(return_value=self.bundle)
        with isolated_v2_dry_run(provider) as runtime:
            result = runtime.cycle(self.now)
            cached = runtime.cycle(self.now + timedelta(hours=1))
        provider.assert_called_once_with(self.now)
        self.assertEqual(result, cached)
        self.assertEqual(result.cache_status, CacheStatus.FRESH)
        self.assertEqual([record["day_role"] for record in result.records],
                         ["history", "history", "today", "future", "future", "future"])
        self.assertEqual({record["schema_version"] for record in result.records}, {4})
        self.assertEqual(unpack_from(">IIBB", result.png, 16), (400, 300, 1, 0))

    def test_delayed_fallback_and_later_recovery(self):
        later = self.now + timedelta(hours=4)
        refreshed = replace(self.bundle, generated_at=later)
        provider = Mock(side_effect=[self.bundle, DryRunProviderUnavailable("fixture outage"), refreshed])
        with isolated_v2_dry_run(provider) as runtime:
            first = runtime.cycle(self.now)
            delayed = runtime.cycle(later)
            recovered = runtime.cycle(later)
        self.assertTrue(delayed.provider_unavailable)
        self.assertEqual(delayed.cache_status, CacheStatus.DELAYED)
        self.assertEqual(first.records, delayed.records)
        self.assertFalse(recovered.provider_unavailable)
        self.assertEqual(recovered.cache_status, CacheStatus.FRESH)

    def test_no_usable_cache_and_invalid_payload_are_distinct(self):
        with isolated_v2_dry_run(Mock(side_effect=DryRunProviderUnavailable)) as runtime:
            result = runtime.cycle(self.now)
        self.assertTrue(result.provider_unavailable)
        self.assertEqual(result.records, ())
        self.assertEqual(unpack_from(">IIBB", result.png, 16), (400, 300, 1, 0))
        with isolated_v2_dry_run(Mock(return_value=replace(self.bundle, city="其他城市"))) as runtime:
            with self.assertRaises(WeatherDataError):
                runtime.cycle(self.now)
