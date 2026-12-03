"""Unreliable devices (drops in 7 days) and the gateway's signal history."""
import datetime as dt
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import netinv  # noqa: E402


class TestSignal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        j = lambda n: os.path.join(self.tmp.name, n)  # noqa: E731
        for k, v in (("EVENTS_LOG", "events.csv"), ("SIGNAL_HISTORY", "signal_history.csv"),
                     ("SOURCE_HEALTH", "source_health.json")):
            p = mock.patch.object(netinv, k, j(v))
            p.start()
            self.addCleanup(p.stop)
        netinv._DROPS["key"] = None

    def row(self, mac, **kw):
        r = {k: "" for k in netinv.FIELDS}
        r.update(MAC=mac, Status="online", **kw)
        return r

    def test_drops_count_leaves_in_the_last_week(self):
        now = dt.datetime.now()
        ts = lambda d: (now - dt.timedelta(days=d)).isoformat(timespec="seconds")  # noqa: E731
        with open(netinv.EVENTS_LOG, "w") as f:
            f.write("Timestamp;Event;MAC;IP;Vendor;Hostname;Band;Device;Source\n")
            for d in (1, 2, 3):
                f.write(f"{ts(d)};leave;00:00:5e:00:53:30;;;;;;scan\n{ts(d)};back;00:00:5E:00:53:30;;;;;;scan\n")
            f.write(f"{ts(9)};leave;00:00:5E:00:53:30;;;;;;scan\n")          # too old
        self.assertEqual(netinv.drops_7d(), {"00:00:5E:00:53:30": 3})
        d = netinv.api_devices({"00:00:5E:00:53:30": self.row("00:00:5E:00:53:30", Device="Sense")})
        self.assertEqual(d[0]["drops_7d"], 3)

    def test_gateway_refresh_updates_signal_not_presence(self):
        master = {"AA:00:00:00:00:01": self.row("AA:00:00:00:00:01", RSSI="-80"),
                  "AA:00:00:00:00:02": self.row("AA:00:00:00:00:02")}
        gw = [{"mac": "AA:00:00:00:00:01", "online": True, "rssi": -58, "link": "Wi-Fi 5 GHz",
               "hostname": "Office Plug", "ip": "", "vendor": "", "source": "router"},
              {"mac": "AA:00:00:00:00:02", "online": False, "rssi": None, "link": "",
               "hostname": "", "ip": "", "vendor": "", "source": "router"}]
        with mock.patch.object(netinv, "router_scan", return_value=gw):
            self.assertEqual(netinv.gateway_refresh(master, ("admin", "pw")), 1)
        self.assertEqual(master["AA:00:00:00:00:01"]["RSSI"], "-58")
        self.assertEqual(master["AA:00:00:00:00:02"]["Status"], "online")   # gateway said offline: ignored
        hist = netinv.signal_of("AA:00:00:00:00:01", "2000-01-01")
        self.assertEqual([v for _, v in hist], [-58])

    def test_old_readings_are_pruned_once_a_day(self):
        old = (dt.datetime.now() - dt.timedelta(days=40)).isoformat(timespec="seconds")
        new = dt.datetime.now().isoformat(timespec="seconds")
        netinv.append_signal([{"Time": old, "MAC": "AA:00:00:00:00:01", "RSSI": "-70", "Link": ""},
                              {"Time": new, "MAC": "AA:00:00:00:00:01", "RSSI": "-60", "Link": ""}])
        self.assertEqual([v for _, v in netinv.signal_of("AA:00:00:00:00:01", "2000-01-01")], [-60])

    def test_history_carries_the_signal(self):
        netinv.append_signal([{"Time": dt.datetime.now().isoformat(timespec="seconds"),
                               "MAC": "AA:00:00:00:00:01", "RSSI": "-61", "Link": ""}])
        h = netinv.api_history("AA:00:00:00:00:01", master={})
        self.assertEqual([v for _, v in h["signal"]], [-61])


if __name__ == "__main__":
    unittest.main()
