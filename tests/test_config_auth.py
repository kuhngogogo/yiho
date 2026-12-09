import os
import tempfile
import traceback
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from yihou_weather.auth import create_token
from yihou_weather.config import CONFIG_ENV, ConfigError, load_config


class ConfigAndAuthTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.config_path = Path(directory) / "config.toml"
        self.key_path = Path(directory) / "key.pem"
        self.text = f'''
api_host = "unit-test.qweatherapi.com"
developer_id = "DemoDeveloper"
project_id = "DemoProject"
credential_id = "DemoCredential"
private_key_path = "{self.key_path}"
city = "杭州"
timezone = "Asia/Shanghai"
forecast_refresh_hours = 3
'''
        self.config_path.write_text(self.text)
        self.config_path.chmod(0o600)
        self.enterContext(patch.dict(os.environ, {CONFIG_ENV: str(self.config_path)}))

    def test_cloud_template_loads_with_three_hour_refresh_and_upload_off(self):
        template = Path(__file__).resolve().parents[1] / "deploy/cloud/config.toml.example"
        self.config_path.write_bytes(template.read_bytes())
        config = load_config()
        self.assertEqual(config.forecast_refresh_hours, 3)
        self.assertFalse(config.cloud.enabled)

    def test_config_loads_from_the_single_override(self):
        config = load_config()
        self.assertEqual(config.city, "杭州")
        self.assertEqual(config.timezone, "Asia/Shanghai")
        self.assertEqual(config.forecast_refresh_hours, 3)
        self.assertEqual(config.private_key_path, self.key_path)
        for value in (config.api_host, config.developer_id, config.project_id, config.credential_id):
            self.assertNotIn(value, repr(config))

    def test_default_path_is_used_without_override(self):
        with patch.dict(os.environ, clear=True), patch("yihou_weather.config.DEFAULT_CONFIG_PATH", self.config_path):
            self.assertEqual(load_config().city, "杭州")

    def test_insecure_config_is_rejected(self):
        self.config_path.chmod(0o644)
        with self.assertRaisesRegex(ConfigError, "0600"):
            load_config()

    def test_bad_config_is_redacted(self):
        self.config_path.write_text('project_id = "UnclosedSensitiveValue')
        with self.assertRaises(ConfigError) as failure:
            load_config()
        self.assertNotIn("UnclosedSensitiveValue", "".join(traceback.format_exception(failure.exception)))

    def test_config_rejects_url_other_hosts_and_invalid_refresh(self):
        for text, field in (
            (self.text.replace("unit-test.qweatherapi.com", "https://unit-test.qweatherapi.com"), "api_host"),
            (self.text.replace("unit-test.qweatherapi.com", "qweatherapi.com.other.invalid"), "api_host"),
            (self.text.replace("hours = 3", "hours = true"), "forecast_refresh_hours"),
            (self.text.replace('project_id = "DemoProject"', ""), "project_id"),
            (self.text.replace("Asia/Shanghai", "UTC"), "timezone"),
        ):
            with self.subTest(field=field):
                self.config_path.write_text(text)
                with self.assertRaisesRegex(ConfigError, field):
                    load_config()

    def test_config_symlinks_are_rejected(self):
        link = self.config_path.with_name("alias.toml")
        link.symlink_to(self.config_path)
        with patch.dict(os.environ, {CONFIG_ENV: str(link)}), self.assertRaises(ConfigError):
            load_config()

    def test_ed25519_jwt_signature_claims_and_lifetime(self):
        key = Ed25519PrivateKey.generate()
        self.key_path.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
        self.key_path.chmod(0o600)
        now = datetime.now(UTC).replace(microsecond=0)
        config = load_config()
        token = create_token(config, now=now)
        self.assertEqual(jwt.get_unverified_header(token)["kid"], "DemoCredential")
        claims = jwt.decode(token, key.public_key(), algorithms=["EdDSA"], issuer="DemoDeveloper",
                            subject="DemoProject", options={"verify_exp": False})
        self.assertEqual(claims, {"iss": "DemoDeveloper", "sub": "DemoProject",
                                  "iat": int(now.timestamp()) - 30, "exp": int(now.timestamp()) + 600})

    def test_invalid_private_key_error_omits_contents(self):
        self.key_path.write_text("PrivateMaterialMustStayHidden")
        self.key_path.chmod(0o600)
        with self.assertRaisesRegex(ConfigError, "Ed25519") as failure:
            create_token(load_config())
        self.assertNotIn("PrivateMaterialMustStayHidden", "".join(traceback.format_exception(failure.exception)))

    def test_private_key_permission_is_checked(self):
        self.key_path.write_text("SensitiveKey")
        self.key_path.chmod(0o644)
        with self.assertRaisesRegex(ConfigError, "0600"):
            create_token(load_config())

    def test_cloud_section_uses_an_explicit_private_key_reference(self):
        cloud = """
[cloud]
enabled = false
device_id = "AA:00:00:00:00:01"
page_id = 4
api_key_file = "/var/local/yihou-test/cloud.key"
"""
        with self.config_path.open("a") as config:
            config.write(cloud)
        settings = load_config()
        self.assertFalse(settings.cloud.enabled)
        self.assertEqual(settings.cloud.page_id, 4)
        self.assertNotIn("AA:00", repr(settings))
        self.assertNotIn("cloud.key", repr(settings))
        with self.config_path.open("a") as config:
            config.write('base_url = "https://example.invalid"\n')
        with self.assertRaises(ConfigError):
            load_config()
