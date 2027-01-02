"""What keeps the pages quick: events.csv read once and then only its new
end, the Keychain asked once, and answers packed or skipped when unchanged."""
import csv
import datetime as dt
import gzip
import json
import os
import sys
import tempfile
import time
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import connectors  # noqa: E402
import netinv  # noqa: E402
import store  # noqa: E402
from test_battery import _ServerCase  # noqa: E402

COLS = ["Timestamp", "Event", "MAC", "IP", "Vendor", "Hostname", "Band", "Device", "Source"]
A, B = "00:00:5E:00:53:01", "00:00:5E:00:53:02"


def row(mac, ago_h, event="leave"):
    ts = (dt.datetime.now() - dt.timedelta(hours=ago_h)).isoformat(timespec="seconds")
    return dict(dict.fromkeys(COLS, ""), Timestamp=ts, Event=event, MAC=mac)


class TestEventIndex(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = os.path.join(d.name, "events.csv")
        p = mock.patch.object(netinv, "EVENTS_LOG", self.path)
        p.start()
        self.addCleanup(p.stop)

    def write(self, rows):
        store.write_rows(self.path, COLS, rows)

    def append(self, *rows, end="\r\n"):
        with open(self.path, "a", newline="") as f:
            for r in rows:
                f.write(";".join(r[c] for c in COLS) + end)

    def check(self, rows):
        """The index says what reading the file from scratch says."""
        for mac in (A, B):
            mine = sorted((r for r in rows if r["MAC"] == mac), key=lambda r: r["Timestamp"])
            self.assertEqual(netinv.events_by_mac([mac.lower()]), {mac: mine})
            self.assertEqual(netinv.last_event_times().get(mac, ""),
                             mine[-1]["Timestamp"] if mine else "")
            week = (dt.datetime.now() - dt.timedelta(days=7)).isoformat()
            self.assertEqual(netinv.drops_7d().get(mac, 0),
                             sum(r["Event"] == "leave" and r["Timestamp"] >= week for r in mine))

    def parsed(self):
        """How many bytes the next calls parse."""
        real, seen = csv.reader, []

        def reader(f, **k):
            seen.append(len(f.getvalue()))
            return real(f, **k)
        return mock.patch.object(netinv.csv, "reader", reader), seen

    def test_only_what_was_added_is_read(self):
        rows = [row(A, 300), row(A, 50), row(B, 40, "back"), row(A, 30)] + \
               [row(B, 20 - i / 100) for i in range(300)]
        self.write(rows)
        self.check(rows)
        more = [row(A, 1), row(B, 2)]                 # one out of time order
        self.append(*more)
        p, seen = self.parsed()
        with p:
            self.check(rows + more)
            self.check(rows + more)
        self.assertEqual(len(seen), 1)
        self.assertLess(seen[0], 200)

    def test_a_half_written_line_waits(self):
        rows = [row(A, 5)]
        self.write(rows)
        self.check(rows)
        late = row(B, 1)
        self.append(late, end="")
        self.check(rows)
        with open(self.path, "a", newline="") as f:
            f.write("\r\n")
        self.check(rows + [late])

    def test_a_replaced_or_pruned_file_is_read_again(self):
        rows = [row(A, 400 - i) for i in range(40)]
        self.write(rows)
        self.check(rows)
        for now in (rows[10:], rows[10:] + [row(B, 3)], [row(B, i) for i in range(90, 0, -1)], []):
            self.write(now)
            self.check(now)
        os.unlink(self.path)
        self.check([])

    def test_answers_are_copies(self):
        self.write([row(A, 5)])
        netinv.events_by_mac([A])[A][0]["Event"] = "changed"
        self.assertEqual(netinv.events_by_mac([A])[A][0]["Event"], "leave")

    def test_prune_reads_it_all_only_when_needed(self):
        old, new = row(A, 24 * 900), row(A, 5)
        today = dt.date.today().isoformat()
        with mock.patch.object(netinv, "_COMPACTED", [today]), \
                mock.patch.object(netinv, "EVENTS_RETENTION_DAYS", 365):
            self.write([new])
            with mock.patch.object(netinv.csv, "reader", side_effect=AssertionError("read it all")):
                netinv.prune_events()
            self.write([old, new])
            netinv.prune_events()
        self.check([new])


class TestKeychainAskedOnce(unittest.TestCase):
    def setUp(self):
        self.asked = []
        for p in (mock.patch.object(connectors, "_keychain", lambda: True),
                  mock.patch.object(netinv, "_STORED", {}),
                  mock.patch.object(netinv.os, "stat", lambda p: types.SimpleNamespace(
                      st_mtime_ns=self.mtime, st_size=1))):
            p.start()
            self.addCleanup(p.stop)
        self.mtime = 1

    def ask(self, field="user", answer=True):
        def fn(src, f):
            self.asked.append(f)
            return answer
        return netinv._remembered("stored", "x", field, fn)

    def test_until_something_changes(self):
        for _ in range(3):
            self.assertTrue(self.ask())
        self.assertEqual(len(self.asked), 1)
        self.mtime = 2                                # another program changed the Keychain
        self.ask()
        with mock.patch.object(connectors.subprocess, "run",
                               return_value=types.SimpleNamespace(returncode=0)):
            connectors.kc_set("x", "user", "v")       # this one did
        self.ask()
        self.assertEqual(len(self.asked), 3)

    def test_a_no_is_asked_again_sooner(self):
        t = time.monotonic()
        for after, yes, no in ((0, 1, 1), (61, 1, 2), (601, 2, 3)):
            with mock.patch.object(netinv.time, "monotonic", lambda a=after: t + a):
                self.ask("has", True)
                self.ask("hasnt", False)
            self.assertEqual((self.asked.count("has"), self.asked.count("hasnt")), (yes, no))


class TestPackedAnswers(_ServerCase):
    def fetch(self, path, **headers):
        req = urllib.request.Request(self.base + path, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def test_gzip_only_when_asked_for(self):
        self.start()
        for path in ("/", "/tree", "/api/board"):
            code, h, plain = self.fetch(path)
            self.assertEqual((code, h["Content-Encoding"]), (200, None))
            code, h, packed = self.fetch(path, **{"Accept-Encoding": "gzip, deflate"})
            if len(plain) > 1400:
                self.assertEqual(h["Content-Encoding"], "gzip")
                self.assertLess(len(packed), len(plain) / 2)
                self.assertEqual(gzip.decompress(packed), plain)
            self.assertEqual(int(h["Content-Length"]), len(packed))

    def test_unchanged_costs_no_body(self):
        self.start()
        _, h, body = self.fetch("/api/batteries")
        code, h2, empty = self.fetch("/api/batteries", **{"If-None-Match": h["ETag"]})
        self.assertEqual((code, empty, h2["ETag"]), (304, b"", h["ETag"]))
        self.assertEqual(h["Cache-Control"], "private, no-cache")
        self.post("/api/battery-log", {"device": "Lock", "battery": "4x AA"})
        code, _, new = self.fetch("/api/batteries", **{"If-None-Match": h["ETag"]})
        self.assertEqual(code, 200)
        self.assertNotEqual(json.loads(new), json.loads(body))

    def test_pages_rest_while_hidden(self):
        self.start()
        for path in ("/", "/rooms", "/tree", "/people", "/batteries", "/status", "/sources", "/traffic"):
            html = self.get(path)
            self.assertIn("function poll(f,ms)", html, path)
            self.assertIn("poll(load,", html, path)
            self.assertEqual(html.count("setInterval("), 1, path)    # poll's own


if __name__ == "__main__":
    unittest.main()
