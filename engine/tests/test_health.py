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
