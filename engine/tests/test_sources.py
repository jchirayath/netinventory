"""sources.py and the Sources page: turning sources off, pausing them,
setting up and deleting their accounts, and what the schedule then skips."""
import datetime as dt
import json
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import connectors  # noqa: E402
import health  # noqa: E402
import netinv  # noqa: E402
import sources  # noqa: E402
import sync  # noqa: E402
from test_battery import _ServerCase  # noqa: E402

T = lambda d, h, m=0: dt.datetime(2026, 12, d, h, m)  # noqa: E731


class _Files(unittest.TestCase):
    """The Sources files and a plain-file credential store in a temp dir."""
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        p = lambda n: os.path.join(self._td.name, n)  # noqa: E731
        self.p = p
        for target, k, v in ((netinv, "SOURCES_CSV", p("sources.csv")),
                             (netinv, "SOURCE_SETUP", p("source_setup.json")),
                             (netinv, "SOURCE_HEALTH", p("h.json")),
                             (netinv, "REFRESH_REQUESTS", p("refresh_requests.csv")),
                             (sources, "PATH", p("sources.csv")),
                             (connectors, "_keychain", lambda: False),
                             (netinv, "keychain_creds", lambda: (None, None))):
            m = mock.patch.object(target, k, v)
            m.start()
            self.addCleanup(m.stop)
        m = mock.patch.dict(os.environ, {"NETINV_CREDENTIALS": p("credentials.json")})
        m.start()
        self.addCleanup(m.stop)


class TestState(_Files):
    def test_off_pause_resume_and_note(self):
        f = netinv.SOURCES_CSV
        self.assertTrue(sources.active("tuya", f))
        sources.update(f, "tuya", enabled=False, who="alex@example.com")
        self.assertEqual(sources.inactive(f), {"tuya": "off"})
        sources.update(f, "tuya", enabled=True)
        self.assertEqual(sources.load(f), {})               # a row saying nothing goes
        sources.update(f, "ble", pause="1d", now=T(1, 9))
        self.assertEqual(sources.load(f)["ble"]["PausedUntil"], "2026-12-02T09:00:00")
        self.assertEqual(sources.state(sources.load(f)["ble"], T(1, 20)), "paused")
        self.assertEqual(sources.state(sources.load(f)["ble"], T(2, 9, 1)), "on")  # by itself
        sources.update(f, "ble", note="  new\\nbattery   week ")
        sources.update(f, "ble", pause="")
        row = sources.load(f)["ble"]
        self.assertEqual((row["PausedUntil"], sources.state(row)), ("", "on"))
        self.assertEqual(row["Note"], "new\\nbattery week")
        with self.assertRaises(ValueError):
            sources.update(f, "ble", pause="tomorrow-ish")
        with self.assertRaises(ValueError):
            sources.update(f, "ble", pause="2020-01-01T00:00", now=T(1, 9))
        sources.forget(f, "ble")
        self.assertEqual(sources.load(f), {})

    def test_health_shows_off_sources_and_never_alerts_on_them(self):
        h = netinv.SOURCE_HEALTH
        health.record(h, "tuya", False, message="token expired", now=T(1, 0))
        health.record(h, "blink", False, message="bad password", now=T(1, 0))
        off = {"tuya": "paused"}
        st = {s["source"]: s["state"] for s in health.summary(h, now=T(1, 1), off=off)}
        self.assertEqual(st, {"tuya": "paused", "blink": "failing"})
        self.assertEqual([a["source"] for a in health.due_alerts(h, now=T(2, 1), off=off)],
                         ["blink"])
        health.forget(h, "blink")
        self.assertNotIn("blink", health.load(h))

    def test_the_schedule_skips_what_is_off_but_check_now_does_not(self):
        sources.update(netinv.SOURCES_CSV, "tuya", enabled=False)
        sources.update(netinv.SOURCES_CSV, "ble", pause="1h")
        ran = []
        readers = {"tuya": lambda c: ran.append("tuya") or [],
                   "blink": lambda c: ran.append("blink") or []}
        with mock.patch.object(connectors, "BATTERY_READERS", readers), \
                mock.patch.object(connectors, "creds", return_value={"x": "y"}), \
                mock.patch.object(connectors, "battery_ble", side_effect=AssertionError("paused")):
            connectors.batteries()
            self.assertEqual(ran, ["blink"])
            connectors.batteries(["tuya"], ble=False)       # asked for by name
            self.assertEqual(ran, ["blink", "tuya"])
            self.assertEqual(connectors.batteries([], ble=False), [])   # none means none
        with mock.patch.object(connectors, "configured_providers", return_value=["tuya", "kasa"]), \
                mock.patch.dict(connectors.DISCOVERERS, {"tuya": lambda c: 1 / 0,
                                                         "kasa": lambda c: []}), \
                mock.patch.object(connectors, "creds", return_value={}), \
                mock.patch("builtins.print"):
            connectors.discover()                            # tuya off: never called
        self.assertFalse(netinv.src_on("tuya"))
        self.assertTrue(netinv.src_on("gateway"))

    def test_refresh_all_leaves_off_sources_alone(self):
        sources.update(netinv.SOURCES_CSV, "internet", enabled=False)
        netinv.request_refresh("*")
        with mock.patch.object(netinv, "refresh_source") as rs, mock.patch("builtins.print"):
            netinv.refresh_requests_pass({})
        self.assertEqual(sorted(c.args[0] for c in rs.call_args_list),
                         ["code", "gateway", "ha-presence"])


class TestAccounts(_Files):
    def test_set_up_edit_and_delete_an_account(self):
        with self.assertRaises(ValueError) as e:
            netinv.set_credentials("ha", {"url": "http://ha.local:8123"})
        self.assertIn("token", str(e.exception))             # still needed
        self.assertEqual(netinv.set_credentials(
            "ha", {"url": "http://ha.local:8123", "token": "s3cret"}), ["url", "token"])
        self.assertEqual(connectors.creds("ha"), {"url": "http://ha.local:8123", "token": "s3cret"})
        # blank keeps what's stored; the setup file names fields, never values
        self.assertEqual(netinv.set_credentials("ha", {"url": "http://h2:8123", "token": ""}),
                         ["url"])
        self.assertEqual(connectors.creds("ha")["token"], "s3cret")
        raw = open(netinv.SOURCE_SETUP).read()
        self.assertNotIn("s3cret", raw)
        self.assertNotIn("h2", raw)
        self.assertEqual(json.loads(raw)["sources"]["ha"]["set"], ["url", "token"])
        for bad in ({"nope": "x"}, {"url": "a\nb"}, {"url": "x" * 5000}):
            with self.assertRaises(ValueError):
                netinv.set_credentials("ha", bad)
        with self.assertRaises(ValueError):
            netinv.set_credentials("mdns", {})               # no account
        health.record(netinv.SOURCE_HEALTH, "ha", True)
        sources.update(netinv.SOURCES_CSV, "ha", note="moving it")
        netinv.delete_source("ha")
        self.assertIsNone(connectors.creds("ha"))
        self.assertNotIn("ha", health.load(netinv.SOURCE_HEALTH))
        self.assertEqual(sources.load(netinv.SOURCES_CSV), {})
        with self.assertRaises(ValueError):
            netinv.delete_source("internet")

    def test_api_lists_every_source_and_values_only_locally(self):
        netinv.set_credentials("ha", {"url": "http://ha.local:8123", "token": "s3cret"})
        sources.update(netinv.SOURCES_CSV, "blink", enabled=False, note="away")
        with mock.patch.object(netinv, "runs_checks_here", return_value=True):
            a = netinv.api_sources(local=True)
            b = netinv.api_sources(local=False)
        s = {x["source"]: x for x in a["sources"]}
        self.assertEqual(s["ha"]["setup"], "ready")
        self.assertEqual(s["tuya"]["setup"], "none")
        self.assertEqual(s["mdns"]["setup"], "builtin")
        self.assertEqual((s["blink"]["state"], s["blink"]["note"]), ("off", "away"))
        self.assertEqual({f["name"]: f.get("value") for f in s["ha"]["fields"]},
                         {"url": "http://ha.local:8123", "token": None})
        self.assertTrue(a["can_credential"])
        self.assertNotIn("s3cret", json.dumps(a))
        self.assertNotIn("ha.local", json.dumps(b))
        self.assertFalse(b["can_credential"])
        # a copy the scanner feeds goes by source_setup.json
        with mock.patch.object(netinv, "runs_checks_here", return_value=False), \
                mock.patch.object(netinv, "credential_stored", side_effect=AssertionError):
            c = {x["source"]: x for x in netinv.api_sources(local=True)["sources"]}
        self.assertEqual((c["ha"]["setup"], c["govee"]["setup"]), ("ready", "none"))
        os.remove(netinv.SOURCE_SETUP)
        with mock.patch.object(netinv, "runs_checks_here", return_value=False):
            c = {x["source"]: x for x in netinv.api_sources()["sources"]}
        self.assertEqual(c["ha"]["setup"], "unknown")

    def test_files_sync_and_back_up(self):
        self.assertEqual(sync.FILES["sources.csv"][:2], ("merge3", ("Source",)))
        self.assertEqual(sync.FILES["source_setup.json"][0], "push")
        self.assertIn("sources.csv", netinv.backup_files())
        self.assertIn("source_setup.json", netinv.SCAN_FILES)


class TestEndpoints(_ServerCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        p = lambda n: os.path.join(self._td.name, n)  # noqa: E731
        for target, k, v in ((netinv, "SOURCES_CSV", p("sources.csv")),
                             (netinv, "SOURCE_SETUP", p("source_setup.json")),
                             (netinv, "SOURCE_HEALTH", p("h.json")),
                             (netinv, "REFRESH_REQUESTS", p("refresh_requests.csv")),
                             (connectors, "_keychain", lambda: False),
                             (netinv, "keychain_creds", lambda: (None, None))):
            m = mock.patch.object(target, k, v)
            m.start()
            self.addCleanup(m.stop)
        m = mock.patch.dict(os.environ, {"NETINV_CREDENTIALS": p("credentials.json")})
        m.start()
        self.addCleanup(m.stop)

    def test_turn_off_and_pause_from_any_editor(self):
        self.start()
        self.assertEqual(self.post("/api/source-set", {"source": "tuya", "enabled": False})[1],
                         {"state": "off", "paused_until": ""})
        code, body = self.post("/api/source-set", {"source": "ble", "pause": "1w"})
        self.assertEqual((code, body["state"]), (200, "paused"))
        self.assertEqual(self.post("/api/source-set", {"source": "nope", "enabled": False})[0], 400)
        self.assertEqual(self.post("/api/source-set", {"source": "ble", "enabled": "no"})[0], 400)
        self.assertEqual(self.post("/api/source-set", {"source": "ble", "pause": "soon"})[0], 400)
        self.assertEqual(sources.inactive(netinv.SOURCES_CSV), {"tuya": "off", "ble": "paused"})
        self.assertIn("Sources", self.get("/sources"))
        self.assertIn('"tuya"', self.get("/api/sources"))

    def test_accounts_only_on_the_scanner_from_itself(self):
        self.start()
        body = {"source": "waterguru", "fields": {"url": "https://ph.example", "token": "t0k"}}
        with mock.patch.object(netinv, "runs_checks_here", return_value=False):
            code, j = self.post("/api/source-credentials", body)
        self.assertEqual(code, 403)
        self.assertIn("Mac that scans", j["error"])
        with mock.patch.object(netinv, "runs_checks_here", return_value=True), \
                mock.patch.object(netinv, "refresh_source",
                                  return_value={"state": "ok", "message": ""}) as rs:
            code, j = self.post("/api/source-credentials", body)
            self.assertEqual((code, j), (200, {"saved": ["url", "token"], "state": "ok",
                                               "message": ""}))
            rs.assert_called_once_with("waterguru")
            self.assertEqual(self.post("/api/source-credentials",
                                       {"source": "waterguru", "fields": {"pin": "1"}})[0], 400)
            self.assertEqual(self.post("/api/source-delete", {"source": "waterguru"}),
                             (200, {"deleted": True}))
        self.assertIsNone(connectors.creds("waterguru"))
        audit = open(netinv.AUDIT_LOG).read()
        self.assertIn("waterguru", audit)
        self.assertNotIn("t0k", audit)                       # names, never values

    def test_a_lan_visitor_cannot_set_accounts(self):
        self.start(local=False, editors="editors", trusted="127.0.0.1")
        with mock.patch.object(netinv, "runs_checks_here", return_value=True):
            code, _ = self.post("/api/source-credentials",
                                {"source": "ha", "fields": {"url": "x", "token": "y"}})
        self.assertEqual(code, 403)


class TestPage(unittest.TestCase):
    def test_sources_tab_and_page_script(self):
        import shutil
        import subprocess
        html = netinv.render_page(netinv._SOURCES_PAGE, "sources", writable=True)
        self.assertIn('href="sources"', html)
        script = html.split("<script>")[1].split("</script>")[0]
        self.assertNotIn("__WRITABLE__", script)
        if shutil.which("node"):                 # a Python escape can break a JS string
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
                f.write(script)
            self.addCleanup(os.remove, f.name)
            r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

if __name__ == "__main__":
    unittest.main()
