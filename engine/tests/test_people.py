"""people.py and /api/people: who's home, from the devices they carry."""
import datetime as dt
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import netinv  # noqa: E402
import people  # noqa: E402
from test_battery import _ServerCase  # noqa: E402

T = lambda h, m=0: dt.datetime(2026, 11, 30, h, m)  # noqa: E731


class TestPresence(unittest.TestCase):
    def test_short_gaps_join_and_overlaps_merge(self):
        spans = [(T(8), T(9)), (T(9, 20), T(12)),          # phone asleep 20 min
                 (T(11), T(12, 30)),                        # the watch overlaps
                 (T(14), T(15))]                            # out for lunch: 90 min
        self.assertEqual(people.merge_spans(spans, T(16)),
                         [(T(8), T(12, 30)), (T(14), T(15))])
        self.assertEqual(people.merge_spans([(T(8), T(9)), (T(9, 10), None)], T(16)), [(T(8), None)])

    def test_state(self):
        self.assertEqual(people.state([(T(8), None)], T(16)), (True, T(8)))
        self.assertEqual(people.state([(T(8), T(15, 45))], T(16)), (True, T(8)))  # under 30 min
        self.assertEqual(people.state([(T(8), T(15))], T(16)), (False, T(15)))
        self.assertEqual(people.state([], T(16)), (False, None))

    def test_assign_moves_a_device_and_guesses_presence(self):
        rows = []
        people.assign(rows, "Alex", "Alex's iPhone")
        people.assign(rows, "Alex", "Alex's MacBook Pro")
        people.assign(rows, "Sam", "Alex’s iPhone")        # curly quote: same device, moved
        self.assertEqual([(r["Person"], r["Device"], r["Presence"]) for r in rows],
                         [("Alex", "Alex's MacBook Pro", "no"), ("Sam", "Alex’s iPhone", "yes")])
        with self.assertRaises(ValueError):
            people.assign(rows, "<script>", "x")
        self.assertTrue(people.unassign(rows, "Alex's MacBook Pro"))
        self.assertEqual(people.persons(rows), ["Sam"])


class TestApiPeople(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        j = lambda n: os.path.join(self.tmp.name, n)  # noqa: E731
        with open(j("people.csv"), "w") as f:
            f.write("Person;Device;Presence\nAlex;Alex's iPhone;yes\nAlex;Alex's Mac;no\n"
                    "Sam;Sam's Phone;yes\n")
        with open(j("events.csv"), "w") as f:
            f.write("Timestamp;Event;MAC;IP;Vendor;Hostname;Band;Device;Source\n"
                    "2026-11-30T07:00:00;back;6A:00:00:00:00:01;;;;;;scan\n"     # Alex's phone
                    "2026-11-30T08:05:00;leave;6A:00:00:00:00:01;;;;;;scan\n"
                    "2026-11-30T17:40:00;back;6A:00:00:00:00:01;;;;;;scan\n"
                    "2026-11-30T09:00:00;leave;6A:00:00:00:00:02;;;;;;scan\n")   # Sam's
        for k, v in (("PEOPLE_CSV", "people.csv"), ("EVENTS_LOG", "events.csv")):
            p = mock.patch.object(netinv, k, j(v))
            p.start()
            self.addCleanup(p.stop)

        def row(mac, dev, status, notes=""):
            r = {k: "" for k in netinv.FIELDS}
            r.update(MAC=mac, Device=dev, Status=status, LastSeen="2026-11-30", Notes=notes)
            return r
        self.master = {r["MAC"]: r for r in (
            row("6A:00:00:00:00:01", "Alex's iPhone", "online"),
            row("AA:00:00:00:00:09", "Alex's Mac", "online"),
            row("6A:00:00:00:00:02", "Sam's Phone", "offline"),
            # an unconfirmed carried name doesn't put Sam at home
            row("6A:00:00:00:00:03", "Sam's Phone", "online",
                notes=f"{netinv.CARRIED_NOTE} 6A:00:00:00:00:02 (same network name); confirm"))}

    def test_who_is_home_and_since_when(self):
        p = {x["person"]: x for x in netinv.api_people(self.master, now=T(18))}
        self.assertTrue(p["Alex"]["home"])
        self.assertEqual(p["Alex"]["since"], "2026-11-30T17:40:00")
        self.assertEqual(p["Alex"]["spans"][-1], ["2026-11-30T17:40:00", None])
        self.assertFalse(p["Sam"]["home"])
        self.assertEqual(p["Sam"]["since"], "2026-11-30T09:00:00")
        self.assertEqual(p["Sam"]["devices"][0]["macs"], ["6A:00:00:00:00:02"])
        mac = {d["device"]: d["presence"] for d in p["Alex"]["devices"]}
        self.assertEqual(mac, {"Alex's iPhone": True, "Alex's Mac": False})

    def test_changes_between_polls(self):
        before = netinv.api_people(self.master, now=T(18))
        self.master["6A:00:00:00:00:02"]["Status"] = "online"
        with open(netinv.EVENTS_LOG, "a") as f:
            f.write("2026-11-30T18:30:00;back;6A:00:00:00:00:02;;;;;;scan\n")
        after = netinv.api_people(self.master, now=T(18, 31))
        self.assertEqual(netinv.people_changes(before, after),
                         [("Sam", "arrived", "2026-11-30T18:30:00")])


class TestPeopleEndpoint(_ServerCase):
    def setUp(self):
        self.tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp2.cleanup)
        r = {k: "" for k in netinv.FIELDS}
        r.update(MAC="6A:00:00:00:00:01", Device="Alex's iPhone", Status="online")
        for name, val in (("PEOPLE_CSV", os.path.join(self.tmp2.name, "people.csv")),
                          ("load_master", lambda: {r["MAC"]: dict(r)})):
            p = mock.patch.object(netinv, name, val)
            p.start()
            self.addCleanup(p.stop)
        self.start()

    def test_assign_validates_and_saves(self):
        self.assertEqual(self.post("/api/person", {"action": "assign", "person": "Alex",
                                                   "device": "Nobody's Phone"})[0], 404)
        self.assertEqual(self.post("/api/person", {"action": "assign", "person": "a;b",
                                                   "device": "Alex's iPhone"})[0], 400)
        self.assertEqual(self.post("/api/person", {"action": "assign", "person": "Alex",
                                                   "device": "Alex's iPhone"})[0], 200)
        self.assertEqual(people.load(netinv.PEOPLE_CSV),
                         [{"Person": "Alex", "Device": "Alex's iPhone", "Presence": "yes"}])
        self.assertEqual(self.post("/api/person", {"action": "presence", "device": "Alex's iPhone",
                                                   "on": False})[0], 200)
        self.assertEqual(people.load(netinv.PEOPLE_CSV)[0]["Presence"], "no")

    def test_renaming_a_device_keeps_its_owner(self):
        self.post("/api/person", {"action": "assign", "person": "Sam", "device": "Alex's iPhone"})
        with mock.patch.object(netinv, "save_master"), mock.patch.object(netinv, "write_reports"):
            self.assertEqual(self.post("/api/name", {"mac": "6A:00:00:00:00:01",
                                                     "name": "Sam's iPhone"})[0], 200)
        self.assertEqual(people.load(netinv.PEOPLE_CSV)[0]["Device"], "Sam's iPhone")


class TestPeoplePage(unittest.TestCase):
    def test_scripts_parse_and_share_the_dialog(self):
        for writable in (True, False):
            html = netinv.render_page(netinv._PEOPLE_PAGE, "people", writable=writable)
            self.assertEqual(html.count("async function showHistory("), 1)
            self.assertNotRegex(html, r"__[A-Z]+__")          # every placeholder filled
            for js in re.findall(r"<script>(.*?)</script>", html, re.S):
                with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
                    f.write(js)
                try:
                    r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
                except FileNotFoundError:
                    self.skipTest("node not installed")
                finally:
                    os.unlink(f.name)
                self.assertEqual(r.returncode, 0, r.stderr[:300])
        self.assertIn('href="people"', netinv.render_page(netinv._DASHBOARD, "devices"))
        # every page's device dialog can set the owner
        for page in (netinv._DASHBOARD, netinv._ROOMS_PAGE, netinv._PEOPLE_PAGE):
            html = netinv.render_page(page, "x", writable=True)
            self.assertIn("async function ownerPicker(", html)
            self.assertIn("async function deviceEditor(", html)     # room / type / app / name
            self.assertRegex(html, r"showHistory\(\{title:[^}]*board:")
            self.assertIn("const onDeviceChange=", html)            # the page refreshes after
            self.assertRegex(html, r"showHistory\(\{title:[^}]*device:")


if __name__ == "__main__":
    unittest.main()
