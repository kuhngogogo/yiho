import json
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fixtures.weather import ZONE, city_payload, forecast_payload, history_payload, synthetic_bundle
from test_qweather import CONFIG, response
from yihou_weather.cache import CacheWriteError
from yihou_weather.png import verify_png
from yihou_weather.models import V2WeatherBundle
from yihou_weather.qweather import NetworkError, fetch_weather
from yihou_weather.render import render_production_v4_screen
from yihou_weather.state import AlreadyRunning, StateError, atomic_write, run_lock
from yihou_weather.v2_cli import main
from yihou_weather.v2_service import Runtime, read_state


def snapshot(now, *, missing=False):
    data = json.loads(synthetic_bundle(now).to_json())
    if missing:
        data["days"][2]["temp_max_c"] = None
    return V2WeatherBundle.from_json(json.dumps(data))


class V2ServiceTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.path = directory / "v2"
        self.path.mkdir(mode=0o700)
        self.t = datetime(2026, 12, 1, 8, tzinfo=ZONE)
        self.provider = Mock(side_effect=lambda now, _: snapshot(now))
        self.app = Runtime(self.path, self.provider, clock=lambda: self.t)
        self.network = self.enterContext(patch("requests.sessions.Session.send", side_effect=AssertionError("network")))

    def tick(self, hours):
        self.t += timedelta(hours=hours)
        return self.app.run()

    def test_first_cycle_and_restart_in_same_slot(self):
        original = self.tick(0)
        later = self.tick(0)
        self.assertEqual(self.provider.call_count, 1)
        self.assertEqual(original["image_sha256"], verify_png(self.path / "latest.png"))
        self.assertEqual(original["request_slot"], later["request_slot"])
        self.assertEqual(later["last_weather"], original["last_weather"])
        self.assertEqual(later["last_cache_commit"], original["last_cache_commit"])

    def test_fresh_same_slot_seed_avoids_fetch(self):
        self.app.cache.write(snapshot(self.t))
        self.assertEqual(self.tick(0)["cache_status"], "fresh")
        self.provider.assert_not_called()

    def test_expired_start_refreshes_once(self):
        self.t = self.t.replace(hour=1)
        self.app.cache.write(snapshot(self.t))
        state = self.tick(14)
        self.assertEqual(state["cache_status"], "fresh")
        self.provider.assert_called_once()

    def test_cross_midnight_and_forward_skip_only_current_slot(self):
        self.tick(0)
        now = self.t
        result = self.tick(49)
        self.assertEqual(self.provider.call_count, 2)
        self.assertEqual(result["request_slot"], "2026-12-03T09")
        args = self.provider.call_args.args
        self.assertEqual(args[0], now + timedelta(hours=49))
        self.assertEqual(args[1].window_anchor_date, now.date())
        self.assertEqual(self.app.cache.read(now=self.t).bundle.window_anchor_date, self.t.date())

    def test_timeout_is_delayed_in_same_window_and_expired_without_provider(self):
        self.tick(0)
        self.provider.side_effect = NetworkError("fixture")
        delayed = self.tick(4)
        self.assertEqual((delayed["cache_status"], delayed["weather_error"]), ("delayed", "NetworkError"))
        self.assertEqual(delayed["weather_failures"], 1)
        self.tick(0)
        self.assertEqual(self.provider.call_count, 2)
        expired = self.tick(10)
        self.assertEqual(expired["cache_status"], "expired")
        self.assertIsNotNone(expired["last_png"])
        self.assertEqual(expired["weather_failures"], 2)

    def test_new_window_does_not_render_yesterday_weather(self):
        self.tick(0)
        self.provider.side_effect = NetworkError("fixture")
        state = self.tick(16)
        self.assertEqual(state["cache_status"], "window_stale")

    def test_write_failure_has_independent_timestamp(self):
        initial = self.tick(0)
        raw = (self.path / "cache/weather_bundle.json").read_bytes()
        with patch.object(self.app.cache, "write", side_effect=CacheWriteError):
            state = self.tick(4)
        self.assertEqual(state["cache_status"], "delayed")
        self.assertNotEqual(state["last_weather"], initial["last_weather"])
        self.assertEqual(state["last_cache_commit"], initial["last_cache_commit"])
        self.assertEqual(state["weather_error"], "cache_write")
        self.assertEqual((self.path / "cache/weather_bundle.json").read_bytes(), raw)

    def test_failed_complete_publication_keeps_previous_complete_over_partial(self):
        self.app.cache.write(snapshot(self.t))
        original = self.t
        self.t += timedelta(hours=4)
        self.app.cache.write(snapshot(self.t, missing=True))
        self.t += timedelta(hours=1)
        with self.assertRaises(CacheWriteError):
            self.app.cache.write(snapshot(self.t), before_publish=Mock(side_effect=OSError))
        selected = self.app.cache.read(now=self.t, prefer_complete=True)
        self.assertEqual((selected.source, selected.bundle.generated_at), ("previous", original))

    def test_incomplete_forecast_retains_unavailable_recommendation(self):
        self.provider.side_effect = lambda now, _: snapshot(now, missing=True)
        with patch("yihou_weather.v2_service.render_production_v4_screen",
                   wraps=render_production_v4_screen) as render:
            self.tick(0)
        record = render.call_args.args[1][2]
        self.assertEqual(record["availability"], "unavailable")
        self.assertIsNotNone(record["weather_needs"])

    def test_wrong_model_rejected_without_commit(self):
        self.provider.side_effect = None
        self.provider.return_value = synthetic_bundle(self.t)
        state = self.tick(0)
        self.assertEqual(state["weather_error"], "WeatherDataError")
        self.assertIsNone(state["last_cache_commit"])

    def test_adapter_bad_http_does_not_commit(self):
        for packet, error in ((response(status=503), "ServerError"), (response({"code": "200"}), "WeatherDataError")):
            with self.subTest(error=error), patch("yihou_weather.qweather.requests.Session") as sessions, patch(
                "yihou_weather.qweather.create_token", return_value="test"
            ):
                get = sessions.return_value.__enter__.return_value.get
                get.return_value = packet
                self.app.provider = lambda *_: fetch_weather(CONFIG, clock=lambda: self.t, bundle_type=V2WeatherBundle)
                state = self.tick(4)
                self.assertEqual(state["weather_error"], error)
                self.assertIsNone(state["last_cache_commit"])
                get.assert_called_once()

    def test_runtime_guard_excludes_concurrent_cycles(self):
        with run_lock(self.path), self.assertRaises(AlreadyRunning):
            self.app.run()
        self.provider.assert_not_called()

    def test_migrates_legacy_weather_state_without_importing_sdk_delivery(self):
        self.app.run()
        path = self.path / "state.json"
        current = json.loads(path.read_text())
        legacy = {key: value for key, value in current.items() if not key.startswith("cloud_")}
        legacy.update(last_connect=None, last_display=self.t.isoformat(), display_sha256="0" * 64,
                      last_close=None, in_flight=None, unknown_frames=[], failed_sha256=None,
                      session="open", delivery="displayed", device_failures=0, device_error=None)
        atomic_write(path, json.dumps(legacy).encode())
        state = self.app.run()
        self.assertEqual(state, current)
        self.assertEqual(state["request_slot"], legacy["request_slot"])
        self.assertNotIn("last_display", state)
        self.provider.assert_called_once()

    def test_invalid_state_has_safe_error(self):
        atomic_write(self.path / "state.json", b'{"cloud_error":"secret fixture"}')
        with self.assertRaisesRegex(StateError, "^Invalid runtime state"):
            read_state(self.path)

    def test_offline_cli_rejects_push_and_bypasses_real_clients(self):
        with patch("yihou_weather.v2_cli.load_config", side_effect=AssertionError), patch(
            "yihou_weather.v2_cli.fetch_weather", side_effect=AssertionError
        ), patch("yihou_weather.v2_cli.CloudDelivery", side_effect=AssertionError), redirect_stdout(StringIO()):
            self.assertEqual(main(["once", "--offline", "--state-dir", str(self.path)]), 0)
            self.assertEqual(main(["status", "--state-dir", str(self.path)]), 0)
            with self.assertRaises(SystemExit), redirect_stderr(StringIO()):
                main(["once", "--offline", "--push"])
        self.network.assert_not_called()

    def test_offline_serve_refreshes_only_builtin_synthetic_data_across_local_dates(self):
        first = datetime(2026, 12, 5, 23, 59, tzinfo=ZONE)
        clock = [first]
        stop = Mock()

        def wait(_):
            if clock[0] != first:
                return True
            clock[0] += timedelta(minutes=2)
            return False

        stop.wait.side_effect = wait
        with (
            patch("yihou_weather.v2_cli.utc_now", side_effect=lambda: clock[0]),
            patch("yihou_weather.v2_cli.Event", return_value=stop),
            patch("yihou_weather.v2_cli.fetch_weather", side_effect=AssertionError),
            patch("yihou_weather.v2_cli.CloudDelivery", side_effect=AssertionError),
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(main(["serve", "--offline", "--state-dir", str(self.path)]), 0)
        state = read_state(self.path)
        self.assertEqual(state["request_slot"], "2026-12-06T00")
        self.assertEqual(state["cache_status"], "fresh")
        self.assertIsNotNone(state["last_recommendation"])
        self.assertIsNone(state["weather_error"])

    def test_historical_requests_reused_by_valid_date_only(self):
        with patch("yihou_weather.qweather.requests.Session") as sessions, patch(
            "yihou_weather.qweather.create_token", return_value="test"
        ):
            get = sessions.return_value.__enter__.return_value.get
            for hours, count in ((0, 4), (3, 2), (16, 3)):
                target = self.t + timedelta(hours=hours)
                rows = [city_payload()]
                if hours == 0:
                    rows += [history_payload(target.date() - timedelta(days=2))]
                if hours != 3:
                    rows += [history_payload(target.date() - timedelta(days=1))]
                rows += [forecast_payload(target.date())]
                get.reset_mock()
                get.side_effect = [response(row) for row in rows]
                self.app.provider = lambda _, previous: fetch_weather(
                    CONFIG, clock=lambda: self.t, bundle_type=V2WeatherBundle, previous_history=previous)
                self.assertIsNone(self.tick(hours)["weather_error"])
                self.assertEqual(get.call_count, count)
                cached = self.app.cache.read(now=self.t).bundle
                if count == 3:
                    self.assertLess(cached.days[0].fetched_at.astimezone(ZONE).date(), target.date())
                    self.assertEqual(cached.days[1].fetched_at.astimezone(ZONE).date(), target.date())
