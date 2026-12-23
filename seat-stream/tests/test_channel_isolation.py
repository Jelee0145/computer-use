import os
import sys
import unittest

SEAT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SEAT_DIR not in sys.path:
    sys.path.insert(0, SEAT_DIR)

import seat_daemon as sd


class ChannelIsolationTests(unittest.TestCase):
    def test_main_keeps_legacy_runtime_names(self):
        paths = sd.build_paths(r"C:\state", "main")
        self.assertEqual(paths["stream_state"], r"C:\state\seat-stream-state.json")
        self.assertEqual(paths["float_state"], r"C:\state\seat-floatview-state.json")

    def test_non_main_runtime_names_are_isolated(self):
        paths = sd.build_paths(r"C:\state", "alpha/beta:01")
        self.assertIn("alpha_beta_01--", paths["stream_state"])
        self.assertIn("alpha_beta_01--", paths["float_profile"])
        self.assertNotEqual(sd.safe_channel("team/a"), sd.safe_channel("team?a"))
        self.assertTrue(sd.is_runtime_state_basename("seat-stream-state-alpha--1234.json"))
        self.assertTrue(sd.is_runtime_state_basename("seat-floatview-alpha--1234.stop"))


if __name__ == "__main__":
    unittest.main()
