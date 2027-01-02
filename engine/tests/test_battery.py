"""Unit tests for battery tracking (battery.py), its API, and who may edit
(this machine, or an Entra editor vouched for by a trusted proxy). Synthetic
data only; the server binds to 127.0.0.1."""
import argparse
import datetime as dt
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import battery  # noqa: E402
import connectors  # noqa: E402
import netinv  # noqa: E402

TODAY = dt.date.today().isoformat()


class TestEntries(unittest.TestCase):
    def test_add_defaults_and_validation(self):
        rows = []
        e = battery.add_entry(rows, "  Front   Lock ", battery="2x  AA", notes="line1\nline2")
        self.assertEqual((e["Device"], e["Event"], e["Date"], e["Battery"], e["Notes"], e["Source"]),
                         ("Front Lock", "replaced", TODAY, "2x AA", "line1 line2", "manual"))
        self.assertEqual(len(e["Id"]), 12)
        for bad in ({"device": ""}, {"device": "x", "event": "exploded"},
                    {"device": "x", "date": "2026-13-40"}, {"device": "x", "level": "140"},
                    {"device": "x", "date": "2999-01-01"}):
            with self.assertRaises(ValueError, msg=bad):
                battery.add_entry([], bad.get("device"), bad.get("event", "replaced"),
                                  bad.get("date", ""), level=bad.get("level", ""))

    def test_edit_delete_tombstone(self):
        rows = []
        e = battery.add_entry(rows, "Lock", date="2026-01-02")
        self.assertIsNotNone(battery.edit_entry(rows, e["Id"], {"Notes": "fresh", "Source": "x"}))
        self.assertEqual((rows[0]["Notes"], rows[0]["Source"]), ("fresh", "manual"))
        self.assertTrue(battery.delete_entry(rows, e["Id"]))
        self.assertEqual(rows[0]["Deleted"], "yes")                # kept, so it syncs
        self.assertFalse(battery.delete_entry(rows, e["Id"]))
        self.assertIsNone(battery.edit_entry(rows, e["Id"], {"Notes": "x"}))

    def test_round_trip_hides_deleted(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "battery_log.csv")
            rows = []
            battery.add_entry(rows, "A", date="2026-01-01")
            gone = battery.add_entry(rows, "B", date="2026-01-02")
            battery.delete_entry(rows, gone["Id"])
            battery.save_log(p, rows)
            self.assertEqual([r["Device"] for r in battery.load_log(p)], ["A"])
            self.assertEqual(len(battery.load_log(p, include_deleted=True)), 2)


class TestLevels(unittest.TestCase):
    def test_history_on_change_and_auto_replaced(self):
        log, hist = [], []
        before = {"Lock": {"pct": 10, "provider": "tuya"}, "Cam": {"pct": 100}}
        after = {"Lock": {"pct": 100, "label": "high", "provider": "tuya"},
                 "Cam": {"pct": 100}, "New": {"pct": 80, "provider": "ha"}, "None": None}
        hist.append({"Time": "2026-02-01T00:00:00", "Device": "Cam", "Provider": "", "Level": "100",
                     "Pct": "100"})
        nh, nl = battery.record_levels(log, hist, before, after, now="2026-03-01T10:00:00")
        self.assertEqual(sorted(h["Device"] for h in nh), ["Lock", "New"])  # Cam unchanged
        self.assertEqual(len(nl), 1)
        self.assertEqual((nl[0]["Device"], nl[0]["Event"], nl[0]["Source"], nl[0]["Date"]),
                         ("Lock", "replaced", "auto", "2026-03-01"))
        self.assertIn("10% to 100%", nl[0]["Notes"])

    def test_first_reading_is_a_baseline_then_only_changes(self):
        hist = []
        battery.record_levels([], hist, {"Cam": {"pct": 100}}, {"Cam": {"pct": 100}})
        self.assertEqual([h["Pct"] for h in hist], ["100"])          # baseline
        battery.record_levels([], hist, {"Cam": {"pct": 100}}, {"Cam": {"pct": 100}})
        self.assertEqual(len(hist), 1)                               # unchanged: nothing

    def test_small_rise_or_high_start_is_not_a_replacement(self):
        log = []
        battery.record_levels(log, [], {"A": {"pct": 30}, "B": {"pct": 60}},
                              {"A": {"pct": 60}, "B": {"pct": 100}})
        self.assertEqual(log, [])

    def replay(self, readings, provider="tuya", labels=None):
        """Feed (time, pct) readings one monitor pass at a time."""
        labels = labels or {10: "low", 50: "middle", 100: "high"}
        log, hist, before = [], [], {}
        for t, pct in readings:
            after = {"S": {"pct": pct, "label": labels.get(pct, str(pct)), "provider": provider}}
            battery.record_levels(log, hist, before, after, now=t)
            before = after
        return log

    def test_word_label_wobble_is_not_a_replacement(self):
        # Casita Sensor, Dec 2026: Tuya flipping low <-> middle for weeks
        casita = [("2026-11-11T23:27:40", 50), ("2026-12-01T12:44:31", 10),
                  ("2026-12-02T12:25:57", 50), ("2026-12-05T18:47:57", 10),
                  ("2026-12-05T19:50:47", 50), ("2026-12-20T03:55:18", 10),
                  ("2026-12-20T06:00:56", 50)]
        self.assertEqual(self.replay(casita), [])
        # ... and middle <-> high
        self.assertEqual(self.replay([("2026-11-11T00:00:00", 50), ("2026-11-12T00:00:00", 100),
                                      ("2026-11-13T00:00:00", 50)]), [])

    def test_low_to_high_is_still_a_replacement(self):
        log = self.replay([("2026-10-01T00:00:00", 100), ("2026-11-20T00:00:00", 50),
                           ("2026-12-10T00:00:00", 10), ("2026-12-12T00:00:00", 100)])
        self.assertEqual([(e["Date"], e["Level"]) for e in log], [("2026-12-12", "100")])

    def test_numeric_bounce_back_is_not_a_replacement(self):
        # a real change, then the reading dips and recovers within two weeks
        log = self.replay([("2026-01-01T00:00:00", 15), ("2026-01-02T00:00:00", 95),
                           ("2026-01-05T00:00:00", 20), ("2026-01-06T00:00:00", 90)],
                          provider="ha")
        self.assertEqual([e["Date"] for e in log], ["2026-01-02"])


class TestSummary(unittest.TestCase):
    def test_summary_intervals_and_order(self):
        log = []
        battery.add_entry(log, "Lock", date="2026-01-01", battery="4x AA")
        battery.add_entry(log, "Lock", date="2026-04-01")
        battery.add_entry(log, "Lock", event="checked", date="2026-05-01")
        hist = [{"Time": "2026-05-01T00:00:00", "Device": "Lock", "Provider": "tuya",
                 "Level": "50", "Pct": "50"}]
        out = battery.summarize(["Cam", "Lock"], log, hist,
                                {"Lock": {"pct": 50, "provider": "tuya"}, "Cam": {"pct": 5}},
                                today="2026-05-11")
        self.assertEqual([s["device"] for s in out], ["Cam", "Lock"])   # worst first
        lock = out[1]
        self.assertEqual((lock["battery"], lock["last_changed"], lock["days_since"],
                          lock["avg_days"], lock["next_due"], lock["changes"], lock["entries"]),
                         ("4x AA", "2026-04-01", 40, 90, "2026-06-30", 2, 3))
        self.assertEqual(lock["trend"], [{"t": "2026-05-01T00:00:00", "pct": 50}])
        self.assertIsNone(out[0]["avg_days"])


class TestHandTracked(unittest.TestCase):
    """A device nothing reports on (a keypad, a door sensor): its changes and
    typed-in levels give it a level, a trend, a forecast and its cycles."""
    def keypad(self):
        log = []
        battery.add_entry(log, "Keypad", "charged", "2026-01-01", "Li-ion pack", "100")
        battery.add_entry(log, "Keypad", "checked", "2026-02-01", level="40")
        battery.add_entry(log, "Keypad", "checked", "2026-03-01", level="10")   # same day as ...
        battery.add_entry(log, "Keypad", "charged", "2026-03-01", level="100")  # ... recharging
        battery.add_entry(log, "Keypad", "checked", "2026-03-21", level="60")
        battery.add_entry(log, "Keypad", "checked", "2026-04-10", level="20")
        battery.add_entry(log, "Keypad", "note", "2026-04-11", notes="beeping")
        return log

    def test_typed_in_levels_become_readings(self):
        pts = battery.manual_points(self.keypad())
        self.assertEqual([p["Pct"] for p in pts], ["100", "40", "10", "100", "60", "20"])
        self.assertTrue(all(p["Provider"] == "manual" for p in pts))
        # the check sorts before the change logged the same day
        same_day = sorted((p for p in pts if p["Time"].startswith("2026-03-01")),
                          key=lambda p: p["Time"])
        self.assertEqual([p["Pct"] for p in same_day], ["10", "100"])
        auto = battery.add_entry([], "Lock", level="90", source="auto")
        self.assertEqual(battery.manual_points([auto]), [])   # its reading is in history already

    def test_level_trend_and_cycles_without_any_reporter(self):
        s = battery.summarize([], self.keypad(), [], {}, today="2026-04-20")[0]
        self.assertEqual((s["device"], s["pct"], s["provider"], s["at"]),
                         ("Keypad", 20, "manual", "2026-04-10"))
        self.assertEqual(len(s["trend"]), 6)
        self.assertEqual((s["changes"], s["avg_days"], s["battery"]), (2, 59, "Li-ion pack"))
        old, cur = s["cycles"]
        self.assertEqual((old["from"], old["to"], old["days"], old["ongoing"]),
                         ("2026-01-01", "2026-03-01", 59, False))
        # 100 -> 10 over 59 days (the same-day check counts for the old pack)
        self.assertEqual(old["per_month"], round(90 / 59 * 30, 1))
        self.assertEqual((cur["from"], cur["to"], cur["days"], cur["ongoing"]),
                         ("2026-03-01", "", 50, True))
        self.assertEqual(cur["per_month"], round(80 / 40 * 30, 1))   # wearing: drains faster
        self.assertEqual(cur["battery"], "Li-ion pack")      # the recharge didn't restate it

    def test_change_without_level_clears_the_old_batterys_level(self):
        log = self.keypad()
        battery.add_entry(log, "Keypad", "replaced", "2026-04-12")     # no level given
        s = battery.summarize([], log, [], {}, today="2026-04-20")[0]
        self.assertIsNone(s["pct"])            # not the 20% the old pack was at
        self.assertEqual(len(s["trend"]), 6)   # the old readings still chart
        # a check the same day counts for the old pack (it came first), as in cycles
        battery.add_entry(log, "Keypad", "checked", "2026-04-12", level="15")
        self.assertIsNone(battery.summarize([], log, [], {}, today="2026-04-20")[0]["pct"])
        battery.add_entry(log, "Keypad", "checked", "2026-04-13", level="95")
        s = battery.summarize([], log, [], {}, today="2026-04-20")[0]
        self.assertEqual((s["pct"], s["at"]), (95, "2026-04-13"))
        # a change that states its level is a reading of the new pack
        battery.add_entry(log, "Keypad", "charged", "2026-04-18", level="100")
        s = battery.summarize([], log, [], {}, today="2026-04-20")[0]
        self.assertEqual((s["pct"], s["at"]), (100, "2026-04-18"))

    def test_forecast_reaches_back_further_for_typed_in_levels(self):
        log = []
        battery.add_entry(log, "Sensor", "replaced", "2026-01-01", level="100")
        battery.add_entry(log, "Sensor", "checked", "2026-04-01", level="80")
        battery.add_entry(log, "Sensor", "checked", "2026-07-01", level="60")
        s = battery.summarize([], log, [], {}, today="2026-07-10")[0]
        self.assertIsNotNone(s["forecast"])          # points older than 90 days still count
        self.assertTrue(5 < s["forecast"]["per_month"] < 8, s["forecast"])

    def test_a_live_reading_wins_over_a_typed_in_level(self):
        log = []
        battery.add_entry(log, "Lock", "checked", "2026-01-01", level="30")
        s = battery.summarize(["Lock"], log, [], {"Lock": {"pct": 90, "provider": "tuya"}},
                              today="2026-02-01")[0]
        self.assertEqual((s["pct"], s["provider"]), (90, "tuya"))

    def test_auto_change_owns_its_whole_day(self):
        log, hist = [], []
        battery.add_entry(log, "Cam", "replaced", "2026-01-01", source="auto")
        battery.add_entry(log, "Cam", "replaced", "2026-03-01", source="auto")
        for t, p in (("2026-01-01T08:00:00", 100), ("2026-02-28T08:00:00", 40),
                     ("2026-03-01T08:00:00", 100)):
            hist.append({"Time": t, "Device": "Cam", "Provider": "ha", "Level": str(p),
                         "Pct": str(p)})
        c = battery.summarize(["Cam"], log, hist, {}, today="2026-03-05")[0]["cycles"]
        self.assertEqual(c[0]["per_month"], round(60 / 58 * 30, 1))   # 100 -> 40, not -> 100


class TestForecast(unittest.TestCase):
    TODAY = dt.date(2026, 11, 30)

    def hist(self, *pts, level=None):
        return [{"Time": f"2026-{m:02d}-{d:02d}T12:00:00", "Pct": str(p), "Level": level or str(p)}
                for m, d, p in pts]

    def test_a_steady_fall_gives_a_date(self):
        h = self.hist((10, 1, 90), (10, 31, 80), (11, 30, 70))     # 10 points a month
        f = battery.forecast(h, today=self.TODAY)
        self.assertEqual(f["per_month"], 10.0)
        self.assertEqual(f["at"], 20)
        self.assertTrue(140 <= f["days"] <= 160, f)              # ~5 months to 20%
        self.assertEqual(battery.forecast(h, threshold=60, today=self.TODAY)["days"] <= 31, True)

    def test_no_forecast_without_a_trend_to_trust(self):
        self.assertIsNone(battery.forecast(self.hist((11, 28, 90), (11, 29, 89), (11, 30, 88)),
                                           today=self.TODAY))                         # 2 days only
        self.assertIsNone(battery.forecast(self.hist((10, 1, 80), (11, 1, 81), (11, 30, 80)),
                                           today=self.TODAY))                         # not falling
        self.assertIsNone(battery.forecast(self.hist((10, 1, 100), (11, 1, 100), (11, 30, 30),
                                                     level="ok"), today=self.TODAY))  # Blink words
        self.assertIsNone(battery.forecast(self.hist((10, 1, 40), (11, 1, 25), (11, 30, 10)),
                                           today=self.TODAY))                         # already low

    def test_only_readings_since_the_last_change_count(self):
        h = self.hist((9, 1, 30), (9, 30, 20), (10, 1, 100), (10, 31, 90), (11, 30, 80))
        f = battery.forecast(h, since="2026-10-01", today=self.TODAY)    # new batteries 10-01
        self.assertEqual(f["per_month"], 10.0)
        self.assertIsNone(battery.forecast(self.hist((10, 1, 100), (10, 31, 97), (11, 30, 94)),
                                           today=self.TODAY))     # 3 a month: years away


class TestDetails(unittest.TestCase):
    """battery_details: telling two 'Garage door' / 'Front Door' devices apart."""
    HOME = [
        {"Device": "", "Room": "Garage", "Type": "lock", "Name": "Garage Door Lock",
         "Description": "Smart Life DY QSLOCK id eb0f664qmit1aowt", "Native": "smartlife",
         "Expose": "", "Via": "", "AppNames": "tuya=Garage door"},
        {"Device": "U-Bolt WiFi Smart Lock", "Room": "Garage", "Type": "lock",
         "Name": "Garage Lock", "Description": "Espressif U-Bolt WiFi Smart Lock", "Native": "",
         "Expose": "", "Via": "", "AppNames": ""},
        {"Device": "", "Room": "Entry", "Type": "sensor", "Name": "Front Door Contact",
         "Description": "SmartThings zigbee 'Front Door' eui 000D6F000E49AC0F",
         "Native": "smartthings", "Expose": "", "Via": "", "AppNames": "smartthings=Front Door"},
        {"Device": "Front Door Camera", "Room": "Entry", "Type": "camera",
         "Name": "Front Door Camera", "Description": "Blink catalina 'Front Door'", "Native": "blink",
         "Expose": "", "Via": "", "AppNames": ""},
    ]
    MASTER = {
        "AA:BB:CC:00:00:01": {"Device": "Front Door Camera", "MAC": "AA:BB:CC:00:00:01", "IP": "",
                              "Vendor": "Amazon", "Hostname": "Front Door", "Status": "offline",
                              "AppNames": "blink=Front Door"},
        "AA:BB:CC:00:00:02": {"Device": "U-Bolt WiFi Smart Lock", "MAC": "AA:BB:CC:00:00:02",
                              "IP": "", "Vendor": "Espressif", "Hostname": "U-Bolt-WiFi",
                              "Status": "online", "AppNames": ""},
    }

    def details(self, device, match="", provider=""):
        import home
        mon = {"Device": device, "Enabled": "yes", "OfflineAfter": "", "BatteryBelow": "20",
               "Check": "cloud" if match else "", "Match": match, "Notes": ""}
        level = {"pct": 50, "provider": provider} if provider else None
        return netinv.battery_details(device, mon, level, self.MASTER, self.HOME,
                                      {"Kitchen Sensor": "Kitchen"},
                                      [{"Room": "Kitchen", "Floor": "", "Aliases": ""}],
                                      home.default_apps())

    def test_tuya_lock_found_by_cloud_name(self):
        d = self.details("Garage door", "tuya=Garage door", "tuya")
        self.assertEqual((d["name"], d["room"], d["type"], d["app"], d["model"]),
                         ("Garage Door Lock", "Garage", "lock", "smartlife", "Smart Life DY QSLOCK"))

    def test_ubolt_lock_by_device_name_and_app_guessed(self):
        d = self.details("U-Bolt WiFi Smart Lock")
        self.assertEqual((d["name"], d["type"], d["app"]), ("Garage Lock", "lock", "utec"))
        self.assertEqual(d["app_label"], "U-tec (U-Bolt)")

    def test_ha_front_door_is_the_smartthings_contact_not_the_camera(self):
        # The camera's hostname is also 'Front Door'; the HA reading is the contact.
        d = self.details("Front Door", "ha=Front Door", "ha")
        self.assertEqual((d["name"], d["type"], d["app"]),
                         ("Front Door Contact", "sensor", "smartthings"))
        self.assertNotIn("eui", d["model"])

    def test_unknown_device_falls_back_to_app_room_and_guessed_type(self):
        d = self.details("Kitchen Sensor", "tuya=Kitchen Sensor", "tuya")
        self.assertEqual((d["name"], d["room"], d["app"]), ("Kitchen Sensor", "Kitchen",
                                                            "smartlife"))
        self.assertEqual(d["type"], "sensor")


class TestApiBatteries(unittest.TestCase):
    def test_locks_listed_without_a_reading_and_rows_carry_details(self):
        import home
        import monitor
        with tempfile.TemporaryDirectory() as d:
            paths = {k: os.path.join(d, v) for k, v in {
                "BATTERY_LOG": "battery_log.csv", "BATTERY_HISTORY": "battery_history.csv",
                "MONITORS_CSV": "monitors.csv", "MONITOR_STATE": "monitor_state.json",
                "HOME_CSV": "home.csv", "ROOMS_CSV": "rooms.csv", "APP_ROOMS_CSV": "app_rooms.csv",
                "APPS_CSV": "apps.csv", "MASTER": "devices.csv"}.items()}
            m = lambda dev, **kw: {**{k: "" for k in monitor.FIELDS}, "Device": dev,  # noqa: E731
                                   "Enabled": "yes", **kw}
            monitor.save(paths["MONITORS_CSV"], [m("U-Bolt WiFi Smart Lock", OfflineAfter="2h"),
                                                 m("QNAP NAS", OfflineAfter="30m"),
                                                 m("Garage door", BatteryBelow="20",
                                                   Match="tuya=Garage door")])
            home.write_csv(paths["HOME_CSV"], home.HOME_FIELDS, TestDetails.HOME)
            with mock.patch.multiple(netinv, **paths):
                out = netinv.api_batteries()["devices"]
        got = {s["device"]: s for s in out}
        self.assertEqual(set(got), {"U-Bolt WiFi Smart Lock", "Garage door"})  # not the NAS
        self.assertIsNone(got["U-Bolt WiFi Smart Lock"]["pct"])
        for s in out:
            for k in ("name", "room", "type", "app", "app_label", "model"):
                self.assertIn(k, s)
        self.assertEqual(got["Garage door"]["name"], "Garage Door Lock")

    def test_no_battery_note_keeps_a_wired_device_off(self):
        """A Blink Mini runs on USB; HA still says its battery is 'low'."""
        import monitor
        with tempfile.TemporaryDirectory() as d:
            paths = {k: os.path.join(d, v) for k, v in {
                "BATTERY_LOG": "battery_log.csv", "BATTERY_HISTORY": "battery_history.csv",
                "MONITORS_CSV": "monitors.csv", "MONITOR_STATE": "monitor_state.json",
                "HOME_CSV": "home.csv", "ROOMS_CSV": "rooms.csv", "APP_ROOMS_CSV": "app_rooms.csv",
                "APPS_CSV": "apps.csv", "MASTER": "devices.csv"}.items()}
            m = lambda dev, **kw: {**{k: "" for k in monitor.FIELDS}, "Device": dev,  # noqa: E731
                                   "Enabled": "yes", "OfflineAfter": "2h", **kw}
            monitor.save(paths["MONITORS_CSV"], [m("Mini Cam", Notes="wired: no battery"),
                                                 m("Doorbell")])
            low = {"pct": 10, "label": "low", "provider": "ha"}
            with open(paths["MONITOR_STATE"], "w") as f:
                json.dump({"Mini Cam": {"battery": low}, "Doorbell": {"battery": low}}, f)
            with mock.patch.multiple(netinv, **paths):
                got = {s["device"] for s in netinv.api_batteries()["devices"]}
        self.assertEqual(got, {"Doorbell"})

    def test_offline_and_word_only_levels(self):
        """A Blink camera reading 'ok' while offline says both; a word level
        is marked coarse; a numeric one is not; no check means online None."""
        import monitor
        with tempfile.TemporaryDirectory() as d:
            paths = {k: os.path.join(d, v) for k, v in {
                "BATTERY_LOG": "battery_log.csv", "BATTERY_HISTORY": "battery_history.csv",
                "MONITORS_CSV": "monitors.csv", "MONITOR_STATE": "monitor_state.json",
                "HOME_CSV": "home.csv", "ROOMS_CSV": "rooms.csv", "APP_ROOMS_CSV": "app_rooms.csv",
                "APPS_CSV": "apps.csv", "MASTER": "devices.csv"}.items()}
            m = lambda dev, **kw: {**{k: "" for k in monitor.FIELDS}, "Device": dev,  # noqa: E731
                                   "Enabled": "yes", "BatteryBelow": "20", "OfflineAfter": "1d", **kw}
            monitor.save(paths["MONITORS_CSV"], [m("Garbage Door"), m("Front Door"), m("Lock"),
                                                 m("Sensor"), m("Old Cam", Enabled="no")])
            ok = {"pct": 100, "label": "ok", "provider": "blink"}
            with open(paths["MONITOR_STATE"], "w") as f:
                json.dump({"Garbage Door": {"battery": ok, "up": False,
                                            "last_ok": "2026-11-29T09:20:56"},
                           "Front Door": {"battery": {"pct": 82, "label": "82", "provider": "ha"},
                                          "up": True, "last_ok": "2026-11-29T12:30:45"},
                           "Sensor": {"battery": {"pct": 50, "label": "50", "provider": "tuya"}},
                           # never seen up since the monitor began: when it was first missed
                           "Lock": {"battery": {"pct": 100, "label": "high", "provider": "tuya"},
                                    "up": False, "missing_since": "2026-11-10T23:19:27"},
                           "Old Cam": {"battery": ok, "up": False, "last_ok": "2026-10-01T00:00:00"}},
                          f)
            with mock.patch.multiple(netinv, **paths):
                got = {s["device"]: s for s in netinv.api_batteries()["devices"]}
                one = netinv.api_battery("Garbage Door")["summary"]
        g = got["Garbage Door"]
        self.assertEqual((g["online"], g["offline_since"], g["coarse"]),
                         (False, "2026-11-29T09:20:56", True))
        self.assertEqual((one["online"], one["offline_since"]), (False, "2026-11-29T09:20:56"))
        self.assertEqual((got["Front Door"]["online"], got["Front Door"]["offline_since"],
                          got["Front Door"]["coarse"]), (True, "", False))
        self.assertEqual((got["Lock"]["online"], got["Lock"]["offline_since"]),
                         (False, "2026-11-10T23:19:27"))
        self.assertIsNone(got["Sensor"]["online"])        # never checked
        self.assertIsNone(got["Old Cam"]["online"])       # monitor switched off: stale state


class TestSetDetails(unittest.TestCase):
    """set_battery_details: naming devices nothing describes (Flume sensor,
    Govee Bluetooth thermometers) and turning battery tracking off."""

    def setUp(self):
        import home
        import monitor
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.paths = {k: os.path.join(d, v) for k, v in {
            "BATTERY_LOG": "battery_log.csv", "BATTERY_HISTORY": "battery_history.csv",
            "MONITORS_CSV": "monitors.csv", "MONITOR_STATE": "monitor_state.json",
            "HOME_CSV": "home.csv", "ROOMS_CSV": "rooms.csv", "APP_ROOMS_CSV": "app_rooms.csv",
            "APPS_CSV": "apps.csv", "TYPES_CSV": "types.csv", "MASTER": "devices.csv"}.items()}
        m = lambda dev, **kw: {**{k: "" for k in monitor.FIELDS}, "Device": dev,  # noqa: E731
                               "Enabled": "yes", **kw}
        monitor.save(self.paths["MONITORS_CSV"], [
            m("Flume Sensor", BatteryBelow="20", Check="cloud", Match="flume=Flume Sensor"),
            m("H5101_4670", BatteryBelow="20", Check="ble", Match="ble=H5101_4670"),
            m("H5043_7038", BatteryBelow="20", Check="ble", Match="ble=H5043_7038"),
            m("Garage door", BatteryBelow="20", Check="cloud", Match="tuya=Garage door")])
        home.write_csv(self.paths["ROOMS_CSV"], home.ROOM_FIELDS,
                       [{"Room": r, "Floor": "", "Aliases": ""} for r in ("Office", "Garage", "Outside")])
        home.write_csv(self.paths["HOME_CSV"], home.HOME_FIELDS, [TestDetails.HOME[0]])
        with open(self.paths["MONITOR_STATE"], "w") as f:
            json.dump({"H5101_4670": {"battery": {"pct": 89, "provider": "ble", "model": "bluetooth"}},
                       "Flume Sensor": {"battery": {"pct": 10, "provider": "flume", "model": "sensor"}}}, f)
        self.patch = mock.patch.multiple(netinv, **self.paths)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def devices(self):
        return {s["device"]: s for s in netinv.api_batteries()["devices"]}

    def test_new_home_row_for_a_bluetooth_sensor_then_found_again(self):
        import home
        d = netinv.set_battery_details("H5101_4670", {"name": "Office Humidor Thermometer",
                                                      "room": "office", "type": "sensor"})
        self.assertEqual((d["name"], d["room"], d["type"], d["app"]),
                         ("Office Humidor Thermometer", "Office", "sensor", "govee"))
        row = [h for h in home.load_home(self.paths["HOME_CSV"]) if h["Name"].startswith("Office")]
        self.assertEqual(row[0]["AppNames"], "govee=H5101_4670")   # how it's matched next time
        self.assertEqual(self.devices()["H5101_4670"]["room"], "Office")
        # a second save updates the same row, doesn't add another
        netinv.set_battery_details("H5101_4670", {"name": "Humidor", "room": "Office"})
        self.assertEqual(len(home.load_home(self.paths["HOME_CSV"])), 2)

    def test_naming_it_like_an_existing_device_links_instead_of_duplicating(self):
        import home
        rows = home.load_home(self.paths["HOME_CSV"]) + [
            {**{k: "" for k in home.HOME_FIELDS}, "Room": "Office", "Type": "sensor",
             "Name": "Office Humidor Thermometer", "Native": "govee",
             "AppNames": "govee=Display-Humidor"}]
        home.write_csv(self.paths["HOME_CSV"], home.HOME_FIELDS, rows)
        d = netinv.set_battery_details("H5101_4670", {"name": "office humidor thermometer"})
        self.assertTrue(d["linked"])
        self.assertEqual((d["name"], d["room"]), ("Office Humidor Thermometer", "Office"))
        rows = home.load_home(self.paths["HOME_CSV"])
        self.assertEqual(len(rows), 2)                              # no duplicate row
        humidor = next(r for r in rows if r["Name"] == "Office Humidor Thermometer")
        self.assertEqual(home.parse_app_names(humidor["AppNames"]),
                         {"govee": "Display-Humidor", "ble": "H5101_4670"})
        self.assertEqual(self.devices()["H5101_4670"]["name"], "Office Humidor Thermometer")

    def test_flume_sensor(self):
        d = netinv.set_battery_details("Flume Sensor", {"name": "Water Meter Sensor",
                                                        "room": "Outside", "type": "sensor"})
        self.assertEqual((d["name"], d["room"], d["app"]), ("Water Meter Sensor", "Outside", "flume"))

    def test_existing_row_updated_in_place(self):
        import home
        netinv.set_battery_details("Garage door", {"name": "Garage Door Lock", "room": "Garage",
                                                   "type": "lock"})
        rows = home.load_home(self.paths["HOME_CSV"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["AppNames"], "tuya=Garage door")

    def test_untrack_a_mains_powered_hub(self):
        self.assertIn("H5043_7038", self.devices())
        d = netinv.set_battery_details("H5043_7038", {"name": "WashRoom Leak Hub", "tracked": False})
        self.assertFalse(d["tracked"])
        self.assertNotIn("H5043_7038", self.devices())             # off the Batteries list
        netinv.set_battery_details("H5043_7038", {"tracked": True})
        self.assertIn("H5043_7038", self.devices())

    def test_rejects_unknown_room_type_and_device(self):
        with self.assertRaises(ValueError):
            netinv.set_battery_details("Flume Sensor", {"room": "Narnia"})
        with self.assertRaises(ValueError):
            netinv.set_battery_details("Flume Sensor", {"type": "spaceship"})
        with self.assertRaises(KeyError):
            netinv.set_battery_details("Not Monitored", {"name": "x"})

    def test_a_battery_logged_only_by_hand_can_be_named_and_placed(self):
        import battery
        import home
        log = []
        battery.add_entry(log, "Garage Door 1 - Single door sensor", event="checked",
                          date="2023-01-16", notes="MyQ email: battery running low")
        battery.save_log(self.paths["BATTERY_LOG"], log)
        self.assertIn("Garage Door 1 - Single door sensor", self.devices())
        d = netinv.set_battery_details("Garage Door 1 - Single door sensor",
                                       {"name": "Garage Door Sensor", "room": "Garage",
                                        "type": "sensor", "tracked": True})
        self.assertEqual((d["name"], d["room"], d["type"]), ("Garage Door Sensor", "Garage", "sensor"))
        self.assertEqual(self.devices()["Garage Door 1 - Single door sensor"]["room"], "Garage")
        rows = [h for h in home.load_home(self.paths["HOME_CSV"]) if h["Name"] == "Garage Door Sensor"]
        self.assertEqual(len(rows), 1)
        # nothing to track: no monitor row appears
        import monitor
        self.assertNotIn("Garage Door 1 - Single door sensor",
                         [m["Device"] for m in monitor.load(self.paths["MONITORS_CSV"])])

    def test_api_lists_rooms_and_types_for_the_form(self):
        data = netinv.api_batteries()
        self.assertIn("Office", data["rooms"])
        self.assertIn("lock", data["types"])


class TestCredentialFile(unittest.TestCase):
    def test_file_store_without_keychain(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "sub", "credentials.json")
            with mock.patch.dict(os.environ, {"NETINV_CREDENTIALS": p}), \
                    mock.patch.object(connectors, "_keychain", return_value=False):
                self.assertIsNone(connectors.kc_get("serve", "passcode"))
                connectors.kc_set("serve", "passcode", "s3cret!")
                self.assertEqual(connectors.kc_get("serve", "passcode"), "s3cret!")
                self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
                self.assertEqual(os.stat(os.path.dirname(p)).st_mode & 0o777, 0o700)
                connectors.kc_delete("serve", "passcode")
                self.assertIsNone(connectors.kc_get("serve", "passcode"))


class TestCredsCopy(unittest.TestCase):
    def test_export_import_round_trip_and_path_safety(self):
        import io
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            def env(d):
                return [mock.patch.dict(os.environ, {"NETINV_CREDENTIALS": os.path.join(d, "c.json"),
                                                     "HOME": d}),
                        mock.patch.object(connectors, "_keychain", return_value=False)]
            for p in env(src):
                p.start()
            connectors.kc_set("tuya", "access_id", "id1")
            connectors.kc_set("serve", "passcode", "left-by-an-old-version")
            with open(os.path.join(src, ".netinv_blink.json"), "w") as f:
                f.write('{"token": "t"}')
            out = io.StringIO()
            with mock.patch.object(sys, "stdout", out):
                netinv.cmd_creds(argparse.Namespace(action="export"))
            mock.patch.stopall()
            data = json.loads(out.getvalue())
            data["tokens"]["../../evil"] = "x"                     # must be ignored
            data["creds"]["not-a-provider"] = {"a": "b"}           # must be ignored
            for p in env(dst):
                p.start()
            with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(data))), \
                    mock.patch("builtins.print"):
                netinv.cmd_creds(argparse.Namespace(action="import"))
            self.assertEqual(connectors.kc_get("tuya", "access_id"), "id1")
            # the old edit passcode is gone: an export no longer carries it
            self.assertIsNone(connectors.kc_get("serve", "passcode"))
            self.assertIsNone(connectors.kc_get("not-a-provider", "a"))
            tok = os.path.join(dst, "blink-token.json")            # next to the credentials
            self.assertEqual(os.stat(tok).st_mode & 0o777, 0o600)
            self.assertFalse(os.path.exists(os.path.join(os.path.dirname(dst), "evil")))
            mock.patch.stopall()

    def test_export_refuses_a_terminal(self):
        with mock.patch.object(sys.stdout, "isatty", return_value=True), \
                self.assertRaises(SystemExit):
            netinv.cmd_creds(argparse.Namespace(action="export"))


class _ServerCase(unittest.TestCase):
    """A real server on a spare port, with the data files in a temp dir."""

    def start(self, allow_write=True, local=True, editors="", trusted="", worker=False):
        self.tmp = tempfile.TemporaryDirectory()
        paths = {"BATTERY_LOG": "battery_log.csv", "BATTERY_HISTORY": "battery_history.csv",
                 "MONITORS_CSV": "monitors.csv", "MONITOR_STATE": "monitor_state.json",
                 "AUDIT_LOG": "audit.csv"}
        self.patches = [mock.patch.object(netinv, k, os.path.join(self.tmp.name, v))
                        for k, v in paths.items()]
        self.patches.append(mock.patch.object(netinv, "EDITOR_GROUPS", editors))
        self.patches.append(mock.patch.object(netinv, "TRUSTED_PROXIES", trusted))
        if local is not None:                      # None: the real loopback/proxy check
            self.patches.append(mock.patch.object(netinv, "_local_client", return_value=local))
        for p in self.patches:
            p.start()
        args = argparse.Namespace(host="127.0.0.1", port=0, allow_write=allow_write, lan=False,
                                  no_worker=not worker)
        with mock.patch("builtins.print"):
            self.srv = netinv.make_server(args)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        if hasattr(self, "srv"):
            self.srv.shutdown()
            self.srv.server_close()
        for p in getattr(self, "patches", []):
            p.stop()
        if hasattr(self, "tmp"):
            self.tmp.cleanup()

    def post(self, path, body, headers=None):
        h = {"Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), headers=h)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def get(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.read().decode()


class TestServer(_ServerCase):
    def test_log_edit_delete_round_trip(self):
        self.start()
        code, j = self.post("/api/battery-log", {"device": "Garage Lock", "battery": "4x AA",
                                                 "notes": "Energizer"})
        self.assertEqual(code, 200)
        eid = j["entry"]["Id"]
        data = json.loads(self.get("/api/batteries"))
        self.assertEqual([s["device"] for s in data["devices"]], ["Garage Lock"])
        self.assertEqual(data["devices"][0]["battery"], "4x AA")
        self.assertEqual(self.post("/api/battery-edit", {"id": eid, "notes": "Duracell"})[0], 200)
        one = json.loads(self.get("/api/battery?device=Garage%20Lock"))
        self.assertEqual(one["log"][0]["Notes"], "Duracell")
        self.assertEqual(self.post("/api/battery-delete", {"id": eid})[0], 200)
        self.assertEqual(json.loads(self.get("/api/batteries"))["log"], [])
        self.assertEqual(self.post("/api/battery-delete", {"id": eid})[0], 404)
        self.assertEqual(self.post("/api/battery-log", {"device": ""})[0], 400)

    def test_battery_device_endpoint(self):
        self.start()
        code, j = self.post("/api/battery-device", {"device": "nope", "name": "x"})
        self.assertEqual(code, 404)

    def test_battery_device_endpoint_is_view_only_for_others(self):
        self.start(local=False)
        self.assertEqual(self.post("/api/battery-device", {"device": "nope"})[0], 403)

    def test_page_has_auth_helper_and_no_placeholders(self):
        self.start()
        for page in ("/", "/rooms", "/batteries"):
            html = self.get(page)
            self.assertIn("function postJSON", html, page)
            self.assertNotIn("__AUTHJS__", html, page)
            self.assertNotIn("__WRITABLE__", html, page)
            # relative links and reads, so a proxy prefix (/netinv/) keeps working
            self.assertNotIn('href="/', html, page)
            self.assertNotIn("fetch('/", html, page)

    def test_no_cors_header_so_other_sites_cannot_read(self):
        self.start()
        with urllib.request.urlopen(self.base + "/api/batteries", timeout=10) as r:
            self.assertIsNone(r.headers.get("Access-Control-Allow-Origin"))
            self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")

    def test_read_only_server_refuses(self):
        self.start(allow_write=False)
        self.assertEqual(self.post("/api/battery-log", {"device": "x"})[0], 403)

    def test_other_devices_are_view_only(self):
        self.start(local=False)
        code, j = self.post("/api/battery-log", {"device": "x"})
        self.assertEqual((code, j.get("view_only")), (403, True))
        self.assertIn("view only", j["error"])
        self.assertNotIn("auth", j)                 # nothing to type in: no prompt

    def test_lockout_is_per_client(self):
        g = netinv.MissGuard()
        with mock.patch("time.sleep"):
            for _ in range(g.MAX):
                g.fail("10.0.0.66")
        self.assertTrue(g.locked("10.0.0.66"))
        self.assertFalse(g.locked("10.0.0.7"))             # everyone else is unaffected

    def test_cross_site_form_post_is_refused_first(self):
        self.start(local=False)
        req = urllib.request.Request(self.base + "/api/battery-log", data=b"device=x",
                                     headers={"Content-Type": "text/plain"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(cm.exception.code, 415)
        cm.exception.close()

    def test_dns_rebinding_host_refused(self):
        self.start(local=True)
        port = self.srv.server_address[1]
        for path, data in (("/api/batteries", None), ("/api/battery-log", b'{"device":"x"}')):
            req = urllib.request.Request(self.base + path, data=data, headers={
                "Host": f"evil.example:{port}", "Origin": f"http://evil.example:{port}",
                "Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req, timeout=10)
            self.assertEqual(cm.exception.code, 421, path)
            cm.exception.close()

    def test_host_check(self):
        h = netinv.HostCheck("0.0.0.0")
        self.assertTrue(h.ok("127.0.0.1:8787"))
        self.assertTrue(h.ok("localhost"))
        self.assertTrue(h.ok("[::1]:8787"))
        self.assertTrue(h.ok("127.0.0.1:9999"))              # a proxy's port is fine
        self.assertFalse(h.ok("evil.example"))
        self.assertFalse(h.ok("evil.example:8787"))
        self.assertFalse(h.ok(""))

    def test_rejection_reads_the_body_first(self):
        # A large body refused with 403 must still be read, so the client
        # gets the 403 instead of a connection reset mid-upload.
        import socket
        self.start(local=False)
        body = json.dumps({"device": "x", "notes": "y" * 200_000}).encode()
        with mock.patch("time.sleep"), socket.create_connection(
                ("127.0.0.1", self.srv.server_address[1]), timeout=10) as s:
            s.sendall(b"POST /api/battery-log HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n"
                      b"Content-Type: application/json\r\nContent-Length: %d\r\n\r\n"
                      % (self.srv.server_address[1], len(body)) + body)
            self.assertIn(b" 403 ", s.recv(200))

    def test_oversized_body_refused(self):
        self.start()
        req = urllib.request.Request(self.base + "/api/battery-log", data=b"x",
                                     headers={"Content-Type": "application/json",
                                              "Content-Length": "5000000"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                code = r.status
        except urllib.error.HTTPError as e:
            code = e.code
            e.close()
        except (urllib.error.URLError, ConnectionError):
            code = 413          # some stacks see the close before the reply
        self.assertEqual(code, 413)

    def _post_via_proxy(self, body, xff="192.168.1.50", **headers):
        h = {"Content-Type": "application/json", "X-Forwarded-For": xff,
             **{k.replace("_", "-"): v for k, v in headers.items()}}
        req = urllib.request.Request(self.base + "/api/battery-log", data=json.dumps(body).encode(),
                                     headers=h)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code

    def test_proxied_request_is_not_local(self):
        # Caddy on the Pi connects from loopback for every LAN client.
        self.start(local=None)
        self.assertEqual(self.post("/api/battery-log", {"device": "x"})[0], 200)  # truly local
        self.assertEqual(self._post_via_proxy({"device": "x"}), 403)

    # betty: Caddy (a trusted proxy) adds who signed in with Entra and their groups
    FAMILY = "0b1e7c9a-family"
    PROXY = {"editors": FAMILY, "trusted": "127.0.0.1/32", "local": None}

    def _signed(self, email, groups, **kw):
        return self._post_via_proxy({"device": "x"}, X_Auth_Request_Email=email,
                                    X_Auth_Request_Groups=groups, **kw)

    def test_editor_group_member_may_edit(self):
        self.start(**self.PROXY)
        self.assertEqual(self._signed("kid@aspl.net", f"other-group,{self.FAMILY.upper()}"), 200)

    def test_signed_in_outside_the_group_is_view_only(self):
        self.start(**self.PROXY)
        self.assertEqual(self._signed("guest@aspl.net", "other-group"), 403)
        self.assertEqual(self._signed("", self.FAMILY), 403)        # no identity, no edit

    def test_identity_headers_ignored_from_an_untrusted_proxy(self):
        # The Pi: its Caddy passes LAN clients' own headers through from
        # loopback, so a LAN device must not be able to claim the group.
        self.start(editors=self.FAMILY, trusted="", local=None)
        self.assertEqual(self._signed("kid@aspl.net", self.FAMILY), 403)
        self.assertEqual(netinv.signed_in("127.0.0.1", {"X-Auth-Request-Email": "a@b"}),
                         ("", set()))

    def test_identity_believed_only_from_a_single_host_entry(self):
        # A range (e.g. a whole Docker network) is fine for X-Forwarded-For,
        # but any container in it could claim an identity: not believed.
        h = {"X-Auth-Request-Email": "kid@aspl.net", "X-Auth-Request-Groups": "g"}
        with mock.patch.object(netinv, "TRUSTED_PROXIES", "172.16.0.0/12"):
            self.assertEqual(netinv.signed_in("172.30.0.3", h), ("", set()))
            self.assertTrue(netinv._trusted_proxy("172.30.0.3"))     # XFF still believed
        with mock.patch.object(netinv, "TRUSTED_PROXIES", "172.16.0.0/12, 172.30.0.3"):
            self.assertEqual(netinv.signed_in("172.30.0.3", h), ("kid@aspl.net", {"g"}))
            self.assertEqual(netinv.signed_in("172.30.0.9", h), ("", set()))

    def test_duplicated_identity_header_is_not_believed(self):
        import email.message
        h = email.message.Message()
        h["X-Auth-Request-Email"] = "kid@aspl.net"
        h["X-Auth-Request-Groups"] = "other"
        h["X-Auth-Request-Groups"] = "g"
        with mock.patch.object(netinv, "TRUSTED_PROXIES", "172.30.0.3"):
            self.assertEqual(netinv.signed_in("172.30.0.3", h), ("", set()))

    def test_api_me(self):
        self.start(**self.PROXY)
        self.assertEqual(json.loads(self.get("/api/me")), {"can_edit": True, "user": ""})
        me = json.loads(self.get("/api/me", {"X-Forwarded-For": "10.0.0.5",
                                             "X-Auth-Request-Email": "guest@aspl.net",
                                             "X-Auth-Request-Groups": "other"}))
        self.assertEqual(me, {"can_edit": False, "user": "guest@aspl.net"})
        me = json.loads(self.get("/api/me", {"X-Forwarded-For": "10.0.0.5",
                                             "X-Auth-Request-Email": "kid@aspl.net",
                                             "X-Auth-Request-Groups": self.FAMILY}))
        self.assertEqual(me, {"can_edit": True, "user": "kid@aspl.net"})

    def test_api_me_on_a_read_only_server(self):
        self.start(allow_write=False)
        self.assertFalse(json.loads(self.get("/api/me"))["can_edit"])

    def test_pages_hide_edit_controls_from_viewers(self):
        self.start(**self.PROXY)
        viewer = {"X-Forwarded-For": "10.0.0.5"}
        for page in ("/", "/rooms", "/batteries", "/traffic"):
            self.assertIn("const WRITABLE=true", self.get(page), page)
            self.assertIn("const WRITABLE=false", self.get(page, viewer), page)
        self.assertIn(netinv.VIEW_ONLY_NOTE, self.get("/batteries", viewer))
        self.assertIn(netinv.VIEW_ONLY_NOTE, self.get("/rooms", viewer))
        self.assertNotIn("Sign in", self.get("/batteries", viewer))   # no sign-in configured

    def test_view_only_page_offers_a_sign_in(self):
        """A sign-in without the editors group (one from before joining it)
        says who, and links to sign in again, coming back to the same page."""
        signin = "https://ssh.aspl.net/oauth2/sign_out?rd={rd}"
        self.start(**self.PROXY)
        with mock.patch.object(netinv, "SIGNIN_URL", signin):
            page = self.get("/batteries", {"X-Forwarded-For": "10.0.0.5",
                                           "X-Auth-Request-Email": "jacobc@aspl.net"})
            anon = self.get("/rooms", {"X-Forwarded-For": "10.0.0.5"})
        self.assertIn("your sign-in (jacobc@aspl.net)", page)
        self.assertRegex(page, r'href="https://ssh\.aspl\.net/oauth2/sign_out\?rd=https%3A%2F%2F'
                               r'127\.0\.0\.1%3A\d+%2Fbatteries">Sign in again</a>')
        self.assertIn(netinv.VIEW_ONLY_NOTE, anon)
        self.assertIn(">Sign in</a>", anon)
        self.assertIn("&lt;b&gt;", netinv.view_only_note("<b>@x"))     # escaped
        # The note is HTML in the page, never inside a script: an apostrophe
        # ("doesn't") inside a quoted JS string stopped the Batteries page.
        for html in (page, anon):
            for js in re.findall(r"<script>(.*?)</script>", html, re.S):
                self.assertNotIn("View only", js)
                self.assertNotIn("Sign in", js)

    def test_client_key(self):
        self.assertEqual(netinv._client_key("127.0.0.1", {"X-Forwarded-For": "1.2.3.4, 10.0.0.9"}),
                         "10.0.0.9")                          # the proxy's own entry
        self.assertEqual(netinv._client_key("192.168.1.5", {"X-Forwarded-For": "1.2.3.4"}),
                         "192.168.1.5")                       # a direct client can't forge it
        self.assertEqual(netinv._client_key("127.0.0.1", {}), "127.0.0.1")

    def test_this_machine_may_edit(self):
        self.start(local=True)
        self.assertEqual(self.post("/api/battery-log", {"device": "x"})[0], 200)

    def test_lan_serve_needs_no_passcode_to_start(self):
        args = argparse.Namespace(host="127.0.0.1", port=0, allow_write=True, lan=True)
        with mock.patch("builtins.print"):
            srv = netinv.make_server(args)
        srv.server_close()


class TestAgent(_ServerCase):
    """The Pi's agent against a real server copy: token auth, a two-way sync
    over HTTP, fingerprints that make an idle sync free, and the nudge."""
    TOKEN = "t0ken-for-tests-only-abcdefghij"

    def start_agent_server(self, token=TOKEN):
        self.patches_extra = [mock.patch.object(netinv, "agent_token", return_value=token)]
        for p in self.patches_extra:
            p.start()
        self.start(local=True)
        self.patches += self.patches_extra
        p = mock.patch.object(netinv, "DATA_DIR", self.tmp.name)
        p.start()
        self.patches.append(p)
        self.pi = tempfile.TemporaryDirectory()
        self.addCleanup(self.pi.cleanup)

    def raw(self, path, data=None, token=TOKEN):
        h = {"Content-Type": "application/json"}
        if token:
            h["Authorization"] = "Bearer " + token
        req = urllib.request.Request(self.base + path, data=data, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def test_agent_paths_absent_without_a_token(self):
        self.start_agent_server(token="")
        self.assertEqual(self.raw("/api/agent/sync", b'{"op":"export"}'), 404)
        self.assertEqual(self.raw("/api/agent/stream"), 404)

    def test_bad_token_refused(self):
        self.start_agent_server()
        self.assertEqual(self.raw("/api/agent/sync", b'{"op":"export"}', token="wrong"), 401)
        self.assertEqual(self.raw("/api/agent/sync", b'{"op":"export"}', token=""), 401)
        self.assertEqual(self.raw("/api/agent/stream", token="nope"), 401)
        self.assertEqual(self.raw("/api/agent/sync", b'{"op":"rm -rf"}'), 400)

    def test_two_way_sync_over_http(self):
        import sync
        self.start_agent_server()
        log = battery.load_log(os.path.join(self.pi.name, "battery_log.csv"), include_deleted=True)
        battery.add_entry(log, "Garage Lock", "replaced", TODAY, "4x AA", "", "from the Pi")
        battery.save_log(os.path.join(self.pi.name, "battery_log.csv"), log)
        tgt = sync.HttpTarget(self.base, self.TOKEN)
        changed = sync.sync(self.pi.name, tgt, log=lambda m: None, scanner=True)
        self.assertEqual(changed["battery_log.csv"], (False, True))
        server = json.loads(self.get("/api/batteries"))
        self.assertEqual(server["log"][0]["Notes"], "from the Pi")
        # an edit on the server (net.aspl.net) comes back down
        self.assertEqual(self.post("/api/battery-log", {"device": "Front Door Lock",
                                                        "notes": "from the web"})[0], 200)
        changed = sync.sync(self.pi.name, tgt, log=lambda m: None, scanner=True)
        self.assertEqual(changed["battery_log.csv"], (True, False))
        pi_log = battery.load_log(os.path.join(self.pi.name, "battery_log.csv"))
        self.assertEqual(sorted(e["Notes"] for e in pi_log), ["from the Pi", "from the web"])
        # nothing changed anywhere: the server sends no file text at all
        with mock.patch.object(tgt, "_post", wraps=tgt._post) as post:
            self.assertEqual(sync.sync(self.pi.name, tgt, log=lambda m: None, scanner=True), {})
        reply = post.call_args_list
        self.assertEqual(len(reply), 1)          # export only, no import

    def test_import_refuses_a_file_that_changed_since_export(self):
        import sync
        with tempfile.TemporaryDirectory() as d:
            sync.import_dir(d, {"rooms.csv": "Room\nGarage\n"})
            with self.assertRaises(sync.Conflict):
                sync.agent_import(d, {"rooms.csv": "Room\nAttic\n"},
                                  {"rooms.csv": sync.fingerprint("Room\n")})
            sync.agent_import(d, {"rooms.csv": "Room\nAttic\n"},
                              {"rooms.csv": sync.fingerprint("Room\nGarage\n")})
            with self.assertRaises(ValueError):
                sync.agent_import(d, {"../evil.csv": "x"}, {})

    def test_big_body_needs_the_token_first(self):
        self.start_agent_server()
        big = b"x" * 1_500_000
        self.assertEqual(self.raw("/api/agent/sync", big), 400)   # read, then bad JSON
        with mock.patch("builtins.print"):
            for _ in range(11):   # refused unread (401, or closed mid-upload), and counted
                try:
                    self.assertIn(self.raw("/api/agent/sync", big, token="wrong"), (401, 429))
                except urllib.error.URLError as e:
                    self.assertIsInstance(e.reason, (BrokenPipeError, ConnectionResetError))
            self.assertEqual(self.raw("/api/agent/stream", token="wrong"), 429)

    def test_agent_url_https_only_and_no_redirects(self):
        import sync
        for bad in ("http://net.aspl.net", "ftp://x", "https://a b", ""):
            with self.assertRaises(ValueError):
                sync.HttpTarget(bad, "tok")
        sync.HttpTarget("https://net.aspl.net", "tok")
        sync.HttpTarget("http://127.0.0.1:8787", "tok")
        import http.server
        import socketserver

        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                # read the body first: replying mid-upload can reset the
                # connection, and the client sees that instead of the 307
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(307)
                self.send_header("Location", "http://127.0.0.1:9/steal")
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = socketserver.TCPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        tgt = sync.HttpTarget(f"http://127.0.0.1:{srv.server_address[1]}", "tok")
        with self.assertRaises(RuntimeError) as e:
            tgt.export()
        self.assertIn("307", str(e.exception))

    def test_client_key_trusts_only_configured_proxies(self):
        h = {"X-Forwarded-For": "203.0.113.9"}
        self.assertEqual(netinv._client_key("172.30.0.3", h), "172.30.0.3")
        with mock.patch.object(netinv, "TRUSTED_PROXIES", "172.30.0.0/16"):
            self.assertEqual(netinv._client_key("172.30.0.3", h), "203.0.113.9")
            self.assertEqual(netinv._client_key("10.0.0.5", h), "10.0.0.5")
        self.assertEqual(netinv._client_key("127.0.0.1", h), "203.0.113.9")

    def test_stream_nudges_after_an_edit(self):
        self.start_agent_server()
        req = urllib.request.Request(self.base + "/api/agent/stream",
                                     headers={"Authorization": "Bearer " + self.TOKEN})
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(r.readline(), b": connected\n")
            r.readline()
            self.assertEqual(self.post("/api/battery-log", {"device": "Garage Lock"})[0], 200)
            self.assertEqual(r.readline(), b"event: sync\n")


if __name__ == "__main__":
    unittest.main()


class TestReminders(unittest.TestCase):
    """A change coming due, and a nudge to log a level for a hand-tracked device."""
    def summaries(self, today):
        log = []
        # door sensor: changed every ~90 days, no levels at all
        for d in ("2026-01-10", "2026-04-10", "2026-07-09"):
            battery.add_entry(log, "Door Sensor", "replaced", d, "CR2450")
        # keypad: hand-tracked levels; its pack changed, then one check
        battery.add_entry(log, "Keypad", "replaced", "2026-07-01")
        battery.add_entry(log, "Keypad", "checked", "2026-07-02", level="98")
        # a lock that reports its own level: never nudged
        hist = [{"Time": "2026-07-01T10:00:00", "Device": "Lock", "Provider": "tuya",
                 "Level": "90", "Pct": "90"}]
        return battery.summarize(["Lock"], log, hist, {"Lock": {"pct": 90, "provider": "tuya"}},
                                 today=today)

    def test_due_a_week_ahead_and_check_after_a_month(self):
        r = battery.reminders(self.summaries("2026-07-20"), "2026-07-20")
        self.assertEqual(r, [])                            # nothing yet
        r = {x["kind"]: x for x in battery.reminders(self.summaries("2026-08-01"), "2026-08-01")}
        self.assertEqual(set(r), {"check"})                # 30 days since the 98%
        self.assertEqual((r["check"]["device"], r["check"]["key"]),
                         ("Keypad", "check:Keypad:2026-07-02"))
        self.assertIn("98% on 2026-07-02", r["check"]["message"])
        r = battery.reminders(self.summaries("2026-10-01"), "2026-10-01")
        due = [x for x in r if x["kind"] == "due"][0]
        self.assertEqual((due["device"], due["key"]), ("Door Sensor", "due:Door Sensor:2026-07-09"))
        self.assertIn("in 6 days", due["message"])
        self.assertIn("CR2450", due["message"])
        self.assertNotIn("Lock", {x["device"] for x in r})

    def test_a_forecast_covers_it_instead(self):
        s = self.summaries("2026-10-01")
        for x in s:
            x["forecast"] = {"date": "2026-10-20"}
        self.assertEqual([x["kind"] for x in battery.reminders(s, "2026-10-01")], ["check"])

    def test_each_occasion_is_sent_once(self):
        import netinv
        from unittest import mock
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(netinv, "MONITOR_STATE", os.path.join(d, "state.json")), \
                mock.patch.object(netinv, "api_batteries",
                                  lambda: {"devices": self.summaries("2026-10-01")}), \
                mock.patch.object(netinv, "send_email") as mail:
            first = netinv.battery_reminders(do_email=True, today="2026-10-01")
            again = netinv.battery_reminders(do_email=True, today="2026-10-02")
        self.assertEqual(sorted(x["kind"] for x in first), ["check", "due"])
        self.assertEqual(again, [])
        self.assertEqual(mail.call_count, 2)


class TestBackfill(unittest.TestCase):
    """Level changes Home Assistant saw while our history wasn't recording."""
    def h(self, t, pct, dev="Lock"):
        return {"Time": t, "Device": dev, "Provider": "ha", "Level": str(pct), "Pct": str(pct)}

    def test_only_the_changes_we_missed(self):
        ours = [self.h("2026-12-10T09:00:00", 80),
                self.h("2026-12-12T10:05:00", 70),        # seen ~1 h after HA's change
                self.h("2026-12-12T10:05:00", 50, dev="Other")]
        ha = [("2026-12-11T00:00:00", 80),                # carried into the window
              ("2026-12-12T09:10:00", 70),                # we have it
              ("2026-12-14T03:00:00", 60),                # scanner off: missed
              ("2026-12-15T03:00:00", 60),                # a repeat, not a change
              ("2026-12-16T03:00:00", 50)]                # missed
        new = battery.backfill_points(ours, "Lock", ha, now="2026-12-20T00:00:00")
        self.assertEqual([(r["Time"], r["Pct"], r["Provider"]) for r in new],
                         [("2026-12-14T03:00:00", "60", "ha"), ("2026-12-16T03:00:00", "50", "ha")])
        self.assertEqual(len(ours), 3)                     # history_rows untouched

    def test_a_change_we_logged_slightly_before_has_timestamp(self):
        ours = [self.h("2026-12-12T08:30:00", 70)]
        self.assertEqual(battery.backfill_points(ours, "Lock", [("2026-12-12T09:10:00", 70)],
                                                 now="2026-12-20T00:00:00"), [])

    def test_a_device_with_no_history_gets_everything(self):
        new = battery.backfill_points([], "Lock", [("2026-12-12T09:10:00", 70),
                                                   ("2026-12-13T09:10:00", 65)])
        self.assertEqual([r["Pct"] for r in new], ["70", "65"])

    def test_reads_ha_history_skipping_unavailable_and_words(self):
        import connectors
        res = {"sensor.lock_battery": [{"s": "80", "lu": 1765900000.5},
                                       {"s": "unavailable", "lu": 1765950000},
                                       {"s": "79.6", "lu": 1766000000},
                                       {"s": "low", "lu": 1766100000}]}
        with mock.patch.object(connectors, "ha_call", return_value=[res]) as call:
            got = connectors.ha_battery_history({}, {"sensor.lock_battery"}, days=10)
        self.assertEqual([p for _, p in got["sensor.lock_battery"]], [80, 80])
        cmd = call.call_args[0][1][0]
        self.assertEqual((cmd["type"], cmd["entity_ids"], cmd["no_attributes"]),
                         ("history/history_during_period", ["sensor.lock_battery"], True))
        self.assertEqual(connectors.ha_battery_history({}, set()), {})   # no call at all


class TestPossiblyDead(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 29, 14, 0)

    def cam(self, **kw):
        s = {"device": "Garbage Door", "pct": 100, "label": "ok", "coarse": True,
             "online": False, "offline_since": "2026-12-29T02:32:40"}
        s.update(kw)
        return s

    def test_word_level_offline_for_hours_is_possibly_dead(self):
        self.assertTrue(battery.possibly_dead(self.cam(), now=self.NOW))
        self.assertTrue(battery.possibly_dead(self.cam(offline_since="2026-11-10"), now=self.NOW))

    def test_not_dead_when_online_recent_numeric_or_unknown(self):
        self.assertFalse(battery.possibly_dead(self.cam(online=True), now=self.NOW))
        self.assertFalse(battery.possibly_dead(self.cam(online=None), now=self.NOW))
        self.assertFalse(battery.possibly_dead(self.cam(offline_since="2026-12-29T10:00:00"),
                                               now=self.NOW))           # only 4h
        self.assertFalse(battery.possibly_dead(self.cam(coarse=False, label="84"), now=self.NOW))
        self.assertFalse(battery.possibly_dead(self.cam(offline_since=""), now=self.NOW))
        self.assertFalse(battery.possibly_dead(self.cam(offline_since="garbage!!!"), now=self.NOW))
