"""/api/events answers with the newest events only, and the Mac's log files
trim themselves."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import netinv  # noqa: E402
from test_battery import _ServerCase  # noqa: E402

HEAD = "Timestamp;Event;MAC;IP;Vendor;Hostname;Band;Device;Source\n"


class _Events:
    def events(self, n, pad="", end="\n"):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = os.path.join(d.name, "events.csv")
        with open(p, "w", newline="", encoding="utf-8") as f:
            f.write(HEAD.replace("\n", end))
            for i in range(n):
                f.write(f"2026-12-01T00:00:00;back;;;;h{i};;Caf\u00e9 {i}{pad};scan{end}")
        m = mock.patch.object(netinv, "EVENTS_LOG", p)
        m.start()
        self.addCleanup(m.stop)
        return p


class TestRecentEvents(_Events, unittest.TestCase):
    def test_same_rows_as_the_whole_history_ends_with(self):
        for n, pad, end in ((0, "", "\n"), (3, "", "\n"), (50, "", "\r\n"), (50, "x" * 900, "\n")):
            self.events(n, pad, end)
            every = netinv.device_history("")
            self.assertEqual(len(every), n)
            for limit in (1, 7, 50, 500):
                self.assertEqual(netinv.recent_events(limit), every[-limit:], (n, len(pad), limit))
            self.assertEqual(netinv.recent_events(0), every)

    def test_no_history_yet(self):
        with mock.patch.object(netinv, "EVENTS_LOG", "/nonexistent/events.csv"):
            self.assertEqual(netinv.recent_events(), [])


class TestEventsEndpoint(_Events, _ServerCase):
    def test_limit(self):
        self.events(netinv.EVENTS_SHOWN + 30)
        self.start()
        count = lambda q: len(json.loads(self.get("/api/events" + q)))  # noqa: E731
        self.assertEqual(count(""), netinv.EVENTS_SHOWN)
        self.assertEqual(count("?limit=5"), 5)
        self.assertEqual(count("?limit=0"), netinv.EVENTS_SHOWN + 30)
        for bad in ("?limit=", "?limit=-3", "?limit=x", "?other=1"):
            self.assertEqual(count(bad), netinv.EVENTS_SHOWN, bad)


class TestTrimLog(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = os.path.join(d.name, "watch.log")
        for k, v in (("LOG_MAX", 1000), ("LOG_KEEP", 500)):
            p = mock.patch.object(netinv, k, v)
            p.start()
            self.addCleanup(p.stop)

    def open(self, flags, lines):
        with open(self.path, "w") as f:
            f.writelines(f"line {i:04d}\n" for i in range(lines))
        fd = os.open(self.path, flags)
        self.addCleanup(os.close, fd)
        return fd

    def read(self):
        with open(self.path) as f:
            return f.read().splitlines()

    def test_keeps_the_newest_whole_lines_and_goes_on_appending(self):
        fd = self.open(os.O_RDWR | os.O_APPEND, 200)
        self.assertTrue(netinv.trim_log(fd))
        got = self.read()
        self.assertEqual(got, [f"line {i:04d}" for i in range(200 - len(got), 200)])
        self.assertTrue(40 <= len(got) <= 50, len(got))
        os.write(fd, b"next\n")
        self.assertEqual(self.read()[-2:], ["line 0199", "next"])
        self.assertFalse(netinv.trim_log(fd))        # small again

    def test_leaves_other_outputs_alone(self):
        for flags in (os.O_WRONLY | os.O_APPEND, os.O_RDWR):     # `>> file`, `> file`
            self.assertFalse(netinv.trim_log(self.open(flags, 200)))
            self.assertEqual(len(self.read()), 200)
        self.assertFalse(netinv.trim_log(self.open(os.O_RDWR | os.O_APPEND, 50)))
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        self.assertFalse(netinv.trim_log(w))

    def test_log_trims_what_it_writes_to(self):
        fd = self.open(os.O_RDWR | os.O_APPEND, 200)
        with os.fdopen(os.dup(fd), "a") as out, mock.patch.object(sys, "stdout", out):
            netinv.log("poll done")
        self.assertLess(len(self.read()), 60)
        self.assertIn("poll done", self.read()[-1])


if __name__ == "__main__":
    unittest.main()
