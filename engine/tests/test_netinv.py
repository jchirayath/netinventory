"""Unit tests for netinventory pure functions. Run: python -m unittest -v
All fixtures are synthetic (AA:BB:CC / 00:11:22 MACs, 10.x IPs) — no real
network data. AA-prefixed MACs are locally-administered; 00/08-prefixed are
treated as global-OUI for the addressing-bit tests."""
import datetime as dt
import io
import json
import re
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import netinv  # noqa: E402
import connectors  # noqa: E402


class TestMac(unittest.TestCase):
    def test_norm_pads_and_uppercases(self):
        self.assertEqual(netinv.norm_mac("aa:bb:cc:1:2:3"), "AA:BB:CC:01:02:03")
        self.assertEqual(netinv.norm_mac("00-11-22-33-44-05"), "00:11:22:33:44:05")

    def test_norm_empty(self):
        self.assertEqual(netinv.norm_mac(""), "")

    def test_local_admin(self):
        self.assertTrue(netinv.is_local_admin_mac("AA:BB:CC:00:00:01"))   # AA: bit 0x2 set
        self.assertTrue(netinv.is_local_admin_mac("A2:00:00:00:00:01"))   # A2: bit 0x2 set
        self.assertFalse(netinv.is_local_admin_mac("00:11:22:33:44:55"))  # 00: global
        self.assertFalse(netinv.is_local_admin_mac("08:00:27:00:00:01"))  # 08: global

    def test_oui_skips_random_mac(self):
        self.assertEqual(netinv.oui_lookup("AA:BB:CC:00:00:01"), "")  # LA -> no OUI

    def test_oui_resolves_known_prefix(self):
        # 00:00:0C is Cisco's classic OUI — stable in the bundled DB
        self.assertIn("Cisco", netinv.oui_lookup("00:00:0C:12:34:56"))


class TestSubnet(unittest.TestCase):
    def test_prefix_derivation(self):
        self.assertEqual(netinv.subnet_prefix("192.168.1.0/24"), "192.168.1.")
        self.assertEqual(netinv.subnet_prefix("10.0.0.0/24"), "10.0.0.")
        self.assertEqual(netinv.subnet_prefix("172.16.5.0/24"), "172.16.5.")

    def test_is_lan_ip_uses_configured_subnet(self):
        # patch the module-derived prefix to a 10.x net and confirm filtering
        orig = netinv.SUBNET
        try:
            netinv.SUBNET = "10.0.0.0/24"
            self.assertTrue(netinv.is_lan_ip("10.0.0.42"))
            self.assertFalse(netinv.is_lan_ip("10.0.0.255"))
            self.assertFalse(netinv.is_lan_ip("192.168.1.42"))
        finally:
            netinv.SUBNET = orig


class TestSortAndFilter(unittest.TestCase):
    def test_ip_key_orders_numerically(self):
        ips = ["10.0.0.20", "10.0.0.3", "10.0.0.100"]
        self.assertEqual(sorted(ips, key=netinv.ip_key),
                         ["10.0.0.3", "10.0.0.20", "10.0.0.100"])

    def test_ip_key_empty_sorts_last(self):
        self.assertGreater(netinv.ip_key(""), netinv.ip_key("10.0.0.254"))

    def test_better_prefers_meaningful(self):
        self.assertEqual(netinv.better("Acme", ""), "Acme")
        self.assertEqual(netinv.better("N/A", "Acme"), "Acme")
        self.assertEqual(netinv.better("", "Acme"), "Acme")


class TestNameQuality(unittest.TestCase):
    def test_friendly_beats_model_beats_junk(self):
        self.assertEqual(netinv.name_quality(""), 0)
        self.assertEqual(netinv.name_quality("aa:bb:cc:00:00:01"), 1)
        self.assertEqual(netinv.name_quality("wlan0-53"), 1)
        self.assertGreaterEqual(netinv.name_quality("Family Room TV"), 3)
        self.assertGreater(netinv.name_quality("Family Room TV"),
                           netinv.name_quality("wlan0-53"))


class TestLinkBand(unittest.TestCase):
    def test_link_class(self):
        self.assertEqual(netinv.link_class("Ethernet"), "Wired")
        self.assertEqual(netinv.link_class("Wi-Fi 5 GHz"), "Wireless")
        self.assertEqual(netinv.link_class(""), "")

    def test_band(self):
        self.assertEqual(netinv.band("Wi-Fi 2.4 GHz"), "2.4 GHz")
        self.assertEqual(netinv.band("Wi-Fi 5 GHz"), "5 GHz")
        self.assertEqual(netinv.band("Ethernet"), "Ethernet")
        self.assertEqual(netinv.band(""), "")


class TestStatus(unittest.TestCase):
    def test_empty_lastseen_is_defunct(self):
        self.assertEqual(netinv.stale_status(""), "defunct")

    def test_recent_is_offline(self):
        import datetime as dt
        recent = dt.date.today().isoformat()
        self.assertEqual(netinv.stale_status(recent), "offline")

    def test_guest_is_an_unnamed_short_visit(self):
        visit = {"Device": "", "FirstSeen": "2026-11-25T19:41:00", "LastSeen": "2026-11-26"}
        self.assertTrue(netinv.is_guest(visit))
        self.assertFalse(netinv.is_guest(dict(visit, Device="Sam's iPhone")))   # named: yours
        self.assertFalse(netinv.is_guest(dict(visit, FirstSeen="2026-07-14")))    # keeps coming back
        self.assertFalse(netinv.is_guest(dict(visit, FirstSeen="")))              # no history to go on

    def test_guests_retire_sooner(self):
        three_weeks = (dt.date.today() - dt.timedelta(days=21)).isoformat()
        self.assertEqual(netinv.stale_status(three_weeks), "offline")
        self.assertEqual(netinv.stale_status(three_weeks, guest=True), "defunct")
        week = (dt.date.today() - dt.timedelta(days=7)).isoformat()
        self.assertEqual(netinv.stale_status(week, guest=True), "offline")


class TestWifiScan(unittest.TestCase):
    SCAN = (
        "2.4 GHz\t6\tAA:BB:CC:00:00:01\tNeighborNet\t-84 dBm\tb,g,n\tWPA2\n"
        "AA:BB:CC:00:00:02\tMyHomeWiFi\t-61 dBm\tb,g,n\tWPA2\n"
        "11\tAA:BB:CC:00:00:03\t\t-66 dBm\tg,n\tWPA2\n"
    )

    def test_parse_counts_and_fields(self):
        items = netinv.parse_wifi_scan(self.SCAN)
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0]["bssid"], "AA:BB:CC:00:00:01")
        self.assertEqual(items[0]["ssid"], "NeighborNet")
        self.assertEqual(items[0]["rssi"], -84)
        self.assertEqual(items[2]["ssid"], "")  # hidden


class TestRadioMatch(unittest.TestCase):
    def test_exact(self):
        self.assertEqual(netinv.radio_match("AA:BB:CC:00:00:01", {"AA:BB:CC:00:00:01"}),
                         "AA:BB:CC:00:00:01")

    def test_la_bit_flip_same_last5(self):
        # client vs its AP/Direct radio: differ in first octet, share last 5
        self.assertEqual(netinv.radio_match("AE:11:22:33:44:55", {"AC:11:22:33:44:55"}),
                         "AC:11:22:33:44:55")

    def test_small_last_octet_offset(self):
        self.assertEqual(netinv.radio_match("AA:BB:CC:00:00:23", {"AA:BB:CC:00:00:20"}),
                         "AA:BB:CC:00:00:20")

    def test_no_match(self):
        self.assertIsNone(netinv.radio_match("AA:BB:CC:00:00:01", {"00:11:22:33:44:55"}))


class TestRouterParse(unittest.TestCase):
    HTML = (
        'var onlineHostMAC = ["AA:BB:CC:00:00:01"];\n'
        'var onlineHostNameArr = ["living-room-tv"];\n'
        'var offlineHostMAC = ["AA:BB:CC:00:00:09"];\n'
        'var offlineHostNameArr = ["old-thing"];\n'
        "IPv4 Address</b><br/></dd>10.0.0.20<dd><b id='macaddlocnew'>MAC Address"
        "</b><br/></dd>AA:BB:CC:00:00:01"
        "MAC Address</b><br/></dd>AA:BB:CC:00:00:01 lorem "
        "headers='rssi-level'> -72 dBm </td>"
        "headers='connection-type' id=ethcon><span id=ethcon>Wi-Fi 5 GHz</span>"
    )

    def test_parses_online_offline_ip_band(self):
        s = netinv.parse_router_html(self.HTML)
        by_mac = {x["mac"]: x for x in s}
        self.assertIn("AA:BB:CC:00:00:01", by_mac)
        self.assertTrue(by_mac["AA:BB:CC:00:00:01"]["online"])
        self.assertEqual(by_mac["AA:BB:CC:00:00:01"]["ip"], "10.0.0.20")
        self.assertEqual(by_mac["AA:BB:CC:00:00:01"]["link"], "Wi-Fi 5 GHz")
        self.assertFalse(by_mac["AA:BB:CC:00:00:09"]["online"])

    def test_parses_rssi(self):
        by_mac = {x["mac"]: x for x in netinv.parse_router_html(self.HTML)}
        # Wi-Fi client gets its signal; the offline one (no rssi cell) stays None
        self.assertEqual(by_mac["AA:BB:CC:00:00:01"]["rssi"], -72)
        self.assertIsNone(by_mac["AA:BB:CC:00:00:09"]["rssi"])


class TestRouterLoginFailure(unittest.TestCase):
    def test_failed_login_backs_off_without_claiming_a_lockout(self):
        # every gateway page says "locked" somewhere ("Blocked" menu, a
        # translated warning), so that word can't mean the account is locked
        import io
        import tempfile
        page = io.BytesIO(b"<a>Add/Edit Device to be Blocked Alert:</a>")
        opener = mock.Mock()
        opener.open.side_effect = lambda *a, **kw: io.BytesIO(page.getvalue())
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(netinv, "ROUTER_COOKIES", os.path.join(d, "c.txt")), \
                mock.patch.object(netinv, "ROUTER_COOLDOWN_FILE", os.path.join(d, "cd")), \
                mock.patch.object(netinv, "SOURCE_HEALTH", os.path.join(d, "health.json")), \
                mock.patch("urllib.request.build_opener", return_value=opener), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(netinv.router_scan("admin", "wrong"), [])
            self.assertTrue(os.path.exists(os.path.join(d, "cd")))
        self.assertIn("wrong password, or", out.getvalue())
        self.assertNotIn("LOCKED", out.getvalue())


class TestCategorizeGuess(unittest.TestCase):
    def test_categorize(self):
        self.assertEqual(netinv.categorize({"Device": "Blink Mini Camera",
                                            "Hostname": "", "Vendor": ""}),
                         "Camera / Security")
        self.assertEqual(netinv.categorize({"Device": "Ecobee Thermostat",
                                            "Hostname": "", "Vendor": ""}),
                         "Thermostat")

    def test_categorize_prefers_home_type(self):
        import tempfile
        import home
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "home.csv")
            home.write_csv(path, home.HOME_FIELDS, [
                {"Device": "Kitchen", "Room": "Kitchen", "Type": "switch", "Name": "Kitchen"},
                {"Device": "Gas sensor", "Room": "Garage", "Type": "sensor", "Name": "Gas"},
                {"Device": "Pool Center", "Room": "Pool", "Type": "pool", "Name": "Pool"},
                {"Device": "Odd", "Room": "Office", "Type": "air_purifier", "Name": "Odd"},
                {"Device": "Watch-4310", "Room": "TODO", "Type": "TODO", "Name": ""},
                # Type beats a misleading keyword ("cam" in the name).
                {"Device": "Camden Plug", "Room": "Office", "Type": "plug", "Name": "Plug"},
                # Broad types: keywords win, the type only fills a blank.
                {"Device": "iPhone JC", "Room": "TODO", "Type": "network", "Name": ""},
                {"Device": "Ice Maker", "Room": "Kitchen", "Type": "appliance", "Name": "Ice"},
                {"Device": "ur mom (3)", "Room": "Yshoo", "Type": "network", "Name": "",
                 "Description": "iPhone or MacBook"},
            ])
            row = lambda n, v="Tuya Smart": {"Device": n, "Hostname": n, "Vendor": v}  # noqa: E731
            with mock.patch.object(netinv, "HOME_CSV", path):
                self.assertEqual(netinv.categorize(row("Kitchen")), "Smart Plug / Switch")
                self.assertEqual(netinv.categorize(row("Gas sensor")), "Sensor")
                self.assertEqual(netinv.categorize(row("Pool Center")), "Pool")
                self.assertEqual(netinv.categorize(row("Odd")), "Air Purifier")
                self.assertEqual(netinv.categorize(row("Camden Plug")), "Smart Plug / Switch")
                self.assertEqual(netinv.categorize(row("iPhone JC", "")), "Phone / Tablet")
                self.assertEqual(netinv.categorize(row("Ice Maker", "Espressif")), "Appliance")
                # The board Description feeds the keywords too.
                self.assertEqual(netinv.categorize(row("ur mom (3)", "")), "Phone / Tablet")
                # TODO type falls back to keywords.
                self.assertEqual(netinv.categorize(row("Watch-4310", "")), "Phone / Tablet")
                # Unlisted device: keywords as before.
                self.assertEqual(netinv.categorize(row("Blink Mini", "")), "Camera / Security")

    def test_guess_type_from_port(self):
        g = netinv.guess_type("Apple", {"ports": [62078], "services": ["62078:iphone-sync"]})
        self.assertIn("iPhone", g)


class TestEventsRetention(unittest.TestCase):
    def test_prune_drops_old_keeps_recent(self):
        import csv
        import datetime as dt
        import tempfile
        old = (dt.date.today() - dt.timedelta(days=400)).isoformat() + "T10:00:00"
        new = dt.date.today().isoformat() + "T10:00:00"
        fd, path = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        with open(path, "w", newline="") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(["Timestamp", "Event", "MAC"])
            w.writerow([old, "join", "AA:BB:CC:00:00:01"])
            w.writerow([new, "join", "AA:BB:CC:00:00:02"])
        orig_log, orig_days = netinv.EVENTS_LOG, netinv.EVENTS_RETENTION_DAYS
        try:
            netinv.EVENTS_LOG, netinv.EVENTS_RETENTION_DAYS = path, 365
            netinv.prune_events()
            with open(path, newline="") as f:
                rows = list(csv.reader(f, delimiter=";"))
        finally:
            netinv.EVENTS_LOG, netinv.EVENTS_RETENTION_DAYS = orig_log, orig_days
            os.remove(path)
        macs = [r[2] for r in rows[1:]]
        self.assertIn("AA:BB:CC:00:00:02", macs)     # recent kept
        self.assertNotIn("AA:BB:CC:00:00:01", macs)  # old pruned


class TestHistory(unittest.TestCase):
    MAC = "AA:BB:CC:00:00:40"
    NOW = __import__("datetime").datetime(2026, 11, 21, 14, 0, 0)

    def hist(self, lines, status="offline", **kw):
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w") as f:
            f.write("Timestamp;Event;MAC;IP;Vendor;Hostname;Band;Device;Source\n")
            for ts, ev, mac in lines:
                f.write(f"{ts};{ev};{mac};10.0.0.20;;;;;scan\n")
        master = {self.MAC: {"Status": status, "Device": "Pool sensor", "IP": "10.0.0.20",
                             "FirstSeen": "2026-06-29T20:26:26", "LastSeen": "2026-11-21"}}
        try:
            with mock.patch.object(netinv, "EVENTS_LOG", path):
                return netinv.api_history(self.MAC, now=self.NOW, master=master, **kw)
        finally:
            os.unlink(path)

    def test_short_visits_become_spans(self):
        h = self.hist([("2026-10-01T10:00:00", "leave", self.MAC),     # before the window
                       ("2026-11-12T11:41:39", "back", self.MAC),
                       ("2026-11-12T11:43:45", "leave", self.MAC),
                       ("2026-11-21T13:42:00", "back", "AA:BB:CC:00:00:41"),   # another device
                       ("2026-11-21T13:42:03", "back", self.MAC),
                       ("2026-11-21T13:45:00", "leave", self.MAC)])
        self.assertEqual(h["spans"], [["2026-11-12T11:41:39", "2026-11-12T11:43:45"],
                                      ["2026-11-21T13:42:03", "2026-11-21T13:45:00"]])
        self.assertEqual(h["stats"]["visits"], 2)
        self.assertEqual(h["stats"]["median_visit_s"], 177.0)
        self.assertEqual([e["Timestamp"] for e in h["events"]][:2],
                         ["2026-11-21T13:45:00", "2026-11-21T13:42:03"])
        self.assertEqual(h["device"], "Pool sensor")

    def test_online_through_the_window_and_still_on(self):
        h = self.hist([("2026-09-01T08:00:00", "join", self.MAC)], status="online")
        self.assertEqual(h["spans"], [["2026-10-22T14:00:00", None]])
        self.assertEqual(h["stats"]["online_pct"], 100.0)
        self.assertEqual(h["stats"]["visits"], 0)

    def test_first_move_in_window_tells_the_state_before(self):
        h = self.hist([("2026-11-20T09:00:00", "leave", self.MAC)])
        self.assertEqual(h["spans"], [["2026-10-22T14:00:00", "2026-11-20T09:00:00"]])

    def test_no_events_uses_current_status(self):
        self.assertEqual(self.hist([], status="offline")["spans"], [])
        self.assertEqual(self.hist([], status="online")["spans"], [["2026-10-22T14:00:00", None]])

    def test_bad_mac(self):
        self.assertIsNone(netinv.api_history("nope", master={}))

    def test_pages_carry_the_theme_and_header(self):
        for page, active in ((netinv._DASHBOARD, "devices"), (netinv._ROOMS_PAGE, "rooms"),
                             (netinv._BATTERY_PAGE, "batteries"), (netinv._TRAFFIC_PAGE, "traffic")):
            html = netinv.render_page(page, active)
            self.assertNotIn("__THEME__", html)
            self.assertIn("--accent:#2dd4bf", html)
            icon = re.search(r'rel=icon href="(data:image/svg\+xml,[^"]*)">', html)
            self.assertTrue(icon)
            self.assertNotIn("<", icon.group(1))       # nothing spills out of the href
            self.assertEqual(html.count('id="niG"'), 1)
            self.assertIn("<header class=top>", html)
            self.assertEqual(html.count("aria-current=page"), 1)
            self.assertNotIn('class=btn href="rooms"', html)


class TestAlerts(unittest.TestCase):
    def _row(self, **kw):
        base = {"Device": "", "MAC": "AA:BB:CC:00:00:01", "IP": "10.0.0.5",
                "Vendor": "", "Hostname": "", "Link": "", "Status": "online",
                "FirstSeen": "2000-01-01", "LastSeen": "2000-01-01"}
        base.update(kw)
        return base

    def test_unknown_online_flagged(self):
        master = {"m": self._row()}  # online, no vendor, unnamed
        alerts = netinv.evaluate_alerts(master)
        self.assertTrue(any(a["rule"] == "unknown-online" for a in alerts))

    def test_named_wired_device_no_high_alert(self):
        master = {"m": self._row(Device="Office PC", Vendor="Intel", Status="online")}
        alerts = netinv.evaluate_alerts(master)
        self.assertFalse(any(a["severity"] == "high" for a in alerts))

    def test_severity_sort(self):
        master = {"a": self._row(Device="X", Status="offline"),   # low
                  "b": self._row()}                                # high
        sevs = [a["severity"] for a in netinv.evaluate_alerts(master)]
        self.assertEqual(sevs, sorted(sevs, key=lambda s: {"high": 0, "med": 1, "low": 2}[s]))

    def test_weak_signal_alert_fires_with_rssi(self):
        master = {"m": self._row(Device="Laptop", Vendor="Intel",
                                 Link="Wi-Fi 5 GHz", Status="online", RSSI="-80")}
        alerts = netinv.evaluate_alerts(master)
        weak = [a for a in alerts if a["rule"] == "weak-signal"]
        self.assertEqual(len(weak), 1)
        self.assertEqual(weak[0]["rssi"], -80)

    def test_weak_signal_alert_ignores_good_and_offline(self):
        master = {"good": self._row(MAC="AA:BB:CC:00:00:02", Link="Wi-Fi 5 GHz",
                                    Status="online", RSSI="-55"),
                  "off": self._row(MAC="AA:BB:CC:00:00:03", Link="Wi-Fi 5 GHz",
                                   Status="offline", RSSI="-88")}
        alerts = netinv.evaluate_alerts(master)
        self.assertFalse(any(a["rule"] == "weak-signal" for a in alerts))

    def test_rssi_of_parses_and_defaults(self):
        self.assertEqual(netinv.rssi_of({"RSSI": "-80"}), -80)
        self.assertIsNone(netinv.rssi_of({"RSSI": ""}))
        self.assertIsNone(netinv.rssi_of({}))
        self.assertEqual(netinv.rssi_label(-80), "-80 dBm (weak)")
        self.assertEqual(netinv.rssi_label(None), "")


class TestApi(unittest.TestCase):
    def _master(self):
        def row(**kw):
            base = {"Device": "", "MAC": "AA:BB:CC:00:00:01", "IP": "10.0.0.5",
                    "Vendor": "", "Hostname": "", "Link": "Ethernet",
                    "Status": "online", "FirstSeen": "2026-01-01",
                    "LastSeen": "2026-01-01", "Source": "scan", "Notes": ""}
            base.update(kw)
            return base
        return {"a": row(Device="Office PC", IP="10.0.0.9"),
                "b": row(MAC="AA:BB:CC:00:00:02", IP="10.0.0.2", Status="offline",
                         Link="Wi-Fi 5 GHz")}

    def test_devices_sorted_and_enriched(self):
        d = netinv.api_devices(self._master())
        self.assertEqual([x["IP"] for x in d], ["10.0.0.2", "10.0.0.9"])  # IP-sorted
        self.assertIn("category", d[0])
        self.assertIn("band", d[0])

    def test_signal_class_buckets(self):
        self.assertEqual(netinv.signal_class(-55), "good")
        self.assertEqual(netinv.signal_class(-67), "good")
        self.assertEqual(netinv.signal_class(-70), "fair")
        self.assertEqual(netinv.signal_class(-80), "weak")
        self.assertEqual(netinv.signal_class(None), "")

    def test_devices_expose_rssi_and_signal(self):
        m = self._master()
        m["b"]["RSSI"] = "-80"          # the Wi-Fi device
        d = {x["MAC"]: x for x in netinv.api_devices(m)}
        wifi = d["AA:BB:CC:00:00:02"]
        self.assertEqual(wifi["rssi"], -80)
        self.assertEqual(wifi["signal"], "weak")
        wired = d["AA:BB:CC:00:00:01"]  # no RSSI -> null / no bucket
        self.assertIsNone(wired["rssi"])
        self.assertEqual(wired["signal"], "")

    def test_summary_counts(self):
        s = netinv.api_summary(self._master())
        self.assertEqual(s["total"], 2)
        self.assertEqual(s["online"], 1)
        self.assertEqual(s["by_band"].get("5 GHz"), 1)
        self.assertEqual(s["by_band"].get("Ethernet"), 1)

    def test_last_seen_to_the_minute_from_the_join_history(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "events.csv")
            with open(log, "w") as f:
                f.write("Timestamp;Event;MAC;IP;Vendor;Hostname;Band;Device;Source\n"
                        "2025-12-31T09:00:00;join;aa:bb:cc:00:00:02;;;;;;scan\n"
                        "2026-01-01T23:15:42;leave;AA:BB:CC:00:00:02;;;;;;scan\n"
                        "2025-12-30T08:00:00;leave;AA:BB:CC:00:00:01;;;;;;scan\n")
            with mock.patch.object(netinv, "EVENTS_LOG", log):
                devs = {x["MAC"]: x for x in netinv.api_devices(self._master())}
        self.assertEqual(devs["AA:BB:CC:00:00:02"]["last_seen_at"], "2026-01-01T23:15:42")
        # LastSeen (2026-01-01) is newer than its last event: the date wins
        self.assertEqual(devs["AA:BB:CC:00:00:01"]["last_seen_at"], "2026-01-01")

    def test_room_board_last_seen_is_the_latest_of_its_macs(self):
        import tempfile
        m = self._master()
        m["b"].update(Device="Office PC", LastSeen="2025-12-01")   # the PC's Wi-Fi MAC
        board = {"devices": [{"id": "Office PC", "macs": ["AA:BB:CC:00:00:01", "aa:bb:cc:00:00:02"]},
                             {"id": "Hue sensor", "macs": []}]}
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "events.csv")
            with open(log, "w") as f:
                f.write("Timestamp;Event;MAC;IP;Vendor;Hostname;Band;Device;Source\n"
                        "2026-01-01T07:30:00;leave;AA:BB:CC:00:00:01;;;;;;scan\n")
            with mock.patch.object(netinv, "EVENTS_LOG", log):
                netinv.board_last_seen(board, m)
        self.assertEqual(board["devices"][0]["last_seen_at"], "2026-01-01T07:30:00")
        self.assertEqual(board["devices"][1]["last_seen_at"], "")

    def test_pages_share_the_last_seen_formatter(self):
        for page, name in ((netinv._DASHBOARD, "devices"), (netinv._ROOMS_PAGE, "rooms")):
            html = netinv.render_page(page, name)
            self.assertEqual(html.count("function seenAt("), 1, name)
            self.assertGreater(html.count("seenAt("), 1, name)               # and uses it

    def test_both_pages_share_the_device_dialog(self):
        for page, name in ((netinv._DASHBOARD, "devices"), (netinv._ROOMS_PAGE, "rooms")):
            html = netinv.render_page(page, name)
            self.assertEqual(html.count("async function showHistory("), 1, name)
            self.assertEqual(html.count("<dialog id=hv>"), 1, name)
            self.assertIn("#hv dl.facts", html, name)
            self.assertNotIn("__HIST", html, name)
        self.assertIn("showCard(d)", netinv._ROOMS_PAGE)       # a card click opens it

    def test_guest_flag_and_count(self):
        m = self._master()            # "b" is unnamed and seen on one day only
        d = {x["MAC"]: x for x in netinv.api_devices(m)}
        self.assertTrue(d["AA:BB:CC:00:00:02"]["guest"])
        self.assertFalse(d["AA:BB:CC:00:00:01"]["guest"])
        self.assertEqual(netinv.api_summary(m)["guests"], 1)
        m["b"]["Status"] = "defunct"  # retired guests aren't counted
        self.assertEqual(netinv.api_summary(m)["guests"], 0)


class TestMdns(unittest.TestCase):
    """mDNS/DNS-SD parsing and its fill-only vendor merge (synthetic packets)."""
    import struct as _struct

    def _lan_ip(self):
        # a valid host IP under whatever subnet is configured (default .9)
        oct3 = [int(x) for x in netinv.subnet_prefix().split(".") if x]
        return oct3 + [9]

    def _resp(self):
        """A response carrying A + SRV(compressed target) + TXT + PTR for one
        AirPlay instance 'Living Room' (model AppleTV6,2) on the LAN subnet."""
        st = self._struct
        buf = bytearray(st.pack(">HHHHHH", 0, 0x8400, 0, 4, 0, 0))
        a_off = len(buf)
        buf += netinv._dns_encode_name("appletv.local")
        buf += st.pack(">HHIH", 1, 1, 120, 4) + bytes(self._lan_ip())         # A
        inst = "DEADBEEF1234@Living Room._airplay._tcp.local"
        buf += netinv._dns_encode_name(inst)
        srv = st.pack(">HHH", 0, 0, 7000) + st.pack(">H", 0xC000 | a_off)      # SRV
        buf += st.pack(">HHIH", 33, 1, 120, len(srv)) + srv
        buf += netinv._dns_encode_name(inst)
        txt = b"\x0dmd=AppleTV6,2\x11fn=Living Room TV"                        # TXT
        buf += st.pack(">HHIH", 16, 1, 120, len(txt)) + txt
        buf += netinv._dns_encode_name("_airplay._tcp.local")
        ptr = netinv._dns_encode_name(inst)                                    # PTR
        buf += st.pack(">HHIH", 12, 1, 120, len(ptr)) + ptr
        return bytes(buf)

    def test_parse_links_a_srv_txt(self):
        a, srv, txt, inst = {}, {}, {}, {}
        netinv._parse_mdns(self._resp(), a, srv, txt, inst)
        self.assertEqual(a.get("appletv.local"),
                         ".".join(str(o) for o in self._lan_ip()))
        key = "deadbeef1234@living room._airplay._tcp.local"
        self.assertEqual(srv.get(key), "appletv.local")
        self.assertEqual(txt[key]["md"], "AppleTV6,2")
        self.assertEqual(txt[key]["fn"], "Living Room TV")

    def test_parse_collects_srv_port(self):
        a, srv, txt, inst, ports = {}, {}, {}, {}, {}
        netinv._parse_mdns(self._resp(), a, srv, txt, inst, ports)
        self.assertEqual(ports["deadbeef1234@living room._airplay._tcp.local"], 7000)

    def test_truncated_srv_does_not_raise(self):
        st = self._struct
        buf = st.pack(">HHHHHH", 0, 0x8400, 0, 1, 0, 0) + netinv._dns_encode_name("x.local")
        buf += st.pack(">HHIH", 33, 1, 120, 8) + b"\x00\x00"      # claims 8 bytes, has 2
        netinv._parse_mdns(buf, {}, {}, {}, {}, {})

    def test_spotify_generic_labels_are_junk(self):
        for n in ("SpotifyConnect", "SpotifyConnect #4", "SpotifyConnect (2)",
                  "StreamSpotifyConnect"):
            self.assertEqual(netinv.name_quality(n), 1, n)
        self.assertEqual(netinv.name_quality("Amazon Echo Dot with clock"), 3)

    def test_spotify_getinfo_name_or_brand_model(self):
        import http.server
        import json
        import threading
        replies = {"/a": {"remoteName": "", "brandDisplayName": "Amazon",
                          "modelDisplayName": "Echo_Dot_with_clock"},
                   "/b": {"remoteName": "Onkyo  TX-NR676", "brandDisplayName": "ONKYO",
                          "modelDisplayName": "TX-NR676"},
                   "/c": {"remoteName": "", "brandDisplayName": "", "modelDisplayName": ""},
                   "/d": ["not", "a", "dict"]}

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                body = json.dumps(replies[self.path.split("?")[0]]).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        try:
            with mock.patch.object(netinv, "is_lan_ip", return_value=True):
                targets = {k: ("127.0.0.1", port, k) for k in replies}
                targets["/e"] = ("127.0.0.1", port, "/x?y=../z")     # unsafe path: skipped
                got = netinv._spotify_names(targets)
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(got, {"/a": ("Amazon Echo Dot with clock", "Echo Dot with clock"),
                               "/b": ("Onkyo TX-NR676", "TX-NR676")})

    def test_auto_name_numbers_look_alikes(self):
        m = {}
        for i, (dev, host) in enumerate([("Amazon Echo Dot", "x"), ("", "Amazon Echo Dot"),
                                         ("", "Amazon Echo Dot"), ("Mine", "Amazon Echo Show")]):
            mac = f"AA:BB:CC:00:00:0{i}"
            m[mac] = dict({k: "" for k in netinv.FIELDS}, MAC=mac, Device=dev, Hostname=host)
        self.assertEqual(netinv.auto_name(m), 2)
        self.assertEqual([r["Device"] for r in m.values()],
                         ["Amazon Echo Dot", "Amazon Echo Dot 2", "Amazon Echo Dot 3", "Mine"])

    def test_clean_model_rejects_numeric_metadata(self):
        self.assertEqual(netinv._clean_model("0,1,2"), "")   # _raop metadata list
        self.assertEqual(netinv._clean_model("AppleTV6,2"), "AppleTV6,2")

    def test_looks_like_id(self):
        self.assertTrue(netinv._looks_like_id("B61A2CDE8909DB5D-7BCE5BF6DAF65E9A"))
        self.assertTrue(netinv._looks_like_id("76aae0d3-a313-504f-9a9b-ccf7497a927f"))
        self.assertFalse(netinv._looks_like_id("Living Room"))
        self.assertFalse(netinv._looks_like_id("Epson837"))

    def test_model_fills_empty_vendor_only(self):
        # empty vendor -> model fills it
        m = {"AA:BB:CC:00:00:01": {k: "" for k in netinv.FIELDS}}
        m["AA:BB:CC:00:00:01"]["MAC"] = "AA:BB:CC:00:00:01"
        netinv.merge(m, [{"mac": "AA:BB:CC:00:00:01", "ip": "10.0.0.5",
                          "vendor": "", "model": "Mac15,11", "hostname": "Studio",
                          "source": "mdns", "online": True}])
        self.assertEqual(m["AA:BB:CC:00:00:01"]["Vendor"], "Mac15,11")

    def test_model_never_clobbers_oui_vendor(self):
        # real OUI vendor present -> model must NOT overwrite it
        m = {"00:11:22:33:44:55": {k: "" for k in netinv.FIELDS}}
        m["00:11:22:33:44:55"].update(MAC="00:11:22:33:44:55", Vendor="Apple, Inc.")
        netinv.merge(m, [{"mac": "00:11:22:33:44:55", "ip": "10.0.0.6",
                          "vendor": "", "model": "AppleTV6,2", "hostname": "Den",
                          "source": "mdns", "online": True}])
        self.assertEqual(m["00:11:22:33:44:55"]["Vendor"], "Apple, Inc.")


class TestStaleIpRelease(unittest.TestCase):
    OLD, NEW, BRIDGE = "AA:BB:CC:00:00:01", "AA:BB:CC:00:00:02", "AA:BB:CC:00:00:03"

    def master(self):
        def row(mac, **kw):
            return dict({k: "" for k in netinv.FIELDS}, MAC=mac, **kw)
        return {self.OLD: row(self.OLD, Device="Old Phone", IP="10.0.0.9", Status="offline",
                              LastSeen=dt.date.today().isoformat(), Notes="kid's phone"),
                self.NEW: row(self.NEW, Device="Ice Maker", IP="10.0.0.4")}

    def sight(self, mac, ip, online=True):
        return {"mac": mac, "ip": ip, "vendor": "", "hostname": "", "source": "router",
                "online": online}

    def test_new_holder_takes_the_ip_and_the_old_row_notes_it(self):
        m = self.master()
        netinv.merge(m, [self.sight(self.NEW, "10.0.0.9")], guard=False)
        self.assertEqual(m[self.NEW]["IP"], "10.0.0.9")
        self.assertEqual(m[self.OLD]["IP"], "")
        self.assertEqual(m[self.OLD]["Notes"], "last IP 10.0.0.9 (now Ice Maker); kid's phone")

    def test_router_still_listing_the_old_lease_does_not_bring_it_back(self):
        m = self.master()
        for _ in range(2):                     # and the note doesn't pile up
            netinv.merge(m, [self.sight(self.NEW, "10.0.0.9"),
                             self.sight(self.OLD, "10.0.0.9", online=False)], guard=False)
        self.assertEqual(m[self.OLD]["IP"], "")
        self.assertEqual(m[self.OLD]["Notes"].count("last IP"), 1)

    def test_online_rows_and_unclaimed_ips_are_left_alone(self):
        m = self.master()
        m[self.BRIDGE] = dict(m[self.NEW], MAC=self.BRIDGE, Device="Mesh Bridge")
        netinv.merge(m, [self.sight(self.NEW, "10.0.0.4"), self.sight(self.BRIDGE, "10.0.0.4")],
                     guard=False)
        self.assertEqual((m[self.NEW]["IP"], m[self.BRIDGE]["IP"]), ("10.0.0.4", "10.0.0.4"))
        self.assertEqual((m[self.OLD]["IP"], m[self.OLD]["Notes"]), ("10.0.0.9", "kid's phone"))

    def test_offline_only_the_one_seen_last_keeps_it(self):
        m = self.master()
        m[self.NEW].update(IP="10.0.0.9", Status="offline", LastSeen="2026-12-29")
        m[self.OLD]["LastSeen"] = "2026-12-20"
        m[self.BRIDGE] = dict(m[self.NEW], MAC=self.BRIDGE, Device="Gone", LastSeen="2026-12-29",
                              Forgotten="2026-12-29")         # forgotten never wins a tie
        out = netinv.release_stale_ips(m, set())
        self.assertEqual(m[self.NEW]["IP"], "10.0.0.9")
        self.assertEqual((m[self.OLD]["IP"], m[self.BRIDGE]["IP"]), ("", ""))
        self.assertEqual(m[self.OLD]["Notes"], "last IP 10.0.0.9 (later Ice Maker); kid's phone")
        self.assertEqual(len(out), 2)

    def test_offline_tie_goes_to_the_newer_device_and_later_becomes_now(self):
        m = self.master()
        m[self.NEW].update(IP="10.0.0.9", Status="offline", LastSeen=m[self.OLD]["LastSeen"],
                           FirstSeen="2026-12-01")
        m[self.OLD]["FirstSeen"] = "2026-06-01"
        netinv.release_stale_ips(m, set())
        self.assertEqual((m[self.NEW]["IP"], m[self.OLD]["IP"]), ("10.0.0.9", ""))
        m[self.OLD]["IP"] = "10.0.0.9"           # the gateway lists its old lease again
        netinv.release_stale_ips(m, {self.NEW})
        self.assertEqual(m[self.OLD]["Notes"], "last IP 10.0.0.9 (now Ice Maker); kid's phone")

    def hint(self, mac, ip):
        return {"mac": mac, "ip": ip, "vendor": "", "hostname": "", "source": "scan",
                "online": False, "hint": True}

    def test_a_silent_arp_entry_moves_the_ip_but_not_the_status(self):
        m = self.master()                         # a sleepy camera that moved .9 -> .12
        netinv.merge(m, [self.sight(self.NEW, "10.0.0.4"),
                         self.sight(self.OLD, "10.0.0.9", online=False),   # its old lease
                         self.hint(self.OLD, "10.0.0.12")], guard=False)
        self.assertEqual((m[self.OLD]["IP"], m[self.OLD]["Status"]), ("10.0.0.12", "offline"))

    def test_a_hint_never_creates_a_device(self):
        m = self.master()
        netinv.merge(m, [self.sight(self.NEW, "10.0.0.4"), self.hint("AA:BB:CC:00:00:77", "10.0.0.77")],
                     guard=False)
        self.assertNotIn("AA:BB:CC:00:00:77", m)

    def test_offline_shared_ip_goes_to_the_arp_entry_before_the_date(self):
        m = self.master()
        m[self.NEW].update(IP="10.0.0.9", Status="offline", LastSeen="2026-12-29")
        m[self.OLD]["LastSeen"] = "2026-12-27"   # seen earlier, but ARP says .9 is its now
        netinv.release_stale_ips(m, set(), {self.OLD: "10.0.0.9"})
        self.assertEqual((m[self.OLD]["IP"], m[self.NEW]["IP"]), ("10.0.0.9", ""))
        self.assertTrue(m[self.NEW]["Notes"].startswith("last IP 10.0.0.9 (later Old Phone)"))

    def test_getting_the_ip_back_clears_its_last_ip_note(self):
        m = self.master()
        m[self.OLD]["Notes"] = "last IP 10.0.0.9 (later Lamp); kid's phone"
        netinv.release_stale_ips(m, set())
        self.assertEqual(m[self.OLD]["Notes"], "kid's phone")

    def test_moving_again_replaces_the_note(self):
        m = self.master()
        m[self.OLD]["Notes"] = "last IP 10.0.0.7 (now Lamp); kid's phone"
        m[self.OLD]["IP"] = "10.0.0.9"
        netinv.merge(m, [self.sight(self.NEW, "10.0.0.9")], guard=False)
        self.assertEqual(m[self.OLD]["Notes"], "last IP 10.0.0.9 (now Ice Maker); kid's phone")


class TestSlowSweep(unittest.TestCase):
    def test_pings_only_addresses_missing_from_arp(self):
        with mock.patch.object(netinv, "SUBNET", "10.0.0.0/29"), \
                mock.patch.object(netinv.sys, "platform", "darwin"), \
                mock.patch.object(netinv.subprocess, "Popen") as popen:
            netinv.slow_sweep({"10.0.0.1", "10.0.0.6"})
        argv = [c.args[0] for c in popen.call_args_list]
        self.assertEqual([a[-1] for a in argv], ["10.0.0.2", "10.0.0.3", "10.0.0.4", "10.0.0.5"])
        self.assertEqual(argv[0][:5], ["ping", "-c", "1", "-t", "3"])

    def test_skips_big_networks(self):
        with mock.patch.object(netinv, "SUBNET", "10.0.0.0/16"), \
                mock.patch.object(netinv.subprocess, "Popen") as popen:
            netinv.slow_sweep(set())
        popen.assert_not_called()


class TestForget(unittest.TestCase):
    @staticmethod
    def row(mac, status, **kw):
        return {**{k: "" for k in netinv.FIELDS}, "MAC": mac, "Status": status, **kw}

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.patches = [mock.patch.object(netinv, n, os.path.join(d, f)) for n, f in
                        (("MASTER", "devices.csv"), ("EVENTS_LOG", "events.csv"))]
        self.patches.append(mock.patch.object(netinv, "write_reports", lambda m: None))
        for p in self.patches:
            p.start()
        netinv.save_master({
            "AA:BB:CC:00:00:01": self.row("AA:BB:CC:00:00:01", "defunct", Device="Old Plug",
                                          LastSeen="2026-01-01"),
            "AA:BB:CC:00:00:02": self.row("AA:BB:CC:00:00:02", "offline", Device="Lamp",
                                          LastSeen="2026-11-20")})

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_forget_hides_a_defunct_device_everywhere(self):
        code, body = netinv.forget_device("aa:bb:cc:00:00:01", today="2026-11-21")
        self.assertEqual((code, body["forgotten"]), (200, "2026-11-21"))
        master = netinv.load_master()
        self.assertEqual(master["AA:BB:CC:00:00:01"]["Forgotten"], "2026-11-21")   # kept, for sync
        self.assertNotIn("AA:BB:CC:00:00:01", netinv.shown(master))
        macs = {d["MAC"] for d in netinv.api_payload("/api/devices")}
        self.assertEqual(macs, {"AA:BB:CC:00:00:02"})
        self.assertEqual(netinv.api_payload("/api/summary")["total"], 1)

    def test_only_defunct_devices_can_be_forgotten(self):
        code, body = netinv.forget_device("AA:BB:CC:00:00:02")
        self.assertEqual(code, 409)
        self.assertIn("offline", body["error"])
        self.assertEqual(netinv.forget_device("AA:BB:CC:00:00:99")[0], 404)
        self.assertEqual(netinv.load_master()["AA:BB:CC:00:00:02"]["Forgotten"], "")

    def test_a_forgotten_device_that_returns_is_shown_again(self):
        netinv.forget_device("AA:BB:CC:00:00:01")
        master = netinv.load_master()
        netinv.merge(master, [{"mac": "AA:BB:CC:00:00:01", "ip": "10.0.0.8", "vendor": "",
                               "hostname": "", "source": "arp", "online": True}])
        self.assertEqual(master["AA:BB:CC:00:00:01"]["Forgotten"], "")
        self.assertEqual(master["AA:BB:CC:00:00:01"]["Device"], "Old Plug")


class TestSaveKeepsConcurrentEdits(unittest.TestCase):
    def test_a_rename_made_during_a_scan_survives_its_save(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(netinv, "MASTER", os.path.join(d, "devices.csv")):
            row = lambda mac, dev="", ip="": {**{k: "" for k in netinv.FIELDS},  # noqa: E731
                                             "MAC": mac, "Device": dev, "IP": ip}
            netinv.save_master({"AA:00:00:00:00:01": row("AA:00:00:00:00:01", "", "10.0.0.1"),
                                "AA:00:00:00:00:02": row("AA:00:00:00:00:02", "Old")})
            scan = netinv.load_master()                  # a long scan loads...
            base = netinv.user_snapshot(scan)
            board = netinv.load_master()                 # ...meanwhile the board renames,
            board["AA:00:00:00:00:02"]["Device"] = "New Name"
            board["AA:00:00:00:00:03"] = row("AA:00:00:00:00:03", "Added")   # and `name` adds
            netinv.save_master(board)
            scan["AA:00:00:00:00:01"]["Device"] = "Auto"  # the scan fills a blank
            scan["AA:00:00:00:00:01"]["Status"] = "online"
            netinv.save_master(scan, base)
            got = {m: (r["Device"], r["Status"]) for m, r in netinv.load_master().items()}
        self.assertEqual(got, {"AA:00:00:00:00:01": ("Auto", "online"),
                               "AA:00:00:00:00:02": ("New Name", ""),
                               "AA:00:00:00:00:03": ("Added", "")})

    def test_fingerprint_keeps_a_persons_note(self):
        r = {**{k: "" for k in netinv.FIELDS}, "MAC": "AA:00:00:00:00:01", "IP": "10.0.0.1",
             "Vendor": "Acme", "Notes": "in the garage"}
        with mock.patch.object(netinv, "fingerprint_host", return_value={"ports": {80}}), \
                mock.patch.object(netinv, "guess_type", return_value="camera"):
            netinv.fingerprint_rows([r], apply_notes=True, verbose=False)
            self.assertEqual(r["Notes"], "in the garage | fp: Acme; camera; ports 80")
            netinv.fingerprint_rows([r], apply_notes=True, verbose=False)   # again: no pile-up
        self.assertEqual(r["Notes"], "in the garage | fp: Acme; camera; ports 80")


class TestPresence(unittest.TestCase):
    def row(self, mac, status, **kw):
        r = {k: "" for k in netinv.FIELDS}
        r.update({"MAC": mac, "Status": status, "IP": "10.0.0.1", **kw})
        return r

    def test_leave_and_back_events(self):
        master = {"A": self.row("A", "offline", Device="Plug"),     # was online
                  "B": self.row("B", "online", Device="Cam"),       # was offline
                  "C": self.row("C", "online")}                     # unchanged
        before = {"A": "online", "B": "offline", "C": "online"}
        with mock.patch.object(netinv, "log_events") as log:
            left, back = netinv.report_presence(master, before)
        self.assertEqual(([r["MAC"] for r in left], [r["MAC"] for r in back]), (["A"], ["B"]))
        self.assertEqual([c.kwargs["kind"] for c in log.call_args_list], ["leave", "back"])

    def test_verify_live_marks_silent_hosts_as_ip_hints(self):
        procs = {"10.0.0.1": 0, "10.0.0.2": 1}

        def popen(argv, **_kw):
            return mock.Mock(wait=mock.Mock(return_value=procs[argv[-1]]))
        with mock.patch.object(netinv.subprocess, "Popen", side_effect=popen):
            got = netinv.verify_live([{"ip": "10.0.0.1", "online": True},
                                      {"ip": "10.0.0.2", "online": True}, {"ip": ""}])
        self.assertEqual(got, [{"ip": "10.0.0.1", "online": True},
                               {"ip": "10.0.0.2", "online": False, "hint": True}])

    def test_event_email_lists_every_detail(self):
        r = self.row("AA:BB:CC:00:00:01", "online", Device="Pool Camera", Vendor="Amazon",
                     Hostname="Blink-Device", Link="Wi-Fi 2.4 GHz", FirstSeen="2026-10-18")
        subject, body = netinv.event_email([("back", r), ("leave", r)], {"Pool Camera": "Pool"})
        self.assertEqual(subject, "netinventory: 1 came online, 1 went offline")
        for s in ("CAME ONLINE: Pool Camera", "WENT OFFLINE", "AA:BB:CC:00:00:01",
                  "10.0.0.1", "Room:     Pool", "Amazon", "Blink-Device", "Wi-Fi 2.4 GHz"):
            self.assertIn(s, body)

    def test_report_changes_finds_new_ip_or_hostname(self):
        master = {"A": self.row("A", "online", Hostname="cam"),     # IP moves
                  "B": self.row("B", "offline", Hostname="plug"),   # just went quiet
                  "C": self.row("C", "online"),                     # gains a hostname
                  "D": self.row("D", "online", Vendor="Samsung")}   # vendor respelled
        before = netinv.detail_snapshot(master)
        master["A"]["IP"] = "10.0.0.9"
        master["C"]["Hostname"] = "Roku"
        master["D"]["Vendor"] = "Samsung Electronics"
        with mock.patch.object(netinv, "log_events") as log:
            changes = netinv.report_changes(master, before)
        self.assertEqual(changes, {"A": {"IP": ("10.0.0.1", "10.0.0.9")},
                                   "C": {"Hostname": ("", "Roku")}})
        self.assertEqual(log.call_args.kwargs["kind"], "update")

    @staticmethod
    def heard(mac, ip="10.0.0.31"):
        return {"mac": mac, "ip": ip, "vendor": "", "hostname": "",
                "source": "listen", "online": True}

    def test_heard_join_refreshes_last_seen_but_router_keeps_status(self):
        # A pool sensor wakes for two minutes between polls: the listener
        # heard its DHCP, and by poll time the router lists it offline again.
        # Anything on the LAN can send that packet, so it proves "here today"
        # (LastSeen) but doesn't overrule the router or move the recorded IP.
        mac = "AA:BB:CC:00:00:40"
        master = {mac: self.row(mac, "offline", LastSeen="2026-11-12")}
        seen = netinv.merge(master, [
            {"mac": mac, "ip": "10.0.0.20", "vendor": "", "hostname": "sensor",
             "source": "router", "online": False},
            self.heard(mac)])
        self.assertEqual(seen, set())
        self.assertEqual(master[mac]["Status"], "offline")
        self.assertEqual(master[mac]["LastSeen"], dt.date.today().isoformat())
        self.assertEqual(master[mac]["IP"], "10.0.0.20")

    def test_heard_device_the_router_does_not_list_is_online(self):
        mac = "AA:BB:CC:00:00:41"
        master = {mac: self.row(mac, "offline", LastSeen="2026-11-12", IP="")}
        seen = netinv.merge(master, [self.heard(mac)])
        self.assertEqual(seen, {mac})
        self.assertEqual(master[mac]["Status"], "online")
        self.assertEqual(master[mac]["IP"], "10.0.0.31")      # a blank IP is filled

    def test_heard_packet_cannot_create_a_device_or_move_an_ip(self):
        known = "AA:BB:CC:00:00:42"
        master = {known: self.row(known, "online", IP="10.0.0.5")}
        netinv.merge(master, [self.heard("AA:BB:CC:00:00:99"), self.heard(known, "10.0.0.66")])
        self.assertNotIn("AA:BB:CC:00:00:99", master)
        self.assertEqual(master[known]["IP"], "10.0.0.5")
        self.assertNotIn("listen", master[known]["Source"])

    def test_a_poll_with_only_listener_sightings_is_blind(self):
        # The Mac's own scan heard nothing; the Pi's listener still reports.
        # That must not read as "every other device went offline".
        self.assertTrue(netinv.poll_is_blind([]))
        self.assertTrue(netinv.poll_is_blind([self.heard("AA:BB:CC:00:00:43")]))
        self.assertFalse(netinv.poll_is_blind([self.heard("AA:BB:CC:00:00:43"),
                                               {"mac": "AA:BB:CC:00:00:44", "source": "arp"}]))

    def test_listener_drain_hands_over_once(self):
        lst = netinv.JoinListener("pi")
        lst.heard = {"AA:BB:CC:00:00:40": {"ip": "10.0.0.31", "how": "dhcp", "ts": 1},
                     "AA:BB:CC:00:00:09": {"ip": "8.8.8.8", "how": "arp", "ts": 2}}
        with mock.patch.object(netinv, "SUBNET", "10.0.0.0/24"):
            got = {s["mac"]: s for s in lst.drain()}
        self.assertEqual(got["AA:BB:CC:00:00:40"]["source"], "listen")
        self.assertEqual(got["AA:BB:CC:00:00:40"]["ip"], "10.0.0.31")
        self.assertEqual(got["AA:BB:CC:00:00:09"]["ip"], "")        # not a LAN address
        self.assertEqual(lst.drain(), [])

    def test_listener_reads_remote_lines(self):
        lst = netinv.JoinListener("pi")
        proc = mock.Mock(stdout=io.BytesIO(
            b'{"mac": "aa:bb:cc:00:00:40", "ip": "10.0.0.31", "how": "dhcp", "ts": 1}\n'
            b'garbage\n'))
        lst._read(proc)
        self.assertEqual(lst.heard["AA:BB:CC:00:00:40"]["ip"], "10.0.0.31")

    def test_merge_keeps_vendor_when_a_source_respells_it(self):
        mac = "00:00:5E:00:53:A8"
        master = {mac: self.row(mac, "online", Vendor="Samsung Electronics")}
        seen = {"mac": mac, "ip": "10.0.0.1", "hostname": "", "online": True}
        netinv.merge(master, [dict(seen, vendor="Samsung", source="ssdp")])
        self.assertEqual(master[mac]["Vendor"], "Samsung Electronics")
        netinv.merge(master, [dict(seen, vendor="Roku, Inc.", source="ssdp")])
        self.assertEqual(master[mac]["Vendor"], "Roku, Inc.")

    def test_a_new_private_address_keeps_its_name(self):
        old, new = "02:00:5E:00:53:01", "02:00:5E:00:53:02"       # both randomized
        master = {old: self.row(old, "offline", Device="Sam's Galaxy Phone",
                                Hostname="sams-galaxy-phone"),
                  new: self.row(new, "online", Hostname="sams-galaxy-phone")}
        with mock.patch.object(netinv, "log"):
            self.assertEqual(netinv.carry_names(master), [(new, "Sam's Galaxy Phone")])
        self.assertEqual(master[new]["Device"], "Sam's Galaxy Phone")
        self.assertIn(f"{netinv.CARRIED_NOTE} {old}", master[new]["Notes"])   # unconfirmed
        p = netinv.api_pairs(master)
        self.assertEqual((p[0]["kind"], p[0]["from"], p[0]["macs"]), ("carried", old, [new]))

    def test_no_carry_while_the_old_address_is_online(self):
        old, new = "02:00:5E:00:53:01", "02:00:5E:00:53:02"   # two devices, one name
        master = {old: self.row(old, "online", Device="Sam's Galaxy Phone",
                                Hostname="sams-galaxy-phone"),
                  new: self.row(new, "online", Hostname="sams-galaxy-phone")}
        self.assertEqual(netinv.carry_names(master), [])

    def test_confirm_or_undo_a_carried_name(self):
        new = "02:00:5E:00:53:02"
        note = f"{netinv.CARRIED_NOTE} 02:00:5E:00:53:01 (same network name); confirm"
        for action, name in (("confirm", "Sam's Galaxy Phone"), ("undo", "")):
            master = {new: self.row(new, "online", Device="Sam's Galaxy Phone",
                                    Notes=note + " left on charger")}
            with mock.patch.object(netinv, "load_master", return_value=master), \
                    mock.patch.object(netinv, "save_master"), \
                    mock.patch.object(netinv, "write_reports"):
                code, body = netinv.settle_carried(new, action)
                self.assertEqual((code, body["name"]), (200, name))
                self.assertEqual(master[new]["Notes"], "left on charger")
                self.assertEqual(netinv.settle_carried(new, action)[0], 404)   # nothing left
        self.assertEqual(netinv.settle_carried(new, "delete")[0], 400)

    def test_real_mac_look_alikes_are_not_merged(self):
        tv, plug = "00:00:5E:00:53:10", "02:00:5E:00:53:11"     # TV: real MAC
        master = {tv: self.row(tv, "online", Device="Apple TV (Living Room)", Hostname="Living Room"),
                  plug: self.row(plug, "online", Hostname="Living Room")}
        self.assertEqual(netinv.carry_names(master), [])
        generic = "6A:00:00:00:00:01"                            # 'iPhone' names nobody
        master = {tv: self.row(tv, "online", Device="Alex's iPhone", Hostname="iPhone"),
                  generic: self.row(generic, "online", Hostname="iPhone")}
        self.assertEqual(netinv.carry_names(master), [])

    def test_a_partial_poll_marks_nobody_gone(self):
        macs = [f"AA:BB:CC:00:01:{i:02X}" for i in range(20)]
        master = {m: self.row(m, "online") for m in macs}
        saw = lambda ms: [{"mac": m, "ip": "", "hostname": "", "vendor": "",  # noqa: E731
                           "online": True, "source": "scan"} for m in ms]
        seen = netinv.merge(master, saw(macs[:8]))           # 8 of 20: partial
        self.assertTrue(netinv.merge.partial)
        self.assertEqual(len(seen), 8)
        self.assertTrue(all(r["Status"] == "online" for r in master.values()))
        netinv.merge(master, saw(macs[:15]))                 # 15 of 20: a normal poll
        self.assertFalse(netinv.merge.partial)
        self.assertEqual(sum(r["Status"] == "online" for r in master.values()), 15)
        master = {m: self.row(m, "online") for m in macs}
        netinv.merge(master, saw(macs[:8]), guard=False)     # watch accepting a lasting drop
        self.assertEqual(sum(r["Status"] == "online" for r in master.values()), 8)

    def test_event_email_shows_what_changed(self):
        r = self.row("AA:BB:CC:00:00:02", "online", Device="Doorbell")
        subject, body = netinv.event_email(
            [("update", r)], changes={r["MAC"]: {"IP": ("10.0.0.5", "10.0.0.1")}})
        self.assertEqual(subject, "netinventory: 1 changed")
        self.assertIn("CHANGED: Doorbell", body)
        self.assertIn("Changed:  IP 10.0.0.5 -> 10.0.0.1", body)

    def test_long_absent_keeps_only_comebacks_after_stale_days(self):
        def ago(d):
            return (netinv.dt.date.today() - netinv.dt.timedelta(days=d)).isoformat()
        back = [self.row(m, "online") for m in ("A", "B", "C")]
        before = {"A": ago(1), "B": ago(netinv.STALE_DAYS), "C": ""}
        self.assertEqual(netinv.long_absent(back, before),
                         {"B": ago(netinv.STALE_DAYS), "C": ""})

    def test_event_email_says_when_a_returning_device_was_last_seen(self):
        r = self.row("AA:BB:CC:00:00:03", "online", Device="Old Tablet")
        subject, body = netinv.event_email([("return", r)],
                                           away={r["MAC"]: "2026-08-01"})
        self.assertEqual(subject, f"netinventory: 1 back after {netinv.STALE_DAYS}+ days")
        self.assertIn("Last seen before: 2026-08-01", body)

    def test_email_events_skips_presence_only_polls(self):
        with mock.patch.object(netinv, "send_email") as send:
            netinv.email_events({}, [], {})
        send.assert_not_called()

    def test_send_email_without_settings_does_not_raise(self):
        empty = {f: None for f, _s, _p in netinv.EMAIL_FIELDS}
        with mock.patch.object(netinv, "email_settings", return_value=empty), \
             mock.patch.object(netinv, "send_via_mail_app") as mail:
            self.assertEqual(netinv.send_email("s", "b")[0], False)
        mail.assert_not_called()

    def test_send_email_without_password_uses_mail_app(self):
        s = {f: None for f, _s, _p in netinv.EMAIL_FIELDS} | {"to": "me@example.com"}
        with mock.patch.object(netinv, "email_settings", return_value=s), \
             mock.patch.object(netinv, "send_smtp") as smtp, \
             mock.patch.object(netinv, "send_via_mail_app",
                               return_value=(True, "sent via Mail.app")) as mail:
            self.assertEqual(netinv.send_email("s", "b"), (True, "sent via Mail.app"))
        smtp.assert_not_called()
        mail.assert_called_once_with("s", "b", "me@example.com", None)

    def test_send_email_falls_back_to_mail_app_when_smtp_fails(self):
        s = {f: "x" for f, _s, _p in netinv.EMAIL_FIELDS} | {"to": "me@example.com"}
        with mock.patch.object(netinv, "send_smtp", return_value=(False, "534 app password")), \
             mock.patch.object(netinv, "send_via_mail_app",
                               return_value=(True, "sent via Mail.app")):
            ok, msg = netinv.send_email("s", "b", s)
        self.assertTrue(ok)
        self.assertIn("534 app password", msg)

    def test_mail_app_gets_text_as_argv_not_script(self):
        done = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(netinv.sys, "platform", "darwin"), \
             mock.patch.object(netinv.subprocess, "run", return_value=done) as run:
            ok, _ = netinv.send_via_mail_app('Cam "1"', "body", "me@example.com")
        self.assertTrue(ok)
        argv, kw = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(argv, ["osascript", "-", 'Cam "1"', "body", "me@example.com", ""])
        self.assertNotIn("Cam", kw["input"])


class TestApplyName(unittest.TestCase):
    def _master(self):
        return {"AA:BB:CC:00:00:01": {k: "" for k in netinv.FIELDS} |
                {"MAC": "AA:BB:CC:00:00:01"}}

    def test_renames_existing(self):
        m = self._master()
        self.assertEqual(netinv.apply_name(m, ["aa:bb:cc:0:0:1"], "  Office PC  "), 1)
        self.assertEqual(m["AA:BB:CC:00:00:01"]["Device"], "Office PC")  # trimmed

    def test_empty_name_clears(self):
        m = self._master()
        m["AA:BB:CC:00:00:01"]["Device"] = "Old"
        netinv.apply_name(m, ["AA:BB:CC:00:00:01"], "")
        self.assertEqual(m["AA:BB:CC:00:00:01"]["Device"], "")

    def test_length_capped(self):
        m = self._master()
        netinv.apply_name(m, ["AA:BB:CC:00:00:01"], "x" * 200)
        self.assertEqual(len(m["AA:BB:CC:00:00:01"]["Device"]), netinv.MAX_NAME_LEN)

    def test_create_false_skips_unknown(self):
        m = self._master()
        self.assertEqual(
            netinv.apply_name(m, ["DE:AD:BE:EF:00:01"], "Ghost", create=False), 0)
        self.assertNotIn("DE:AD:BE:EF:00:01", m)

    def test_create_true_adds_manual(self):
        m = self._master()
        self.assertEqual(netinv.apply_name(m, ["DE:AD:BE:EF:00:01"], "New"), 1)
        self.assertEqual(m["DE:AD:BE:EF:00:01"]["Source"], "manual")

    def test_bad_mac_ignored(self):
        m = self._master()
        self.assertEqual(netinv.apply_name(m, ["not-a-mac"], "X"), 0)


class TestPairs(unittest.TestCase):
    def _m(self, *rows):
        out = {}
        for mac, host, link, dev in rows:
            out[mac] = dict({k: "" for k in netinv.FIELDS}, MAC=mac, Hostname=host,
                            Link=link, Device=dev, IP="10.0.0.1")
        return out

    def test_router_suffix_on_two_links_is_one_box(self):
        m = self._m(("00:00:5E:00:53:A5", "homeassistant", "Ethernet", "Home Assistant"),
                    ("00:00:5E:00:53:A6", "homeassistant-29", "Wi-Fi 2.4 GHz", "Home Assistant 2"))
        self.assertEqual([sorted(r["MAC"] for r in g) for g in netinv.suggest_pairs(m)],
                         [["00:00:5E:00:53:A5", "00:00:5E:00:53:A6"]])

    def test_router_suffix_on_one_link_stays_separate(self):
        m = self._m(("68:FF:7B:00:00:01", "HS200", "Wi-Fi 2.4 GHz", "Switch 1"),
                    ("68:FF:7B:00:00:09", "HS200-47", "Wi-Fi 2.4 GHz", "Switch 2"),
                    ("68:FF:7B:00:00:20", "HS200-80", "Wi-Fi 2.4 GHz", "Switch 3"))
        self.assertEqual(netinv.suggest_pairs(m), [])


class TestConnectors(unittest.TestCase):
    def test_tuya_id_embeds_mac_for_hex_id(self):
        # all-hex WiFi id: trailing 12 hex are the MAC
        self.assertEqual(connectors._mac_from_tuya_id("0020032900aabbcc0011"),
                         "00:AA:BB:CC:00:11")

    def test_tuya_factory_macs_batches_and_formats(self):
        calls = []

        class Cloud:
            def cloudrequest(self, url, query):
                ids = query["device_ids"].split(",")
                calls.append(ids)
                return {"result": [{"id": i, "mac": "00005e0053a2" if i == "a" else None}
                                   for i in ids]}
        got = connectors._tuya_factory_macs(Cloud(), ["a"] + [f"x{n}" for n in range(20)] + [""])
        self.assertEqual(got, {"a": "00:00:5E:00:53:A2"})
        self.assertEqual([len(c) for c in calls], [20, 1])

    def test_cloud_merge_keeps_other_providers_reference_rows(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            ref = os.path.join(d, "cloud_devices.csv")
            with open(ref, "w") as f:
                f.write("Provider;Name;Model;MAC;IP\ntuya;Front Door Sensor;mcs;00:00:5E:00:53:A2;\n"
                        "govee;Old Govee;H1;;\n")
            item = {"provider": "govee", "name": "Thermo", "model": "H5074", "mac": "", "ip": ""}
            with mock.patch.object(netinv, "CLOUD_REF", ref), \
                    mock.patch.object(netinv, "arp_table", return_value={}):
                netinv.cloud_merge({}, [item])
            with open(ref) as f:
                names = [ln.split(";")[1] for ln in f.read().splitlines()[1:]]
        self.assertEqual(names, ["Front Door Sensor", "Thermo"])   # govee replaced, tuya kept

    def test_cloud_merge_records_app_names_per_provider(self):
        import tempfile
        m = "00:00:5E:00:53:A9"
        master = {m: {k: "" for k in netinv.FIELDS}, "AA:00:00:00:00:09": {k: "" for k in netinv.FIELDS}}
        master[m].update(MAC=m, Device="WeMo Study", AppNames="kasa=Old; smartthings=Gone")
        master["AA:00:00:00:00:09"].update(AppNames="smartthings=Removed From App")
        st = {"provider": "smartthings", "name": "Study", "model": "", "mac": "00:00:5E:00:53:A8", "ip": ""}
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(netinv, "CLOUD_REF", os.path.join(d, "ref.csv")), \
                mock.patch.object(netinv, "arp_table", return_value={}):
            netinv.cloud_merge(master, [st])
        self.assertEqual(master[m]["AppNames"], "kasa=Old; smartthings=Study")   # base MAC + 1
        self.assertEqual(master["AA:00:00:00:00:09"]["AppNames"], "")             # smartthings ran

    def test_adjacent_mac_only_when_unambiguous(self):
        master = {"00:00:5E:00:53:A9": {}, "AA:00:00:00:00:05": {}, "AA:00:00:00:00:07": {}}
        self.assertEqual(netinv._adjacent_mac("00:00:5E:00:53:A8", master), "00:00:5E:00:53:A9")
        self.assertEqual(netinv._adjacent_mac("AA:00:00:00:00:06", master), "")   # two neighbours
        self.assertEqual(netinv._adjacent_mac("AA:00:00:00:00:FF", master), "")

    def test_smartthings_lan_network_id_is_the_mac(self):
        data = {"items": [
            {"label": "Study", "type": "LAN", "lan": {"networkId": "00005E0053A8"}},
            {"label": "Leak", "type": "ZIGBEE", "zigbee": {"networkId": "4B75", "eui": "00005EEF10000001"}},
            {"label": "Plug", "type": "VIPER", "viper": {"modelName": "HS103(US)"}}]}
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = json.dumps(data).encode()
        with mock.patch.object(connectors.urllib.request, "urlopen", return_value=resp):
            got = [(i["name"], i["mac"], i["model"]) for i in connectors.discover_smartthings({"token": "t"})]
        self.assertEqual(got, [("Study", "00:00:5E:00:53:A8", ""), ("Leak", "", ""),
                               ("Plug", "", "HS103(US)")])

    def test_tuya_room_move_keeps_what_the_room_already_holds(self):
        rooms = {"r1": {"keep"}}                  # room_id -> device ids

        class Cloud:                               # Tuya's call REPLACES the room's list
            def getdevices(self, _v):
                return {"result": [{"id": i, "owner_id": "h"} for i in ("keep", "new", "new2")]}

            def cloudrequest(self, url, action="GET", post=None):
                if url.endswith("/rooms"):
                    return {"success": True, "result": {"rooms": [{"name": "Casita", "room_id": "r1"}]}}
                rid = url.split("/rooms/")[1].split("/")[0]
                if action == "POST":
                    rooms[rid] = set(post["device_ids"].split(","))
                    return {"success": True}
                return {"success": True, "result": [{"id": i} for i in rooms[rid]]}
        with mock.patch.object(connectors, "_tuya_cloud", return_value=Cloud()):
            tr = connectors.TuyaRooms({})
            self.assertEqual(tr.move(["new"], "Casita"), (True, "moved"))
            self.assertEqual(tr.move(["new2"], "Casita "), (True, "moved"))
        self.assertEqual(rooms["r1"], {"keep", "new", "new2"})

    def test_govee_lan_scan_drops_an_id_two_hosts_claim(self):
        import socket as so
        pkt = lambda did: json.dumps({"msg": {"data": {"device": did, "sku": "H6159"}}}).encode()  # noqa: E731
        replies = [(pkt("11:22:AA:00:00:00:00:01"), ("10.0.0.5", 4002)),
                   (pkt("11:22:AA:00:00:00:00:01"), ("10.0.0.66", 4002)),    # spoofed copy
                   (pkt("11:22:AA:00:00:00:00:02"), ("10.0.0.7", 4002))]
        sock = mock.MagicMock()

        def recv(_n):
            if replies:
                return replies.pop(0)
            raise so.timeout()
        sock.recvfrom.side_effect = recv
        with mock.patch.object(so, "socket", return_value=sock):
            got = connectors.govee_lan_scan(timeout=0.2)
        self.assertEqual(got, {"11:22:AA:00:00:00:00:02": ("10.0.0.7", "H6159")})

    def test_govee_lan_scan_flooding_cannot_hide_a_second_claim(self):
        import socket as so
        pkt = lambda did: json.dumps({"msg": {"data": {"device": did}}}).encode()  # noqa: E731
        replies = ([(pkt("11:22:AA:00:00:00:00:01"), ("10.0.0.66", 4002))]       # spoof first
                   + [(pkt(f"99:99:BB:00:00:00:{n // 256:02X}:{n % 256:02X}"), ("10.0.0.66", 4002))
                      for n in range(300)]                                    # fill the cap
                   + [(pkt("11:22:AA:00:00:00:00:01"), ("10.0.0.5", 4002))])  # real device
        sock = mock.MagicMock()

        def recv(_n):
            if replies:
                return replies.pop(0)
            raise so.timeout()
        sock.recvfrom.side_effect = recv
        with mock.patch.object(so, "socket", return_value=sock):
            got = connectors.govee_lan_scan(timeout=0.5)
        self.assertNotIn("11:22:AA:00:00:00:00:01", got)
        self.assertLessEqual(len(got), 256)

    def test_govee_id_mac_guess(self):
        self.assertEqual(connectors._mac_from_govee_id("2d:13:00:00:5e:00:53:b0"),
                         "00:00:5E:00:53:B0")
        self.assertEqual(connectors._mac_from_govee_id("AA:BB:CC"), "")

    def test_govee_hub_sensor_ids_yield_the_hub_mac(self):
        self.assertEqual(connectors._govee_hub_mac("02005E0053A100A00A"), "00:00:5E:00:53:A1")
        self.assertEqual(connectors._govee_hub_mac("04:47:00:00:5E:00:53:B1"), "")
        from unittest import mock
        cloud = [{"device": "02005E0053A100A00A", "sku": "H5054", "deviceName": "Washer"},
                 {"device": "02005E0053A1009FD7", "sku": "H5054", "deviceName": "Guest"}]
        with mock.patch.object(connectors, "_govee_cloud_devices", return_value=cloud), \
                mock.patch.object(connectors, "govee_lan_scan", return_value={}):
            got = [(i["name"], i["mac"]) for i in connectors.discover_govee({"api_key": "k"})]
        self.assertEqual(got, [("Washer", ""), ("Guest", ""),
                               ("Govee Hub (H5054 sensors)", "00:00:5E:00:53:A1")])

    def test_govee_lan_mac_beats_the_guess_and_lan_only_devices_are_kept(self):
        from unittest import mock
        cloud = [{"device": "11:22:AA:00:00:00:00:01", "sku": "H6159", "deviceName": "Hall Strip"},
                 {"device": "11:22:AA:00:00:00:00:02", "sku": "H5075", "deviceName": "Thermo"}]
        lan = {"11:22:AA:00:00:00:00:01": ("10.0.0.5", "H6159"),
               "99:99:BB:00:00:00:00:09": ("10.0.0.9", "H6008")}
        with mock.patch.object(connectors, "_govee_cloud_devices", return_value=cloud), \
                mock.patch.object(connectors, "govee_lan_scan", return_value=lan), \
                mock.patch.object(connectors, "_resolve_arp",
                                  return_value={"10.0.0.5": "00:00:5E:00:53:A4",
                                                "10.0.0.9": "00:00:5E:00:53:A1"}):
            got = {i["name"]: (i["mac"], i["ip"]) for i in connectors.discover_govee({"api_key": "k"})}
        self.assertEqual(got, {"Hall Strip": ("00:00:5E:00:53:A4", "10.0.0.5"),
                               "Thermo": ("AA:00:00:00:00:02", ""),        # id guess only
                               "Govee H6008": ("00:00:5E:00:53:A1", "10.0.0.9")})

    def test_resolve_arp_never_pings_a_non_ip(self):
        from unittest import mock
        with mock.patch.object(connectors.subprocess, "Popen") as popen, \
                mock.patch.object(connectors.subprocess, "run",
                                  return_value=mock.Mock(stdout="", returncode=0)):
            connectors._resolve_arp({"-f", "10.0.0.5", "10.0.0.5; rm x"})
        self.assertEqual([c.args[0][-1] for c in popen.call_args_list], ["10.0.0.5"])

    def test_tuya_uuid_with_letters_yields_no_mac(self):
        self.assertEqual(connectors._mac_from_tuya_id("eb00112233445566klmno"), "")

    def test_norm_mac(self):
        self.assertEqual(connectors._norm_mac("aa:bb:cc:0:0:1"), "AA:BB:CC:00:00:01")

    def test_kasa_xor_round_trip_and_known_bytes(self):
        enc = connectors._kasa_xor(b'{"a":1}', True)
        self.assertEqual(enc[:2], bytes([171 ^ ord("{"), (171 ^ ord("{")) ^ ord('"')]))
        self.assertEqual(connectors._kasa_xor(enc, False), b'{"a":1}')

    def test_kasa_discover_drops_spoofed_and_wrong_port_replies(self):
        import json
        import socket as _s

        def reply(alias, mac):
            return connectors._kasa_xor(json.dumps(
                {"system": {"get_sysinfo": {"alias": alias, "mac": mac}}}).encode(), True)

        packets = [(reply("Garage", "AA:00:00:00:00:01"), ("10.0.0.1", 9999)),
                   (reply("Evil", "AA:00:00:00:00:02"), ("10.0.0.9", 9999)),  # MAC not its own
                   (reply("Port", "AA:00:00:00:00:03"), ("10.0.0.3", 5555))]  # wrong port

        class FakeSock:
            def __init__(self, *a):
                self.q = list(packets)

            def setsockopt(self, *a):
                pass

            def settimeout(self, *a):
                pass

            def sendto(self, *a):
                pass

            def recvfrom(self, n):
                if self.q:
                    return self.q.pop(0)
                raise _s.timeout

            def close(self):
                pass

        arp = {"10.0.0.1": "AA:00:00:00:00:01", "10.0.0.9": "AA:00:00:00:00:99",
               "10.0.0.3": "AA:00:00:00:00:03"}
        with mock.patch("socket.socket", FakeSock), mock.patch("builtins.print"):
            got = connectors.kasa_discover(timeout=0.2, arp=arp)
        self.assertEqual([d["alias"] for d in got], ["Garage"])

    def _locate(self, cams, sweeps, vendor=lambda m: ""):
        """Run blink_locate against fake cameras and a scripted sweep."""
        import asyncio

        class Cam:
            def __init__(self, name, kind, cid):
                self.name, self.camera_id = name, cid
                self.attributes = {"type": kind, "network_id": 1}
                self.snapped = False

            async def snap_picture(self):
                self.snapped = True

        class Blink:
            cameras = {n: Cam(n, k, i) for i, (n, k, _) in enumerate(cams)}

        api_macs = {i: m for i, (_, _, m) in enumerate(cams)}

        async def fake_mac_ip(blink, cam):
            return api_macs[cam.camera_id], ""

        script = iter(sweeps)
        last = [{}]

        def sweep():
            last[0] = next(script, last[0])
            return dict(last[0])

        with mock.patch.object(connectors, "blink_run",
                               lambda c, work: asyncio.run(work(Blink()))), \
             mock.patch.object(connectors, "_blink_mac_ip", fake_mac_ip), \
             mock.patch("asyncio.sleep", mock.AsyncMock()):
            return connectors.blink_locate({}, sweep, wait=0.05, settle=0, poll=0,
                                           log=lambda *a: None, vendor=vendor), Blink.cameras

    @unittest.skipUnless(__import__("importlib.util").util.find_spec("blinkpy"),
                         "blinkpy not installed (the Pi's engine has no cloud SDKs)")
    def test_blink_mac_ip_skips_minis_and_doorbells(self):
        # their ids 404 at the camera config endpoint (blinkpy logs that as
        # "Connection error ... possibly down or throttled")
        import asyncio

        class Cam:
            def __init__(self, kind):
                self.camera_type, self.camera_id = kind, 7
                self.attributes = {"network_id": 1}

        calls = []

        async def info(blink, net, cid):
            calls.append(cid)
            return {"camera": [{"mac_address": "00:00:5e:00:53:a7",
                                "last_connect": {"ip_address": "10.0.0.7"}}]}

        with mock.patch("blinkpy.api.request_camera_info", info):
            for kind in ("mini", "doorbell"):
                self.assertEqual(asyncio.run(connectors._blink_mac_ip(None, Cam(kind))),
                                 ("", ""))
            self.assertEqual(calls, [])
            self.assertEqual(asyncio.run(connectors._blink_mac_ip(None, Cam(""))),
                             ("00:00:5E:00:53:A7", "10.0.0.7"))

    def test_blink_locate_new_host_blink_mac_and_mini(self):
        base = {"AA:00:00:00:00:01": "10.0.0.1"}
        bell = dict(base, **{"B4:E4:54:00:00:01": "10.0.0.9"})
        res, cams = self._locate(
            [("Doorbell", "lotus", ""), ("Pool", "sedona", "00:00:5E:00:53:A7"),
             ("Garage Main", "owl", "")],
            [base, base, base,                                         # warm-up
             base, bell, bell,                                         # doorbell wakes
             base, dict(base, **{"00:00:5E:00:53:A7": "10.0.0.7"})])   # pool wakes
        got = {r["name"]: (r["how"], r["mac"], r["ip"]) for r in res}
        self.assertEqual(got["Doorbell"], ("appeared", "B4:E4:54:00:00:01", "10.0.0.9"))
        self.assertEqual(got["Pool"], ("blink", "00:00:5E:00:53:A7", "10.0.0.7"))
        self.assertEqual(got["Garage Main"][0], "always on")
        self.assertFalse(cams["Garage Main"].snapped)          # a Mini is never woken

    def test_blink_locate_two_newcomers_is_ambiguous(self):
        base = {"AA:00:00:00:00:01": "10.0.0.1"}
        two = dict(base, **{"B4:E4:54:00:00:01": "10.0.0.9", "B4:E4:54:00:00:02": "10.0.0.5"})
        res, _ = self._locate([("Doorbell", "lotus", "")], [base] * 4 + [two, two],
                              vendor=lambda m: "Amazon Technologies")
        self.assertEqual((res[0]["how"], res[0]["mac"]), ("ambiguous", ""))
        res, _ = self._locate([("Doorbell", "lotus", "")], [base] * 4 + [two, two])
        self.assertEqual(res[0]["how"], "ambiguous")              # vendors unknown
        res, _ = self._locate([("Doorbell", "lotus", "")], [base] * 4 + [two, two],
                              vendor=lambda m: "Espressif")
        self.assertEqual((res[0]["how"], len(res[0]["candidates"])), ("no Blink newcomer", 2))

    def test_blink_locate_prefers_the_blink_made_newcomer(self):
        base = {"AA:00:00:00:00:01": "10.0.0.1"}
        two = dict(base, **{"00:00:5E:00:53:A0": "10.0.0.5", "74:AB:93:00:00:09": "10.0.0.9"})
        vendors = {"00:00:5E:00:53:A0": "TP-Link Technologies", "74:AB:93:00:00:09": "Blink by Amazon"}
        res, _ = self._locate([("Doorbell", "lotus", "")], [base] * 4 + [two, two],
                              vendor=lambda m: vendors.get(m, ""))
        self.assertEqual((res[0]["how"], res[0]["mac"]), ("appeared", "74:AB:93:00:00:09"))

    def test_blink_locate_lone_non_blink_newcomer_is_not_the_camera(self):
        base = {"AA:00:00:00:00:01": "10.0.0.1"}
        lock = dict(base, **{"00:00:5E:00:53:AA": "10.0.0.47"})     # a sleepy Wi-Fi lock
        res, _ = self._locate([("Back door", "lotus", "")], [base] * 4 + [lock, lock],
                              vendor=lambda m: {"00:00:5E:00:53:AA": "Espressif"}.get(m, ""))
        self.assertEqual((res[0]["how"], res[0]["mac"]), ("no Blink newcomer", ""))

    def test_blink_locate_host_seen_earlier_in_run_is_not_the_camera(self):
        base = {"AA:00:00:00:00:01": "10.0.0.1"}
        mini = dict(base, **{"00:00:5E:00:53:A3": "10.0.0.50"})   # flaky always-on Mini
        # Mini shows in a warm-up sweep, drops out, then "reappears" after the wake.
        res, _ = self._locate([("Back door", "lotus", "")],
                              [mini, base, base, base, mini, mini],
                              vendor=lambda m: "Amazon Technologies")
        self.assertEqual(res[0]["how"], "not seen")

    def test_blink_locate_one_off_flicker_is_not_the_camera(self):
        base = {"AA:00:00:00:00:01": "10.0.0.1"}
        flicker = dict(base, **{"AA:00:00:00:00:02": "10.0.0.5"})     # seen once only
        res, _ = self._locate([("Doorbell", "lotus", "")], [base] * 4 + [flicker, base, base])
        self.assertEqual(res[0]["how"], "not seen")

    def test_kasa_needs_no_credentials(self):
        self.assertEqual(connectors.creds("kasa"), {})

    def test_kasa_rename_over_tcp(self):
        import json
        import socket
        import struct
        import threading
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        got = {}

        def device():
            conn, _ = srv.accept()
            with conn:
                n = struct.unpack(">I", conn.recv(4))[0]
                got.update(json.loads(connectors._kasa_xor(conn.recv(n), False)))
                body = connectors._kasa_xor(
                    b'{"system":{"set_dev_alias":{"err_code":0}}}', True)
                conn.sendall(struct.pack(">I", len(body)) + body)

        t = threading.Thread(target=device, daemon=True)
        t.start()
        port = srv.getsockname()[1]
        try:
            self.assertEqual(connectors.kasa_rename("127.0.0.1", "Garage Lights", port=port),
                             (True, "renamed"))
        finally:
            t.join(2)
            srv.close()
        self.assertEqual(got, {"system": {"set_dev_alias": {"alias": "Garage Lights"}}})
        self.assertFalse(connectors.kasa_rename("127.0.0.1", "x" * 32, port=port)[0])


class TestSmartThingsRooms(unittest.TestCase):
    def fake(self):
        devices = {"d1": {"deviceId": "d1", "label": "Fan Light", "locationId": "L", "roomId": "r1"},
                   "d2": {"deviceId": "d2", "label": "Study", "locationId": "L"}}
        rooms = {"r1": "Living Room", "r2": "Office "}

        def st(c, path, method="GET", body=None):
            if path == "/devices":
                return {"items": list(devices.values())}
            if path == "/locations/L/rooms" and method == "GET":
                return {"items": [{"roomId": k, "name": v} for k, v in rooms.items()]}
            if path == "/locations/L/rooms":
                rooms["r%d" % (len(rooms) + 1)] = body["name"]
                return {}
            dev = devices[path.rsplit("/", 1)[1]]
            if method == "PUT":
                dev["roomId"] = body["roomId"]
            return dev
        return st, devices, rooms

    def test_app_rooms_and_move(self):
        st, devices, rooms = self.fake()
        with mock.patch.object(connectors, "_st", side_effect=st):
            r = connectors.SmartThingsRooms({"token": "t"})
            self.assertEqual(r.app_rooms(), {"Living Room": [("Fan Light", "d1")],
                                             "Office": [], "": [("Study", "d2")]})
            self.assertEqual(r.move(["d2"], "Office"), (True, "moved"))
            self.assertEqual(devices["d2"]["roomId"], "r2")
            self.assertEqual(r.move(["d1"], "Garage"), (True, "moved"))   # created
            self.assertEqual(rooms[devices["d1"]["roomId"]], "Garage")


class TestPackaging(unittest.TestCase):
    def test_every_engine_module_is_packaged(self):
        # The installed `netinv` script (the Pi runs .venv/bin/netinv) can only
        # import modules listed in py-modules; a missing one crashes there
        # while `python netinv.py` from the engine dir still works.
        import glob
        import re
        engine = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(engine, "pyproject.toml")) as f:
            listed = set(re.findall(r'"(\w+)"', re.search(r"py-modules\s*=\s*\[(.*?)\]",
                                                          f.read(), re.S).group(1)))
        present = {os.path.basename(p)[:-3] for p in glob.glob(os.path.join(engine, "*.py"))}
        self.assertEqual(present - listed, set(), "add these to py-modules in pyproject.toml")


class TestExportSite(unittest.TestCase):
    def test_writes_read_only_pages_and_every_api_answer(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(netinv, "api_payload", side_effect=lambda p: {"path": p}):
            files = netinv.export_site(d)
            for rel in ("index.html", "rooms/index.html", "batteries/index.html",
                        "api/board", "api/batteries", "api/devices"):
                self.assertIn(rel, files)
            with open(os.path.join(d, "api", "batteries")) as f:
                self.assertEqual(json.load(f), {"path": "/api/batteries"})
            for page in ("index.html", "rooms/index.html", "batteries/index.html"):
                with open(os.path.join(d, page)) as f:
                    html = f.read()
                self.assertIn("const WRITABLE=false;", html)
                self.assertNotIn("__WRITABLE__", html)
                self.assertNotIn("__AUTHJS__", html)
                # no "start with --allow-write" hint left to mislead
                self.assertNotIn("--allow-write", html)
                # pages in a subfolder fetch api/... from the site root
                self.assertEqual('<base href="../">' in html, "/" in page)
            with open(os.path.join(d, "batteries", "index.html")) as f:
                self.assertIn("Read-only snapshot taken", f.read())


sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_battery import _ServerCase  # noqa: E402


class TestLinkPairs(_ServerCase):
    """The Devices page's 'looks like one device' panel: /api/pairs, and
    /api/name with several MACs (all or nothing)."""

    def setUp(self):
        self.master = {}
        for mac, ip, link, dev in (("00:00:5E:00:53:20", "10.0.0.44", "Ethernet", "Office Desktop"),
                                   ("00:00:5E:00:53:21", "10.0.0.199", "Wi-Fi 5 GHz", "")):
            r = {k: "" for k in netinv.FIELDS}
            r.update(MAC=mac, IP=ip, Link=link, Device=dev, Hostname="DESKTOP-TEST1", Status="online")
            self.master[mac] = r
        self.saved = []
        for name, fn in (("load_master", lambda: {k: dict(v) for k, v in self.master.items()}),
                         ("save_master", lambda m: self.saved.append(m)),
                         ("write_reports", lambda m: None)):
            p = mock.patch.object(netinv, name, fn)
            p.start()
            self.addCleanup(p.stop)
        self.start()

    def test_pairs_suggests_the_shared_name(self):
        p = json.loads(self.get("/api/pairs"))
        self.assertEqual(len(p), 1)
        self.assertEqual(p[0]["name"], "Office Desktop")
        self.assertEqual(p[0]["confidence"], "strong")      # wired + Wi-Fi
        self.assertEqual(sorted(p[0]["macs"]), sorted(self.master))

    def test_link_names_every_mac(self):
        code, j = self.post("/api/name", {"macs": list(self.master), "name": "Office Desktop"})
        self.assertEqual(code, 200)
        self.assertEqual({r["Device"] for r in self.saved[-1].values()}, {"Office Desktop"})

    def test_not_the_same_hides_it_for_everyone(self):
        with mock.patch.object(netinv, "PAIRS_DISMISSED", os.path.join(self.tmp.name, "pd.csv")):
            macs = list(reversed(list(self.master)))                     # any order
            self.assertEqual(self.post("/api/pair-dismiss", {"macs": macs})[0], 200)
            self.assertEqual(json.loads(self.get("/api/pairs")), [])
            self.assertEqual(self.post("/api/pair-dismiss", {"macs": macs[:1]})[0], 400)

    def test_link_is_all_or_nothing(self):
        code, _ = self.post("/api/name", {"macs": ["00:00:5E:00:53:21", "00:00:5E:00:53:FF"],
                                          "name": "Office Desktop"})
        self.assertEqual(code, 404)
        self.assertEqual(self.saved, [])
        self.assertEqual(self.post("/api/name", {"macs": "00:00:5E:00:53:21", "name": "x"})[0], 400)


if __name__ == "__main__":
    unittest.main()
