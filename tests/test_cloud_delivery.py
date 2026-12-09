"""Offline tests for fixed-slot upload, write-ahead state and conservative retries."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
import hashlib
import json
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image
import requests

from yihou_weather.cloud_delivery import CloudDelivery, DeliveryStatus, Reason
from yihou_weather.config import CloudConfig, ConfigError
from yihou_weather.png import verify_png
from yihou_weather.state import StateError


def response(http, body=None, retry_after=None):
    result = requests.Response()
    result.status_code = http
    result._content = json.dumps(body).encode()
    result._content_consumed = True
    if retry_after is not None:
        result.headers["Retry-After"] = retry_after
    return result


def accepted(page="3"):
    return response(200, {"code": 0, "data": {"pageId": page}})


class CloudDeliveryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.key = self.root / "key"
        self.key.write_text("zt_mock_secret\n")
        self.key.chmod(0o600)
        self.device_id = "aa:00:00:00:00:01"
        self.config = CloudConfig(True, self.device_id, 3, self.key)
        self.now = datetime(2026, 12, 8, tzinfo=UTC)
        self.client = self.client_for()
        self.a = self.root / "a.png"
        self.b = self.root / "b.png"
        Image.new("1", (400, 300), 1).save(self.a)
        Image.new("1", (400, 300), 0).save(self.b)
        self.post = self.enterContext(patch.object(requests.Session, "post", autospec=True))

    def client_for(self, config=None):
        return CloudDelivery(self.root, config or self.config, clock=lambda: self.now)

    def send(self, path=None, client=None):
        frame = path or self.a
        return (client or self.client).send(frame, hashlib.sha256(frame.read_bytes()).hexdigest())

    def test_success_uses_fixed_multipart_and_persists_before_post(self):
        def inspect(session, url, **kw):
            pending = json.loads(self.client.path.read_text())
            self.assertEqual(pending["status"], "in_flight")
            self.assertFalse(session.trust_env)
            self.assertEqual(session.get_adapter(url).max_retries.total, 0)
            self.assertEqual(url, "https://cloud.zectrix.com/open/v1/devices/AA:00:00:00:00:01/display/image")
            self.assertEqual(kw["headers"], {"X-API-Key": "zt_mock_secret"})
            self.assertEqual(kw["data"], {"pageId": "3", "bitDepth": "1", "dither": "false"})
            self.assertEqual(kw["files"], {"images": ("weather.png", self.a.read_bytes(), "image/png")})
            self.assertEqual(kw["timeout"], (5, 15))
            self.assertIs(kw["verify"], True)
            self.assertIs(kw["allow_redirects"], False)
            return accepted()

        self.post.side_effect = inspect
        result = self.send()
        self.assertEqual(result.status, DeliveryStatus.ACCEPTED)
        self.assertEqual(result.cloud_accepted_at, self.now.isoformat())
        ledger = self.client.path.read_text()
        self.assertEqual(stat.S_IMODE(self.client.path.stat().st_mode), 0o600)
        self.assertNotIn("last_display", ledger)
        self.assertNotIn("zt_mock_secret", ledger)
        self.assertNotIn("AA:00", ledger)

    def test_dedup_after_restart_and_across_case_but_not_device_or_page(self):
        self.post.side_effect = [accepted(), accepted("4"), accepted()]
        self.assertEqual(self.send().status, DeliveryStatus.ACCEPTED)
        upper = replace(self.config, device_id=self.device_id.upper())
        self.assertEqual(self.send(client=self.client_for(upper)).status, DeliveryStatus.ACCEPTED)
        self.assertEqual(self.post.call_count, 1)
        other_page = self.client_for(replace(self.config, page_id=4))
        other_device = self.client_for(replace(self.config, device_id="aa:00:00:00:00:02"))
        self.assertEqual(self.send(client=other_page).status, DeliveryStatus.ACCEPTED)
        self.assertEqual(self.send(client=other_device).status, DeliveryStatus.ACCEPTED)
        self.assertEqual(self.post.call_count, 3)

    def test_clear_rejection_is_not_retried_and_diagnostics_are_sanitized(self):
        cases = [
            (response(200, {"code": 4, "msg": "zt_mock_secret"}), Reason.BUSINESS),
            (response(401, {"message": "zt_mock_secret"}), Reason.AUTH),
            (response(403), Reason.AUTH),
            (response(404), Reason.TARGET),
            (response(422), Reason.REQUEST),
        ]
        for page, (reply, reason) in enumerate(cases, 1):
            with self.subTest(reason=reason, page=page):
                self.post.reset_mock()
                self.post.return_value = reply
                client = self.client_for(replace(self.config, page_id=page))
                result = self.send(client=client)
                self.assertEqual((result.status, result.reason), (DeliveryStatus.REJECTED, reason))
                self.assertEqual(self.send(client=client), result)
                self.post.assert_called_once()
                self.assertNotIn("zt_mock_secret", client.path.read_text())

    def test_unknown_outcome_fences_target_after_restart_including_a_new_frame(self):
        cases = [
            (accepted("5"), Reason.PAGE_MISMATCH),
            (response(200, {"code": False}), Reason.RESPONSE),
            (response(302, {"code": 0, "data": {"pageId": "3"}}), Reason.RESPONSE),
            (requests.ReadTimeout("zt_mock_secret"), Reason.READ_TIMEOUT),
            (requests.ConnectionError("zt_mock_secret"), Reason.NETWORK),
        ]
        for number, (reply, reason) in enumerate(cases, 1):
            with self.subTest(reason=reason):
                cfg = replace(self.config, device_id=f"aa:00:00:00:00:{number:02d}")
                client = self.client_for(cfg)
                self.post.reset_mock()
                self.post.side_effect = [reply]
                result = self.send(client=client)
                self.assertEqual((result.status, result.reason), (DeliveryStatus.UNKNOWN, reason))
                self.assertEqual(self.send(client=self.client_for(cfg)), result)
                self.assertEqual(self.send(self.b, self.client_for(cfg)), result)
                self.post.assert_called_once()
                self.assertNotIn("zt_mock_secret", client.path.read_text())

    def test_interrupted_post_remains_fenced_on_restart(self):
        self.post.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.send()
        self.assertEqual(json.loads(self.client.path.read_text())["status"], "in_flight")
        result = self.send(client=self.client_for())
        self.assertEqual((result.status, result.reason), (DeliveryStatus.UNKNOWN, Reason.INTERRUPTED))
        self.post.assert_called_once()

    def test_rate_limit_holds_slot_across_frames_and_restarts(self):
        retry_after = format_datetime(self.now + timedelta(seconds=120), usegmt=True)
        self.post.side_effect = [response(429, retry_after=retry_after), accepted()]
        self.assertEqual(self.send().reason, Reason.RATE_LIMIT)
        self.now += timedelta(seconds=119)
        self.assertEqual(self.send(self.b, self.client_for()).reason, Reason.RATE_LIMIT)
        self.post.assert_called_once()
        self.now += timedelta(seconds=1)
        self.assertEqual(self.send(self.b).status, DeliveryStatus.ACCEPTED)
        self.assertEqual(self.post.call_count, 2)

    def test_rate_limited_same_frame_has_only_one_retry(self):
        self.post.return_value = response(429, retry_after="20")
        self.assertEqual(self.send().attempts, 1)
        self.now += timedelta(seconds=19)
        self.assertEqual(self.send().attempts, 1)
        self.now += timedelta(seconds=1)
        self.assertEqual(self.send(client=self.client_for()).attempts, 2)
        self.now += timedelta(hours=1)
        self.assertEqual(self.send().attempts, 2)
        self.assertEqual(self.post.call_count, 2)

    def test_confirmed_connect_timeout_is_retried_at_most_once(self):
        tests = [
            requests.ConnectTimeout("zt_mock_secret"),
            requests.ConnectTimeout("zt_mock_secret"),
        ]
        self.post.side_effect = tests
        self.assertEqual(self.send().reason, Reason.CONNECT_TIMEOUT)
        self.now += timedelta(seconds=4)
        self.send()
        self.post.assert_called_once()
        self.now += timedelta(seconds=1)
        self.assertEqual(self.send(client=self.client_for()).attempts, 2)
        self.now += timedelta(minutes=10)
        self.send()
        self.assertEqual(self.post.call_count, 2)

    def test_rejects_invalid_cloud_settings_and_unsafe_credentials(self):
        for page in (0, 6, True, "1"):
            with self.subTest(page=page), self.assertRaises(ConfigError):
                replace(self.config, page_id=page)
        with self.assertRaises(ConfigError):
            replace(self.config, device_id="host/another/path")
        with self.assertRaises(ConfigError):
            replace(self.config, api_key_file=Path("key"))
        repository = self.root / "example-checkout"
        repository.mkdir()
        (repository / ".git").write_text("gitdir: synthetic-fixture\n")
        with self.assertRaises(ConfigError):
            replace(self.config, api_key_file=repository / "a-secret")
        with self.assertRaises(ConfigError):
            self.client_for(replace(self.config, enabled=False))
        self.key.chmod(0o644)
        with self.assertRaises(ConfigError):
            self.client_for()
        self.post.assert_not_called()

    def test_invalid_png_and_changed_bytes_are_rejected_before_send(self):
        bad = self.root / "bad.png"
        for mode, size in (("1", (400, 301)), ("L", (400, 300)), ("P", (400, 300))):
            with self.subTest(mode=mode, size=size):
                Image.new(mode, size).save(bad)
                with self.assertRaises(ValueError):
                    self.send(bad)
        with self.assertRaises(ValueError):
            self.client.send(self.b, verify_png(self.a))
        self.post.assert_not_called()

    def test_invalid_state_and_failed_atomic_write_never_submit(self):
        self.client.path.write_text('{"status":"bad"}')
        self.client.path.chmod(0o600)
        with self.assertRaises(StateError):
            self.send()
        self.client.path.unlink()
        with patch("yihou_weather.cloud_delivery.atomic_write", side_effect=OSError):
            with self.assertRaises(OSError):
                self.send()
        self.post.assert_not_called()
