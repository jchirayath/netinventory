"""The watch syncs in a thread of its own: scanning goes on meanwhile, and
neither undoes what the other writes. Fictional data only."""
import argparse
import csv
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import health  # noqa: E402
import netinv  # noqa: E402
import store  # noqa: E402
import sync  # noqa: E402

A, B = "00:00:5E:00:53:30", "00:00:5E:00:53:31"


def row(mac, name, ip, status="online"):
    return {**dict.fromkeys(netinv.FIELDS, ""), "MAC": mac, "Device": name, "IP": ip, "Status": status}


class SlowTarget(sync.LocalTarget):
    """The other copy behind a slow link: the export waits for `go`."""
    def __init__(self, path):
        super().__init__(path)
        self.asked, self.go = threading.Event(), threading.Event()

    def export(self):
        got = super().export()
        self.asked.set()
        assert self.go.wait(10)
        return got


class BackgroundSync(unittest.TestCase):
    def setUp(self):
        self.mine, self.theirs = (self.enterContext(tempfile.TemporaryDirectory()) for _ in "ab")
        for k, v in (("DATA_DIR", self.mine), ("MASTER", os.path.join(self.mine, "devices.csv")),
                     ("SOURCE_HEALTH", os.path.join(self.mine, "source_health.json")),
                     ("REFRESH_REQUESTS", os.path.join(self.mine, "refresh_requests.csv"))):
            self.enterContext(mock.patch.object(netinv, k, v))
        self.lines = []
        self.enterContext(mock.patch.object(netinv, "log", lambda m, level="INFO": self.lines.append(m)))
        for d in (self.mine, self.theirs):
            store.write_rows(os.path.join(d, "devices.csv"), netinv.FIELDS,
                             [row(A, "Lamp", "192.0.2.1"), row(B, "Plug", "192.0.2.2")])
        sync.sync(self.mine, sync.LocalTarget(self.theirs), log=lambda m: None, scanner=True)

    def names(self, d):
        with open(os.path.join(d, "devices.csv"), newline="") as f:
            return {r["MAC"]: (r["Device"], r["IP"]) for r in csv.DictReader(f, delimiter=";")}

    def rename_there(self, mac, name):
        p = os.path.join(self.theirs, "devices.csv")
        rows = store.read_rows(p, netinv.FIELDS)
        next(r for r in rows if r["MAC"] == mac)["Device"] = name
        store.write_rows(p, netinv.FIELDS, rows)

    def finish(self):
        end = time.monotonic() + 10
        while netinv._SYNCING.locked() and time.monotonic() < end:
            time.sleep(.01)
        self.assertFalse(netinv._SYNCING.locked())

    def test_a_scan_during_the_sync(self):
        """A device moved (the scan) and another was renamed (the other copy)."""
        self.rename_there(B, "Heater")
        tgt = SlowTarget(self.theirs)
        with mock.patch.object(sync, "target", lambda *a: tgt), mock.patch.object(netinv, "SYNC_SCANNER", True):
            self.assertTrue(netinv.start_sync("x"))
            self.assertTrue(tgt.asked.wait(5))
            self.assertFalse(netinv.start_sync("x"))          # one at a time
            master = netinv.load_master()                     # the scan goes on
            base = netinv.user_snapshot(master)
            master[A]["IP"] = "192.0.2.77"
            netinv.save_master(master, base)
            health.record(netinv.SOURCE_HEALTH, "scan", True, count=2)
            tgt.go.set()
            self.finish()
        want = {A: ("Lamp", "192.0.2.77"), B: ("Heater", "192.0.2.2")}
        self.assertEqual(self.names(self.mine), want)
        self.assertEqual(self.names(self.theirs), want)
        h = health.load(netinv.SOURCE_HEALTH)
        self.assertEqual((h["scan"]["state"], h["sync"]["state"]), ("ok", "ok"))
        self.assertRegex(self.lines[-1], r"merged \(.*devices\.csv.*\), \d+ s$")

    def test_a_scan_that_began_before_the_sync_wrote(self):
        master = netinv.load_master()
        base = netinv.user_snapshot(master)
        self.rename_there(B, "Heater")
        sync.sync(self.mine, sync.LocalTarget(self.theirs), log=lambda m: None, scanner=True)
        master[A]["IP"] = "192.0.2.77"
        netinv.save_master(master, base)
        self.assertEqual(self.names(self.mine), {A: ("Lamp", "192.0.2.77"), B: ("Heater", "192.0.2.2")})

    def test_threads_writing_one_file(self):
        """Every entry lands, and no thread takes another's temporary file."""
        errors = []

        def work(n):
            try:
                for i in range(15):
                    health.record(netinv.SOURCE_HEALTH, f"s{n}-{i}", True)
                    sync.agent_import(self.mine, {"source_health.json": json.dumps(
                        {f"r{n}-{i}": {"last_try": "2027-01-01T00:00:00"}})}, {})
                    store.write_text(os.path.join(self.mine, "x.txt"), str(n) * 50)
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        ts = [threading.Thread(target=work, args=(n,)) for n in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len([k for k in health.load(netinv.SOURCE_HEALTH) if k[0] in "sr" and "-" in k]), 120)
        self.assertEqual([f for f in os.listdir(self.mine) if ".tmp" in f], [])

    def watch(self, once, polls=1):
        args = argparse.Namespace(no_router=True, interval=0, notify=False, once=once, no_sweep=True,
                                  no_ssdp=True, no_mdns=True, email=False, no_monitor=True, sync="x")
        quiet = mock.Mock(return_value=None)
        naps = iter([None] * (polls - 1))

        def nap(_s):
            try:
                next(naps)
            except StopIteration:
                raise KeyboardInterrupt from None
        names = ("housekeeping", "health_alerts", "heartbeat", "write_reports", "refresh_requests_pass",
                 "forecast_alerts", "battery_reminders")
        with mock.patch.multiple(netinv, **dict.fromkeys(names, quiet)), \
                mock.patch.object(netinv, "TRAFFIC_VIA", ""), mock.patch.object(netinv, "PEOPLE_NOTIFY", False), \
                mock.patch.object(netinv, "SYNC_EVERY", "0s"), \
                mock.patch.object(netinv, "GATEWAY_EVERY", ""), \
                mock.patch.object(netinv, "local_scan", lambda **k: []), \
                mock.patch.object(netinv, "verify_live", lambda rows: [
                    {"mac": A, "ip": "192.0.2.1", "vendor": "", "hostname": "", "source": "scan", "online": True}]), \
                mock.patch("time.sleep", nap), mock.patch("builtins.print"):
            try:
                netinv.cmd_watch(args)
            except KeyboardInterrupt:
                pass
            finally:
                netinv.logs.service(False)

    def test_polls_go_on_while_a_sync_hangs(self):
        tgt = SlowTarget(self.theirs)
        with mock.patch.object(sync, "target", lambda *a: tgt):
            self.watch(once=False, polls=3)
            self.assertEqual(len([m for m in self.lines if m.startswith("poll #")]), 3)
            self.assertTrue(netinv._SYNCING.locked())
            tgt.go.set()
            self.finish()

    def test_once_sees_its_sync_through(self):
        with mock.patch.object(sync, "target", lambda *a: sync.LocalTarget(self.theirs)):
            self.watch(once=True)
        self.assertTrue(any(m.startswith("sync with") for m in self.lines), self.lines)


if __name__ == "__main__":
    unittest.main()
