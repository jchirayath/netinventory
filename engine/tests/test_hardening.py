"""Tests for the fixes from the engineering-standard review: atomic writes,
who may edit, security headers, the audit trail, honest alerts and
battery detection, a blind scan, sync's local conflict check, one name key,
and the static snapshot. Synthetic data only."""
import argparse
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import battery  # noqa: E402
import home  # noqa: E402
import monitor  # noqa: E402
import netinv  # noqa: E402
import store  # noqa: E402
import sync  # noqa: E402
from test_battery import _ServerCase  # noqa: E402

T0 = dt.datetime(2026, 1, 1, 12, 0, 0)


def _text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _put(path, text, mode="w"):
    with open(path, mode, encoding="utf-8", newline="") as f:
        f.write(text)


class TestStore(unittest.TestCase):
    def test_write_is_whole_or_not_at_all(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "home.csv")
            store.write_rows(p, ["Device", "Room"], [{"Device": "TV", "Room": "Den"}])

            def boom():
                yield {"Device": "Lamp", "Room": "Hall"}
                raise RuntimeError("killed mid-write")
            with self.assertRaises(RuntimeError):
                store.write_rows(p, ["Device", "Room"], boom())
            self.assertEqual(store.read_rows(p, ["Device", "Room"]),
                             [{"Device": "TV", "Room": "Den"}])     # the old file, whole
            self.assertEqual(os.listdir(d), ["home.csv"])             # no temp file left

    def test_secret_mode(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "token.json")
            store.write_text(p, "{}", mode=0o600)
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)


class TestCredsOnly(unittest.TestCase):
    def test_export_only_named_providers(self):
        store_ = {("agent", "token"): "tok",
                  ("tuya", "api_key"): "vendor-secret"}
        out = io.StringIO()
        with mock.patch("connectors.kc_get", lambda p, f: store_.get((p, f))), \
                mock.patch.object(sys, "stdout", out), \
                mock.patch.object(out, "isatty", return_value=False, create=True):
            netinv.cmd_creds(argparse.Namespace(action="export", only="agent"))
        data = json.loads(out.getvalue())
        self.assertEqual(sorted(data["creds"]), ["agent"])
        self.assertEqual(data["tokens"], {})
        self.assertNotIn("vendor-secret", out.getvalue())


class TestServeHardening(_ServerCase):
    def test_security_headers(self):
        self.start()
        import urllib.request
        with urllib.request.urlopen(self.base + "/", timeout=10) as r:
            self.assertIn("frame-ancestors 'none'", r.headers["Content-Security-Policy"])
            self.assertEqual(r.headers["X-Frame-Options"], "DENY")
            self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
            html = r.read().decode()
        self.assertNotIn('onclick="rename(', html)    # no value inside an inline handler

    def test_audit_records_who_edited(self):
        self.start(editors="family", trusted="127.0.0.1/32", local=None)
        signed = {"X-Forwarded-For": "10.0.0.5", "X-Auth-Request-Groups": "family"}
        self.assertEqual(self.post("/api/battery-log", {"device": "Garage Lock"},
                                   {**signed, "X-Auth-Request-Email": "kid@aspl.net"})[0], 200)
        self.assertEqual(self.post("/api/battery-log", {"device": "Garage Lock"})[0], 200)
        # a viewer's refusal stays in the access log only
        self.assertEqual(self.post("/api/battery-log", {"device": "Garage Lock"},
                                   {"X-Forwarded-For": "10.0.0.6"})[0], 403)
        # the line is written just after the reply goes out: give it a moment
        import time
        for _ in range(100):
            rows = store.read_rows(netinv.AUDIT_LOG, ["Who", "Action", "Target", "Status"])
            if len(rows) >= 2:
                break
            time.sleep(0.02)
        time.sleep(0.1)
        rows = store.read_rows(netinv.AUDIT_LOG, ["Who", "Action", "Target", "Status"])
        self.assertEqual([(r["Who"], r["Action"], r["Target"], r["Status"]) for r in rows],
                         [("kid@aspl.net", "battery-log", "Garage Lock", "200"),
                          ("this machine", "battery-log", "Garage Lock", "200")])

    def test_refusals_are_not_audited(self):
        self.start(local=False)
        import urllib.error
        import urllib.request
        for _ in range(5):                 # wrong Content-Type: 415
            req = urllib.request.Request(self.base + "/api/battery-log", data=b"{}",
                                         headers={"Content-Type": "text/plain"})
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(req, timeout=10).close()
        self.assertFalse(os.path.exists(netinv.AUDIT_LOG))

    def test_reads_are_not_audited(self):
        self.start()
        self.get("/api/batteries")
        self.assertFalse(os.path.exists(netinv.AUDIT_LOG))


class TestBatteryDetection(unittest.TestCase):
    def levels(self, *readings):
        log, hist, before = [], [], {}
        for r in readings:
            after = {"Flume": r}
            battery.record_levels(log, hist, before, after)
            before = after
        return log

    def test_label_wobble_is_not_a_replacement(self):
        m = {"pct": 50, "label": "medium", "provider": "flume"}
        h = {"pct": 100, "label": "high", "provider": "flume"}
        self.assertEqual(self.levels(m, h, m, h), [])

    def test_provider_switch_is_not_a_replacement(self):
        self.assertEqual(self.levels({"pct": 30, "label": "30", "provider": "ha"},
                                     {"pct": 100, "label": "high", "provider": "tuya"}), [])

    def test_real_rises_still_count(self):
        self.assertEqual(len(self.levels({"pct": 15, "label": "15", "provider": "ha"},
                                         {"pct": 95, "label": "95", "provider": "ha"})), 1)
        self.assertEqual(len(self.levels({"pct": 10, "label": "low", "provider": "blink"},
                                         {"pct": 100, "label": "ok", "provider": "blink"})), 1)


def _row(device, mac):
    r = {k: "" for k in netinv.FIELDS}
    r.update({"Device": device, "MAC": mac, "IP": "10.0.0.5", "Status": "online"})
    return r


class TestBlindScan(unittest.TestCase):
    def test_no_lan_view_judges_no_one(self):
        m = {k: "" for k in monitor.FIELDS}
        m.update({"Device": "NAS", "Enabled": "yes", "OfflineAfter": "1m"})
        master = {"AA:BB:CC:00:00:01": _row("NAS", "AA:BB:CC:00:00:01")}
        state = {}
        probes = []
        for minutes in (0, 5, 60):
            a = monitor.run([m], master, state, seen_online=set(), lan_checked=False,
                            now=T0 + dt.timedelta(minutes=minutes),
                            probe_fn=lambda *x: probes.append(x))
            self.assertEqual(a, [])
        self.assertEqual(probes, [])
        self.assertNotIn("up", state["NAS"])           # 'not checked', not 'offline'


class TestUndeliveredAlerts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(netinv, "EVENTS_LOG", os.path.join(self.tmp.name, "events.csv"))
        p.start()
        self.addCleanup(p.stop)
        for name in ("log", "warn", "error"):
            q = mock.patch.object(netinv, name)
            q.start()
            self.addCleanup(q.stop)
        self.master = {"AA:BB:CC:00:00:01": _row("NAS", "AA:BB:CC:00:00:01")}

    def test_failed_email_is_kept_and_resent(self):
        alerts = [("NAS", "offline", "offline for 31m")]
        with mock.patch.object(netinv, "email_settings", return_value={"to": "x@example.com"}), \
                mock.patch.object(netinv, "send_email", return_value=(False, "SMTP: 535")):
            left = netinv.deliver_monitor_alerts(alerts, self.master, [], True, False)
        self.assertEqual([a[:3] for a in left], [list(alerts[0])])
        sent = []
        with mock.patch.object(netinv, "email_settings", return_value={"to": "x@example.com"}), \
                mock.patch.object(netinv, "send_email",
                                  side_effect=lambda s, b: sent.append(b) or (True, "sent")):
            left2 = netinv.deliver_monitor_alerts([], self.master, [], True, False, pending=left)
        self.assertEqual(left2, [])
        self.assertIn("NAS", sent[0])

    def test_not_configured_is_not_queued_forever(self):
        with mock.patch.object(netinv, "email_settings", return_value={}):
            self.assertEqual(netinv.deliver_monitor_alerts(
                [("NAS", "offline", "x")], self.master, [], True, False), [])


class TestAlertNames(unittest.TestCase):
    def test_a_sensor_with_no_network_row_gets_its_home_name_and_room(self):
        mon = dict({k: "" for k in monitor.FIELDS}, Device="Motion Sensor", Match="ha=Motion Sensor")
        blank = {k: "" for k in home.HOME_FIELDS}
        rows = [dict(blank, Name="Entry Motion Sensor", Room="Entry",
                     AppNames="smartthings=Motion Sensor"),
                dict(blank, Device="NAS", Name="Office NAS", Room="Office")]
        master = {"AA:BB:CC:00:00:01": _row("NAS", "AA:BB:CC:00:00:01")}
        sent, events = [], []
        with mock.patch.object(monitor, "load", return_value=[mon]), \
                mock.patch.object(netinv, "log"), \
                mock.patch.object(netinv, "log_events", side_effect=lambda r, kind: events.extend(r)), \
                mock.patch.object(netinv, "email_settings", return_value={"to": "x@example.com"}), \
                mock.patch.object(netinv, "send_email",
                                  side_effect=lambda s, b: sent.append((s, b)) or (True, "sent")):
            for dev in ("Motion Sensor", "NAS", "Unlisted Sensor"):
                netinv.deliver_monitor_alerts([(dev, "online", "back online after 2h")],
                                              master, rows, True, False)
        self.assertEqual(sent[0][0], "netinventory: Entry Motion Sensor back online after 2h")
        self.assertIn("BACK ONLINE: Entry Motion Sensor\n", sent[0][1])
        self.assertIn("Room: Entry ", sent[0][1])
        self.assertIn("BACK ONLINE: NAS\n", sent[1][1])        # a network device keeps its name
        self.assertIn("Room: Office ", sent[1][1])
        self.assertIn("BACK ONLINE: Unlisted Sensor\n", sent[2][1])
        self.assertIn("Room: - ", sent[2][1])
        self.assertEqual(events[0]["Device"], "Motion Sensor")  # the history's key


class TestSyncLocalConflict(unittest.TestCase):
    def test_edit_during_sync_is_not_overwritten(self):
        hdr = "Room;Floor;Aliases\r\n"
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            _put(os.path.join(a, "rooms.csv"), hdr + "Kitchen;1;\r\n")
            _put(os.path.join(b, "rooms.csv"), hdr + "Kitchen;1;\r\nOffice;2;\r\n")

            class Racing(sync.LocalTarget):
                def export(self):
                    out = super().export()
                    # serve saves an edit here while the other copy answers
                    _put(os.path.join(a, "rooms.csv"), "Garage;0;\r\n", "a")
                    return out
            with self.assertRaises(sync.Conflict):
                sync.sync(a, Racing(b), log=lambda *_: None)
            self.assertIn("Garage", _text(os.path.join(a, "rooms.csv")))
            sync.sync(a, sync.LocalTarget(b), log=lambda *_: None)     # next try merges all
            text = _text(os.path.join(a, "rooms.csv"))
            self.assertTrue(all(r in text for r in ("Kitchen", "Office", "Garage")))


class TestSyncMissingFile(unittest.TestCase):
    def test_a_wiped_copy_gets_the_file_back_instead_of_deleting_it_here(self):
        hdr = "Room;Floor;Aliases\r\n"
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            _put(os.path.join(a, "rooms.csv"), hdr + "Kitchen;1;\r\nOffice;2;\r\n")
            sync.sync(a, sync.LocalTarget(b), log=lambda *_: None)    # both have it now
            os.remove(os.path.join(b, "rooms.csv"))                    # the other copy is wiped
            sync.sync(a, sync.LocalTarget(b), log=lambda *_: None)
            for d in (a, b):
                text = _text(os.path.join(d, "rooms.csv"))
                self.assertIn("Kitchen", text)
                self.assertIn("Office", text)


class TestStoreKeepsMode(unittest.TestCase):
    def test_rewrite_keeps_permissions(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.csv")
            store.write_text(p, "a", mode=0o600)
            store.write_text(p, "b")
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)


class TestServeEdges(_ServerCase):
    def test_garbled_request_still_gets_an_answer(self):
        import socket
        self.start()
        port = self.srv.server_address[1]
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(b"NONSENSE\r\n\r\n")
            self.assertIn(b"400", s.recv(200))

    def test_tokenless_agent_probes_are_not_audited(self):
        with mock.patch.object(netinv, "agent_token", return_value="tok-for-tests-0123456789"):
            self.start()
        import urllib.error
        import urllib.request
        for _ in range(3):
            req = urllib.request.Request(self.base + "/api/agent/sync", data=b"{}",
                                         headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(req, timeout=10).close()
        self.assertFalse(os.path.exists(netinv.AUDIT_LOG))


class TestNameKey(unittest.TestCase):
    def test_quote_style_and_spacing_are_the_same_name(self):
        self.assertEqual(home.name_key("Jacob’s  Mac"), home.name_key("jacob's mac"))
        self.assertIs(monitor.norm, home.name_key)


class TestSnapshot(unittest.TestCase):
    def test_every_page_says_snapshot_and_none_polls(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(netinv, "api_payload", return_value={}):
            netinv.export_site(d)
            for rel in ("index.html", "rooms/index.html", "batteries/index.html"):
                html = _text(os.path.join(d, rel))
                self.assertIn("snapshot taken", html, rel)
                self.assertNotIn("setInterval(load", html, rel)


if __name__ == "__main__":
    unittest.main()
