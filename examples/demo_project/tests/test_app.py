import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import collect, read_config  # noqa: E402


class TestApp(unittest.TestCase):
    def test_collect_does_not_leak_between_calls(self):
        self.assertEqual(collect("a"), ["a"])
        self.assertEqual(collect("b"), ["b"])

    def test_read_config_missing_file(self):
        self.assertEqual(read_config("/nonexistent/config.json"), {})


if __name__ == "__main__":
    unittest.main()
