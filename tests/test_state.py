from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from yihou_weather.state import AlreadyRunning, atomic_write, run_lock


class StateTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "state"

    def test_atomic_write_and_failure_preserve_prior_file(self):
        with run_lock(self.root):
            path = self.root / "state.json"
            before = b'{"cache_status":"fresh"}'
            atomic_write(path, before)
            with patch("yihou_weather.state.os.replace", side_effect=OSError):
                with self.assertRaises(OSError):
                    atomic_write(path, b'{"cache_status":"delayed"}')
            self.assertEqual((self.root / "state.json").read_bytes(), before)
            self.assertEqual(stat.S_IMODE((self.root / "state.json").stat().st_mode), 0o600)
            self.assertFalse(tuple(self.root.glob(".yihou-*")))

    def test_lock_conflict_and_release_on_exception(self):
        with self.assertRaises(ValueError), run_lock(self.root):
            with self.assertRaises(AlreadyRunning), run_lock(self.root):
                self.fail("lock acquired twice")
            raise ValueError
        with run_lock(self.root):
            self.assertTrue((self.root / "run.lock").exists())
