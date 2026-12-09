"""Exercise the normal Cloud Runtime entry points without making HTTP requests."""

from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import requests

from fixtures.weather import ZONE
from test_cloud_delivery import accepted
from test_qweather import CONFIG
from test_v2_service import snapshot
from yihou_weather.cloud_delivery import CloudDelivery
from yihou_weather.config import CloudConfig
from yihou_weather.qweather import NetworkError
from yihou_weather.render import render_production_v4_screen
from yihou_weather.v2_cli import main
from yihou_weather.v2_service import Runtime


class CloudRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.now = datetime(2026, 12, 8, 9, 0, tzinfo=ZONE)
        key = self.root / "cloud.key"
        key.write_text("zt_mock_secret")
        key.chmod(0o600)
        self.config = CloudConfig(True, "AA:00:00:00:00:01", 3, key)
        self.provider = Mock(side_effect=lambda now, _: snapshot(now))
        self.post = self.enterContext(patch.object(requests.Session, "post", autospec=True))

    def runtime(self):
        return Runtime(self.root, self.provider, clock=lambda: self.now)

    def delivery(self):
        return CloudDelivery(self.root, self.config, clock=lambda: self.now)

    def test_delivery_retry_uses_same_png_without_weather_or_render_reexecution(self):
        self.post.side_effect = [requests.ConnectTimeout("sensitive fixture"), accepted()]
        values = iter((False, False, False, False, False, True))

        def wait(seconds):
            if seconds == 2:
                self.now += timedelta(seconds=5)
            return next(values)

        with patch("yihou_weather.v2_service.render_production_v4_screen",
                   wraps=render_production_v4_screen) as render:
            state = self.runtime().run(wait=wait, delivery=self.delivery())
        self.provider.assert_called_once()
        render.assert_called_once()
        self.assertEqual(state["cloud_status"], "cloud_accepted")
        self.assertEqual(self.post.call_count, 2)
        sent_files = [call.kwargs["files"]["images"][1] for call in self.post.call_args_list]
        self.assertEqual(sent_files, [(self.root / "latest.png").read_bytes()] * 2)
        self.assertNotIn("last_display", state)
        self.assertNotIn("zt_mock_secret", (self.root / "state.json").read_text())

    def test_cloud_unknown_after_restart_keeps_weather_running_and_never_reposts(self):
        self.post.side_effect = requests.ReadTimeout("zt_mock_secret")
        first = self.runtime().run(delivery=self.delivery())
        self.assertEqual(first["cloud_status"], "outcome_unknown")
        self.assertEqual(first["cloud_error"], "read_timeout")
        second = self.runtime().run(delivery=self.delivery())
        self.assertEqual(second["request_slot"], first["request_slot"])
        self.provider.assert_called_once()
        self.now += timedelta(hours=3)
        third = self.runtime().run(delivery=self.delivery())
        self.assertEqual(self.provider.call_count, 2)
        self.assertNotEqual(third["request_slot"], first["request_slot"])
        self.assertNotEqual(third["last_cache_commit"], first["last_cache_commit"])
        self.post.assert_called_once()
        self.assertIsNone(third["cloud_accepted_at"])

    def test_weather_failure_keeps_cache_and_can_deliver_delayed_frame(self):
        self.post.return_value = accepted()
        first = self.runtime().run(delivery=self.delivery())
        old = (self.root / "cache/weather_bundle.json").read_bytes()
        self.now += timedelta(hours=4)
        self.provider.side_effect = NetworkError("offline test")
        delayed = self.runtime().run(delivery=self.delivery())
        self.assertEqual(delayed["cache_status"], "delayed")
        self.assertEqual(delayed["weather_error"], "NetworkError")
        self.assertIsNone(delayed["cloud_error"])
        self.assertNotEqual(first["image_sha256"], delayed["image_sha256"])
        self.assertEqual(old, (self.root / "cache/weather_bundle.json").read_bytes())
        self.assertEqual(self.post.call_count, 2)

    def test_invalid_ledger_does_not_stop_weather_runtime(self):
        delivery = self.delivery()
        delivery.path.write_text("damaged state")
        delivery.path.chmod(0o600)
        first = self.runtime().run(delivery=delivery)
        self.now += timedelta(hours=3)
        second = self.runtime().run(delivery=delivery)
        self.assertEqual(second["cloud_error"], "invalid_delivery_state")
        self.assertNotEqual(first["last_cache_commit"], second["last_cache_commit"])
        self.post.assert_not_called()

    def test_public_live_entry_requires_explicit_enabled_cloud_and_dedups_on_restart(self):
        self.post.return_value = accepted()
        output = StringIO()
        with (
            patch("yihou_weather.v2_cli.STATE_DIR", self.root),
            patch("yihou_weather.v2_cli.utc_now", side_effect=lambda: self.now),
            patch("yihou_weather.v2_cli.load_config", return_value=CONFIG) as config,
            patch("yihou_weather.v2_cli.fetch_weather", side_effect=lambda *args, **kwargs: snapshot(self.now)) as fetch,
            redirect_stdout(output),
        ):
            self.assertEqual(main(["once", "--live", "--push"]), 1)
            fetch.assert_not_called()
            config.return_value = replace(CONFIG, cloud=self.config)
            self.assertEqual(main(["once", "--live"]), 0)
            self.post.assert_not_called()
            self.assertEqual(main(["once", "--live", "--push"]), 0)
            self.assertEqual(main(["once", "--live", "--push"]), 0)
            fetch.assert_called_once()
        self.post.assert_called_once()
        self.assertNotIn("zt_mock_secret", output.getvalue())
        self.assertNotIn("AA:00:00:00:00:01", output.getvalue())
        self.assertNotIn('"last_display"', output.getvalue())
