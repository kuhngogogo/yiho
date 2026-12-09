import unittest
from importlib.metadata import metadata

import yihou_weather


class ProjectSmokeTest(unittest.TestCase):
    def test_package_is_installed(self):
        installed = metadata("yiho")
        self.assertEqual(installed["Name"], "yiho")
        self.assertEqual(installed["Version"], "0.2.0")
        self.assertEqual(installed["License-Expression"], "MIT")
        self.assertEqual(yihou_weather.__name__, "yihou_weather")
