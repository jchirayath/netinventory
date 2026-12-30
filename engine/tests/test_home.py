"""Unit tests for the home registry (docs/home-standard.md). Run: python -m unittest -v
Fixtures are the committed *.example.csv files plus synthetic rows — no real data."""
import os
import sys
import unittest

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ENGINE)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import home  # noqa: E402

ROOMS = home.load_rooms(os.path.join(ENGINE, "rooms.example.csv"))
HOME = home.load_home(os.path.join(ENGINE, "home.example.csv"))
WORDS = home.room_words(ROOMS)


def row(**kw):
    r = {k: "" for k in home.HOME_FIELDS}
    r.update(Room="Kitchen", Type="light", Name="Kitchen Ceiling Light")
    r.update(kw)
    return r


class TestExamples(unittest.TestCase):
    def test_examples_pass_the_standard(self):
        errors, warnings = home.check(ROOMS, HOME)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])


class TestNames(unittest.TestCase):
    def problems(self, name, room="Kitchen"):
        return home.name_problems(name, room, WORDS)

    def test_good_name(self):
        self.assertEqual(self.problems("Kitchen Ceiling Light"), [])

    def test_alias_counts_as_room(self):
        self.assertEqual(self.problems("Den Lamp", "Family Room"), [])

    def test_room_name_beats_another_rooms_alias(self):
        rooms = [{"Room": "Garage", "Floor": "Down", "Aliases": ""},
                 {"Room": "Driveway", "Floor": "Down", "Aliases": "Garage"}]
        words = home.room_words(rooms)
        self.assertEqual(home.name_problems("Garage Camera", "Garage", words), [])

    def test_must_start_with_room(self):
        self.assertIn("must start with its room", " ".join(self.problems("Ceiling Light")))

    def test_brand_rejected(self):
        self.assertIn("brand", " ".join(self.problems("Kitchen Kasa Plug")))

    def test_brackets_and_case_and_length(self):
        self.assertTrue(self.problems("Kitchen Plug (HS103)"))
        self.assertTrue(self.problems("Kitchen ceiling light"))
        self.assertTrue(self.problems("Kitchen " + "Very Long Name " * 3))

    def test_reserved_word(self):
        self.assertIn("reserved", " ".join(self.problems("Kitchen All Lights")))

    def test_tv_acronym_is_title_case(self):
        self.assertEqual(self.problems("Living Room TV", "Living Room"), [])


class TestCheck(unittest.TestCase):
    def test_todo_and_unknown_room_and_type(self):
        errors, _ = home.check(ROOMS, [row(Room="TODO", Type="TODO"),
                                       row(Room="Attic", Type="toaster")])
        text = " ".join(errors)
        for needle in ("Room not set", "Type not set", "'Attic' is not in rooms.csv",
                       "'toaster' is not one of"):
            self.assertIn(needle, text)

    def test_duplicate_names_case_insensitive(self):
        errors, _ = home.check(ROOMS, [row(), row(Name="Kitchen Ceiling Light")])
        self.assertIn("duplicates home.csv:2", " ".join(errors))

    def test_infrastructure_not_exposed_to_voice(self):
        errors, _ = home.check(ROOMS, [row(Type="hub", Name="Kitchen Hub",
                                           Expose="ha, alexa")])
        self.assertIn("infrastructure", " ".join(errors))

    def test_unknown_app(self):
        errors, _ = home.check(ROOMS, [row(Expose="ha, siri")])
        self.assertIn("unknown app(s) siri", " ".join(errors))

    def test_floor_required(self):
        errors, _ = home.check(home.starter_rooms(), [])
        self.assertIn("has no Floor", " ".join(errors))

    def test_device_missing_from_devices_csv_warns(self):
        errors, warnings = home.check(ROOMS, [row(Device="Gone Plug")], {"Other"})
        self.assertEqual(errors, [])
        self.assertIn("not in devices.csv", " ".join(warnings))


class TestDraft(unittest.TestCase):
    MASTER = [
        {"Device": "Roku Express (Office)", "Vendor": "Roku", "Hostname": ""},
        {"Device": "Kitchen", "Vendor": "Tuya Smart", "Hostname": "wlan0"},
        {"Device": "Kasa Smart Switch (HS200) 2", "Vendor": "TP-Link", "Hostname": "HS200"},
        {"Device": "Kasa Smart Switch (HS200) 2", "Vendor": "TP-Link", "Hostname": "HS200"},
        {"Device": "Blink Camera 3", "Vendor": "Immedia", "Hostname": ""},
        {"Device": "SmartThings Hub", "Vendor": "Physical Graph", "Hostname": ""},
        {"Device": "Alex's MacBook", "Vendor": "Apple", "Hostname": ""},
        {"Device": "", "Vendor": "Unknown", "Hostname": ""},
    ]

    def drafted(self, existing=()):
        rooms = home.starter_rooms()
        return {r["Device"]: r for r in home.draft(self.MASTER, rooms, list(existing))}

    def test_room_from_brackets_and_bare_name(self):
        d = self.drafted()
        self.assertEqual(d["Roku Express (Office)"]["Room"], "Office")
        self.assertEqual(d["Kitchen"]["Room"], "Kitchen")
        self.assertEqual(d["Blink Camera 3"]["Room"], "TODO")

    def test_type_and_native(self):
        d = self.drafted()
        self.assertEqual(d["Roku Express (Office)"]["Type"], "media_player")
        self.assertEqual((d["Kitchen"]["Type"], d["Kitchen"]["Native"]), ("TODO", "smartlife"))
        self.assertEqual(d["Kasa Smart Switch (HS200) 2"]["Native"], "kasa")
        self.assertEqual(d["Blink Camera 3"]["Type"], "camera")

    def test_infrastructure_gets_no_voice_exposure(self):
        self.assertEqual(self.drafted()["SmartThings Hub"]["Expose"], "")

    def test_guess_type_edge_cases(self):
        def g(dev, vendor=""):
            return home.guess_type({"Device": dev, "Vendor": vendor})
        self.assertEqual(g("Blink Sync Module 2"), ("hub", "blink"))
        self.assertEqual(g("Gas sensor")[0], "sensor")
        self.assertEqual(g("Water Monitor", "Espressif Inc.")[1], "")   # chip maker, not app
        self.assertEqual(g("Amazon Echo 2"), ("speaker", "alexa"))
        self.assertEqual(home.default_expose("speaker"), "ha")

    def test_sorted_known_rooms_first(self):
        rooms = [r["Room"] for r in home.draft(self.MASTER, home.starter_rooms(), [])]
        self.assertEqual(rooms, sorted(rooms, key=lambda r: (r == "TODO", r)))

    def test_skips_computers_unnamed_duplicates_and_known(self):
        d = self.drafted(existing=[row(Device="Blink Camera 3")])
        self.assertNotIn("Alex's MacBook", d)
        self.assertNotIn("", d)
        self.assertNotIn("Blink Camera 3", d)
        self.assertEqual(len(d), 4)


class TestAppRooms(unittest.TestCase):
    def test_merge_adds_only_new_rooms_once(self):
        rooms = [dict(r) for r in ROOMS]
        before = [dict(r) for r in rooms]
        added = home.merge_rooms(rooms, ["Living Room", "den", "Bedroom ", "Closet",
                                         "Closet", "  Guest   Room "])
        self.assertEqual([r["Room"] for r in added], ["Bedroom", "Closet", "Guest Room"])
        self.assertTrue(all(r["Floor"] == "TODO" for r in added))
        self.assertEqual(rooms[:len(before)], before)      # existing rows untouched

    def test_draft_name_room_wins_then_app_room(self):
        master = [{"Device": "Kitchen", "Vendor": "Tuya Smart"},
                  {"Device": "Blinds", "Vendor": "Tuya Smart"},
                  {"Device": "Flood sensor", "Vendor": "Tuya Smart"}]
        device_rooms = {"Kitchen": "Living Room", "Blinds": "Den ",
                        "Flood sensor": "Attic"}
        d = {r["Device"]: r["Room"] for r in home.draft(master, ROOMS, [], device_rooms)}
        self.assertEqual(d["Kitchen"], "Kitchen")         # the name names a room
        self.assertEqual(d["Blinds"], "Family Room")      # app room, via alias
        self.assertEqual(d["Flood sensor"], "TODO")       # app room not in rooms.csv


class TestPushPlan(unittest.TestCase):
    def test_renames_only_linked_devices_whose_name_differs(self):
        app_rooms = [{"App": "tuya", "Device": "Kitchen Kettle", "Room": "", "Id": "a"},
                     {"App": "tuya", "Device": "Blinds", "Room": "", "Id": "b"},
                     {"App": "tuya", "Device": "Patio Light", "Room": "", "Id": "c"},
                     {"App": "tuya", "Device": "No Id", "Room": "", "Id": ""},
                     {"App": "tuya", "Device": "Gone", "Room": "", "Id": "z"}]
        home_rows = [row(Device="Kitchen Kettle", Name="Kitchen Kettle"),
                     row(Device="Blinds", Name="Family Room Blinds"),
                     row(Device="Patio Light", Name="")]       # no chosen Name: left alone
        app_names = {"a": "Kitchen", "b": "Blinds", "c": "Patio Lamp"}
        self.assertEqual(home.push_plan("tuya", app_rooms, home_rows, app_names),
                         [("a", "Kitchen", "Kitchen Kettle"),
                          ("b", "Blinds", "Family Room Blinds")])


class TestMacPushPlan(unittest.TestCase):
    def test_matches_by_mac_and_prefers_home_name(self):
        master = [{"MAC": "AA:00:00:00:00:01", "Device": "Kasa Smart Switch (HS200) 2"},
                  {"MAC": "AA:00:00:00:00:02", "Device": "Casita"},
                  {"MAC": "AA:00:00:00:00:03", "Device": ""}]
        home_rows = [row(Device="Kasa Smart Switch (HS200) 2", Name="Garage Lights"),
                     row(Device="Casita", Name="")]
        found = [{"ip": "10.0.0.1", "mac": "aa:00:00:00:00:01", "alias": "Garage"},
                 {"ip": "10.0.0.2", "mac": "AA:00:00:00:00:02", "alias": "Casita Plug"},
                 {"ip": "10.0.0.3", "mac": "AA:00:00:00:00:03", "alias": "Unnamed"},
                 {"ip": "10.0.0.4", "mac": "AA:00:00:00:00:09", "alias": "Unknown"}]
        self.assertEqual(home.mac_push_plan(found, master, home_rows),
                         [("10.0.0.1", "Garage", "Garage Lights")])


class TestHaPushPlan(unittest.TestCase):
    def test_name_and_area_only_when_chosen_and_different(self):
        master = [{"MAC": "AA:00:00:00:00:01", "Device": "Kasa Smart Switch (HS200) 2"},
                  {"MAC": "AA:00:00:00:00:02", "Device": "Casita"},
                  {"MAC": "AA:00:00:00:00:03", "Device": "Roku"}]
        home_rows = [row(Device="Kasa Smart Switch (HS200) 2", Name="Garage Lights", Room="Garage"),
                     row(Device="Casita", Name="", Room="Kitchen"),
                     row(Device="Roku", Name="Office Roku", Room="Office")]
        areas = {"k1": "Kitchen", "o1": "Office"}
        devices = [{"id": "d1", "name": "Garage", "mac": "aa:00:00:00:00:01", "area_id": ""},
                   {"id": "d2", "name": "Casita", "mac": "AA:00:00:00:00:02", "area_id": "k1"},
                   {"id": "d3", "name": "Office Roku", "mac": "AA:00:00:00:00:03", "area_id": "o1"},
                   {"id": "d4", "name": "Zigbee Bulb", "mac": "", "area_id": ""}]
        self.assertEqual(home.ha_push_plan(devices, areas, master, home_rows),
                         [{"id": "d1", "old": "Garage", "name": "Garage Lights",
                           "old_area": "", "area": "Garage", "area_id": None}])


class TestHaPushRoaming(unittest.TestCase):
    def test_roaming_is_no_place_so_never_pushed(self):
        master = [{"MAC": "AA:00:00:00:00:01", "Device": "Phone"}]
        rows = [row(Device="Phone", Name="", Room="Roaming")]
        devices = [{"id": "p", "name": "Phone", "mac": "AA:00:00:00:00:01", "area_id": ""}]
        self.assertEqual(home.ha_push_plan(devices, {}, master, rows), [])


class TestHaAreaAliases(unittest.TestCase):
    def test_alias_named_area_counts_as_the_room(self):
        master = [{"MAC": "AA:00:00:00:00:01", "Device": "Desk Lamp"},
                  {"MAC": "AA:00:00:00:00:02", "Device": "Desk Fan"}]
        rows = [row(Device="Desk Lamp", Name="", Room="Family Room"),
                row(Device="Desk Fan", Name="", Room="Family Room")]
        areas = {"den": "Den", "lr": "Living Room"}           # 'Den' is Family Room's alias
        devices = [{"id": "a", "name": "Desk Lamp", "mac": "AA:00:00:00:00:01", "area_id": "den"},
                   {"id": "b", "name": "Desk Fan", "mac": "AA:00:00:00:00:02", "area_id": "lr"}]
        plan = home.ha_push_plan(devices, areas, master, rows, ROOMS)
        self.assertEqual([(p["id"], p["area"], p["area_id"]) for p in plan],
                         [("b", "Family Room", "den")])     # no change for a; b goes to Den


class TestHaMatch(unittest.TestCase):
    def test_mac_then_unique_name_or_discovered_name(self):
        master = [{"MAC": "AA:00:00:00:00:01", "Device": "Kasa Smart Switch (HS200) 2",
                   "Hostname": "Garage"},
                  {"MAC": "AA:00:00:00:00:02", "Device": "Family Room TV (Chromecast)",
                   "Hostname": "Family Room TV"},
                  {"MAC": "AA:00:00:00:00:03", "Device": "Study Lamp", "Hostname": "Study"},
                  {"MAC": "AA:00:00:00:00:04", "Device": "Study Fan", "Hostname": "study"},
                  {"MAC": "AA:00:00:00:00:05", "Device": "", "Hostname": "Unnamed"}]
        devices = [{"id": "kasa", "name": "Garage", "mac": "aa:00:00:00:00:01"},
                   {"id": "st", "name": "garage", "mac": ""},             # SmartThings mirror
                   {"id": "cast", "name": "Family  Room TV", "mac": ""},
                   {"id": "amb", "name": "Study", "mac": ""},             # two devices: skip
                   {"id": "none", "name": "Unnamed", "mac": ""},
                   {"id": "x", "name": "Garage", "mac": "AA:00:00:00:00:99"}]  # MAC wins
        self.assertEqual(home.ha_match(devices, master),
                         {"kasa": "Kasa Smart Switch (HS200) 2",
                          "st": "Kasa Smart Switch (HS200) 2",
                          "cast": "Family Room TV (Chromecast)"})


class TestBoard(unittest.TestCase):
    MASTER = [
        {"Device": "Kitchen Plug", "Vendor": "TP-Link", "Status": "offline"},
        {"Device": "Kitchen Plug", "Vendor": "TP-Link", "Status": "online"},
        {"Device": "Blink Camera", "Vendor": "Immedia", "Status": "online"},
        {"Device": "Alex's MacBook", "Vendor": "Apple", "Status": "online"},
        {"Device": "", "Vendor": "Unknown", "Status": "online"},
    ]

    def test_every_named_device_appears_once(self):
        home_rows = [row(Device="Kitchen Plug", Room="kitchen"),
                     row(Device="", Name="Kitchen Ceiling Light")]
        b = home.board(self.MASTER, ROOMS, home_rows)
        d = {x["id"]: x for x in b["devices"]}
        self.assertEqual(sorted(d), ["Alex's MacBook", "Blink Camera", "Kitchen Plug",
                                     "name:Kitchen Ceiling Light"])
        self.assertEqual(d["Kitchen Plug"]["room"], "Kitchen")     # canonical case
        self.assertEqual(d["Kitchen Plug"]["status"], "online")    # any MAC online
        self.assertEqual(d["Blink Camera"]["room"], "")            # not in home.csv
        self.assertEqual(d["Blink Camera"]["type"], "camera")
        self.assertEqual(b["rooms"][0], "Living Room")

    def test_seen_as_prefers_a_human_discovered_name(self):
        master = [{"Device": "Amazon Echo 2", "Hostname": "amazon-7646e5494", "IP": "10.0.0.2"},
                  {"Device": "Amazon Echo 2", "Hostname": "Amazon Echo Show", "IP": "10.0.0.3"},
                  {"Device": "Amazon Echo 2", "Hostname": "aa:bb:cc:dd:ee:ff", "IP": ""}]
        d = home.board(master, ROOMS, [])["devices"][0]
        self.assertEqual((d["seen_as"], d["ip"]), ("Amazon Echo Show", "10.0.0.3"))

    def test_every_mac_and_the_live_ip(self):
        master = [{"Device": "TV", "MAC": "AA:00:00:00:00:01", "IP": "10.0.0.9",
                   "Hostname": "Living Room TV", "Status": "offline"},
                  {"Device": "TV", "MAC": "AA:00:00:00:00:02", "IP": "10.0.0.4",
                   "Status": "online"},
                  {"Device": "TV", "MAC": "AA:00:00:00:00:01", "IP": "", "Status": ""},
                  {"Device": "Plug", "MAC": "AA:00:00:00:00:03", "IP": "10.0.0.5"}]
        d = {x["id"]: x for x in home.board(master, ROOMS, [])["devices"]}
        self.assertEqual(d["TV"]["macs"], ["AA:00:00:00:00:01", "AA:00:00:00:00:02"])
        self.assertEqual(d["TV"]["ip"], "10.0.0.4")        # online MAC, not the stale one
        self.assertEqual(d["Plug"]["ip"], "10.0.0.5")      # no hostname still has an IP

    def test_unnamed_macs_show_and_naming_makes_a_device(self):
        master = [{"Device": "", "MAC": "AA:00:00:00:00:07", "IP": "10.0.0.7",
                   "Hostname": "wlan0-90", "Vendor": "Tuya Smart", "Status": "online"},
                  {"Device": "", "MAC": "AA:00:00:00:00:08", "Status": "defunct"}]
        devs = home.board(master, ROOMS, [])["devices"]
        self.assertEqual([(d["id"], d["seen_as"], d["unnamed"]) for d in devs],
                         [("mac:AA:00:00:00:00:07", "wlan0-90", True)])
        rows = []
        self.assertIsNone(home.set_room(rows, master, "mac:AA:00:00:00:00:07", "Kitchen"))
        self.assertEqual(home.rename(rows, master, [], "mac:AA:00:00:00:00:07", "Kitchen Plug"),
                         ("", "Kitchen Plug"))
        self.assertEqual(master[0]["Device"], "Kitchen Plug")
        self.assertEqual(master[1]["Device"], "")                # other unnamed MACs untouched
        self.assertEqual((rows[0]["Device"], rows[0]["Name"]), ("Kitchen Plug", "Kitchen Plug"))
        with self.assertRaises(ValueError):
            home.rename(rows, master, [], "mac:AA:00:00:00:00:08", "kitchen plug")

    def test_hub_linked_sensors_take_the_hubs_address_and_own_rooms(self):
        master = [{"Device": "Leak Hub", "MAC": "00:00:5E:00:53:A1", "IP": "10.0.0.8",
                   "Hostname": "ESP-91D1D8", "Status": "online"}]
        rows = [row(Device="", Name="Washer Leak Sensor", Room="Kitchen", Type="sensor", Via="Leak Hub"),
                row(Device="", Name="Guest Leak Sensor", Room="Garage", Type="sensor", Via="Leak Hub")]
        d = {x["id"]: x for x in home.board(master, ROOMS, rows)["devices"]}
        w = d["name:Washer Leak Sensor"]
        # the hub's status, but not its IP or MACs: those are the hub's
        self.assertEqual((w["via"], w["ip"], w["hub_ip"], w["macs"], w["status"], w["seen_as"],
                          w["room"]), ("Leak Hub", "", "10.0.0.8", [], "online", "", "Kitchen"))
        self.assertEqual(d["name:Guest Leak Sensor"]["room"], "Garage")
        self.assertEqual(d["Leak Hub"]["via"], "")
        self.assertEqual([x["name"] for x in d["Leak Hub"]["linked"]],
                         ["Guest Leak Sensor", "Washer Leak Sensor"])
        self.assertEqual(w["via_id"], "Leak Hub")
        home.rename(rows, master, [], "Leak Hub", "Govee Hub")      # links follow a rename
        self.assertEqual({r["Via"] for r in rows if not r["Device"]}, {"Govee Hub"})

    def test_linked_devices_with_and_without_a_mac_and_a_protocol(self):
        master = [{"Device": "Camera Hub", "MAC": "00:00:5E:00:53:B1", "IP": "10.0.0.20",
                   "Status": "online"},
                  {"Device": "Porch Camera", "MAC": "00:00:5E:00:53:B2", "IP": "10.0.0.21",
                   "Status": "offline"}]
        rows = [row(Device="Camera Hub", Name="Garage Camera Hub", Type="hub"),
                row(Device="Porch Camera", Name="Porch Camera", Type="camera",
                    Via="Camera Hub", Protocol="proprietary"),
                row(Device="", Name="Porch Motion", Type="sensor", Via="Camera Hub",
                    Protocol="zigbee")]
        b = home.board(master, ROOMS, rows)
        d = {x["id"]: x for x in b["devices"]}
        cam, mot = d["Porch Camera"], d["name:Porch Motion"]
        # one with its own MAC keeps its own address and status
        self.assertEqual((cam["ip"], cam["status"], cam["protocol"]),
                         ("10.0.0.21", "offline", "proprietary"))
        self.assertEqual((mot["ip"], mot["macs"], mot["status"], mot["protocol"]),
                         ("", [], "online", "zigbee"))
        self.assertEqual([(x["name"], x["own_mac"], x["protocol"]) for x in d["Camera Hub"]["linked"]],
                         [("Porch Camera", True, "proprietary"), ("Porch Motion", False, "zigbee")])
        self.assertEqual(b["hubs"], ["Camera Hub"])
        self.assertIn({"key": "z-wave", "label": "Z-Wave"}, b["protocols"])

    def test_set_link_and_add_linked(self):
        master = [{"Device": "Hue Bridge", "MAC": "00:00:5E:00:53:C1", "Status": "online"},
                  {"Device": "Lamp Plug", "MAC": "00:00:5E:00:53:C2", "Status": "online"}]
        rows = [row(Device="Hue Bridge", Name="Hue Bridge", Type="hub")]
        r = home.set_link(rows, master, "Lamp Plug", "hue bridge ", "Z-Wave")   # drafts a row
        self.assertEqual((r["Device"], r["Via"], r["Protocol"]), ("Lamp Plug", "Hue Bridge", "z-wave"))
        self.assertEqual(home.set_link(rows, master, "Lamp Plug", "", "")["Via"], "")
        self.assertIsNone(home.set_link(rows, master, "Nope", "Hue Bridge", ""))
        for via, proto in (("Not A Device", ""), ("Hue Bridge", "carrier pigeon")):
            with self.assertRaises(ValueError):
                home.set_link(rows, master, "Lamp Plug", via, proto)
        with self.assertRaises(ValueError):
            home.set_link(rows, master, "Hue Bridge", "Hue Bridge", "")       # not itself
        n = len(rows)
        new = home.add_linked(rows, master, "  Kitchen  Bulb ", "Hue Bridge", "zigbee",
                              "kitchen", "light", ROOMS)
        self.assertEqual((new["Device"], new["Name"], new["Room"], new["Type"], new["Via"],
                          new["Protocol"], home._key(new)),
                         ("", "Kitchen Bulb", "Kitchen", "light", "Hue Bridge", "zigbee",
                          "name:Kitchen Bulb"))
        for args in (("kitchen bulb", "Hue Bridge"), ("Lamp Plug", "Hue Bridge"), ("", "Hue Bridge"),
                     ("Desk Bulb", ""), ("Desk Bulb", "Ghost Hub"), ("Desk Bulb", "Hue Bridge", "x")):
            with self.assertRaises(ValueError, msg=args):
                home.add_linked(rows, master, *args)
        self.assertEqual(len(rows), n + 1)                 # a refused add leaves nothing behind
        self.assertEqual(home.protocol_key("Wi-Fi"), "wifi")
        self.assertEqual(home.protocol_key("zwave"), "z-wave")
        self.assertEqual(home.protocol_key("RF"), "rf")
        errors, _ = home.check(ROOMS, [row(Device="", Name="Kitchen Bulb", Room="Kitchen",
                                           Type="light", Via="Hue Bridge", Protocol="smoke")])
        self.assertTrue(any("Protocol 'smoke'" in e for e in errors), errors)

    def test_app_names_round_trip_and_on_the_board(self):
        self.assertEqual(home.parse_app_names("tuya=Loft; smartthings=Fan Light; bad; x="),
                         {"tuya": "Loft", "smartthings": "Fan Light"})
        self.assertEqual(home.format_app_names({"tuya": "a;b=c", "ha": "  "}), "tuya=a b c")
        master = [{"Device": "WeMo Study", "MAC": "AA:00:00:00:00:01", "Status": "online",
                   "AppNames": "smartthings=Study"}]
        rows = [row(Device="WeMo Study", Name="Office Switch"),
                row(Device="", Name="Washer Leak Sensor", AppNames="govee=H5054_A00A_Washer")]
        d = {x["id"]: x for x in home.board(master, ROOMS, rows)["devices"]}
        self.assertEqual(d["WeMo Study"]["apps"], {"smartthings": "Study"})
        rows[0]["AppNames"] = "blink=Study Cam; smartthings=Stale"          # row's own + scanned
        d = {x["id"]: x for x in home.board(master, ROOMS, rows)["devices"]}
        self.assertEqual(d["WeMo Study"]["apps"], {"blink": "Study Cam", "smartthings": "Study"})
        self.assertEqual(d["name:Washer Leak Sensor"]["apps"], {"govee": "H5054_A00A_Washer"})
        self.assertEqual(home.board(master, ROOMS, rows)["platforms"],
                         ["blink", "govee", "smartthings"])

    def test_board_matches_names_whatever_the_quotes(self):
        # devices.csv says Alex's (straight); the room row was typed Alex’s (curly)
        master = [{"Device": "Alex's Mac Studio", "MAC": "AA:00:00:00:00:01",
                   "Status": "online", "IP": "10.0.0.8"},
                  {"Device": "Alex's Mac Studio", "MAC": "AA:00:00:00:00:02",
                   "Status": "offline", "IP": "10.0.0.9"}]
        rows = [row(Device="Alex’s Mac Studio", Name="Office Mac Studio")]
        devs = home.board(master, ROOMS, rows)["devices"]
        self.assertEqual(len(devs), 1)                      # no extra unassigned card
        d = devs[0]
        self.assertEqual((d["name"], d["status"]), ("Office Mac Studio", "online"))
        self.assertEqual(sorted(d["macs"]), ["AA:00:00:00:00:01", "AA:00:00:00:00:02"])
        self.assertEqual(d["device"], "Alex’s Mac Studio")  # the row's own spelling, for edits

    def test_guess_app_brand_before_parent_company(self):
        g = lambda dev, vendor="", host="": home.guess_app(  # noqa: E731
            {"Device": dev, "Vendor": vendor, "Hostname": host})
        self.assertEqual(g("Front Door Camera", "Amazon Technologies", "blink-sync-module"), "blink")
        self.assertEqual(g("Echo Dot", "Amazon Technologies"), "alexa")
        self.assertEqual(g("PetCube", "Tianjin Hualai Technology"), "petcube")
        self.assertEqual(g("Pet Cam", "Tianjin Hualai Technology"), "wyze")
        self.assertEqual(g("OBi200 VoIP"), "obihai")
        self.assertEqual(g("Living Room TV", "Samsung Electronics"), "smartthings")
        self.assertEqual(g("Hue Bridge", "Signify"), "hue")
        self.assertEqual(g("Sprinkler", "Orbit Irrigation"), "bhyve")
        self.assertEqual(g("Mystery box", "Acme"), "")
        # every catalog app has a label and a portal
        self.assertTrue(all(a["label"] and a["portal"] for a in home.app_catalog()))

    def test_device_app_set_then_cloud_then_guess(self):
        cam = {"Device": "Front Door Camera", "Vendor": "Amazon Technologies"}
        self.assertEqual(home.device_app("", {"blink": "Front Door"}, cam), ("blink", False))
        self.assertEqual(home.device_app("", {}, cam), ("alexa", False))
        # a hub that lists the device says nothing about its own app
        self.assertEqual(home.device_app("", {"ha": "Plug"}, {"Device": "Kasa Plug"}),
                         ("kasa", False))
        self.assertEqual(home.device_app("tuya", {}, cam), ("smartlife", True))
        self.assertEqual(home.device_app(home.NO_APP, {"blink": "x"}, cam), ("", True))

    def test_board_app_columns_and_set_app(self):
        master = [{"Device": "Kasa Plug", "MAC": "AA:00:00:00:00:01", "Status": "online",
                   "Vendor": "TP-Link", "AppNames": "ha=Sofa; kasa=Sofa"},
                  {"Device": "Pet Cam", "MAC": "AA:00:00:00:00:02", "Status": "online",
                   "Vendor": "Tianjin Hualai Technology"}]
        rows = [row(Device="", Name="Kitchen Lamp", Description="Feit smart bulb")]
        b = home.board(master, ROOMS, rows)
        d = {x["id"]: x for x in b["devices"]}
        self.assertEqual(d["Kasa Plug"]["in_apps"], ["kasa", "ha"])
        self.assertEqual((d["Pet Cam"]["app"], d["Pet Cam"]["app_set"]), ("wyze", False))
        self.assertEqual(d["name:Kitchen Lamp"]["app"], "feit")      # brand from Description
        self.assertEqual(sorted(a["key"] for a in b["apps"]), sorted(home.APP_KEYS))
        labels = [a["label"].lower() for a in b["apps"]]
        self.assertEqual(labels, sorted(labels))                   # columns by name
        # moving Pet Cam to Petcube drafts its home.csv row with Native set
        self.assertIsNotNone(home.set_app(rows, master, "Pet Cam", "petcube"))
        self.assertEqual(rows[-1]["Device"], "Pet Cam")
        self.assertEqual(rows[-1]["Native"], "petcube")
        d = {x["id"]: x for x in home.board(master, ROOMS, rows)["devices"]}
        self.assertEqual((d["Pet Cam"]["app"], d["Pet Cam"]["app_set"]), ("petcube", True))
        home.set_app(rows, master, "Pet Cam", home.NO_APP)
        d = {x["id"]: x for x in home.board(master, ROOMS, rows)["devices"]}
        self.assertEqual(d["Pet Cam"]["in_apps"], [])
        with self.assertRaises(ValueError):
            home.set_app(rows, master, "Pet Cam", "nosuchapp")
        self.assertIsNone(home.set_app(rows, master, "mac:AA:00:00:00:00:09", "kasa"))

    def test_app_room_plan(self):
        rooms = [{"Room": "Kitchen", "Floor": "Down", "Aliases": ""},
                 {"Room": "Master Bedroom", "Floor": "Up", "Aliases": "Bedroom"},
                 {"Room": "Garage", "Floor": "Down", "Aliases": ""}]
        master = [{"Device": "Plug A", "AppNames": "tuya=Bed Plug"},
                  {"Device": "Plug B", "AppNames": "tuya=Kitchen Plug"},
                  {"Device": "Plug C", "AppNames": "tuya=Odd"}]
        rows = [row(Device="Plug A", Room="Master Bedroom"), row(Device="Plug B", Room="Kitchen"),
                row(Device="Plug C", Room="TODO"),
                row(Device="", Name="Garage Sensor", Room="Garage", AppNames="tuya=Door")]
        app = {"Living Room": [("Bed Plug", "a"), ("Kitchen Plug", "b")],
               "Bedroom ": [], "Kitchen": [], "": [("Odd", "c"), ("Door", "d"), ("Unknown", "e")]}
        got = [(p["id"], p["from"], p["to"], p["app_room"])
               for p in home.app_room_plan("tuya", app, master, rows, rooms)]
        self.assertEqual(got, [("d", "", "Garage", None),                   # room to create
                               ("b", "Living Room", "Kitchen", "Kitchen"),
                               ("a", "Living Room", "Master Bedroom", "Bedroom ")])  # alias room

    def test_check_via(self):
        rows = [row(Device="Plug", Via="Hub"), row(Device="", Name="Kitchen Leak Sensor",
                                                  Type="sensor", Via="Gone Hub")]
        errors, warnings = home.check(ROOMS, rows, master_names={"Plug", "Hub"})
        self.assertFalse(any("Via" in e for e in errors))      # a MAC'd device may have a hub too
        self.assertTrue(any("Via hub 'Gone Hub'" in w for w in warnings))

    def test_device_with_own_mac_and_a_hub_keeps_its_own_address(self):
        master = [{"Device": "Sync", "MAC": "AA:00:00:00:00:01", "IP": "10.0.0.1", "Status": "online"},
                  {"Device": "Pool Camera", "MAC": "AA:00:00:00:00:02", "IP": "10.0.0.2",
                   "Status": "offline"}]
        rows = [row(Device="Pool Camera", Name="Pool Camera", Type="camera", Via="Sync")]
        d = {x["id"]: x for x in home.board(master, ROOMS, rows)["devices"]}["Pool Camera"]
        self.assertEqual((d["via"], d["ip"], d["status"], d["macs"]),
                         ("Sync", "10.0.0.2", "offline", ["AA:00:00:00:00:02"]))

    def test_set_type_follows_default_expose_and_drafts_rows(self):
        rows = [row(Device="Hub", Type="TODO", Expose="")]
        home.set_type(rows, self.MASTER, "Hub", "hub")
        self.assertEqual((rows[0]["Type"], rows[0]["Expose"]), ("hub", ""))
        rows[0]["Type"], rows[0]["Expose"] = "plug", home.default_expose("plug")
        home.set_type(rows, self.MASTER, "Hub", "hub")            # default -> infra default
        self.assertEqual(rows[0]["Expose"], "")
        rows[0]["Expose"] = "ha"                                   # hand-set: kept
        home.set_type(rows, self.MASTER, "Hub", "light")
        self.assertEqual(rows[0]["Expose"], "ha")
        home.set_type(rows, self.MASTER, "Kitchen Plug", "")       # not in home.csv yet
        self.assertEqual((rows[-1]["Device"], rows[-1]["Type"]), ("Kitchen Plug", "TODO"))
        self.assertIsNone(home.set_type(rows, self.MASTER, "mac:AA:00:00:00:00:01", "plug"))
        with self.assertRaises(ValueError):
            home.set_type(rows, self.MASTER, "Hub", "spaceship")

    def test_delete_only_devices_without_a_mac(self):
        rows = [row(Device="Kitchen Plug"), row(Device="", Name="Pool Camera")]
        self.assertFalse(home.delete(rows, "Kitchen Plug"))
        self.assertFalse(home.delete(rows, "name:"))
        self.assertTrue(home.delete(rows, "name:Pool Camera"))
        self.assertEqual([r["Device"] for r in rows], ["Kitchen Plug"])

    def test_room_not_in_rooms_csv_is_unassigned(self):
        b = home.board([], ROOMS, [row(Device="Plug", Room="Attic")])
        self.assertEqual(b["devices"][0]["room"], "")

    def test_set_room_updates_or_adds(self):
        rows = [row(Device="Kitchen Plug")]
        home.set_room(rows, self.MASTER, "Kitchen Plug", "Garage")
        self.assertEqual(rows[0]["Room"], "Garage")
        home.set_room(rows, self.MASTER, "Kitchen Plug", "")
        self.assertEqual(rows[0]["Room"], "TODO")
        added = home.set_room(rows, self.MASTER, "Alex's MacBook", "Kitchen")
        self.assertEqual((added["Room"], len(rows)), ("Kitchen", 2))
        self.assertIsNone(home.set_room(rows, self.MASTER, "Nope", "Kitchen"))
        master = self.MASTER + [{"Device": "", "Vendor": "Unknown"}]
        for key in ("", "name:"):
            self.assertIsNone(home.set_room(rows, master, key, "Kitchen"))
        self.assertEqual(len(rows), 2)

    def test_rename_everywhere(self):
        master = [dict(r) for r in self.MASTER]
        rows = [row(Device="Kitchen Plug", Name="")]
        app = [{"App": "tuya", "Device": "Kitchen Plug", "Room": "Kitchen"}]
        old, new_id = home.rename(rows, master, app, "Kitchen Plug", "  Kitchen  Kettle ")
        self.assertEqual((old, new_id), ("Kitchen Plug", "Kitchen Kettle"))
        self.assertEqual([r["Device"] for r in master[:2]], ["Kitchen Kettle"] * 2)  # every MAC
        self.assertEqual((rows[0]["Device"], rows[0]["Name"]), ("Kitchen Kettle", "Kitchen Kettle"))
        self.assertEqual(app[0]["Device"], "Kitchen Kettle")

    def test_rename_adds_home_row_and_rejects_taken_names(self):
        master = [dict(r) for r in self.MASTER]
        rows = []
        home.rename(rows, master, [], "Blink Camera", "Driveway Camera")
        self.assertEqual((rows[0]["Device"], rows[0]["Type"]), ("Driveway Camera", "camera"))
        with self.assertRaisesRegex(ValueError, "already used"):
            home.rename(rows, master, [], "Kitchen Plug", "driveway camera")
        with self.assertRaisesRegex(ValueError, "unknown device"):
            home.rename(rows, master, [], "Nope", "Anything")
        home.rename(rows, master, [], "Driveway Camera", "Driveway camera")   # case-only change

    def test_rename_blank_key_touches_nothing(self):
        master = [dict(r) for r in self.MASTER]
        rows = [row(Device="", Name="Kitchen Ceiling Light")]
        for key in ("", "  ", "name:", "name: "):
            with self.assertRaisesRegex(ValueError, "unknown device"):
                home.rename(rows, master, [], key, "Oops")
        self.assertEqual([r["Device"] for r in master], [r["Device"] for r in self.MASTER])
        with self.assertRaisesRegex(ValueError, "60"):
            home.rename(rows, master, [], "Kitchen Plug", "x" * 61)

    def test_rename_device_with_no_network_presence(self):
        rows = [row(Device="", Name="Kitchen Ceiling Light")]
        _, new_id = home.rename(rows, [], [], "name:Kitchen Ceiling Light", "Kitchen Pendant")
        self.assertEqual((new_id, rows[0]["Name"]), ("name:Kitchen Pendant", "Kitchen Pendant"))

    def test_add_room_dedupes_by_alias(self):
        rooms = [dict(r) for r in ROOMS]
        self.assertEqual(home.add_room(rooms, "den"), "Family Room")
        self.assertEqual(home.add_room(rooms, " Attic  Room"), "Attic Room")
        self.assertEqual(rooms[-1], {"Room": "Attic Room", "Floor": "TODO", "Aliases": ""})


class TestRoomEdit(unittest.TestCase):
    def setUp(self):
        self.rooms = [dict(r) for r in ROOMS]          # Living Room, Family Room (Den), Kitchen...
        self.home = [row(Device="Lamp", Room="Kitchen"), row(Device="Plug", Room="kitchen"),
                     row(Device="TV", Room="Family Room")]

    def test_delete_room_unassigns_or_moves_its_devices(self):
        self.assertEqual(home.delete_room(self.rooms, self.home, "Kitchen"), 2)
        self.assertEqual([h["Room"] for h in self.home], ["TODO", "TODO", "Family Room"])
        self.assertNotIn("Kitchen", [r["Room"] for r in self.rooms])
        self.assertEqual(home.delete_room(self.rooms, self.home, "family room", "Living Room"), 1)
        self.assertEqual(self.home[2]["Room"], "Living Room")

    def test_delete_room_rejects_unknown_room_or_target(self):
        with self.assertRaisesRegex(ValueError, "unknown room"):
            home.delete_room(self.rooms, self.home, "Attic")
        with self.assertRaisesRegex(ValueError, "cannot move"):
            home.delete_room(self.rooms, self.home, "Kitchen", "Kitchen")
        with self.assertRaisesRegex(ValueError, "cannot move"):
            home.delete_room(self.rooms, self.home, "Kitchen", "Attic")
        self.assertEqual(len(self.rooms), len(ROOMS))   # nothing removed on error

    def test_rename_room_relabels_devices_and_keeps_old_name_as_alias(self):
        self.assertEqual(home.rename_room(self.rooms, self.home, "Kitchen", " Galley  Kitchen "), 2)
        r = next(r for r in self.rooms if r["Room"] == "Galley Kitchen")
        self.assertEqual(r["Aliases"], "Kitchen")
        self.assertEqual([h["Room"] for h in self.home][:2], ["Galley Kitchen"] * 2)
        self.assertEqual(home.room_words(self.rooms)["kitchen"], "Galley Kitchen")

    def test_rename_room_to_own_alias_drops_that_alias(self):
        home.rename_room(self.rooms, self.home, "Family Room", "Den")
        r = next(r for r in self.rooms if r["Room"] == "Den")
        self.assertEqual(r["Aliases"], "Family Room")

    def test_rename_room_rejects_a_name_another_room_uses(self):
        with self.assertRaisesRegex(ValueError, "already used by room 'Family Room'"):
            home.rename_room(self.rooms, self.home, "Kitchen", "den")
        with self.assertRaisesRegex(ValueError, "already used"):
            home.rename_room(self.rooms, self.home, "Kitchen", "Living Room")
        home.rename_room(self.rooms, self.home, "Kitchen", "KITCHEN")   # case-only is fine
        self.assertIn("KITCHEN", [r["Room"] for r in self.rooms])

    def test_edit_room_floor_and_aliases(self):
        home.edit_room(self.rooms, "kitchen", " Downstairs ", "Galley, galley,  Cook Room ")
        r = next(r for r in self.rooms if r["Room"] == "Kitchen")
        self.assertEqual((r["Floor"], r["Aliases"]), ("Downstairs", "Galley, Cook Room"))
        with self.assertRaisesRegex(ValueError, "already used by room 'Family Room'"):
            home.edit_room(self.rooms, "Kitchen", "Downstairs", "Den")   # Family Room's alias
        with self.assertRaisesRegex(ValueError, "unknown room"):
            home.edit_room(self.rooms, "Attic", "", "")


class TestTypeEdit(unittest.TestCase):
    def setUp(self):
        self.types = home.default_types()
        self.home = [row(Device="Hub", Type="hub", Expose=""),
                     row(Device="Pump", Type="appliance", Expose="ha, google, alexa, apple"),
                     row(Device="Odd", Type="appliance", Expose="ha")]

    def test_add_type_normalises_and_rejects_duplicates(self):
        self.assertEqual(home.add_type(self.types, " Pool  Pump ", infra=False), "pool_pump")
        self.assertIn("pool_pump", home.type_names(self.types))
        with self.assertRaisesRegex(ValueError, "already exists"):
            home.add_type(self.types, "pool-pump")
        for bad in ("", "9volt", "todo", "a/b"):
            with self.assertRaises(ValueError):
                home.add_type(self.types, bad)

    def test_edit_type_renames_devices_and_infra_moves_default_expose(self):
        key, moved = home.edit_type(self.types, self.home, "appliance", "Pool Equipment", True)
        self.assertEqual((key, moved), ("pool_equipment", 2))
        self.assertEqual([h["Type"] for h in self.home], ["hub", "pool_equipment", "pool_equipment"])
        self.assertIn("pool_equipment", home.infra_types(self.types))
        self.assertEqual(self.home[1]["Expose"], "")        # was the default: follows
        self.assertEqual(self.home[2]["Expose"], "ha")      # set by hand: kept
        with self.assertRaisesRegex(ValueError, "already exists"):
            home.edit_type(self.types, self.home, "hub", "network", True)

    def test_delete_type_moves_devices_or_marks_todo(self):
        self.assertEqual(home.delete_type(self.types, self.home, "appliance", "plug"), 2)
        self.assertEqual(self.home[1]["Type"], "plug")
        self.assertEqual(home.delete_type(self.types, self.home, "hub"), 1)
        self.assertEqual(self.home[0]["Type"], "TODO")
        self.assertNotIn("hub", home.type_names(self.types))
        with self.assertRaisesRegex(ValueError, "cannot move"):
            home.delete_type(self.types, self.home, "plug", "hub")       # gone now
        # an emptied list stays empty: it never falls back to the built-in one
        for t in home.type_names(self.types):
            home.delete_type(self.types, [], t)
        self.assertEqual(home.type_names(self.types), [])
        with self.assertRaisesRegex(ValueError, "unknown type"):
            home.set_type(self.home, [], "Hub", "plug", self.types)

    def test_board_and_check_use_the_edited_types(self):
        home.add_type(self.types, "pool pump")
        rows = [row(Device="Pump", Room="Kitchen", Type="pool_pump", Name="Kitchen Pump")]
        b = home.board([], ROOMS, rows, self.types)
        self.assertIn("pool_pump", b["types"])
        errors, _ = home.check(ROOMS, rows, None, self.types)
        self.assertFalse([e for e in errors if "Type" in e])
        errors, _ = home.check(ROOMS, rows)                       # built-in list: unknown
        self.assertTrue([e for e in errors if "pool_pump" in e])


class TestAppEdit(unittest.TestCase):
    def setUp(self):
        self.apps = home.default_apps()

    def test_add_app_goes_first_so_a_brand_beats_its_parent(self):
        cam = {"Device": "Ring Doorbell", "Vendor": "Amazon Technologies"}
        self.assertEqual(home.guess_app(cam, self.apps), "alexa")
        key = home.add_app(self.apps, "Ring", "https://account.ring.com", "Ring|doorbell")
        self.assertEqual(key, "ring")
        self.assertEqual(self.apps[0]["Match"], "ring|doorbell")       # lower-cased
        self.assertEqual(home.guess_app(cam, self.apps), "ring")
        with self.assertRaisesRegex(ValueError, "already exists"):
            home.add_app(self.apps, "RING")
        for label, portal, match in (("", "", ""), ("X", "javascript:alert(1)", ""),
                                     ("X", "https://a b", ""), ("X", "", "(unclosed"),
                                     ("None", "", ""), ("123", "", "")):
            with self.assertRaises(ValueError):
                home.add_app(self.apps, label, portal, match)

    def test_edit_app_keeps_key_and_delete_unsets_native(self):
        home.edit_app(self.apps, "kasa", "TP-Link Kasa", "LOCAL", "kasa|tapo")
        a = home._find_app(self.apps, "kasa")
        self.assertEqual((a["Label"], a["Portal"], a["Match"]), ("TP-Link Kasa", "local", "kasa|tapo"))
        rows = [row(Device="Plug", Native="kasa"), row(Device="Light", Native="hue")]
        self.assertEqual(home.delete_app(self.apps, rows, "kasa"), 1)
        self.assertEqual([r["Native"] for r in rows], ["", "hue"])
        self.assertIsNone(home._find_app(self.apps, "kasa"))
        with self.assertRaises(ValueError):
            home.set_app(rows, [], "Plug", "kasa", self.apps)              # gone now
        with self.assertRaisesRegex(ValueError, "unknown app"):
            home.edit_app(self.apps, "kasa", "Kasa", "", "")

    def test_load_apps_and_types_fall_back_only_when_the_file_is_missing(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "apps.csv")
            self.assertEqual(len(home.load_apps(p)), len(home.APP_CATALOG))
            home.write_csv(p, home.APP_FIELDS, [])
            self.assertEqual(home.load_apps(p), [])
            t = os.path.join(d, "types.csv")
            self.assertEqual(home.type_names(home.load_types(t)), home.TYPES)
            home.write_csv(t, home.TYPE_FIELDS, [{"Type": "gizmo", "Infra": "yes"}])
            self.assertEqual(home.infra_types(home.load_types(t)), {"gizmo"})


if __name__ == "__main__":
    unittest.main()
