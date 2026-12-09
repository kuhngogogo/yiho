from pathlib import Path
import unittest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"


class ScheduleTemplateTest(unittest.TestCase):
    def test_cloud_service_uses_one_resident_python_scheduler_with_upload_opt_in(self):
        unit = (DEPLOY / "cloud/yihou-weather-cloud.service").read_text()
        self.assertIn("python -B -m yihou_weather serve --live", unit)
        for legacy in ("--push", "bridge", "sdk", "yihou-weather-v2"):
            self.assertNotIn(legacy, unit)
        self.assertIn("UMask=0077", unit)
        self.assertFalse(list(DEPLOY.rglob("*.timer")))
        self.assertFalse(list(DEPLOY.rglob("*.rs")))
