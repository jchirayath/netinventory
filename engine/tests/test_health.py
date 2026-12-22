"""health.py: each data source's last read, and alerting once on an outage."""
import datetime as dt
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import health  # noqa: E402
import netinv  # noqa: E402

T0 = dt.datetime(2026, 11, 29, 14, 24)


class TestHealth(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "source_health.json")

    def test_failing_since_holds_until_it_works_again(self):
        health.record(self.path, "gateway", True, count=143, now=T0 - dt.timedelta(days=1))
        health.record(self.path, "gateway", False, message="login refused", now=T0)
        health.record(self.path, "gateway", False, message="login refused",
                      now=T0 + dt.timedelta(hours=5))
        g = health.summary(self.path, now=T0 + dt.timedelta(hours=5))[0]
        self.assertEqual((g["state"], g["failing_since"]), ("failing", T0.isoformat()))
        self.assertEqual(g["last_ok"], (T0 - dt.timedelta(days=1)).isoformat())
        health.record(self.path, "gateway", True, count=140, now=T0 + dt.timedelta(hours=6))
        g = health.summary(self.path, now=T0 + dt.timedelta(hours=6))[0]
        self.assertEqual((g["state"], g["failing_since"], g["count"]), ("ok", "", 140))

    def test_home_assistant_integrations_follow_ha_presence(self):
        health.record(self.path, "ha/smartthings", False, count=12, message="all down", now=T0)
        health.record(self.path, "ha/xtend_tuya", True, now=T0)
        s = {x["source"]: x for x in health.summary(self.path, now=T0)}
        self.assertEqual(s["ha/smartthings"]["label"], "Home Assistant: SmartThings")
        self.assertEqual(s["ha/xtend_tuya"]["label"], "Home Assistant: xtend tuya")
        # idles on ha-presence's clock (1 h), not the 48 h default
        later = T0 + dt.timedelta(hours=2)
        self.assertEqual({x["source"]: x["state"] for x in health.summary(self.path, now=later)}
                         ["ha/xtend_tuya"], "idle")
        # turned off with ha-presence: shown off, and never alerts
        off = health.summary(self.path, now=T0, off={"ha-presence": "off"})
        self.assertEqual({x["state"] for x in off}, {"off"})
        self.assertEqual(health.due_alerts(self.path, now=T0 + dt.timedelta(days=2),
                                           off={"ha-presence": "off"}), [])
        due = health.due_alerts(self.path, now=T0 + dt.timedelta(days=2))
        self.assertEqual([(a["source"], a["label"]) for a in due],
                         [("ha/smartthings", "Home Assistant: SmartThings")])

    def test_integration_health_from_the_ha_pass(self):
        with mock.patch.object(netinv, "SOURCE_HEALTH", self.path):
            health.record(self.path, "ha/removed", True, now=T0)
            netinv.ha_integration_health({
                "smartthings": {"entities": 51, "unavailable": 51, "devices": 12},
                "xtend_tuya": {"entities": 163, "unavailable": 63, "devices": 30},
                "tplink": {"entities": 48, "unavailable": 0, "devices": 8}})
            d = health.load(self.path)
        self.assertEqual(d["ha/smartthings"]["state"], "failing")
        self.assertIn("all 51 entities unavailable", d["ha/smartthings"]["message"])
        self.assertEqual((d["ha/xtend_tuya"]["state"], d["ha/xtend_tuya"]["message"]),
                         ("ok", "63 of 163 entities unavailable"))
        self.assertEqual((d["ha/tplink"]["message"], d["ha/tplink"]["count"]), ("", 8))
        self.assertTrue(d["ha/removed"].get("deleted"))      # gone from HA: forgotten

    def test_ha_bluetooth_covered_by_the_macs_scan_is_not_failing(self):
        gone = {"govee_ble": {"entities": 3, "unavailable": 3, "devices": 1}}
        with mock.patch.object(netinv, "SOURCE_HEALTH", self.path), \
                mock.patch.object(netinv, "sources_off", return_value={}):
            netinv.ha_integration_health(gone)               # no Bluetooth scan: failing
            self.assertEqual(health.load(self.path)["ha/govee_ble"]["state"], "failing")
            health.record(self.path, "ble", True, count=18)
            netinv.ha_integration_health(gone)
            g = health.load(self.path)["ha/govee_ble"]
            self.assertEqual(g["state"], "ok")
            self.assertIn("reads them directly (Bluetooth)", g["message"])
            health.record(self.path, "ble", False, message="scan unavailable")
            netinv.ha_integration_health(gone)               # neither hears it: failing
            self.assertEqual(health.load(self.path)["ha/govee_ble"]["state"], "failing")
        self.assertEqual(netinv.check_node("ha/smartthings"), netinv.check_node("ha-presence"))

    def test_a_source_not_read_for_two_days_is_idle(self):
        health.record(self.path, "gateway", True, count=143, now=T0)
        health.record(self.path, "scan", True, count=98, now=T0 + dt.timedelta(days=3))
        s = {x["source"]: x["state"] for x in health.summary(self.path, now=T0 + dt.timedelta(days=3))}
        self.assertEqual(s, {"gateway": "idle", "scan": "ok"})

    def test_worst_first(self):
        health.record(self.path, "scan", True, now=T0)
        health.record(self.path, "smartthings", False, message="401", now=T0)
        self.assertEqual(health.summary(self.path, now=T0)[0]["source"], "smartthings")

    def test_alerts_once_after_a_day(self):
        health.record(self.path, "smartthings", False, message="401 Unauthorized", now=T0)
        self.assertEqual(health.due_alerts(self.path, now=T0 + dt.timedelta(hours=23)), [])
        due = health.due_alerts(self.path, now=T0 + dt.timedelta(hours=25))
        self.assertEqual([d["label"] for d in due], ["SmartThings"])
        self.assertEqual(health.due_alerts(self.path, now=T0 + dt.timedelta(hours=30)), [])
        health.record(self.path, "smartthings", True, now=T0 + dt.timedelta(hours=31))
        health.record(self.path, "smartthings", False, now=T0 + dt.timedelta(hours=32))
        self.assertEqual(len(health.due_alerts(self.path, now=T0 + dt.timedelta(hours=57))), 1)

    def test_router_scan_records_why_it_failed(self):
        with mock.patch.object(netinv, "SOURCE_HEALTH", self.path), \
                mock.patch.object(netinv, "_router_cooldown_remaining", return_value=12), \
                mock.patch("builtins.print"):
            self.assertEqual(netinv.router_scan("admin", "pw"), [])
        g = health.summary(self.path)[0]
        self.assertEqual(g["state"], "failing")
        self.assertIn("waiting 12 min", g["message"])

    def test_cloud_connectors_report_each_source(self):
        import connectors
        seen = []
        boom = mock.Mock(side_effect=RuntimeError("401 Unauthorized"))
        with mock.patch.dict(connectors.BATTERY_READERS, {"smartthings": boom,
                                                          "tuya": lambda c: [{"x": 1}]}, clear=True), \
                mock.patch.object(connectors, "creds", return_value={"token": "t"}):
            connectors.batteries(log=lambda *a: None, ble=False,
                                 report=lambda *a: seen.append(a))
        self.assertEqual(sorted(seen), [("smartthings", False, None, "401 Unauthorized"),
                                        ("tuya", True, 1, "")])


if __name__ == "__main__":
    unittest.main()
