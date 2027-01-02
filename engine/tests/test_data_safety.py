"""Edits and logins that must survive: a rename carries the device's room, a
file saved by a spreadsheet still reads, a damaged credential store is not
saved over, a stalled cloud call ends, and a failed report loses no events."""
import datetime as dt
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import connectors  # noqa: E402
import home  # noqa: E402
import netinv  # noqa: E402
import store  # noqa: E402
import sync  # noqa: E402
from test_battery import _ServerCase  # noqa: E402

A, B, C = "00:00:5E:00:53:20", "00:00:5E:00:53:21", "00:00:5E:00:53:22"


def inventory(*rows):
    return [{"MAC": m, "Device": d, "IP": ip, "Status": "online", "Vendor": "Acme"}
            for m, d, ip in rows]


class TestRenameKeepsRoom(_ServerCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        for k in ("MASTER", "HOME_CSV", "APP_ROOMS_CSV", "ROOMS_CSV", "PEOPLE_CSV", "EVENTS_LOG",
                  "REPORT_BY_DEVICE", "REPORT_MD", "REPORT_XLSX"):
            p = mock.patch.object(netinv, k, os.path.join(d.name, k.lower()))
            p.start()
            self.addCleanup(p.stop)
        store.write_rows(netinv.MASTER, netinv.FIELDS, inventory(
            (A, "Old Lamp", "10.0.0.20"), (B, "Hub", "10.0.0.21"), (C, "", "10.0.0.22")))
        store.write_rows(netinv.ROOMS_CSV, home.ROOM_FIELDS, [{"Room": "Den", "Floor": "1"}])
        self.home([{"Device": "Old Lamp", "Name": "Reading Lamp", "Room": "Den", "Type": "light"},
                   {"Device": "Hub", "Name": "Hub", "Room": "Den", "Type": "hub"},
                   {"Device": "", "Name": "Bulb", "Room": "Den", "Type": "light", "Via": "Hub"}])
        store.write_rows(netinv.APP_ROOMS_CSV, home.APP_ROOM_FIELDS,
                         [{"App": "tuya", "Device": "Old Lamp", "Room": "Den", "Id": "x1"}])
        self.start()

    def home(self, rows=None):
        if rows is not None:
            store.write_rows(netinv.HOME_CSV, home.HOME_FIELDS, rows)
        return {h["Device"] or "name:" + h["Name"]: h for h in home.load_home(netinv.HOME_CSV)}

    def name(self, macs, name):
        code, j = self.post("/api/name", {"macs": macs, "name": name})
        self.assertEqual(code, 200, j)

    def test_rename_takes_everything_along(self):
        self.name([A], "New Lamp")
        h = self.home()
        self.assertNotIn("Old Lamp", h)
        self.assertEqual((h["New Lamp"]["Name"], h["New Lamp"]["Room"], h["New Lamp"]["Type"]),
                         ("New Lamp", "Den", "light"))
        self.assertEqual(home.load_app_rooms(netinv.APP_ROOMS_CSV)[0]["Device"], "New Lamp")
        cards = [d for d in json.loads(self.get("/api/board"))["devices"] if "Lamp" in d["name"]]
        self.assertEqual([(d["name"], d["room"], d["macs"]) for d in cards],
                         [("New Lamp", "Den", [A])])

    def test_renaming_a_hub_keeps_its_devices(self):
        self.name([B], "Main Hub")
        self.assertEqual(self.home()["name:Bulb"]["Via"], "Main Hub")

    def test_linking_keeps_the_row_of_the_name_chosen(self):
        rows = [{"Device": "Old Lamp", "Name": "Reading Lamp", "Room": "Den", "Type": "light"},
                {"Device": "Hub", "Name": "House Hub", "Room": "TODO", "Type": "hub",
                 "Via": "Old Lamp", "Protocol": "zigbee"}]
        self.home(rows)
        self.name([A, B], "Hub")
        h = self.home()
        self.assertEqual(list(h), ["Hub"])
        self.assertEqual([h["Hub"][k] for k in ("Name", "Room", "Type", "Via", "Protocol")],
                         ["House Hub", "Den", "hub", "", ""])       # a gap filled, no self link

    def test_a_split_or_cleared_name_moves_nothing(self):
        before = self.home()
        self.name([C], "Old Lamp")           # two MACs, one device
        self.name([C], "Other")              # split off again: the lamp keeps its room
        self.name([C], "")
        self.assertEqual(self.home(), before)

    def test_a_name_in_use_by_another_row_is_not_doubled(self):
        self.name([A], "Bulb")
        h = self.home()
        self.assertEqual((h["Bulb"]["Name"], h["Bulb"]["Room"]), ("Reading Lamp", "Den"))

    def test_command_line(self):
        with mock.patch("builtins.print"):
            netinv.cmd_name(types.SimpleNamespace(macs=[A.lower()], device="New Lamp"))
        self.assertEqual(self.home()["New Lamp"]["Room"], "Den")


class TestSpreadsheetFiles(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = os.path.join(d.name, "devices.csv")
        p = mock.patch.object(netinv, "MASTER", self.path)
        p.start()
        self.addCleanup(p.stop)
        self.text = store.rows_text(netinv.FIELDS, inventory((A, "Lamp", "10.0.0.20")))

    def write(self, text):
        with open(self.path, "w", encoding="utf-8", newline="") as f:
            f.write(text)

    def test_bom_and_other_separators(self):
        for text in ("\ufeff" + self.text, "\ufeff" + self.text.replace(";", ","),
                     self.text.replace(";", "\t")):
            self.write(text)
            m = netinv.load_master()
            self.assertEqual((m[A]["Device"], m[A]["IP"]), ("Lamp", "10.0.0.20"))
            netinv.save_master(m)
            with open(self.path, encoding="utf-8", newline="") as f:
                self.assertEqual(f.read(), store.rows_text(netinv.FIELDS, m.values()))

    def test_a_file_without_its_columns_is_refused(self):
        for head in ("Column1;Column2", "Device;IP", "MAC;IP"):
            self.write(head + "\na;b\n")
            with self.assertRaisesRegex(ValueError, "left as it is"):
                netinv.load_master()
        self.write("Column1;Column2\na;b\n")
        with self.assertRaises(ValueError):
            store.read_rows(self.path, home.HOME_FIELDS)

    def test_sync_keeps_names(self):
        bom = "\ufeff" + self.text
        for mine, theirs in ((bom, self.text), (self.text, bom)):
            for out in sync.merge_file("devices.csv", self.text, mine, theirs)[:2]:
                self.assertEqual([r["Device"] for r in sync.parse(out)[1]], ["Lamp"])

    def test_sync_leaves_a_broken_file_alone(self):
        for broken in ("Column1;Column2\na;b\n", "MAC;IP\n" + A + ";1\n"):
            self.assertEqual(sync.merge_file("devices.csv", self.text, broken, self.text),
                             (broken, self.text, self.text))


class TestCredentialStore(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = os.path.join(d.name, "c", "credentials.json")
        for p in (mock.patch.object(connectors, "_cred_file", lambda: self.path),
                  mock.patch.object(connectors, "_keychain", lambda: False),
                  mock.patch.object(connectors, "_cred_warned", [None])):
            p.start()
            self.addCleanup(p.stop)

    def test_damaged_store_is_never_saved_over(self):
        connectors.kc_set("tuya", "region", "us")
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        for bad in ('{"tuya": {"region": "u', "", "[]", '{"tuya": "x"}'):
            with open(self.path, "w") as f:
                f.write(bad)
            with mock.patch("builtins.print") as out:
                self.assertIsNone(connectors.kc_get("tuya", "region"))
                connectors.kc_get("tuya", "region")
            self.assertLessEqual(out.call_count, 1)
            for change in (lambda: connectors.kc_set("ha", "url", "http://x"),
                           lambda: connectors.kc_delete("tuya", "region")):
                with self.assertRaisesRegex(ValueError, "not saving over it"):
                    change()
            with open(self.path) as f:
                self.assertEqual(f.read(), bad)

    def test_round_trip(self):
        connectors.kc_set("tuya", "region", "us")
        connectors.kc_set("ha", "url", "http://x")
        connectors.kc_delete("ha", "url")
        self.assertEqual(connectors.kc_get("tuya", "region"), "us")
        self.assertIsNone(connectors.kc_get("ha", "url"))


class TestTuyaTimeout(unittest.TestCase):
    def test_every_request_has_a_time_limit(self):
        calls = []
        real = types.SimpleNamespace(
            get=lambda url, **k: calls.append(("get", k)),
            request=lambda action, url, **k: calls.append((action, k)), Request="kept")
        mod = types.ModuleType("tinytuya.Cloud")
        mod.requests = real

        class Cloud:                     # as tinytuya's: calls its module's requests
            def __init__(self, **k):
                mod.requests.get("u", headers={})
                mod.requests.request("PUT", "u", data="")
        pkg = types.ModuleType("tinytuya")
        pkg.Cloud = Cloud
        c = {"region": "us", "access_id": "a", "access_secret": "b"}
        with mock.patch.dict(sys.modules, {"tinytuya": pkg, "tinytuya.Cloud": mod}):
            connectors._tuya_cloud(c)
            connectors._tuya_cloud(c)    # wrapped once, not twice
        self.assertEqual([k["timeout"] for _, k in calls], [(10, 30)] * 4)
        self.assertEqual(mod.requests.Request, "kept")
        self.assertIs(mod.requests._real, real)


class TestReportsAndDates(unittest.TestCase):
    def test_a_report_that_fails_is_a_warning(self):
        with mock.patch.object(netinv, "_write_reports", side_effect=OSError("disk full")), \
                mock.patch.object(netinv, "warn") as warn:
            netinv.write_reports({})
        self.assertIn("disk full", warn.call_args[0][0])

    def test_new_today_follows_the_calendar(self):
        rule = next(r[3] for r in netinv.ALERT_RULES if r[0] == "new-today")

        class Tomorrow(dt.date):
            @classmethod
            def today(cls):
                return cls(2031, 5, 2)
        with mock.patch.object(netinv.dt, "date", Tomorrow):
            self.assertTrue(rule({"FirstSeen": "2031-05-02T08:00:00"}))
            self.assertFalse(rule({"FirstSeen": dt.datetime.now().isoformat()}))


if __name__ == "__main__":
    unittest.main()
