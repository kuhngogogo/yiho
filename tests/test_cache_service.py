import json
import os
import stat
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fixtures.weather import synthetic_bundle
from test_qweather import CONFIG
from yihou_weather.cache import (
    PREVIOUS, PRIMARY, CacheAccessError, CacheStatus, CacheWriteError, WeatherCache,
)
from yihou_weather.qweather import AccessDeniedError, NetworkError
from yihou_weather.service import RefreshFailure, refresh_weather

NOW = datetime(2026, 11, 30, 0, tzinfo=UTC)


class CacheTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "cache"
        self.cache = WeatherCache(self.root)
        self.bundle = synthetic_bundle(NOW)

    def test_roundtrip_regular_files_permissions_and_second_write(self):
        self.cache.write(self.bundle)
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.root / PRIMARY).stat().st_mode), 0o600)
        self.assertFalse((self.root / PREVIOUS).exists())
        first_inode = (self.root / PRIMARY).stat().st_ino
        newer = synthetic_bundle(NOW + timedelta(minutes=1))
        self.cache.write(newer)
        self.assertNotEqual((self.root / PRIMARY).stat().st_ino, first_inode)
        self.assertEqual((self.root / PREVIOUS).stat().st_ino != first_inode, True)
        self.assertEqual(stat.S_IMODE((self.root / PREVIOUS).stat().st_mode), 0o600)
        self.assertEqual(self.cache.read(now=newer.generated_at).bundle, newer)
        self.assertEqual((self.root / PREVIOUS).read_text().strip(), self.bundle.to_json())

    def test_freshness_boundaries(self):
        self.cache.write(self.bundle)
        for delta, expected in (
            (timedelta(hours=3), CacheStatus.FRESH),
            (timedelta(hours=3, microseconds=1), CacheStatus.DELAYED),
            (timedelta(hours=12), CacheStatus.DELAYED),
            (timedelta(hours=12, microseconds=1), CacheStatus.EXPIRED),
        ):
            with self.subTest(delta=delta):
                reading = self.cache.read(now=NOW + delta)
                self.assertEqual(reading.status, expected)
                self.assertEqual(reading.age, delta)
                self.assertEqual(reading.bundle.generated_at, NOW)

    def test_missing_cache(self):
        reading = self.cache.read(now=NOW)
        self.assertEqual(reading.status, CacheStatus.UNAVAILABLE)
        self.assertIsNone(reading.bundle)
        self.assertFalse(self.root.exists())

    def test_future_naive_and_midnight(self):
        last = NOW + timedelta(hours=15, minutes=59)
        self.cache.write(synthetic_bundle(last))
        for check, state in (
            (last - timedelta(seconds=1), CacheStatus.CLOCK_INVALID),
            (last.replace(tzinfo=None), CacheStatus.CLOCK_INVALID),
            (last + timedelta(minutes=1), CacheStatus.WINDOW_STALE),
        ):
            with self.subTest(check=check):
                reading = self.cache.read(now=check)
                self.assertEqual(reading.status, state)
                self.assertFalse(reading.allows_advice)

    def test_corrupt_primary_recovers_previous(self):
        self.cache.write(self.bundle)
        newer = synthetic_bundle(NOW + timedelta(hours=1))
        self.cache.write(newer)
        (self.root / PRIMARY).write_text("{broken")
        reading = self.cache.read(now=newer.generated_at)
        self.assertEqual((reading.status, reading.source, reading.bundle),
                         (CacheStatus.FRESH, "previous", self.bundle))
        self.assertEqual((self.root / PRIMARY).read_text(), "{broken")
        latest = synthetic_bundle(NOW + timedelta(hours=2))
        self.cache.write(latest)
        self.assertEqual((self.root / PREVIOUS).read_text().strip(), self.bundle.to_json())
        self.assertEqual(self.cache.read(now=latest.generated_at).bundle, latest)

    def test_invalid_schema_and_semantically_incomplete_cache(self):
        self.cache.write(self.bundle)
        for case in ("schema", "missing_hour", "wrong_measurement", "unexpected_key"):
            with self.subTest(case=case):
                data = json.loads(self.bundle.to_json())
                if case == "schema":
                    data["schema_version"] = 999
                elif case == "missing_hour":
                    data["days"][0]["history_detail"]["hours"].pop()
                elif case == "unexpected_key":
                    data["unexpected"] = "not weather data"
                else:
                    data["days"][2]["forecast_detail"]["daytime"]["precip_mm"] = -1
                (self.root / PRIMARY).write_text(json.dumps(data))
                self.assertEqual(self.cache.read(now=NOW).status, CacheStatus.UNAVAILABLE)

    def test_fsync_interrupt_does_not_touch_primary_and_removes_temp(self):
        self.cache.write(self.bundle)
        with patch("yihou_weather.cache.os.fsync", side_effect=OSError("interrupted")):
            with self.assertRaises(CacheWriteError):
                self.cache.write(synthetic_bundle(NOW + timedelta(minutes=1)))
        self.assertEqual(self.cache.read(now=NOW).bundle, self.bundle)
        self.assertEqual({item.name for item in self.root.iterdir()}, {PRIMARY})

    def test_backup_and_primary_replace_errors_leave_old_main_readable(self):
        self.cache.write(self.bundle)
        for fail in (PREVIOUS, PRIMARY):
            original = os.replace

            def replace(src, dst, **kwargs):
                if dst == fail:
                    raise OSError("interrupted")
                return original(src, dst, **kwargs)

            with self.subTest(fail=fail), patch("yihou_weather.cache.os.replace", side_effect=replace):
                with self.assertRaises(CacheWriteError):
                    self.cache.write(synthetic_bundle(NOW + timedelta(minutes=1)))
                self.assertEqual(self.cache.read(now=NOW).bundle, self.bundle)
                self.assertFalse(any(self.root.glob(".weather-*")))

    def test_final_directory_sync_failure_restores_previous_primary(self):
        self.cache.write(self.bundle)
        original = os.fsync
        directory_syncs = 0

        def fsync(fd):
            nonlocal directory_syncs
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                directory_syncs += 1
                if directory_syncs == 2:
                    raise OSError("final sync failed")
            return original(fd)

        with patch("yihou_weather.cache.os.fsync", side_effect=fsync):
            with self.assertRaises(CacheWriteError):
                self.cache.write(synthetic_bundle(NOW + timedelta(minutes=1)))
        self.assertEqual(self.cache.read(now=NOW).bundle, self.bundle)
        self.assertEqual((self.root / PREVIOUS).read_text().strip(), self.bundle.to_json())
        self.assertFalse(any(self.root.glob(".weather-*")))

    def test_existing_bad_permissions_or_symlink_are_not_replaced(self):
        self.cache.write(self.bundle)
        (self.root / PRIMARY).chmod(0o644)
        with self.assertRaises(CacheAccessError):
            self.cache.read(now=NOW)
        with self.assertRaises(CacheAccessError):
            self.cache.write(self.bundle)
        (self.root / PRIMARY).unlink()
        (self.root / PRIMARY).symlink_to("/missing")
        with self.assertRaises(CacheAccessError):
            self.cache.read(now=NOW)
        self.assertTrue((self.root / PRIMARY).is_symlink())
        self.assertFalse(any(self.root.glob(".weather-*")))
        self.root.chmod(0o755)
        with self.assertRaises(CacheAccessError):
            self.cache.write(self.bundle)

    def test_older_writer_cannot_replace_newer_primary(self):
        self.cache.write(self.bundle)
        with self.assertRaises(CacheWriteError):
            self.cache.write(synthetic_bundle(NOW - timedelta(minutes=1)))
        self.assertEqual(self.cache.read(now=NOW).bundle, self.bundle)


class RefreshTest(unittest.TestCase):
    def setUp(self):
        self.cache = WeatherCache(Path(self.enterContext(tempfile.TemporaryDirectory())) / "cache")
        self.network = self.enterContext(patch("requests.sessions.Session.send", side_effect=AssertionError))
        self.fetch = self.enterContext(patch("yihou_weather.service.fetch_weather"))
        self.addCleanup(self.network.assert_not_called)

    def test_refresh_writes_then_reads_a_complete_bundle(self):
        self.fetch.return_value = synthetic_bundle(NOW)
        result = refresh_weather(CONFIG, self.cache, clock=lambda: NOW)
        self.assertEqual(result.weather.bundle, self.fetch.return_value)
        self.assertIsNone(result.failure)
        self.assertEqual(result.weather.status, CacheStatus.FRESH)
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(self.fetch.call_args.kwargs["max_requests"], 4)

    def test_failure_without_cache_returns_safe_reason(self):
        self.fetch.side_effect = NetworkError("test-value-must-not-leak")
        with self.assertNoLogs():
            result = refresh_weather(CONFIG, self.cache, clock=lambda: NOW)
        self.assertEqual(result.failure, RefreshFailure.NETWORK)
        self.assertNotIn("test-value-must-not-leak", repr(result))
        self.assertEqual(result.weather.status, CacheStatus.UNAVAILABLE)

    def test_failure_uses_prior_timestamp_and_reports_previous(self):
        old = synthetic_bundle(NOW)
        later = NOW + timedelta(hours=4)
        self.cache.write(old)
        self.cache.write(synthetic_bundle(later))
        (self.cache.directory / PRIMARY).write_text("{invalid")
        self.fetch.side_effect = AccessDeniedError("secret")
        result = refresh_weather(CONFIG, self.cache, clock=lambda: later)
        self.assertEqual(result.failure, RefreshFailure.PERMISSION)
        self.assertEqual(result.weather.status, CacheStatus.DELAYED)
        self.assertEqual(result.weather.source, "previous")
        self.assertEqual(result.weather.bundle.generated_at, NOW)

    def test_cache_write_failure_returns_old_data(self):
        self.cache.write(synthetic_bundle(NOW))
        later = NOW + timedelta(minutes=15)
        self.fetch.return_value = synthetic_bundle(later)
        with patch("yihou_weather.cache.os.replace", side_effect=OSError):
            result = refresh_weather(CONFIG, self.cache, clock=lambda: later)
        self.assertEqual(result.failure, RefreshFailure.CACHE_WRITE)
        self.assertEqual(result.weather.bundle.generated_at, NOW)

    def test_clock_rollback_during_refresh_preserves_main(self):
        self.cache.write(synthetic_bundle(NOW))
        start = NOW + timedelta(minutes=1)
        self.fetch.return_value = synthetic_bundle(start)
        times = iter((start, NOW, NOW))
        result = refresh_weather(CONFIG, self.cache, clock=lambda: next(times))
        self.assertEqual(result.failure, RefreshFailure.CLOCK_INVALID)
        self.assertEqual(result.weather.status, CacheStatus.CLOCK_INVALID)
        self.assertEqual(result.weather.bundle.generated_at, NOW)

    def test_midnight_before_atomic_publish_aborts_new_window(self):
        last = NOW + timedelta(hours=15, minutes=59)
        midnight = NOW + timedelta(hours=16)
        self.cache.write(synthetic_bundle(NOW))
        self.fetch.return_value = synthetic_bundle(last)
        times = iter((last, last, midnight, midnight))
        result = refresh_weather(CONFIG, self.cache, clock=lambda: next(times))
        self.assertEqual(result.failure, RefreshFailure.WINDOW_CHANGED)
        self.assertEqual(result.weather.status, CacheStatus.WINDOW_STALE)
        self.assertEqual(result.weather.bundle.generated_at, NOW)
        self.assertFalse(any(self.cache.directory.glob(".weather-*")))

    def test_future_cache_blocks_refresh_before_api(self):
        self.cache.write(synthetic_bundle(NOW + timedelta(seconds=1)))
        result = refresh_weather(CONFIG, self.cache, clock=lambda: NOW)
        self.assertEqual(result.failure, RefreshFailure.CLOCK_INVALID)
        self.fetch.assert_not_called()
