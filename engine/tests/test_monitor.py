"""Unit tests for device monitors (monitor.py). Run: python -m unittest -v
Synthetic fixtures only (AA:BB:CC MACs, 10.x IPs); no network."""
import datetime as dt
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import monitor  # noqa: E402
import connectors  # noqa: E402

T0 = dt.datetime(2026, 1, 1, 12, 0, 0)


def mon(device, **kw):
    m = {k: "" for k in monitor.FIELDS}
    m.update({"Device": device, "Enabled": "yes", **kw})
    return m


def row(device, mac, ip="10.0.0.5", status="online", hostname="", apps=""):
    return {"Device": device, "MAC": mac, "IP": ip, "Vendor": "", "Hostname": hostname,
            "Link": "", "Status": status, "FirstSeen": "", "LastSeen": "", "Source": "scan",
            "Notes": "", "RSSI": "", "AppNames": apps}


def reading(provider, name, level, online=True, mac=""):
    return {"provider": provider, "name": name, "mac": mac, "level": level,
            "pct": monitor.battery_pct(level), "online": online, "model": "", "seen": ""}


class TestParsing(unittest.TestCase):
    def test_durations(self):
        self.assertEqual(monitor.parse_duration("30m"), 1800)
        self.assertEqual(monitor.parse_duration("2h"), 7200)
        self.assertEqual(monitor.parse_duration("1d"), 86400)
        self.assertEqual(monitor.parse_duration("45"), 2700)        # bare = minutes
        self.assertEqual(monitor.parse_duration("2 hours"), 7200)
        self.assertIsNone(monitor.parse_duration(""))
        self.assertIsNone(monitor.parse_duration("soon"))

    def test_battery_pct(self):
        self.assertEqual(monitor.battery_pct(84), 84)
        self.assertEqual(monitor.battery_pct("84"), 84)
        self.assertEqual(monitor.battery_pct("84%"), 84)
        self.assertEqual(monitor.battery_pct("low"), 10)
        self.assertEqual(monitor.battery_pct("middle"), 50)
        self.assertEqual(monitor.battery_pct("High"), 100)
        self.assertEqual(monitor.battery_pct(140), 100)
        self.assertIsNone(monitor.battery_pct(None))
        self.assertIsNone(monitor.battery_pct(True))
        self.assertIsNone(monitor.battery_pct("unavailable"))

    def test_validate(self):
        self.assertEqual(monitor.validate(mon("A", OfflineAfter="2h", BatteryBelow="20%",
                                              Check="tcp:8080")), [])
        bad = monitor.validate(mon("A", OfflineAfter="later", BatteryBelow="x",
                                   Check="carrier pigeon", Match="flume"))
        self.assertEqual(len(bad), 4)

    def test_csv_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "monitors.csv")
            monitor.save(p, [mon("QNAP NAS", OfflineAfter="30m"), mon("Lock", Enabled="no")])
            got = monitor.load(p)
        self.assertEqual([m["Device"] for m in got], ["QNAP NAS", "Lock"])
        self.assertTrue(monitor.enabled(got[0]))
        self.assertFalse(monitor.enabled(got[1]))


class TestMatching(unittest.TestCase):
    def setUp(self):
        self.master = {
            "AA:BB:CC:00:00:01": row("Jacob’s Mac Studio", "AA:BB:CC:00:00:01"),
            "AA:BB:CC:00:00:02": row("Front Door Camera", "AA:BB:CC:00:00:02",
                                     hostname="Front Door", apps="blink=Front Door"),
        }

    def test_rows_quote_insensitive(self):
        rows = monitor.rows_for(mon("jacob's mac studio"), self.master)
        self.assertEqual([r["MAC"] for r in rows], ["AA:BB:CC:00:00:01"])

    def test_rows_by_mac(self):
        rows = monitor.rows_for(mon("aa:bb:cc:00:00:02"), self.master)
        self.assertEqual(rows[0]["Device"], "Front Door Camera")

    def test_reading_by_provider_app_name(self):
        m = mon("Front Door Camera")
        rows = monitor.rows_for(m, self.master)
        rds = [reading("ha", "Front Door", 0), reading("blink", "Front Door", "low")]
        # blink=Front Door in AppNames picks Blink's, not HA's same-named sensor
        self.assertEqual(monitor.match_reading(m, rows, rds)["provider"], "blink")

    def test_reading_by_mac(self):
        m = mon("Front Door Camera")
        rows = monitor.rows_for(m, self.master)
        rds = [reading("tuya", "whatever", 50, mac="AA:BB:CC:00:00:02")]
        self.assertIsNotNone(monitor.match_reading(m, rows, rds))

    def test_explicit_match(self):
        rds = [reading("flume", "Flume Sensor", "low")]
        self.assertIsNotNone(monitor.match_reading(mon("Water", Match="flume=*"), [], rds))
        self.assertIsNotNone(monitor.match_reading(
            mon("Water", Match="flume=flume sensor"), [], rds))
        self.assertIsNone(monitor.match_reading(mon("Water", Match="tuya=*"), [], rds))

    def test_default_check(self):
        self.assertEqual(monitor.check_of(mon("A"), [{"MAC": "x"}]), "ping")
        self.assertEqual(monitor.check_of(mon("A"), []), "cloud")
        self.assertEqual(monitor.check_of(mon("A", Check="TCP:443"), []), "tcp:443")

    def test_candidate_ips_prefers_arp(self):
        rows = [row("A", "AA:BB:CC:00:00:01", ip="10.0.0.5")]
        ips = monitor.candidate_ips(rows, {"10.0.0.9": "AA:BB:CC:00:00:01",
                                           "10.0.0.7": "AA:BB:CC:00:00:99"})
        self.assertEqual(ips, ["10.0.0.9", "10.0.0.5"])


class TestEvaluate(unittest.TestCase):
    def test_offline_alerts_once_after_threshold_then_recovers(self):
        m, st = mon("NAS", OfflineAfter="30m"), {}
        self.assertEqual(monitor.evaluate(m, st, True, None, T0), [])
        t = T0 + dt.timedelta(minutes=20)
        self.assertEqual(monitor.evaluate(m, st, False, None, t), [])     # not long enough
        t = T0 + dt.timedelta(minutes=31)
        a = monitor.evaluate(m, st, False, None, t)
        self.assertEqual([k for k, _ in a], ["offline"])
        self.assertIn("31m", a[0][1])
        t = T0 + dt.timedelta(minutes=60)
        self.assertEqual(monitor.evaluate(m, st, False, None, t), [])     # no repeat
        a = monitor.evaluate(m, st, True, None, T0 + dt.timedelta(hours=2))
        self.assertEqual([k for k, _ in a], ["online"])
        self.assertIn("2h", a[0][1])

    def test_unchecked_changes_nothing(self):
        m, st = mon("NAS", OfflineAfter="30m"), {"last_ok": T0.isoformat()}
        self.assertEqual(monitor.evaluate(m, st, None, None, T0 + dt.timedelta(days=3)), [])

    def test_offline_from_first_run_counts_from_now(self):
        m, st = mon("NAS", OfflineAfter="1h"), {}
        self.assertEqual(monitor.evaluate(m, st, False, None, T0), [])
        a = monitor.evaluate(m, st, False, None, T0 + dt.timedelta(hours=1))
        self.assertIn("not seen since monitoring began", a[0][1])

    def test_no_offline_threshold_never_alerts(self):
        m, st = mon("Cam"), {}
        monitor.evaluate(m, st, False, None, T0)
        self.assertEqual(monitor.evaluate(m, st, False, None, T0 + dt.timedelta(days=9)), [])

    def test_battery_low_once_then_replaced(self):
        m, st = mon("Lock", BatteryBelow="20"), {}
        self.assertEqual(monitor.evaluate(m, st, None, reading("tuya", "Lock", 25), T0), [])
        a = monitor.evaluate(m, st, None, reading("tuya", "Lock", 18), T0)
        self.assertEqual([k for k, _ in a], ["battery-low"])
        self.assertEqual(monitor.evaluate(m, st, None, reading("tuya", "Lock", 10), T0), [])
        # bouncing just above the threshold doesn't re-arm
        self.assertEqual(monitor.evaluate(m, st, None, reading("tuya", "Lock", 25), T0), [])
        a = monitor.evaluate(m, st, None, reading("tuya", "Lock", 100), T0)
        self.assertEqual([k for k, _ in a], ["battery-ok"])

    def test_battery_label_low(self):
        m, st = mon("Cam", BatteryBelow="20"), {}
        a = monitor.evaluate(m, st, None, reading("blink", "Cam", "low"), T0)
        self.assertEqual([k for k, _ in a], ["battery-low"])
        self.assertIn("blink: low", a[0][1])

    def test_status_line(self):
        st = {}
        monitor.evaluate(mon("X", BatteryBelow="20"), st, False, reading("ha", "X", 84), T0)
        self.assertEqual(monitor.status_line(st, T0 + dt.timedelta(hours=3)),
                         "offline 3h, battery 84%")


class TestRun(unittest.TestCase):
    def setUp(self):
        self.master = {"AA:BB:CC:00:00:01": row("NAS", "AA:BB:CC:00:00:01"),
                       "AA:BB:CC:00:00:02": row("Cam", "AA:BB:CC:00:00:02", status="offline")}
        self.probes = []

    def fake_probe(self, result):
        def p(check, ips):
            self.probes.append((check, tuple(ips)))
            return result
        return p

    def test_watch_sweep_sends_nothing_extra(self):
        mons = [mon("NAS", OfflineAfter="1m")]
        state = {}
        monitor.run(mons, self.master, state, seen_online={"AA:BB:CC:00:00:01"},
                    now=T0, probe_fn=self.fake_probe(False))
        self.assertEqual(self.probes, [])
        self.assertTrue(state["NAS"]["up"])
        a = monitor.run(mons, self.master, state, seen_online=set(),
                        now=T0 + dt.timedelta(minutes=2), probe_fn=self.fake_probe(True))
        self.assertEqual(self.probes, [])
        self.assertEqual([k for _, k, _ in a], ["offline"])

    def test_tcp_check_probes_even_in_watch(self):
        mons = [mon("NAS", Check="tcp:8080")]
        monitor.run(mons, self.master, {}, seen_online={"AA:BB:CC:00:00:01"},
                    now=T0, probe_fn=self.fake_probe(True))
        self.assertEqual(self.probes, [("tcp:8080", ("10.0.0.5",))])

    def test_standalone_probes_once_per_device(self):
        mons = [mon("NAS"), mon("Cam", Enabled="no")]
        monitor.run(mons, self.master, {}, now=T0, probe_fn=self.fake_probe(True))
        self.assertEqual(self.probes, [("ping", ("10.0.0.5",))])

    def test_cloud_check_uses_reading_online(self):
        mons = [mon("Cam", Check="cloud", OfflineAfter="1h", BatteryBelow="20")]
        state = {}
        rds = [reading("blink", "Cam", "ok", online=False)]
        monitor.run(mons, self.master, state, rds, now=T0, probe_fn=self.fake_probe(True))
        a = monitor.run(mons, self.master, state, rds, now=T0 + dt.timedelta(hours=1),
                        probe_fn=self.fake_probe(True))
        self.assertEqual(self.probes, [])
        self.assertEqual([k for _, k, _ in a], ["offline"])


class TestBluetooth(unittest.TestCase):
    def test_ble_name(self):
        self.assertEqual(connectors.ble_name("GVH5101_4670"), "H5101_4670")
        self.assertEqual(connectors.ble_name("Govee_H5074_0447"), "H5074_0447")
        self.assertEqual(connectors.ble_name("ihoment_H5043_7038"), "H5043_7038")
        self.assertEqual(connectors.ble_name("GVHome"), "GVHome")     # not a model

    def test_govee_battery(self):
        self.assertEqual(connectors.govee_ble_battery(
            {0xEC88: bytes.fromhex("000c08c61e6402")}), 100)         # H5074
        self.assertEqual(connectors.govee_ble_battery(
            {0x0001: bytes.fromhex("0101031bfa56")}), 86)            # H5101
        self.assertIsNone(connectors.govee_ble_battery({0x004C: b"\x02\x15"}))

    def test_ble_check(self):
        mons = [mon("H5074_0447", Check="ble", OfflineAfter="1h", BatteryBelow="20",
                    Match="ble=H5074_0447")]
        heard = [reading("ble", "H5074_0447", 15), reading("ha", "H5074_0447", None, online=False)]
        other = [reading("ble", "Keys", None)]
        state = {}
        a = monitor.run(mons, {}, state, heard, now=T0)
        self.assertTrue(state["H5074_0447"]["up"])                  # HA's stale copy ignored
        self.assertEqual([k for _, k, _ in a], ["battery-low"])
        monitor.run(mons, {}, state, None, now=T0 + dt.timedelta(hours=5))   # not asked
        self.assertTrue(state["H5074_0447"]["up"])
        # the scan ran and didn't hear it: gone since its last broadcast at T0
        a = monitor.run(mons, {}, state, other, now=T0 + dt.timedelta(hours=6))
        self.assertEqual([k for _, k, _ in a], ["offline"])
        self.assertIn("6h", a[0][2])

    def test_ble_matches_govee_app_name(self):
        m = mon("Office Thermometer", Check="ble")
        home_rows = [{"Device": "Office Thermometer", "AppNames": "govee=H5101_4670"}]
        rd = monitor.match_reading(m, [], [reading("ble", "H5101_4670", 86)], home_rows)
        self.assertIsNotNone(rd)

    def test_spoofed_ble_name_is_not_trusted(self):
        # A phone renamed 'Front Door' must not feed a cloud monitor or an
        # unmatched ble monitor a battery or presence.
        spoof = [reading("ble", "Front Door", 100)]
        state = {}
        monitor.run([mon("Front Door", Check="cloud", BatteryBelow="20")], {}, state, spoof, now=T0)
        self.assertNotIn("battery", state["Front Door"])
        self.assertIsNone(state["Front Door"].get("up"))
        rd = monitor.match_reading(mon("Front Door", Check="ble"), [], spoof)
        self.assertIsNone(rd)

    def test_suggest_ble(self):
        rds = [reading("ble", "H5074_0447", 100), reading("ble", "H5043_7038", None),
               reading("ble", "Jacob's Keys", None)]
        got = {m["Device"]: m for m, _ in monitor.suggest({}, rds, [])}
        self.assertEqual((got["H5074_0447"]["Check"], got["H5074_0447"]["BatteryBelow"]),
                         ("ble", "20"))
        self.assertEqual(got["H5043_7038"]["BatteryBelow"], "20")
        self.assertNotIn("Jacob's Keys", got)

    def test_ble_keeps_only_smart_home(self):
        for name in ("H5101_4670", "MyQ-D5E", "bhyve_419648", "WaterGuru:92DECB", "TY",
                     "WoSensorTH", "LYWSD03MMC", "Yale Lock"):
            self.assertTrue(connectors.ble_smart_home(name), name)
        for name in ("Jacob's AirPods Pro", "iPhone", "[TV] Samsung", "Tile", "Model Y",
                     "TYPE-C hub"):
            self.assertFalse(connectors.ble_smart_home(name), name)
        # a name a monitor already watches stays, whatever it looks like
        self.assertTrue(connectors.ble_smart_home("Pool Float", keep={"Pool Float"}))

    def test_scan_that_heard_only_phones_still_counts(self):
        # The filter drops everything heard: the scan still ran, so a watched
        # sensor it missed goes offline instead of 'not asked' (fail closed).
        mons = [mon("H5074_0447", Check="ble", OfflineAfter="1h", Match="ble=H5074_0447")]
        state = {}
        monitor.run(mons, {}, state, [reading("ble", "H5074_0447", 90)], now=T0)
        ran = [connectors.ble_scan_ran()]
        a = monitor.run(mons, {}, state, ran, now=T0 + dt.timedelta(hours=2))
        self.assertEqual([k for _, k, _ in a], ["offline"])
        # and the marker is nobody's reading, not even a wildcard match's
        self.assertIsNone(monitor.match_reading(mon("Any", Match="ble=*"), [], ran))
        self.assertEqual(monitor.suggest({}, ran, []), [])


class TestAutoTrack(unittest.TestCase):
    def test_new_smart_home_batteries_are_tracked(self):
        rds = [reading("ha", "Guest Room Ecobee Sensor", 100),
               reading("tuya", "Drain-Valve Controller", 28),
               reading("ble", "H5101_4670", 71),
               reading("ha", "iPhone JC", 70),                  # charged, not changed
               reading("ha", "Kitchen Speaker", None)]          # online only, no battery
        master = {"AA:BB:CC:00:00:01": row("QNAP NAS", "AA:BB:CC:00:00:01")}
        got = {m["Device"]: m for m, _ in monitor.auto_track(master, rds, [])}
        self.assertEqual(set(got), {"Guest Room Ecobee Sensor", "Drain-Valve Controller"})
        self.assertEqual(got["Drain-Valve Controller"]["BatteryBelow"], "20")
        self.assertNotIn("QNAP NAS", got)                       # always-on: not a battery

    def test_bluetooth_auto_track_needs_a_trusted_name(self):
        known = [{"Device": "Humidor", "AppNames": "govee=H5101_4670"}]
        rds = [reading("ble", "H5101_4670", 60),           # home.csv knows it: added
               reading("ble", "H5043_7038", None),          # no level: suggest only
               reading("ble", "H5101", 50),                 # not the full pattern
               reading("ble", "MyQ-D5E", 80)] + \
              [reading("ble", f"H5101_{i:04X}", 60) for i in range(15)]   # a neighbour's flood
        got = [m["Device"] for m, _ in monitor.auto_track({}, rds, [], known)]
        self.assertEqual(got, ["H5101_4670"])
        # the flood is still there for a person to review
        self.assertGreater(len(monitor.suggest({}, rds, [], known)), 10)

    def test_phone_on_the_network_is_not_tracked(self):
        master = {"AA:BB:CC:00:00:01": row("iPhone JC", "AA:BB:CC:00:00:01")}
        got = monitor.auto_track(master, [reading("ha", "iPhone JC", 70)], [])
        self.assertEqual(got, [])

    def test_same_sensor_under_its_home_name_is_not_added_twice(self):
        # Govee's cloud names it H5054_A00A_Washer (monitored), HA's Govee
        # integration names it by its home.csv name: one device, one monitor.
        existing = [mon("H5054_A00A_Washer", Check="cloud", BatteryBelow="20",
                        Match="govee-app=H5054_A00A_Washer")]
        home_rows = [{"Name": "WashRoom Washer Leak Sensor",
                      "AppNames": "govee=H5054_A00A_Washer"}]
        rds = [reading("govee-app", "H5054_A00A_Washer", 85),
               reading("ha", "WashRoom Washer Leak Sensor", 85),
               reading("ha", "Guest Room Ecobee Sensor", 100)]
        got = [m["Device"] for m, _ in monitor.auto_track({}, rds, existing, home_rows)]
        self.assertEqual(got, ["Guest Room Ecobee Sensor"])
        # and through the home row's own name, when the monitor carries it
        existing = [mon("WashRoom Washer Leak Sensor", BatteryBelow="20")]
        rds = [reading("govee-app", "H5054_A00A_Washer", 85)]
        self.assertEqual(monitor.auto_track({}, rds, existing, home_rows), [])

    def test_space_and_underscore_name_one_sensor(self):
        # Bluetooth hears "H5101_4670"; HA's Govee integration says "H5101 4670"
        existing = [mon("H5101_4670", Check="ble", BatteryBelow="20", Match="ble=H5101_4670")]
        rds = [reading("ha", "H5101 4670", 77)]
        self.assertEqual(monitor.auto_track({}, rds, existing), [])

    def test_home_name_of_a_monitored_network_device_is_not_added(self):
        # HA reports the Blink doorbell by its home name; its monitor uses
        # the home row's Device (network) name
        existing = [mon("Blink Doorbell Front", Check="cloud", BatteryBelow="20")]
        home_rows = [{"Device": "Blink Doorbell Front", "Name": "Entry Doorbell",
                      "AppNames": "blink=Doorbell; ha=Entry Doorbell"}]
        rds = [reading("ha", "Entry Doorbell", 100)]
        self.assertEqual(monitor.auto_track({}, rds, existing, home_rows), [])

    def test_untracked_stays_untracked(self):
        # turned off on the Batteries page: its row stays, threshold blank
        off = mon("Guest Room Ecobee Sensor", BatteryBelow="", Check="cloud")
        got = monitor.auto_track({}, [reading("ha", "Guest Room Ecobee Sensor", 100)], [off])
        self.assertEqual(got, [])


def govee_dev(name, sku, settings=None, data=None):
    import json
    return {"deviceName": name, "sku": sku, "device": "AABBCCDDEEFF0011",
            "deviceExt": {"deviceSettings": json.dumps(settings or {}),
                          "lastDeviceData": json.dumps(data or {})}}


class TestGoveeApp(unittest.TestCase):
    def test_leak_sensor_offline_when_hub_is(self):
        rd = connectors.govee_app_reading(govee_dev(
            "H5054_A00A_Washer", "H5054", {"battery": 80},
            {"online": True, "gwonline": False, "lastTime": 1767268800000}))
        self.assertEqual((rd["provider"], rd["pct"], rd["online"]), ("govee-app", 80, False))
        self.assertTrue(rd["seen"].startswith("2026-01-0"))

    def test_leak_sensor_online_no_alert_yet(self):
        rd = connectors.govee_app_reading(govee_dev(
            "H5058_0EB3_AC2", "H5058", {"battery": 15},
            {"online": True, "gwonline": True, "lastTime": 0}))
        self.assertEqual((rd["pct"], rd["online"], rd["seen"]), (15, True, ""))

    def test_bluetooth_thermometer_and_appliance_skipped(self):
        # synced only via a phone: 'offline' and battery may be years old
        self.assertIsNone(connectors.govee_app_reading(govee_dev(
            "Display-Humidor", "H5101", {"battery": 80},
            {"online": False, "tem": 2200, "lastTime": 1729495800000})))
        self.assertIsNone(connectors.govee_app_reading(govee_dev(
            "Smart Ice Maker", "H717D", {}, {"online": False})))
        self.assertIsNone(connectors.govee_app_reading(govee_dev("Lamp", "H6008")))
        self.assertIsNone(connectors.govee_app_reading({"deviceName": "x", "deviceExt": {
            "deviceSettings": "not json", "lastDeviceData": None}}))

    def test_login_asks_for_code(self):
        calls = []

        def fake(path, email, token=None, body=None):
            calls.append(path)
            return {"status": 454, "message": "need code"}
        with mock.patch.object(connectors, "_govee_app_call", fake):
            with self.assertRaises(connectors.GoveeCodeRequired):
                connectors.govee_app_login({"email": "a@example.com", "password": "p"})
            with self.assertRaises(RuntimeError):     # a code given and still 454: rejected
                connectors.govee_app_login({"email": "a@example.com", "password": "p"}, "123")
        self.assertEqual(calls[:2], ["/account/rest/account/v2/login",
                                     "/account/rest/account/v1/verification"])

    def test_devices_relogin_once_on_stale_token(self):
        with tempfile.TemporaryDirectory() as d:
            tok = os.path.join(d, "tok.json")
            with open(tok, "w") as f:
                f.write('{"email": "a@example.com", "token": "old"}')

            def fake(path, email, token=None, body=None):
                if path.endswith("/login"):
                    return {"client": {"token": "new"}}
                if token == "new":
                    return {"data": {"devices": [govee_dev("S", "H5054", {"battery": 50},
                                                           {"online": True, "gwonline": True})]}}
                return {"status": 401, "message": "token expired"}
            with mock.patch.object(connectors, "token_path", lambda p: tok), \
                    mock.patch.object(connectors, "_govee_app_call", fake):
                devs = connectors.govee_app_devices({"email": "a@example.com", "password": "p"})
            self.assertEqual(len(devs), 1)
            with open(tok) as f:
                self.assertIn('"new"', f.read())
            self.assertEqual(os.stat(tok).st_mode & 0o777, 0o600)

    def test_matches_govee_app_name(self):
        home_rows = [{"Device": "Washer Leak", "AppNames": "govee=H5054_A00A_Washer"}]
        rds = [reading("govee-app", "H5054_A00A_Washer", 80)]
        self.assertIsNotNone(monitor.match_reading(mon("Washer Leak"), [], rds, home_rows))

    def test_suggest_leak_sensor_without_battery(self):
        rds = [reading("govee-app", "H5058_5E1B_1", None, online=True)]
        got = {m["Device"]: m for m, _ in monitor.suggest({}, rds, [])}
        m = got["H5058_5E1B_1"]
        self.assertEqual((m["Check"], m["Match"], m["BatteryBelow"]),
                         ("cloud", "govee-app=H5058_5E1B_1", "20"))


class TestSuggest(unittest.TestCase):
    def test_suggestions(self):
        master = {
            "AA:BB:CC:00:00:01": row("QNAP NAS", "AA:BB:CC:00:00:01"),
            "AA:BB:CC:00:00:02": row("Jacob's Mac Studio", "AA:BB:CC:00:00:02"),
            "AA:BB:CC:00:00:03": row("Sam's MacBook Pro", "AA:BB:CC:00:00:03"),
            "AA:BB:CC:00:00:04": row("Front Door Camera", "AA:BB:CC:00:00:04",
                                     apps="blink=Front Door"),
            "AA:BB:CC:00:00:05": row("Wifi Smart Lock", "AA:BB:CC:00:00:05"),
            "AA:BB:CC:00:00:06": row("Old NAS", "AA:BB:CC:00:00:06", status="defunct"),
            "AA:BB:CC:00:00:07": row("Echo Dot with clock", "AA:BB:CC:00:00:07"),
            "AA:BB:CC:00:00:08": row("Shed Camera", "AA:BB:CC:00:00:08", status="defunct",
                                     apps="blink=Shed"),
            "AA:BB:CC:00:00:09": row("Mini Camera", "AA:BB:CC:00:00:09", status="offline"),
            "AA:BB:CC:00:00:0A": row("Patio Door Sensor", "AA:BB:CC:00:00:0A",
                                     apps="tuya=Patio Door Sensor"),
        }
        rds = [reading("blink", "Front Door", "ok"), reading("tuya", "Garage door", "high"),
               reading("blink", "Shed", "ok"), reading("tuya", "Patio Door Sensor", "high")]
        got = {m["Device"]: m for m, _ in monitor.suggest(
            master, rds, [mon("Wifi Smart Lock")], self_macs={"AA:BB:CC:00:00:02"})}
        self.assertEqual(got["QNAP NAS"]["OfflineAfter"], "30m")
        self.assertNotIn("Jacob's Mac Studio", got)         # this machine
        self.assertNotIn("Sam's MacBook Pro", got)       # laptop
        self.assertNotIn("Wifi Smart Lock", got)            # already monitored
        self.assertNotIn("Old NAS", got)                    # defunct
        self.assertNotIn("Echo Dot with clock", got)        # 'clock' is not a lock
        cam = got["Front Door Camera"]
        self.assertEqual((cam["BatteryBelow"], cam["Check"]), ("20", "cloud"))
        lock = got["Garage door"]                          # cloud-only battery device
        self.assertEqual((lock["Check"], lock["Match"]), ("cloud", "tuya=Garage door"))
        # a sleepy battery camera keeps its own name even though it reads defunct
        self.assertEqual(got["Shed Camera"]["Check"], "cloud")
        self.assertNotIn("Shed", got)
        # a battery Wi-Fi sensor is judged by its cloud, never by ping
        self.assertEqual(got["Patio Door Sensor"]["Check"], "cloud")
        # a plugged-in camera already offline comes in switched off
        self.assertEqual((got["Mini Camera"]["Enabled"], got["Mini Camera"]["OfflineAfter"]),
                         ("no", "2h"))
        self.assertEqual(got["QNAP NAS"]["Enabled"], "yes")

    def test_rerun_adds_no_duplicates(self):
        master = {"AA:BB:CC:00:00:01": row("Outside Garbage Door Camera", "AA:BB:CC:00:00:01",
                                           apps="blink=Garbage Door"),
                  "AA:BB:CC:00:00:02": row("Living Room TV Hub", "AA:BB:CC:00:00:02")}
        rds = [reading("blink", "Garbage Door", "ok")]
        first = [m for m, _ in monitor.suggest(master, rds, [])]
        self.assertEqual([m["Device"] for m in first], ["Outside Garbage Door Camera"])
        self.assertEqual(monitor.suggest(master, rds, first), [])


class TestConnectorReadings(unittest.TestCase):
    def test_tuya_level_prefers_label_over_stuck_zero(self):
        st = [{"code": "residual_electricity", "value": 0}, {"code": "battery_state", "value": "high"}]
        self.assertEqual(connectors._tuya_level(st), "high")
        self.assertEqual(connectors._tuya_level([{"code": "battery_percentage", "value": 64}]), 64)
        self.assertEqual(connectors._tuya_level([{"code": "battery_state", "value": "low"}]), "low")
        self.assertIsNone(connectors._tuya_level([{"code": "switch_1", "value": True}]))

    POD = {"pulled": "2026-01-01T09:00", "pods": [{
        "pod_id": 7, "water_body": "Home", "mac": "aabbcc000009",
        "last_connected": "2026-01-01T10:00:00.000Z", "battery_pct": 99.0,
        "battery_status": "GREEN", "battery_left": "6 months left",
        "rssi": -67, "rssi_desc": "Fair", "rssi_time": "2026-01-01T09:55:00.000Z"}]}

    def test_waterguru_pod_reading(self):
        now = dt.datetime(2026, 1, 2, 9, 0, tzinfo=dt.timezone.utc)
        rd, = connectors.waterguru_readings(self.POD, now=now)
        self.assertEqual((rd["provider"], rd["name"], rd["pct"], rd["online"]),
                         ("waterguru", "WaterGuru Pool Sensor", 99, True))
        self.assertEqual(rd["mac"], "AA:BB:CC:00:00:09")       # wifiId has no colons
        self.assertEqual(rd["model"], "pod, signal -67 dBm (Fair)")
        self.assertEqual(rd["seen"], "2026-01-01T10:00:00.000Z")

    def test_waterguru_pod_offline_after_two_days_quiet(self):
        later = dt.datetime(2026, 1, 3, 11, 0, tzinfo=dt.timezone.utc)
        rd, = connectors.waterguru_readings(self.POD, now=later)
        self.assertFalse(rd["online"])
        empty = {"pods": [{"mac": "", "last_connected": "", "battery_pct": None}]}
        rd, = connectors.waterguru_readings(empty)
        self.assertEqual((rd["pct"], rd["online"], rd["mac"]), (None, False, ""))
        self.assertEqual(connectors.waterguru_readings({}), [])

    def test_waterguru_pod_matches_its_network_row_by_mac(self):
        rows = [row("Pool Sensor", "AA:BB:CC:00:00:09", status="offline")]
        rds = connectors.waterguru_readings(self.POD)
        self.assertIsNotNone(monitor.match_reading(mon("Pool Sensor"), rows, rds))

    def test_waterguru_reader_calls_poolhound_with_its_token(self):
        import io
        import json
        seen = {}

        def fake(req, timeout=None):
            seen["url"], seen["auth"] = req.full_url, req.get_header("Authorization")
            return io.BytesIO(json.dumps(self.POD).encode())
        with mock.patch.object(connectors, "_open_account_url", fake):
            got = connectors.battery_waterguru({"url": "https://ph.example/", "token": "t0k"})
        self.assertEqual(seen, {"url": "https://ph.example/api/agent/pod", "auth": "Bearer t0k"})
        self.assertEqual(len(got), 1)


def ha_fixture():
    """A hub with a Zigbee sensor behind it, a SmartThings plug that is gone,
    a lock with a battery, and the Sun (a service, not a device)."""
    devs = [{"id": "hub", "name": "SkyConnect", "manufacturer": "Nabu Casa", "model": "ZBT-1",
             "sw_version": "7.4", "connections": [["mac", "aa:bb:cc:00:00:09"]], "area_id": "lr"},
            {"id": "z1", "name": "zb sensor", "name_by_user": "Casita Sensor", "model": "TS0203",
             "via_device_id": "hub", "area_id": "casita"},
            {"id": "st", "name": "Plug-HDX", "manufacturer": "Samsung"},
            {"id": "lock", "name": "Front Door"},
            {"id": "sun", "name": "Sun", "entry_type": "service"}]
    ents = [{"entity_id": "sensor.hub_rssi", "device_id": "hub", "platform": "zha"},
            {"entity_id": "binary_sensor.casita", "device_id": "z1", "platform": "zha"},
            {"entity_id": "sensor.casita_lqi", "device_id": "z1", "platform": "zha"},
            {"entity_id": "switch.plug", "device_id": "st", "platform": "smartthings"},
            {"entity_id": "sensor.plug_power", "device_id": "st", "platform": "smartthings"},
            {"entity_id": "sensor.plug_old", "device_id": "st", "platform": "smartthings",
             "disabled_by": "user"},
            {"entity_id": "sensor.front_door_battery", "device_id": "lock", "platform": "zwave_js"},
            {"entity_id": "sensor.sun_next_dawn", "device_id": "sun", "platform": "sun"}]
    st = lambda e, v, **a: {"entity_id": e, "state": v, "attributes": a,  # noqa: E731
                            "last_changed": "2026-12-20T10:00:00+00:00"}
    states = [st("sensor.hub_rssi", "-60"), st("binary_sensor.casita", "off"),
              st("sensor.casita_lqi", "unavailable"), st("switch.plug", "unavailable"),
              st("sensor.plug_power", "unknown"),
              st("sensor.front_door_battery", "80", device_class="battery"),
              st("sensor.sun_next_dawn", "2026-12-21T15:00:00+00:00")]
    return states, ents, devs, [{"area_id": "casita", "name": "Casita"}]


class TestHomeAssistantDevices(unittest.TestCase):
    def test_devices_and_integrations(self):
        devs, integ = connectors.ha_devices(*ha_fixture())
        by = {d["name"]: d for d in devs}
        self.assertEqual(sorted(by), ["Casita Sensor", "Front Door", "Plug-HDX", "SkyConnect"])
        c = by["Casita Sensor"]
        self.assertEqual((c["via"], c["model"], c["area"], c["integration"], c["available"],
                          c["unavailable"], c["entities"]),
                         ("SkyConnect", "TS0203", "Casita", "zha", True, 1, 2))
        self.assertEqual((by["SkyConnect"]["firmware"], by["SkyConnect"]["mac"]),
                         ("7.4", "AA:BB:CC:00:00:09"))
        self.assertFalse(by["Plug-HDX"]["available"])      # every enabled entity is down
        self.assertEqual(integ["smartthings"], {"entities": 2, "unavailable": 2, "devices": 1})
        self.assertEqual(integ["zha"], {"entities": 3, "unavailable": 1, "devices": 2})
        self.assertNotIn("sun", integ)                     # a service, not a device

    def test_battery_ha_adds_online_only_readings(self):
        states, ents, devs, _ = ha_fixture()
        with mock.patch.object(connectors, "ha_call", return_value=[states, ents, devs]):
            got = connectors.battery_ha({})
        batt = [r for r in got if not r.get("presence")]
        pres = {r["name"]: r for r in got if r.get("presence")}
        self.assertEqual([(r["name"], r["pct"]) for r in batt], [("Front Door", 80)])
        self.assertEqual(sorted(pres), ["Casita Sensor", "Plug-HDX", "SkyConnect"])
        self.assertIs(pres["Plug-HDX"]["online"], False)
        self.assertIsNone(pres["Plug-HDX"]["pct"])

    def test_online_only_reading_never_displaces_a_battery_reading(self):
        rds = [dict(reading("ha", "Casita Sensor", None, online=True), presence=True),
               reading("tuya", "Casita Sensor", "low", online=False)]
        state = {}
        monitor.run([mon("Casita Sensor", Check="cloud", BatteryBelow="20")], {}, state, rds,
                    now=T0)
        self.assertEqual((state["Casita Sensor"]["battery"]["provider"],
                          state["Casita Sensor"]["up"]), ("tuya", False))

    def test_online_only_reading_answers_when_nothing_else_does(self):
        rds = [dict(reading("ha", "Plug-HDX", None, online=False), presence=True)]
        state = {}
        mons = [mon("Plug-HDX", Check="cloud", OfflineAfter="1h")]
        monitor.run(mons, {}, state, rds, now=T0)
        a = monitor.run(mons, {}, state, rds, now=T0 + dt.timedelta(hours=1))
        self.assertEqual([k for _, k, _ in a], ["offline"])
        self.assertNotIn("battery", state["Plug-HDX"])


if __name__ == "__main__":
    unittest.main()
