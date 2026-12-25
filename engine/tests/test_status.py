"""status.py and the Status page: internet, code version, backups, old
flaps, the per-source health clocks, and Check now / Refresh all."""
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import health  # noqa: E402
import netinv  # noqa: E402
import status  # noqa: E402
import store  # noqa: E402
import sync  # noqa: E402
from test_battery import _ServerCase  # noqa: E402

T = lambda d, h, m=0: dt.datetime(2026, 11, d, h, m)  # noqa: E731


class _Tmp(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = self._td.name

    def p(self, name):
        return os.path.join(self.dir, name)


class TestInternet(_Tmp):
    def test_outages_and_uptime(self):
        f = self.p("internet.json")
        self.assertIsNone(status.record_internet(f, True, T(29, 10)))
        self.assertIsNone(status.record_internet(f, True, T(29, 11)))
        self.assertEqual(status.record_internet(f, False, T(29, 12)), ("down", "2026-11-29T12:00:00"))
        self.assertIsNone(status.record_internet(f, False, T(29, 12, 10)))
        self.assertEqual(status.record_internet(f, True, T(29, 12, 30)),
                         ("2026-11-29T12:00:00", "2026-11-29T12:30:00"))
        status.record_speed(f, 412.5, T(29, 13))
        s = status.internet_summary(f, T(30, 12), days=1)
        self.assertTrue(s["up"])
        self.assertEqual(s["since"], "2026-11-29T12:30:00")
        self.assertEqual(s["outages"], [{"start": "2026-11-29T12:00:00",
                                         "end": "2026-11-29T12:30:00", "minutes": 30}])
        self.assertEqual(s["down_minutes"], 30)
        self.assertAlmostEqual(s["uptime_pct"], 97.92, places=2)
        self.assertEqual(s["speed_last"], ["2026-11-29T13:00:00", 412.5])

    def test_ongoing_outage_and_unknown(self):
        f = self.p("internet.json")
        self.assertFalse(status.internet_summary(f)["known"])
        status.record_internet(f, False, T(30, 9))
        s = status.internet_summary(f, T(30, 10))
        self.assertEqual(s["outages"][0]["end"], None)
        self.assertEqual(s["down_minutes"], 60)

    def test_check_internet_needs_one_probe(self):
        with mock.patch("socket.create_connection", side_effect=[OSError, OSError, mock.MagicMock()]):
            self.assertTrue(status.check_internet())
        with mock.patch("socket.create_connection", side_effect=OSError):
            self.assertFalse(status.check_internet())


class TestFlaps(unittest.TestCase):
    def row(self, ts, ev, mac="6A:00:00:00:00:01"):
        return [ts, ev, mac, "", "", "", "", "", "scan"]

    def test_old_short_flaps_go_long_gaps_and_new_rows_stay(self):
        rows = [self.row("2026-10-01T08:00:00", "join"),
                self.row("2026-10-01T09:00:00", "leave"),          # back 4 min later: a flap
                self.row("2026-10-01T09:04:00", "back"),
                self.row("2026-10-01T12:00:00", "leave"),          # gone 2 hours: real
                self.row("2026-10-01T14:00:00", "back"),
                self.row("2026-10-01T15:00:00", "leave", "6A:00:00:00:00:02"),
                self.row("2026-11-29T09:00:00", "leave"),          # recent: kept as is
                self.row("2026-11-29T09:02:00", "back")]
        kept = status.compact_flaps(rows, dt.datetime(2026, 11, 1))
        self.assertEqual([r[0][11:16] for r in kept],
                         ["08:00", "12:00", "14:00", "15:00", "09:00", "09:02"])

    def test_spans_survive_to_the_gap(self):
        rows = [self.row("2026-10-01T09:00:00", "leave"), self.row("2026-10-01T09:10:00", "back"),
                self.row("2026-10-01T10:00:00", "offline"), self.row("2026-10-01T10:20:00", "online")]
        self.assertEqual(len(status.compact_flaps(rows, dt.datetime(2026, 11, 1), gap_min=15)), 2)


class TestBackups(_Tmp):
    def setUp(self):
        super().setUp()
        self.data = self.p("data")
        self.dest = self.p("data/backups")
        os.makedirs(self.data)
        for n, t in (("home.csv", "Device;Room\nx;Office\n"), ("people.csv", "Person;Device;Presence\n")):
            with open(os.path.join(self.data, n), "w") as f:
                f.write(t)

    def test_daily_archive_keeps_days_and_lists(self):
        allowed = ["home.csv", "people.csv", "events.csv"]
        for day in (1, 20, 30):
            path, names = status.make_backup(self.data, self.dest, allowed,
                                             today=dt.date(2026, 11, day), keep_days=15)
        self.assertEqual(names, ["home.csv", "people.csv"])     # events.csv doesn't exist
        self.assertEqual([b["date"] for b in status.list_backups(self.dest)],
                         ["2026-11-30", "2026-11-20"])
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
        self.assertEqual(status.backup_contents(self.dest, "2026-11-30"), ["home.csv", "people.csv"])

    def test_restore_puts_files_back_and_keeps_what_was_there(self):
        allowed = ["home.csv", "people.csv"]
        status.make_backup(self.data, self.dest, allowed, today=dt.date(2026, 11, 29))
        with open(os.path.join(self.data, "home.csv"), "w") as f:
            f.write("Device;Room\nx;Garage\n")
        done = status.restore(self.data, self.dest, "2026-11-29", allowed, only=["home.csv"],
                              today=dt.date(2026, 11, 30))
        self.assertEqual(done, ["home.csv"])
        self.assertIn("Office", open(os.path.join(self.data, "home.csv")).read())
        with tarfile.open(os.path.join(self.dest, "netinv-2026-11-30.tar.gz")) as t:
            self.assertIn(b"Garage", t.extractfile("home.csv").read())   # the edit isn't lost
        with self.assertRaises(ValueError):
            status.restore(self.data, self.dest, "../x", allowed)
        with self.assertRaises(ValueError):
            status.restore(self.data, self.dest, "2026-11-29", allowed, only=["devices.csv"])

    def test_restore_ignores_names_outside_the_data_files(self):
        os.makedirs(self.dest, exist_ok=True)
        with tarfile.open(os.path.join(self.dest, "netinv-2026-11-28.tar.gz"), "w:gz") as t:
            t.add(os.path.join(self.data, "home.csv"), arcname="../evil.csv")
            t.add(os.path.join(self.data, "home.csv"), arcname="home.csv")
        done = status.restore(self.data, self.dest, "2026-11-28", ["home.csv"],
                              today=dt.date(2026, 11, 30))
        self.assertEqual(done, ["home.csv"])
        self.assertFalse(os.path.exists(self.p("evil.csv")))


class TestCodeVersion(_Tmp):
    def git(self, cwd, *a):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *a],
                       cwd=cwd, check=True, capture_output=True)

    def test_version_file_outside_git(self):
        with open(self.p("VERSION"), "w") as f:
            f.write("abc1234\n")
        with mock.patch("subprocess.run", side_effect=OSError):
            self.assertEqual(status.code_version(self.dir), "abc1234")
        with open(self.p("VERSION"), "w") as f:
            f.write("$Format:%h$\n")                    # not from git archive
        with mock.patch("subprocess.run", side_effect=OSError):
            self.assertEqual(status.code_version(self.dir), "")

    def test_behind_main(self):
        origin, work = self.p("origin"), self.p("work")
        os.makedirs(origin)
        self.git(origin, "init", "-q", "-b", "main")
        self.git(origin, "commit", "-q", "--allow-empty", "-m", "one")
        self.git(self.dir, "clone", "-q", origin, work)
        running = status.code_version(work)
        self.assertEqual(status.code_check(work, running),
                         (True, f"runs {running}, the latest on main"))
        self.git(origin, "commit", "-q", "--allow-empty", "-m", "two")
        ok, msg = status.code_check(work, running)
        self.assertFalse(ok)
        self.assertIn("1 change(s) behind main", msg)
        self.assertIn("./scan-jobs.sh update", msg)
        self.git(work, "merge", "-q", "--ff-only", "origin/main")    # pulled, not restarted
        ok, msg = status.code_check(work, running)
        self.assertIn("restart the jobs", msg)


class TestHealthClocks(_Tmp):
    def test_scan_goes_idle_in_minutes_others_in_days(self):
        f = self.p("h.json")
        health.record(f, "scan", True, now=T(30, 10))
        health.record(f, "tuya", True, now=T(30, 10))
        st = {s["source"]: s["state"] for s in health.summary(f, now=T(30, 10, 30))}
        self.assertEqual(st, {"scan": "idle", "tuya": "ok"})
        kinds = {s["source"]: s["kind"] for s in health.summary(f, now=T(30, 10, 30))}
        self.assertEqual(kinds, {"scan": "network", "tuya": "cloud"})

    def test_sync_alerts_after_an_hour(self):
        f = self.p("h.json")
        health.record(f, "sync", False, message="refusing", now=T(30, 10))
        health.record(f, "tuya", False, message="401", now=T(30, 10))
        self.assertEqual([a["source"] for a in health.due_alerts(f, now=T(30, 11, 5))], ["sync"])
        self.assertEqual(health.due_alerts(f, now=T(30, 11, 10)), [])        # once


class _Files(_Tmp):
    """netinv's Status files in a temp dir; this copy isn't the scanner."""
    def setUp(self):
        super().setUp()
        for k, v in (("REFRESH_REQUESTS", "refresh_requests.csv"), ("SOURCE_HEALTH", "h.json"),
                     ("INTERNET_JSON", "internet.json"), ("BACKUP_DIR", "backups"),
                     ("HA_PRESENCE", "ha_presence.json"), ("SYNC_TARGET", "")):
            m = mock.patch.object(netinv, k, self.p(v) if v else v)
            m.start()
            self.addCleanup(m.stop)


class TestHaRooms(_Files):
    """ha_rooms_pass: netinventory's rooms -> Home Assistant's areas."""
    def run_pass(self, refuse=False):
        import home
        master = {"1": {"MAC": "AA:00:00:00:00:01", "Device": "Desk Lamp", "Hostname": ""},
                  "2": {"MAC": "AA:00:00:00:00:02", "Device": "Fridge Plug", "Hostname": ""},
                  "3": {"MAC": "AA:00:00:00:00:03", "Device": "Phone", "Hostname": ""},
                  "4": {"MAC": "AA:00:00:00:00:04", "Device": "Hall Light", "Hostname": ""}}

        def h(dev, room, name=""):
            r = {k: "" for k in home.HOME_FIELDS}
            r.update(Device=dev, Room=room, Name=name)
            return r
        rows = [h("Desk Lamp", "Den", name="Den Desk Lamp"), h("Fridge Plug", "Kitchen"),
                h("Phone", "Roaming"), h("Hall Light", "TODO")]
        devices = [{"id": "d1", "name": "Desk Lamp", "mac": "AA:00:00:00:00:01", "area_id": ""},
                   {"id": "d2", "name": "Fridge Plug", "mac": "AA:00:00:00:00:02", "area_id": "lr"},
                   {"id": "d3", "name": "Phone", "mac": "AA:00:00:00:00:03", "area_id": ""},
                   {"id": "d4", "name": "Hall Light", "mac": "AA:00:00:00:00:04", "area_id": "lr"},
                   {"id": "d5", "name": "Zigbee Bulb", "mac": "", "area_id": "lr"}]
        areas = {"k1": "kitchen", "lr": "Living Room"}           # case differs: still Kitchen
        calls = []

        def ha_call(c, msgs, **kw):
            calls.extend(msgs)
            if msgs[0]["type"] == "config/area_registry/create":
                return [{"name": m["name"], "area_id": m["name"].lower()} for m in msgs]
            if refuse:
                raise RuntimeError("Unauthorized")
            return [{}]
        with mock.patch("connectors.creds", return_value={"url": "x", "token": "t"}), \
                mock.patch("connectors.ha_registry", return_value=(devices, areas)), \
                mock.patch("connectors.ha_call", side_effect=ha_call), \
                mock.patch.object(netinv, "load_master", return_value=master), \
                mock.patch("home.load_home", return_value=rows), \
                mock.patch("home.load_rooms", return_value=[]), \
                mock.patch.object(netinv, "log"):
            moved = netinv.ha_rooms_pass()
        return moved, calls, health.load(netinv.SOURCE_HEALTH)["ha-rooms"]

    def test_moves_matched_devices_creates_areas_never_renames(self):
        moved, calls, h = self.run_pass()
        self.assertEqual(moved, 2)
        self.assertEqual([m for m in calls if m["type"] == "config/area_registry/create"],
                         [{"type": "config/area_registry/create", "name": "Den"}])
        updates = {m["device_id"]: m for m in calls
                   if m["type"] == "config/device_registry/update"}
        # Den created for d1, d2 to the existing Kitchen; no Name ever pushed;
        # Roaming, TODO and the unmatched Zigbee bulb are left alone
        self.assertEqual(updates, {
            "d1": {"type": "config/device_registry/update", "device_id": "d1", "area_id": "den"},
            "d2": {"type": "config/device_registry/update", "device_id": "d2", "area_id": "k1"}})
        self.assertEqual(h["state"], "ok")
        self.assertIn("moved 2 device(s)", h["message"])
        self.assertIn("created area(s) Den", h["message"])

    def test_refused_change_is_a_failing_source(self):
        moved, _, h = self.run_pass(refuse=True)
        self.assertEqual(moved, 0)
        self.assertEqual(h["state"], "failing")
        self.assertIn("admin", h["message"])

    def test_failed_area_create_is_recorded_not_raised(self):
        with mock.patch("connectors.creds", return_value={"url": "x", "token": "t"}), \
                mock.patch("connectors.ha_registry", return_value=(
                    [{"id": "d1", "name": "Lamp", "mac": "AA:00:00:00:00:01", "area_id": ""}], {})), \
                mock.patch("connectors.ha_call", side_effect=RuntimeError("Unauthorized")), \
                mock.patch.object(netinv, "load_master", return_value={
                    "1": {"MAC": "AA:00:00:00:00:01", "Device": "Lamp", "Hostname": ""}}), \
                mock.patch("home.load_home", return_value=[
                    {**{k: "" for k in __import__("home").HOME_FIELDS}, "Device": "Lamp",
                     "Room": "Den"}]), \
                mock.patch("home.load_rooms", return_value=[]):
            self.assertIsNone(netinv.ha_rooms_pass())
        h = health.load(netinv.SOURCE_HEALTH)["ha-rooms"]
        self.assertEqual(h["state"], "failing")
        self.assertIn("Unauthorized", h["message"])

    def test_no_ha_setup_is_none_and_reads_nothing(self):
        with mock.patch("connectors.creds", return_value=None), \
                mock.patch("connectors.ha_registry") as reg:
            self.assertIsNone(netinv.ha_rooms_pass())
        reg.assert_not_called()


class TestRefresh(_Files):
    def test_requests_are_run_once_and_star_reads_everything(self):
        netinv.request_refresh("tuya", "alex@example.com")
        netinv.request_refresh("tuya")
        netinv.request_refresh("*")
        rows = store.read_rows(netinv.REFRESH_REQUESTS, netinv.REFRESH_FIELDS)
        self.assertEqual([r["Source"] for r in rows], ["tuya", "*", "*hub", "*web"])
        with mock.patch.object(netinv, "refresh_source") as rs, \
                mock.patch.object(netinv, "NODE", "scanner"), mock.patch("builtins.print"):
            self.assertTrue(netinv.refresh_requests_pass({}))
        ran = {c.args[0] for c in rs.call_args_list}
        self.assertLessEqual({"code", "gateway", "ha-presence", "internet", "tuya"}, ran)
        self.assertNotIn("traffic", ran)                    # a capture is never part of it
        # each other copy answers its own Refresh all
        self.assertEqual([r["Source"] for r in store.read_rows(netinv.REFRESH_REQUESTS,
                                                               netinv.REFRESH_FIELDS)],
                         ["*hub", "*web"])
        with mock.patch.object(netinv, "refresh_source") as rs, \
                mock.patch.object(netinv, "NODE", "scanner"):
            self.assertIsNone(netinv.refresh_requests_pass({}))
        rs.assert_not_called()
        with self.assertRaises(ValueError):
            netinv.request_refresh("scan")                  # runs every poll anyway

    def test_refresh_source_records_a_missing_setup(self):
        with mock.patch("connectors.creds", return_value=None):
            h = netinv.refresh_source("tuya")
        self.assertEqual(h["state"], "failing")
        self.assertIn("set-cloud tuya", h["message"])
        h = netinv.refresh_source("sync")
        self.assertIn("sync_target", h["message"])

    def test_api_status(self):
        health.record(netinv.SOURCE_HEALTH, "tuya", True, count=4)
        health.record(netinv.SOURCE_HEALTH, "scan", True, count=90)
        netinv.request_refresh("tuya")
        with mock.patch.object(netinv, "NODE", "web"):
            s = netinv.api_status()
        src = {x["source"]: x for x in s["sources"]}
        self.assertTrue(src["tuya"]["refreshable"])
        self.assertTrue(src["tuya"]["pending"])
        self.assertFalse(src["scan"]["refreshable"])
        self.assertIn("blink", [u["source"] for u in s["unused"]])
        self.assertNotIn("tuya", [u["source"] for u in s["unused"]])
        self.assertFalse(s["runs_here"])
        self.assertFalse(s["internet"]["known"])
        self.assertEqual(s["backups"], [])

    def test_sync_is_recorded(self):
        with mock.patch("sync.sync", side_effect=ValueError("refusing to write 'x.csv'")), \
                mock.patch("builtins.print"):
            self.assertIsNone(netinv.run_sync("pi@host:/x"))
        h = health.load(netinv.SOURCE_HEALTH)["sync"]
        self.assertEqual(h["state"], "failing")
        self.assertIn("refusing", h["message"])
        with mock.patch("sync.sync", side_effect=RuntimeError(
                "ssh pi@host: connection refused for pi@host:/x")), mock.patch("builtins.print"):
            netinv.run_sync("pi@host:/x")
        msg = health.load(netinv.SOURCE_HEALTH)["sync"]["message"]
        self.assertNotIn("host", msg)                 # every viewer reads this
        self.assertNotIn("/x", msg)
        with mock.patch("sync.sync", return_value={"people.csv": (False, True)}), \
                mock.patch("builtins.print"):
            netinv.run_sync("pi@host:/x")
        self.assertEqual(health.load(netinv.SOURCE_HEALTH)["sync"]["state"], "ok")

    def test_housekeeping_backs_up_daily_and_checks_the_internet(self):
        clocks = {}
        data = self.p("")
        with open(self.p("people.csv"), "w") as f:
            f.write("Person;Device;Presence\n")
        with mock.patch.object(netinv, "DATA_DIR", data), \
                mock.patch("status.check_internet", return_value=False), \
                mock.patch.object(netinv, "CODE_CHECK", False), \
                mock.patch("connectors.creds", return_value=None), \
                mock.patch("builtins.print"):
            netinv.housekeeping(clocks, once=True)
            netinv.housekeeping(clocks, once=True)
        self.assertEqual(len(status.list_backups(netinv.BACKUP_DIR)), 1)
        self.assertEqual(health.load(netinv.SOURCE_HEALTH)["internet"]["state"], "failing")
        self.assertFalse(status.load_json(netinv.INTERNET_JSON)["up"])


class TestRefreshEndpoint(_ServerCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        for k, v in (("REFRESH_REQUESTS", "refresh_requests.csv"), ("SOURCE_HEALTH", "h.json")):
            m = mock.patch.object(netinv, k, os.path.join(self._td.name, v))
            m.start()
            self.addCleanup(m.stop)
        self.start()

    def test_a_server_copy_queues_the_request(self):
        with mock.patch.object(netinv, "NODE", "web"):
            self.assertEqual(self.post("/api/refresh", {"source": "scan"})[0], 400)
            self.assertEqual(self.post("/api/refresh", {"source": "tuya"}), (202, {"queued": True}))
        self.assertEqual([r["Source"] for r in store.read_rows(netinv.REFRESH_REQUESTS,
                                                               netinv.REFRESH_FIELDS)], ["tuya"])

    def test_the_scanner_checks_right_away(self):
        with mock.patch.object(netinv, "runs_checks_here", return_value=True), \
                mock.patch.object(netinv, "refresh_source",
                                  return_value={"state": "failing", "message": "401"}):
            code, body = self.post("/api/refresh", {"source": "tuya"})
        self.assertEqual((code, body), (200, {"ran": True, "state": "failing", "message": "401"}))
        with mock.patch.object(netinv, "runs_checks_here", return_value=True):
            self.assertEqual(self.post("/api/refresh", {"source": "*"})[0], 202)  # the watch does it


class TestHaPresence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        j = lambda n: os.path.join(self.tmp.name, n)  # noqa: E731
        with open(j("people.csv"), "w") as f:
            f.write("Person;Device;Presence\nAlex;Alex's iPhone;yes\n")
        with open(j("events.csv"), "w") as f:
            f.write("Timestamp;Event;MAC;IP;Vendor;Hostname;Band;Device;Source\n"
                    "2026-11-30T07:00:00;back;6A:00:00:00:00:01;;;;;;scan\n"
                    "2026-11-30T16:00:00;leave;6A:00:00:00:00:01;;;;;;scan\n")
        for k, v in (("PEOPLE_CSV", "people.csv"), ("EVENTS_LOG", "events.csv"),
                     ("HA_PRESENCE", "ha.json")):
            m = mock.patch.object(netinv, k, j(v))
            m.start()
            self.addCleanup(m.stop)
        r = {k: "" for k in netinv.FIELDS}
        r.update(MAC="6A:00:00:00:00:01", Device="Alex's iPhone", Status="offline", LastSeen="2026-11-30")
        self.master = {r["MAC"]: r}

    def ha(self, state):
        with open(netinv.HA_PRESENCE, "w") as f:
            json.dump({"trackers": {"Alex’s iPhone": {"state": state, "changed": "2026-11-30T06:58:00"}}}, f)

    def test_a_sleeping_phone_is_home_when_ha_says_so(self):
        p = netinv.api_people(self.master, now=T(30, 18))[0]
        self.assertFalse(p["home"])
        self.ha("home")
        p = netinv.api_people(self.master, now=T(30, 18))[0]
        self.assertTrue(p["home"])
        self.assertEqual(p["since"], "2026-11-30T07:00:00")
        self.assertEqual(p["devices"][0]["ha"], "home")
        self.ha("not_home")
        self.assertFalse(netinv.api_people(self.master, now=T(30, 18))[0]["home"])

    def test_a_stuck_tracker_is_ignored_after_half_a_day(self):
        self.ha("home")
        self.assertFalse(netinv.api_people(self.master, now=T(30, 23) + dt.timedelta(hours=6))[0]["home"])


class TestPageAndEmail(unittest.TestCase):
    def test_status_page_scripts_parse(self):
        for writable in (True, False):
            html = netinv.render_page(netinv._STATUS_PAGE, "status", writable=writable)
            self.assertNotRegex(html, r"__[A-Z]+__")
            self.assertIn('href="status" class=on', html)
            for js in re.findall(r"<script>(.*?)</script>", html, re.S | re.I):
                with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
                    f.write(js)
                try:
                    r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
                except FileNotFoundError:
                    self.skipTest("node not installed")
                finally:
                    os.unlink(f.name)
                self.assertEqual(r.returncode, 0, r.stderr[:300])

    def test_devices_page_opens_a_linked_device(self):
        self.assertIn("get('device')", netinv.render_page(netinv._DASHBOARD, "devices"))

    def test_new_device_email_links_to_it(self):
        r = {k: "" for k in netinv.FIELDS}
        r.update(MAC="6A:00:00:00:00:07", IP="192.168.1.50")
        with mock.patch.object(netinv, "PUBLIC_URL", "https://net.example.org"):
            body = netinv.event_email([("join", r)])[1]
        self.assertIn("https://net.example.org/?device=6A:00:00:00:00:07", body)
        with mock.patch.object(netinv, "PUBLIC_URL", ""):
            self.assertNotIn("Open:", netinv.event_email([("join", r)])[1])

    def test_new_files_sync(self):
        self.assertEqual(sync.FILES["refresh_requests.csv"][0], "merge3")
        self.assertEqual(sync.FILES["internet.json"][0], "newest")
        self.assertIn("refresh_requests.csv", netinv.backup_files())


if __name__ == "__main__":
    unittest.main()
