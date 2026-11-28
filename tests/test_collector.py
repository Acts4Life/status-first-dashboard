import contextlib
import json
import os
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "collector"))
import collector  # noqa: E402

DOC_NETS = ("192.0.2.", "198.51.100.", "203.0.113.")
PUBLIC_RESOLVERS = {"1.1.1.1", "8.8.8.8"}   # WAN targets the collector pings; not private addresses


def load_sample():
    with open(os.path.join(ROOT, "sample-data", "status.json"), encoding="utf-8") as f:
        return json.load(f)


class WifiAndNamingTests(unittest.TestCase):
    def test_wifi_rating_bands(self):
        self.assertEqual(collector.wifi_rating({"signal": -50, "snr": 45}), "Excellent")
        self.assertEqual(collector.wifi_rating({"signal": -65, "snr": 30}), "Good")
        self.assertEqual(collector.wifi_rating({"signal": -72, "snr": 18}), "Fair")
        self.assertEqual(collector.wifi_rating({"signal": -85, "snr": 5}), "Bad")

    def test_heavy_retries_or_poor_health_drop_one_step(self):
        self.assertEqual(collector.wifi_rating({"signal": -50, "snr": 45, "tx_retry_percentage": 35}), "Good")
        self.assertEqual(collector.wifi_rating({"signal": -50, "snr": 45, "health": {"x": {"severity": "poor"}}}), "Good")
        self.assertEqual(collector.wifi_rating({"signal": -90, "snr": 2, "tx_retry_percentage": 60}), "Bad")

    def test_client_name_prefers_reservation_then_hostname_then_maker(self):
        names = {"aa:bb:cc:dd:ee:ff": "Living Room TV"}
        self.assertEqual(collector.client_name({"mac": "AA:BB:CC:DD:EE:FF"}, names), "Living Room TV")
        self.assertEqual(collector.client_name({"hostname": "office-laptop"}), "office-laptop")
        self.assertEqual(collector.client_name({"hostname": "a1b2c3d4e5f6", "manufacturer": "Example"}), "Example device")
        self.assertEqual(collector.client_name({}), "Unknown device")


class FeedTests(unittest.TestCase):
    def test_read_feed_fresh_stale_and_missing(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "feed.json")
            with open(p, "w") as f:
                json.dump({"ts": time.time(), "rows": [{"mac": "aa:bb:cc:dd:ee:ff"}]}, f)
            self.assertEqual(len(collector.read_feed(p, 180)), 1)
            with open(p, "w") as f:
                json.dump({"ts": time.time() - 600, "rows": [{}]}, f)
            self.assertIsNone(collector.read_feed(p, 180))
            self.assertIsNone(collector.read_feed(os.path.join(d, "missing.json"), 180))


class StorageAndBackupTests(unittest.TestCase):
    def test_storage_list_rebuilds_the_sample_storage_section(self):
        s = load_sample()
        local = [{"name": r["name"], "used": r["used"], "total": r["total"]}
                 for r in s["storage"] if r["machine"] == "app-server"]
        rows = collector.storage_list(local, s["workstation"], s["nas"], s["hive"])
        self.assertEqual(rows, s["storage"])

    def test_storage_list_marks_old_reports_stale_and_skips_errors(self):
        fg = {"age": collector.WORKSTATION_STALE + 1, "disks": [{"d": "C:", "label": "", "size": 100, "free": 10}]}
        hv = {"age": 0, "hive": {"error": "timeout"}, "runner": {"disks": [{"name": "/", "used": 1, "total": 0}]}}
        rows = collector.storage_list([], fg, {"error": "x"}, hv)
        self.assertEqual(len(rows), 1)   # NAS error, hive error and zero-size disk are all left out
        self.assertTrue(rows[0]["stale"])
        self.assertEqual(rows[0]["pct"], 90.0)

    def test_backup_levels_from_file_age_and_job_counts(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as ha, tempfile.TemporaryDirectory() as n8n:
            old = os.path.join(ha, "backup.tar")
            open(old, "w").close()
            os.utime(old, (now - 80 * 3600, now - 80 * 3600))   # older than HA_BACKUP_BAD (72 h)
            open(os.path.join(n8n, "flows.json"), "w").close()   # just written: recent
            with mock.patch.object(collector, "HA_BACKUPS", ha), mock.patch.object(collector, "N8N_BACKUPS", n8n):
                hv = {"hive": {"backup_jobs": [], "last_backup": {}}}
                rows = {r["id"]: r for r in collector.backups(hv, {"snapshot": 0, "replication": 0, "cloudsync": 0})}
        self.assertEqual(rows["ha"]["level"], "bad")
        self.assertEqual(rows["n8n"]["level"], "ok")
        self.assertEqual(rows["nas"]["level"], "warn")
        self.assertIn("No copy of the NAS", rows["nas"]["detail"])
        self.assertEqual(rows["pve"]["level"], "warn")

    def test_missing_backup_folder_is_bad(self):
        with mock.patch.object(collector, "HA_BACKUPS", os.path.join(ROOT, "does-not-exist")):
            rows = collector.backups(None, None)
        self.assertEqual(rows[0]["level"], "bad")
        self.assertEqual(rows[0]["detail"], "No backup files found.")
        self.assertEqual([r["id"] for r in rows], ["ha", "n8n"])   # no NAS or Proxmox rows without their data


class SampleRuleTests(unittest.TestCase):
    """Runs collector.sample() with every probe replaced, so the urgency rules can be checked offline."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cpu = [0, 0]   # idle, total counters for the fake /proc/stat
        self.cpu_busy = 0.0
        self.wan = (12.0, "1.1.1.1", [])
        self.down_ids = {"office"}
        self.conts = [{"id": n, "name": l, "state": "running", "status": "Up"} for n, l in collector.CONTAINERS]
        self.disk = 50.0

    def tearDown(self):
        self.tmp.cleanup()

    def fake_cpu_times(self):
        self.cpu[0] += int(100 * (1 - self.cpu_busy))
        self.cpu[1] += 100
        return tuple(self.cpu)

    def run_samples(self, state, n):
        out = None
        with contextlib.ExitStack() as st:
            p = st.enter_context
            p(mock.patch.object(collector, "cpu_times", self.fake_cpu_times))
            p(mock.patch.object(collector, "mem_pct", lambda: 50.0))
            p(mock.patch.object(collector, "disk_pct", lambda: self.disk))
            p(mock.patch.object(collector, "uptime_s", lambda: 100))
            p(mock.patch.object(collector, "wan_check", lambda: self.wan))
            p(mock.patch.object(collector, "wan_diagnosis", lambda failed: "diagnosis"))
            p(mock.patch.object(collector, "probe", lambda h: None if h["id"] in self.down_ids else 1.0))
            p(mock.patch.object(collector, "containers", lambda: self.conts))
            p(mock.patch.object(collector, "workstation", lambda: None))
            p(mock.patch.object(collector, "hive_report", lambda: None))
            p(mock.patch.object(collector, "local_disks", lambda: []))
            p(mock.patch.object(collector, "HA_BACKUPS", self.tmp.name))
            p(mock.patch.object(collector, "N8N_BACKUPS", self.tmp.name))
            p(mock.patch.object(collector.os, "getloadavg", lambda: (0.5, 0.5, 0.5), create=True))
            for _ in range(n):
                out = collector.sample(state, {"nas": None, "nas_jobs": None})
        return out

    @staticmethod
    def ids(status):
        return {a["id"]: a["level"] for a in status["attention"]}

    def test_host_counts_as_down_only_after_two_misses(self):
        state = {}
        first = self.run_samples(state, 1)
        self.assertNotIn("down:office", self.ids(first))
        second = self.run_samples(state, 1)
        self.assertEqual(self.ids(second)["down:office"], "amber")   # office-vm is not critical
        self.assertEqual(second["events"][0]["text"], "office-vm stopped responding")
        self.down_ids = set()
        third = self.run_samples(state, 1)
        self.assertNotIn("down:office", self.ids(third))
        self.assertEqual(third["events"][0]["text"], "office-vm is back")

    def test_critical_host_down_is_red_and_red_sorts_first(self):
        self.down_ids = {"gate"}
        self.disk = 85.0
        s = self.run_samples({}, 2)
        self.assertEqual(self.ids(s)["down:gate"], "red")
        self.assertEqual(self.ids(s)["disk"], "amber")
        self.assertEqual(s["attention"][0]["level"], "red")

    def test_stopped_container_and_missing_backup(self):
        self.conts[0] = dict(self.conts[0], state="exited")
        s = self.run_samples({}, 1)
        self.assertEqual(self.ids(s)["ct:" + self.conts[0]["id"]], "red")
        self.assertEqual(self.ids(s)["backup:ha"], "amber")   # the temp backup folder is empty

    def test_internet_down_needs_all_targets_failing_twice(self):
        self.wan = (None, "1.1.1.1", list(collector.WAN_TARGETS))
        state = {}
        self.assertNotIn("wan", self.ids(self.run_samples(state, 1)))
        s = self.run_samples(state, 1)
        self.assertEqual(self.ids(s)["wan"], "red")
        self.wan = (12.0, "8.8.8.8", ["1.1.1.1"])   # partial failure: internet still up
        self.assertNotIn("wan", self.ids(self.run_samples(state, 1)))

    def test_slow_internet_is_amber(self):
        self.wan = (collector.RTT_WARN + 50, "1.1.1.1", [])
        self.assertEqual(self.ids(self.run_samples({}, 1))["wan_slow"], "amber")

    def test_cpu_alerts_need_a_sustained_streak(self):
        self.cpu_busy = 0.95
        state = {}
        self.run_samples(state, 1)   # first sample has no previous counters, so CPU reads 0
        seen = []
        for _ in range(collector.CPU_CRIT_N):
            seen.append(self.ids(self.run_samples(state, 1)).get("cpu"))
        self.assertIsNone(seen[collector.CPU_WARN_N - 2])
        self.assertEqual(seen[collector.CPU_WARN_N - 1], "amber")
        self.assertEqual(seen[-1], "red")

    def test_output_has_every_section_the_page_reads(self):
        s = self.run_samples({}, 1)
        self.assertEqual(set(s), set(load_sample()))


class RepoContentTests(unittest.TestCase):
    def test_sample_data_has_every_section_the_page_reads(self):
        s = load_sample()
        for key in ("generated", "self", "wan", "hosts", "containers", "workstation", "nas", "hive",
                    "storage", "backups", "wifi", "attention", "events"):
            self.assertIn(key, s)
        self.assertTrue(all(a["level"] in ("red", "amber") for a in s["attention"]))
        self.assertTrue(all(b["level"] in ("ok", "warn", "bad") for b in s["backups"]))
        # renderMachines() looks hosts up by these ids
        self.assertTrue({"gate", "workstation", "vault", "office", "hive", "runner"} <= {h["id"] for h in s["hosts"]})
        self.assertEqual([h["id"] for h in s["hosts"]], [h["id"] for h in collector.HOSTS])

    def test_example_files_use_documentation_addresses_only(self):
        for rel in ("sample-data/status.json", "template.example.json", "collector/collector.py"):
            with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
                text = f.read()
            for ip in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text):
                self.assertTrue(ip.startswith(DOC_NETS) or ip in PUBLIC_RESOLVERS, "%s in %s" % (ip, rel))

    def test_page_elements_exist(self):
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as f:
            html = f.read()
        ids = set(re.findall(r'getElementById\("([^"]+)"\)', html))
        self.assertTrue(ids)
        for i in ids:
            self.assertIn('id="%s"' % i, html)

    def test_template_has_required_fields_and_no_credentials(self):
        with open(os.path.join(ROOT, "template.example.json"), encoding="utf-8") as f:
            t = json.load(f)
        self.assertTrue(t["company"]["name"])
        self.assertTrue(t["brand"]["name"])
        for v in t["brand"]["colors"].values():
            self.assertRegex(v, r"^#[0-9a-fA-F]{6}$")
        self.assertTrue(t["services"])
        self.assertTrue(t["schedules"]["time_zone"])
        self.assertIn("provider", t["ai"])
        self.assertIn("model", t["ai"])
        self.assertNotIn("ai", t["brand"])   # provider choice is independent of branding
        flat = json.dumps(t).lower()
        for word in ("api_key", "apikey", "password", "token", "secret"):
            self.assertNotIn(word, flat)


if __name__ == "__main__":
    unittest.main()
