import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "collector"))
import collector  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


class CollectorTests(unittest.TestCase):
    def test_wifi_rating_bands(self):
        self.assertEqual(collector.wifi_rating({"signal": -50, "snr": 45}), "Excellent")
        self.assertEqual(collector.wifi_rating({"signal": -65, "snr": 30}), "Good")
        self.assertEqual(collector.wifi_rating({"signal": -72, "snr": 18}), "Fair")
        self.assertEqual(collector.wifi_rating({"signal": -85, "snr": 5}), "Bad")

    def test_heavy_retries_drop_one_step(self):
        self.assertEqual(collector.wifi_rating({"signal": -50, "snr": 45, "tx_retry_percentage": 35}), "Good")

    def test_client_name_prefers_reservation_then_hostname_then_maker(self):
        names = {"aa:bb:cc:dd:ee:ff": "Living Room TV"}
        self.assertEqual(collector.client_name({"mac": "AA:BB:CC:DD:EE:FF"}, names), "Living Room TV")
        self.assertEqual(collector.client_name({"hostname": "office-laptop"}), "office-laptop")
        self.assertEqual(collector.client_name({"hostname": "a1b2c3d4e5f6", "manufacturer": "Example"}), "Example device")
        self.assertEqual(collector.client_name({}), "Unknown device")

    def test_sample_data_has_every_section_the_page_reads(self):
        with open(os.path.join(ROOT, "sample-data", "status.json"), encoding="utf-8") as f:
            s = json.load(f)
        for key in ("generated", "self", "wan", "hosts", "containers", "workstation", "nas", "wifi", "attention", "events"):
            self.assertIn(key, s)
        self.assertTrue(all(a["level"] in ("red", "amber") for a in s["attention"]))


if __name__ == "__main__":
    unittest.main()
