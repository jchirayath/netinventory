"""sources.py and the Sources page: turning sources off, pausing them,
running each on the copy that can (the Mac, the Pi, the website), their
accounts on that copy, and how what they find reaches the scanner."""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import connectors  # noqa: E402
import health  # noqa: E402
import netinv  # noqa: E402
import sources  # noqa: E402
import store  # noqa: E402
import sync  # noqa: E402
from test_battery import _ServerCase  # noqa: E402

T = lambda d, h, m=0: dt.datetime(2026, 12, d, h, m)  # noqa: E731
CAN_ALL = {"lan": True, "ble": True, "traffic": True,
           "libs": {m: True for m in sources.LIBS}, "setup": {}}


def files_in(tc, tmp, node="scanner"):
    """The Sources files, a plain-file credential store, and the node, in tmp."""
    p = lambda n: os.path.join(tmp, n)  # noqa: E731
    for target, k, v in ((netinv, "SOURCES_CSV", p("sources.csv")),
                         (netinv, "SOURCE_RESULTS", p("source_results.json")),
                         (netinv, "NODES_JSON", p("nodes.json")),
                         (netinv, "SOURCE_HEALTH", p("h.json")),
                         (netinv, "REFRESH_REQUESTS", p("refresh_requests.csv")),
                         (netinv, "NODE", node),
                         (sources, "PATH", p("sources.csv")),
                         (sources, "RESULTS", p("source_results.json")),
                         (sources, "NODES", p("nodes.json")),
                         (sources, "NODE", node),
                         (connectors, "_keychain", lambda: False),
                         (netinv, "keychain_creds", lambda: (None, None)),
                         (netinv, "_on_home_network", lambda: True),
                         (netinv, "running_version", lambda: "abc1234")):
        m = mock.patch.object(target, k, v)
        m.start()
        tc.addCleanup(m.stop)
    m = mock.patch.dict(os.environ, {"NETINV_CREDENTIALS": p("credentials.json")})
    m.start()
    tc.addCleanup(m.stop)
    return p


class _Files(unittest.TestCase):
    node = "scanner"

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.p = files_in(self, self._td.name, self.node)


class TestState(_Files):
    def test_off_pause_resume_note_and_runs_on(self):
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
        sources.update(f, "ble", note="  new   battery ", pause="")
        self.assertEqual(sources.load(f)["ble"]["Note"], "new battery")
        for bad in ({"pause": "tomorrow-ish"}, {"pause": "2020-01-01T00:00"},
                    {"runs_on": "laptop"}):
            with self.assertRaises(ValueError):
                sources.update(f, "ble", now=T(1, 9), **bad)
        with self.assertRaises(ValueError):
            sources.update(f, "mdns", runs_on="hub")         # part of the scan
        sources.update(f, "tuya", runs_on="hub")
        self.assertEqual(sources.runner("tuya", path=f), "hub")
        self.assertFalse(sources.runs_here("tuya", f, "scanner"))
        self.assertTrue(sources.runs_here("tuya", f, "hub"))
        sources.update(f, "tuya", runs_on="scanner")
        self.assertNotIn("tuya", sources.load(f))            # the default says nothing

    def test_each_copy_knows_what_it_is(self):
        with mock.patch.object(netinv, "SYNC_TARGET", ""), \
                mock.patch.object(netinv, "AGENT_URL", ""), \
                mock.patch.object(netinv, "agent_token", return_value="t"):
            self.assertEqual(netinv._infer_node(), "hub")       # on the home network
            with mock.patch.object(netinv, "_on_home_network", return_value=False):
                self.assertEqual(netinv._infer_node(), "web")
            with mock.patch.dict(os.environ, {"NETINV_NODE": "web"}):
                self.assertEqual(netinv._infer_node(), "web")
        with mock.patch.object(netinv, "SYNC_TARGET", "pi@192.0.2.4:/x"):
            self.assertEqual(netinv._infer_node(), "scanner")

    def test_can_run(self):
        self.assertEqual(sources.can_run("tuya", None), (False, "not heard from yet"))
        web = {"node": "web", "lan": False, "libs": {}, "ble": False, "traffic": False}
        self.assertEqual(sources.can_run("smartthings", web), (True, ""))   # stdlib only
        self.assertEqual(sources.can_run("tuya", web), (False, "needs tinytuya"))
        self.assertEqual(sources.can_run("gateway", web)[1], "not on the home network")
        pi = dict(CAN_ALL, node="hub", ble=False)
        self.assertEqual(sources.can_run("ble", pi), (False, "no Bluetooth"))
        self.assertTrue(sources.can_run("traffic", pi)[0])
        self.assertFalse(sources.can_run("mdns", pi)[0])

    def test_health_off_sources_and_tombstones(self):
        h = netinv.SOURCE_HEALTH
        health.record(h, "tuya", False, message="token expired", now=T(1, 0))
        health.record(h, "blink", False, message="bad password", now=T(1, 0))
        off = {"tuya": "paused"}
        st = {s["source"]: s["state"] for s in health.summary(h, now=T(1, 1), off=off)}
        self.assertEqual(st, {"tuya": "paused", "blink": "failing"})
        self.assertEqual([a["source"] for a in health.due_alerts(h, now=T(2, 1), off=off)],
                         ["blink"])
        health.forget(h, "blink", now=T(2, 2))
        self.assertNotIn("blink", [s["source"] for s in health.summary(h, now=T(2, 3))])
        # the tombstone beats the other copy's older entry when they sync
        other = json.dumps({"blink": {"state": "failing", "last_try": "2026-12-01T00:00:00"}})
        merged = json.loads(sync.merge_keyed(open(h).read(), other, "last_try"))
        self.assertTrue(merged["blink"]["deleted"])
        health.record(h, "blink", True, now=T(3, 0))         # set up again: back
        self.assertEqual(health.load(h)["blink"]["state"], "ok")
        self.assertNotIn("deleted", health.load(h)["blink"])


class TestSyncRules(unittest.TestCase):
    def test_keyed_and_newest(self):
        self.assertEqual(sync.FILES["source_health.json"][:2], ("keyed", ("last_try",)))
        self.assertEqual(sync.FILES["source_results.json"][0], "keyed")
        self.assertEqual(sync.FILES["nodes.json"][0], "keyed")
        self.assertEqual(sync.FILES["sources.csv"][:2], ("merge3", ("Source",)))
        for f in ("traffic.json", "internet.json", "ha_presence.json"):
            self.assertEqual(sync.FILES[f][0], "newest")
        mine = json.dumps({"scan": {"last_try": "2026-12-01T10:00:00"},
                           "tuya": {"last_try": "2026-12-01T08:00:00", "state": "failing"}})
        theirs = json.dumps({"tuya": {"last_try": "2026-12-01T09:00:00", "state": "ok"},
                             "ha": {"last_try": "2026-12-01T07:00:00"}})
        m, t, _b = sync.merge_file("source_health.json", "", mine, theirs)
        self.assertEqual(m, t)
        d = json.loads(m)
        self.assertEqual(sorted(d), ["ha", "scan", "tuya"])
        self.assertEqual(d["tuya"]["state"], "ok")           # the Pi's later read wins
        self.assertEqual(sync.merge_file("source_health.json", "", "{bad", theirs)[:2],
                         ("{bad", theirs))                    # a broken file: left alone
        self.assertEqual(sync.merge_file("internet.json", "", "A", "B", mine_newer=False)[:2],
                         ("B", "B"))
        self.assertEqual(sync.merge_file("internet.json", "", "A", "", mine_newer=False)[:2],
                         ("A", "A"))

    def test_whole_sync_carries_the_pis_results_to_the_mac(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            with open(os.path.join(b, "source_results.json"), "w") as f:
                json.dump({"tuya": {"node": "hub", "at": "2026-12-01T09:00:00",
                                    "readings": [{"name": "x"}]}}, f)
            with open(os.path.join(a, "source_health.json"), "w") as f:
                json.dump({"scan": {"last_try": "2026-12-01T09:00:00"}}, f)
            sync.sync(a, sync.LocalTarget(b), log=lambda m: None, scanner=True)
            got = json.load(open(os.path.join(a, "source_results.json")))
            self.assertEqual(got["tuya"]["node"], "hub")
            self.assertIn("scan", json.load(open(os.path.join(b, "source_health.json"))))


class TestScheduleAndResults(_Files):
    def test_the_scanner_skips_sources_run_elsewhere_and_uses_their_results(self):
        sources.update(netinv.SOURCES_CSV, "tuya", runs_on="hub")
        sources.update(netinv.SOURCES_CSV, "blink", enabled=False)
        sources.update(netinv.SOURCES_CSV, "ble", runs_on="hub")
        now = dt.datetime.now()
        sources.put_result("tuya", {"readings": [{"name": "Door", "level": 80}],
                                    "items": [{"provider": "tuya", "name": "Door"}]},
                           node="hub", now=now)
        sources.put_result("ble", {"readings": [{"name": "Fridge", "level": 50}]},
                           node="hub", now=now - dt.timedelta(hours=10))      # too old
        sources.put_result("flume", {"readings": [{"name": "Meter"}]}, node="hub", now=now)
        ran = []
        readers = {"tuya": lambda c: ran.append("tuya") or [],
                   "blink": lambda c: ran.append("blink") or [],
                   "flume": lambda c: ran.append("flume") or []}
        with mock.patch.object(connectors, "BATTERY_READERS", readers), \
                mock.patch.object(connectors, "creds", return_value={"x": "y"}), \
                mock.patch.object(connectors, "battery_ble",
                                  side_effect=AssertionError("runs on the Pi")):
            got = connectors.batteries()
            # flume runs here: read here, and its old result from the Pi
            # (it ran there once) is not used
            self.assertEqual(ran, ["flume"])
            self.assertEqual([r["name"] for r in got], ["Door"])
            connectors.batteries(["tuya"], ble=False)          # asked for by name
            self.assertEqual(ran, ["flume", "tuya"])
            self.assertEqual(connectors.batteries([], ble=False), [])
        with mock.patch.dict(connectors.DISCOVERERS, {"tuya": lambda c: 1 / 0},
                             clear=True), \
                mock.patch.object(connectors, "creds", return_value={}), \
                mock.patch("builtins.print"):
            items = connectors.discover()                    # tuya on the Pi: not called
        self.assertEqual(items, [{"provider": "tuya", "name": "Door"}])

    def test_gateway_rows_from_the_pi_are_applied_once(self):
        sources.update(netinv.SOURCES_CSV, "gateway", runs_on="hub")
        mac = "6A:00:00:00:00:01"
        master = {mac: {k: "" for k in netinv.FIELDS}}
        master[mac].update(MAC=mac)
        sources.put_result("gateway", {"rows": [{"mac": mac, "online": True, "rssi": -50,
                                                 "link": "5G", "hostname": "lamp"}]},
                           node="hub")
        applied = [""]
        with mock.patch.object(netinv, "append_signal") as sig:
            self.assertEqual(netinv.remote_gateway_pass(master, applied), 1)
            self.assertEqual(netinv.remote_gateway_pass(master, applied), 0)   # same list
        self.assertEqual(master[mac]["RSSI"], "-50")
        sig.assert_called_once()


class TestHub(_Files):
    node = "hub"

    def test_collect_keeps_results_for_the_scanner(self):
        with mock.patch.object(connectors, "creds", return_value={"k": "v"}), \
                mock.patch.object(connectors, "batteries",
                                  return_value=[{"name": "Door", "level": 80}]), \
                mock.patch.object(connectors, "discover",
                                  return_value=[{"provider": "tuya", "name": "Door"}]):
            netinv.collect_source("tuya")
        e = json.load(open(netinv.SOURCE_RESULTS))["tuya"]
        self.assertEqual((e["node"], e["readings"][0]["name"], e["items"][0]["name"]),
                         ("hub", "Door", "Door"))
        with mock.patch.object(connectors, "creds", return_value=None):
            netinv.collect_source("blink")
        self.assertIn("the Pi", health.load(netinv.SOURCE_HEALTH)["blink"]["message"])

    def test_node_pass_runs_what_is_assigned_and_asked_here(self):
        sources.update(netinv.SOURCES_CSV, "tuya", runs_on="hub")
        sources.update(netinv.SOURCES_CSV, "flume", runs_on="web")
        netinv.request_refresh("tuya")
        netinv.request_refresh("code")                       # the scanner's
        with mock.patch.object(netinv, "collect_source") as cs, \
                mock.patch.object(netinv, "refresh_source") as rs, \
                mock.patch.object(netinv, "internet_pass"), \
                mock.patch.object(netinv, "INTERNET_CHECK", False), \
                mock.patch.object(netinv, "traffic_can_run", return_value=False), \
                mock.patch("builtins.print"):
            netinv.node_pass({})
        self.assertEqual([c.args[0] for c in rs.call_args_list], ["tuya"])
        self.assertEqual([c.args[0] for c in cs.call_args_list], ["tuya"])
        left = [r["Source"] for r in store.read_rows(netinv.REFRESH_REQUESTS,
                                                     netinv.REFRESH_FIELDS)]
        self.assertEqual(left, ["code"])
        self.assertIn("hub", json.load(open(netinv.NODES_JSON)))

    def test_refresh_all_asks_every_copy(self):
        netinv.request_refresh("*")
        rows = [r["Source"] for r in store.read_rows(netinv.REFRESH_REQUESTS,
                                                     netinv.REFRESH_FIELDS)]
        self.assertEqual(rows, ["*", "*hub", "*web"])
        with mock.patch.object(netinv, "refresh_source"), mock.patch("builtins.print"):
            self.assertTrue(netinv.refresh_requests_pass())
        rows = [r["Source"] for r in store.read_rows(netinv.REFRESH_REQUESTS,
                                                     netinv.REFRESH_FIELDS)]
        self.assertEqual(rows, ["*", "*web"])


class TestAccounts(_Files):
    def test_set_up_edit_and_delete_an_account(self):
        with self.assertRaises(ValueError) as e:
            netinv.set_credentials("ha", {"url": "http://ha.local:8123"})
        self.assertIn("token", str(e.exception))             # still needed
        self.assertEqual(netinv.set_credentials(
            "ha", {"url": "http://ha.local:8123", "token": "s3cret"}), ["url", "token"])
        self.assertEqual(connectors.creds("ha"), {"url": "http://ha.local:8123", "token": "s3cret"})
        # a new address needs the secret typed again: no sending the stored
        # token somewhere new without knowing it
        with self.assertRaises(ValueError) as e:
            netinv.set_credentials("ha", {"url": "http://elsewhere:8123"})
        self.assertIn("token typed again", str(e.exception))
        self.assertEqual(netinv.set_credentials("ha", {"url": "http://h2:8123", "token": "n3w"}),
                         ["url", "token"])
        self.assertEqual(netinv.set_credentials("ha", {"token": "n4w"}), ["token"])
        raw = open(netinv.NODES_JSON).read()
        self.assertNotIn("n4w", raw)
        self.assertNotIn("h2", raw)
        self.assertEqual(json.loads(raw)["scanner"]["setup"]["ha"], ["url", "token"])
        for bad in ({"nope": "x"}, {"url": "a\nb", "token": "t"}, {"token": "x" * 5000}):
            with self.assertRaises(ValueError):
                netinv.set_credentials("ha", bad)
        with self.assertRaises(ValueError):
            netinv.set_credentials("mdns", {})               # no account
        health.record(netinv.SOURCE_HEALTH, "ha", True)
        netinv.delete_source("ha")
        self.assertIsNone(connectors.creds("ha"))
        self.assertTrue(health.load(netinv.SOURCE_HEALTH)["ha"]["deleted"])
        with self.assertRaises(ValueError):
            netinv.delete_source("internet")

    def test_the_gateway_off_the_mac_lives_in_the_credential_store(self):
        netinv.set_credentials("gateway", {"password": "pw1"})
        self.assertEqual(netinv.gateway_creds(), ("admin", "pw1"))
        self.assertEqual(netinv.credentials_bundle("gateway")["creds"],
                         {"gateway": {"user": "admin", "password": "pw1"}})

    def test_copy_to_the_pi_pipes_the_account_over_ssh(self):
        netinv.set_credentials("flume", {"client_id": "c", "client_secret": "s",
                                         "username": "u@example.com", "password": "p"})
        with mock.patch.object(netinv, "SYNC_TARGET", "pi@192.0.2.4:/opt/x"), \
                mock.patch.object(sync.SshTarget, "_run", return_value="stored 4") as run:
            netinv.copy_credentials_to_hub("flume")
        sub, = run.call_args.args
        self.assertEqual(sub, "creds-import")
        self.assertEqual(json.loads(run.call_args.kwargs["stdin"])["creds"]["flume"]["password"], "p")
        with mock.patch.object(netinv, "NODE", "web"), self.assertRaises(ValueError):
            netinv.copy_credentials_to_hub("flume")

    def test_api_lists_where_each_source_can_run(self):
        netinv.set_credentials("ha", {"url": "http://ha.local:8123", "token": "s3cret"})
        sources.update(netinv.SOURCES_CSV, "blink", enabled=False, note="away")
        sources.update(netinv.SOURCES_CSV, "smartthings", runs_on="web")
        sources.put_node({"lan": False, "ble": False, "traffic": False, "libs": {},
                          "setup": {"smartthings": ["token"]}}, node="web")
        a = netinv.api_sources(local=True)
        b = netinv.api_sources(local=False)
        s = {x["source"]: x for x in a["sources"]}
        self.assertEqual(s["ha"]["setup"], "ready")
        self.assertEqual(s["mdns"]["setup"], "builtin")
        self.assertTrue(s["mdns"]["fixed"])
        self.assertEqual((s["blink"]["state"], s["blink"]["note"]), ("off", "away"))
        self.assertEqual((s["smartthings"]["runs_on"], s["smartthings"]["setup"]),
                         ("web", "ready"))                   # set up where it runs
        self.assertEqual(s["smartthings"]["setup_here"], "none")
        w = {x["node"]: x for x in s["tuya"]["where"]}
        self.assertEqual((w["web"]["can"], w["web"]["why"]), (False, "needs tinytuya"))
        self.assertEqual(w["hub"]["setup"], "unknown")        # the Pi hasn't reported
        self.assertEqual({f["name"]: f.get("value") for f in s["ha"]["fields"]},
                         {"url": "http://ha.local:8123", "token": None})
        self.assertTrue(a["can_credential"])
        self.assertNotIn("s3cret", json.dumps(a))
        self.assertNotIn("ha.local", json.dumps(b))
        self.assertFalse(b["can_credential"])
        self.assertEqual([n["node"] for n in a["nodes"]], ["scanner", "web"])


class TestEndpoints(_ServerCase):
    node = "scanner"

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        files_in(self, self._td.name, self.node)

    def test_turn_off_pause_and_move_from_any_editor(self):
        self.start()
        self.assertEqual(self.post("/api/source-set", {"source": "tuya", "enabled": False})[1],
                         {"state": "off", "runs_on": "scanner", "paused_until": ""})
        code, body = self.post("/api/source-set", {"source": "ble", "pause": "1w"})
        self.assertEqual((code, body["state"]), (200, "paused"))
        for bad in ({"source": "nope", "enabled": False}, {"source": "ble", "enabled": "no"},
                    {"source": "ble", "pause": "soon"}, {"source": "mdns", "runs_on": "hub"}):
            self.assertEqual(self.post("/api/source-set", bad)[0], 400)
        # the website has said it lacks tinytuya: refused; the Pi not heard: allowed
        sources.put_node({"lan": False, "libs": {}}, node="web")
        code, body = self.post("/api/source-set", {"source": "tuya", "runs_on": "web"})
        self.assertEqual(code, 400)
        self.assertIn("tinytuya", body["error"])
        self.assertEqual(self.post("/api/source-set", {"source": "tuya", "runs_on": "hub"})[1]
                         ["runs_on"], "hub")
        self.assertEqual(sources.inactive(netinv.SOURCES_CSV), {"tuya": "off", "ble": "paused"})
        self.assertIn("Runs on", self.get("/sources"))
        self.assertIn('"where"', self.get("/api/sources"))

    def test_check_now_runs_here_or_is_passed_on(self):
        self.start()
        sources.update(netinv.SOURCES_CSV, "tuya", runs_on="hub")
        with mock.patch.object(netinv, "refresh_source", return_value={"state": "ok"}) as rs:
            self.assertEqual(self.post("/api/refresh", {"source": "flume"})[0], 200)
            self.assertEqual(self.post("/api/refresh", {"source": "tuya"}), (202, {"queued": True}))
        self.assertEqual([c.args[0] for c in rs.call_args_list], ["flume"])
        sources.update(netinv.SOURCES_CSV, "traffic", runs_on="hub")
        code, body = self.post("/api/traffic-run", {})
        self.assertEqual((code, body["on"]), (202, "the Pi"))

    def test_accounts_on_the_mac_from_itself_only(self):
        self.start()
        body = {"source": "waterguru", "fields": {"url": "https://ph.example", "token": "t0k"}}
        with mock.patch.object(netinv, "refresh_source",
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

    def test_a_lan_visitor_cannot_set_or_copy_accounts(self):
        self.start(local=False, editors="editors", trusted="127.0.0.1")
        self.assertEqual(self.post("/api/source-credentials",
                                   {"source": "ha", "fields": {"url": "x", "token": "y"}})[0], 403)
        self.assertEqual(self.post("/api/source-copy", {"source": "ha"})[0], 403)


class TestWebEndpoints(_ServerCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        files_in(self, self._td.name, "web")

    def test_a_signed_in_editor_sets_up_the_websites_accounts(self):
        hdr = {"X-Auth-Request-Email": "alex@example.com", "X-Auth-Request-Groups": "editors",
               "X-Forwarded-For": "10.0.0.5"}
        self.start(local=False, editors="editors", trusted="127.0.0.1", worker=False)
        with mock.patch.object(netinv, "refresh_source", return_value={"state": "ok"}):
            code, _ = self.post("/api/source-credentials",
                                {"source": "smartthings", "fields": {"token": "t0k"}}, hdr)
        self.assertEqual(code, 200)
        self.assertEqual(connectors.creds("smartthings"), {"token": "t0k"})
        self.assertEqual(self.post("/api/source-copy", {"source": "smartthings"}, hdr)[0], 403)
        self.assertEqual(self.post("/api/source-credentials",
                                   {"source": "smartthings", "fields": {"token": "x"}})[0], 403)


class TestWebGuards(_Files):
    """The website fetches nothing private, runs nothing it can't, and is
    the website only on a positive answer."""
    node = "web"

    def test_urls_must_be_public_https(self):
        for bad in ("http://example.com", "https://127.0.0.1/", "https://169.254.169.254/",
                    "https://10.0.0.5:8443/", "https://[::1]/", "file:///etc/passwd", ""):
            with self.assertRaises(ValueError, msg=bad):
                netinv.check_public_url(bad)
        with mock.patch("socket.getaddrinfo",
                        return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
            self.assertEqual(netinv.check_public_url("https://ph.example/"), "https://ph.example/")
        with mock.patch("socket.getaddrinfo",          # a public name that points inside
                        return_value=[(2, 1, 6, "", ("172.30.0.3", 443))]):
            with self.assertRaises(ValueError):
                netinv.check_public_url("https://ph.example/")
            with self.assertRaises(ValueError):
                netinv.set_credentials("waterguru", {"url": "https://ph.example", "token": "t"})
        self.assertIsNone(connectors.creds("waterguru"))

    def test_the_website_runs_nothing_it_cannot(self):
        with mock.patch.object(netinv, "node_info", return_value={"lan": False, "libs": {},
                                                                    "setup": {}}):
            self.assertTrue(netinv.web_refuses("tuya"))         # needs tinytuya
            self.assertTrue(netinv.web_refuses("ha-presence"))  # needs the home network
            self.assertFalse(netinv.web_refuses("code"))        # the scanner's anyway
            with mock.patch.object(connectors, "creds",
                                   return_value={"url": "https://10.1.1.1", "token": "t"}):
                self.assertTrue(netinv.web_refuses("waterguru"))
            netinv.refresh_source("ha-presence")
        self.assertIn("can't run it", health.load(netinv.SOURCE_HEALTH)["ha-presence"]["message"])

    def test_redirects_and_connections_are_checked(self):
        import socket
        import urllib.request
        inside = [(2, 1, 6, "", ("172.30.0.3", 443))]
        outside = [(2, 1, 6, "", ("93.184.216.34", 443))]
        h = connectors._GuardedRedirect()
        req = urllib.request.Request("https://ph.example/api")
        with mock.patch.object(connectors, "PUBLIC_ONLY", True):
            with mock.patch("socket.getaddrinfo", return_value=inside):
                with self.assertRaises(Exception):
                    h.redirect_request(req, None, 302, "Found", {}, "https://inside.example/")
                with self.assertRaises(ValueError):
                    connectors._open_account_url(req)
                # every connector that reads an account URL refuses, whoever calls it
                got = []
                with mock.patch.object(connectors, "creds",
                                       return_value={"url": "https://ph.example", "token": "t"}):
                    connectors.batteries(["waterguru"], ble=False,
                                         report=lambda *a: got.append(a))
                self.assertEqual(got[0][:2], ("waterguru", False))
            with mock.patch("socket.getaddrinfo", return_value=outside):
                with self.assertRaises(Exception):          # http:// after a redirect
                    h.redirect_request(req, None, 302, "Found", {}, "http://ph.example/")
                with self.assertRaises(RuntimeError):       # HA: home network only
                    connectors.ha_call({"url": "https://ha.example", "token": "t"}, [])
            # the connection goes to the address that was checked, by name for TLS
            Conn = None
            handler = connectors._pinned_https()
            with mock.patch.object(handler, "do_open", side_effect=lambda c, r: c):
                Conn = handler.https_open(req)
            conn = Conn("ph.example", 443, timeout=5)
            fake = mock.MagicMock()
            with mock.patch("socket.getaddrinfo", return_value=outside), \
                    mock.patch("socket.socket", return_value=fake), \
                    mock.patch("ssl.create_default_context") as ctx:
                conn.connect()
            fake.connect.assert_called_once_with(("93.184.216.34", 443))
            self.assertEqual(ctx.return_value.wrap_socket.call_args.kwargs["server_hostname"],
                             "ph.example")
            with mock.patch("socket.getaddrinfo", return_value=inside), \
                    mock.patch("socket.socket", return_value=fake), self.assertRaises(ValueError):
                Conn("ph.example", 443).connect()                # switched since: refused
        del socket

    def test_the_pi_reads_home_assistant_on_the_lan_and_nothing_else(self):
        inside = [(2, 1, 6, "", ("192.168.1.30", 443))]
        with mock.patch.object(connectors, "PUBLIC_ONLY", True), \
                mock.patch.object(connectors, "HA_ON_LAN", True), \
                mock.patch("socket.getaddrinfo", return_value=inside):
            connectors._guard_account({"url": "http://192.168.1.30:8123"}, "ha")   # allowed
            with self.assertRaises(ValueError):
                connectors._guard_account({"url": "https://ph.lan"}, "waterguru")

    def test_no_answer_is_the_pi_not_the_website(self):
        with mock.patch.object(netinv, "SYNC_TARGET", ""), \
                mock.patch.object(netinv, "AGENT_URL", ""), \
                mock.patch.object(netinv, "agent_token", return_value="t"), \
                mock.patch.object(netinv, "_on_home_network", return_value=None):
            self.assertEqual(netinv._infer_node(), "hub")


class TestRelay(_ServerCase):
    """Accounts typed on the website for the Pi: held in memory, collected
    by the Pi over the agent's link, then forgotten."""
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        files_in(self, self._td.name, "web")
        m = mock.patch.object(netinv, "agent_token", return_value="agent-tok")
        m.start()
        self.addCleanup(m.stop)

    def test_typed_on_the_website_collected_by_the_pi(self):
        hdr = {"X-Auth-Request-Email": "alex@example.com", "X-Auth-Request-Groups": "editors",
               "X-Forwarded-For": "10.0.0.5"}
        self.start(local=False, editors="editors", trusted="127.0.0.1")
        body = {"source": "tuya", "node": "hub",
                "fields": {"access_id": "id1", "access_secret": "s3c", "region": "us"}}
        self.assertEqual(self.post("/api/source-credentials", body)[0], 403)      # not an editor
        self.assertEqual(self.post("/api/source-credentials", body, hdr),
                         (202, {"relayed": True, "to": "the Pi"}))
        self.assertEqual(self.post("/api/source-credentials",
                                   {"source": "tuya", "node": "hub", "fields": {"nope": "1"}},
                                   hdr)[0], 400)
        src = {s["source"]: s for s in json.loads(self.get("/api/sources", hdr))["sources"]}
        self.assertEqual(src["tuya"]["relay"]["state"], "waiting")
        self.assertNotIn("s3c", self.get("/api/sources", hdr))
        for d in os.listdir(self._td.name):                  # never on disk
            if os.path.isfile(os.path.join(self._td.name, d)):
                self.assertNotIn("s3c", open(os.path.join(self._td.name, d)).read(), d)
        # the Pi: only with the agent token
        self.assertIn(self.post("/api/agent/creds", {"op": "take"})[0], (401, 403))
        code, got = self.post("/api/agent/creds", {"op": "take"},
                              {"Authorization": "Bearer agent-tok"})
        self.assertEqual(code, 200)
        self.assertEqual(got["items"][0]["fields"]["access_secret"], "s3c")
        self.assertEqual(self.post("/api/agent/creds", {"op": "take"},
                                   {"Authorization": "Bearer agent-tok"})[1], {"items": []})
        src = {s["source"]: s for s in json.loads(self.get("/api/sources", hdr))["sources"]}
        self.assertEqual(src["tuya"]["relay"]["state"], "taken")


class TestRelayRules(_Files):
    node = "hub"

    def test_relay_check(self):
        self.assertEqual(netinv.relay_check("smartthings", {"token": " t "}, set()), {"token": "t"})
        with self.assertRaises(ValueError):
            netinv.relay_check("waterguru", {"url": "https://x"}, set())     # token needed
        # the Pi holds both: a new address needs the token again
        with self.assertRaises(ValueError):
            netinv.relay_check("waterguru", {"url": "https://y"}, {"url", "token"})
        self.assertEqual(netinv.relay_check("waterguru", {"token": "n"}, {"url", "token"}),
                         {"token": "n"})
        with self.assertRaises(ValueError):
            netinv.relay_check("waterguru", {}, {"url", "token"})

    def test_urls_from_the_website_follow_a_policy_on_the_pi(self):
        lan = [(2, 1, 6, "", ("192.168.1.30", 8123))]
        pub = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with mock.patch("socket.getaddrinfo", return_value=lan):
            self.assertEqual(netinv.check_relayed_url("ha", "http://ha.lan:8123"),
                             "http://ha.lan:8123")
            for bad in ("http://ha.lan:22", "http://ha.lan", "ftp://ha.lan:8123"):
                with self.assertRaises(ValueError, msg=bad):
                    netinv.check_relayed_url("ha", bad)
            with self.assertRaises(ValueError):                 # not public
                netinv.check_relayed_url("waterguru", "https://ph.example")
        with mock.patch("socket.getaddrinfo", return_value=pub):
            with self.assertRaises(ValueError):                 # HA off the home network
                netinv.check_relayed_url("ha", "https://ha.example:8123")
            self.assertEqual(netinv.check_relayed_url("waterguru", "https://ph.example"),
                             "https://ph.example")
        # the URL already stored is always fine (an editor re-typing a token)
        connectors.kc_set("ha", "url", "http://10.9.9.9:9000")
        self.assertEqual(netinv.check_relayed_url("ha", "http://10.9.9.9:9000/"),
                         "http://10.9.9.9:9000/")

    def test_the_pi_collects_stores_and_tries(self):
        import io
        items = {"items": [
            {"source": "flume", "op": "set", "by": "alex@example.com",
             "fields": {"client_id": "c", "client_secret": "s", "username": "u", "password": "p"}},
            {"source": "waterguru", "op": "set", "by": "x", "fields": {"url": "https://ph"}}]}

        class Opener:
            def open(self, req, timeout=None):
                Opener.req = req
                return io.BytesIO(json.dumps(items).encode())
        with mock.patch.object(netinv, "AGENT_URL", "https://net.example.org"), \
                mock.patch.object(netinv, "agent_token", return_value="agent-tok"), \
                mock.patch.object(sync, "agent_opener", return_value=Opener()), \
                mock.patch.object(netinv, "refresh_source") as rs, mock.patch("builtins.print"):
            self.assertEqual(netinv.relay_take(), 1)
        self.assertEqual(Opener.req.full_url, "https://net.example.org/api/agent/creds")
        self.assertEqual(Opener.req.get_header("Authorization"), "Bearer agent-tok")
        self.assertEqual(connectors.creds("flume")["password"], "p")
        rs.assert_called_once_with("flume")
        self.assertIn("wasn't stored",
                      health.load(netinv.SOURCE_HEALTH)["waterguru"]["message"])


class TestTrafficPlace(_Files):
    def test_the_page_says_who_captures_and_how(self):
        sources.update(netinv.SOURCES_CSV, "traffic", runs_on="hub")
        sources.put_node(dict(CAN_ALL, host="homehub", ip="192.0.2.4",
                              capture="captures on this machine (sudo)", traffic_every="1h"),
                         node="hub")
        with mock.patch.object(netinv, "TRAFFIC_JSON", self.p("traffic.json")):
            t = netinv.api_traffic()
        w = {x["node"]: x for x in t["places"]}
        self.assertEqual((t["runs_on"], t["runs_on_label"]), ("hub", "the Pi"))
        self.assertEqual((w["hub"]["host"], w["hub"]["ip"]), ("homehub", "192.0.2.4"))
        self.assertTrue(t["can_run"])
        self.assertEqual(t["every"], "1h")
        self.assertFalse(w["web"]["can"])
        with mock.patch.object(netinv, "TRAFFIC_VIA", "pi@192.0.2.4"):
            self.assertNotIn("pi@", netinv._capture_how())
        with mock.patch.object(netinv, "TRAFFIC_VIA", "sudo"):
            self.assertEqual(netinv._capture_how(), "captures on this machine (sudo)")


class TestRemoteOutages(_Files):
    def test_the_mac_emails_outages_the_pi_recorded_once(self):
        sources.update(netinv.SOURCES_CSV, "internet", runs_on="hub")
        path = self.p("internet.json")
        old = [["2026-12-01T08:00:00", "2026-12-01T08:30:00"]]
        with open(path, "w") as f:
            json.dump({"up": True, "outages": old}, f)
        sent = []
        with mock.patch.object(netinv, "INTERNET_JSON", path), \
                mock.patch.object(netinv, "INTERNET_TOLD", self.p(".told")), \
                mock.patch.object(netinv, "send_email",
                                  side_effect=lambda s, b: sent.append((s, b)) or (True, "")), \
                mock.patch("builtins.print"):
            self.assertEqual(netinv.remote_outages_pass(do_email=True), 0)   # history: no email
            with open(path, "w") as f:
                json.dump({"up": True, "outages": old + [
                    ["2026-12-01T10:00:00", "2026-12-01T10:25:00"],     # 25 min: emailed
                    ["2026-12-01T11:00:00", "2026-12-01T11:03:00"],     # 3 min: logged only
                    ["2026-12-01T12:00:00", None]]}, f)                 # still down: later
            self.assertEqual(netinv.remote_outages_pass(do_email=True), 2)
            self.assertEqual(netinv.remote_outages_pass(do_email=True), 0)   # once
        self.assertEqual(len(sent), 1)
        self.assertIn("25 min", sent[0][0])
        self.assertIn("seen by the Pi", sent[0][1])


class TestSmartThingsFailure(unittest.TestCase):
    def test_a_refused_token_is_failing_not_zero_found(self):
        import urllib.error
        got = []
        err = urllib.error.HTTPError("https://api.smartthings.com/v1/devices", 401,
                                     "Unauthorized", {}, None)
        with mock.patch.object(connectors, "creds", return_value={"token": "old"}), \
                mock.patch("urllib.request.urlopen", side_effect=err), \
                mock.patch("builtins.print"):
            items = connectors.discover(["smartthings"], report=lambda *a: got.append(a))
        self.assertEqual(items, [])
        src, ok, _count, msg = got[0]
        self.assertEqual((src, ok), ("smartthings", False))
        self.assertIn("24 hours", msg)


class TestArpOnLinux(unittest.TestCase):
    def test_ip_neigh_when_there_is_no_arp_command(self):
        neigh = ("192.0.2.39 dev wlan0 lladdr 6a:00:00:00:00:0a REACHABLE\n"
                 "192.0.2.40 dev wlan0  FAILED\n")

        def run(cmd, **kw):
            if cmd[0] == "arp":
                raise FileNotFoundError("arp")
            return mock.Mock(stdout=neigh)
        with mock.patch("subprocess.Popen"), mock.patch("subprocess.run", side_effect=run):
            got = connectors._resolve_arp({"192.0.2.39", "192.0.2.40"})
        self.assertEqual(got, {"192.0.2.39": "6A:00:00:00:00:0A"})


class TestEmailWhoTells(_Files):
    def test_send_as_another_address(self):
        sent = {}

        class S:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def starttls(self, **k): pass
            def login(self, u, p): sent["login"] = u
            def send_message(self, m): sent["from"] = m["From"]
        c = {"smtp_host": "mail.example.org", "smtp_port": "587", "username": "app@localdomain",
             "password": "pw", "to": "me@example.org", "from": "app@example.org"}
        with mock.patch("smtplib.SMTP", S):
            self.assertEqual(netinv.send_smtp("s", "b", c), (True, "sent"))
        self.assertEqual(sent, {"login": "app@localdomain", "from": "app@example.org"})

    def test_the_copy_that_runs_a_source_tells_if_it_can_email(self):
        sources.update(netinv.SOURCES_CSV, "tuya", runs_on="hub")
        health.record(netinv.SOURCE_HEALTH, "tuya", False, message="x", now=T(1, 0))
        health.record(netinv.SOURCE_HEALTH, "scan", False, message="y", now=T(1, 0))
        sources.put_node({"email": False}, node="hub")
        self.assertEqual(netinv.alert_sources(), {"tuya", "scan"})   # the Pi can't: the Mac
        sources.put_node({"email": True}, node="hub")
        self.assertEqual(netinv.alert_sources(), {"scan"})           # the Pi tells itself
        self.assertTrue(netinv.alerts_elsewhere("internet") is False)  # runs here

    def test_a_failure_is_told_once_even_if_the_mark_is_lost(self):
        health.record(netinv.SOURCE_HEALTH, "scan", False, message="y",
                      now=dt.datetime.now() - dt.timedelta(days=2))
        sent = []
        with mock.patch.object(netinv, "HEALTH_TOLD", self.p(".told.json")), \
                mock.patch.object(netinv, "send_email",
                                  side_effect=lambda s, b: sent.append(s) or (True, "")), \
                mock.patch("builtins.print"):
            netinv.health_alerts(do_email=True)
            d = health.load(netinv.SOURCE_HEALTH)              # another copy's entry
            d["scan"].pop("alerted")                           # arrives without the mark
            with open(netinv.SOURCE_HEALTH, "w") as f:
                json.dump(d, f)
            netinv.health_alerts(do_email=True)
        self.assertEqual(len(sent), 1)

    def test_the_pi_emails_what_it_runs_when_it_can(self):
        with mock.patch.object(netinv, "NODE", "hub"), mock.patch.object(sources, "NODE", "hub"):
            sources.update(netinv.SOURCES_CSV, "internet", runs_on="hub")
            with mock.patch.object(netinv, "email_ready", return_value=True), \
                    mock.patch.object(netinv, "INTERNET_CHECK", True), \
                    mock.patch.object(netinv, "internet_pass") as ip, \
                    mock.patch.object(netinv, "speed_pass"), \
                    mock.patch.object(netinv, "health_alerts") as ha, \
                    mock.patch.object(netinv, "write_node_info"), \
                    mock.patch.object(netinv, "relay_take", return_value=0), \
                    mock.patch.object(netinv, "traffic_can_run", return_value=False), \
                    mock.patch.object(netinv, "collect_source"), mock.patch("builtins.print"):
                netinv.node_pass({})
        ip.assert_called_once_with(do_email=True)
        ha.assert_called_once_with(do_email=True)


class TestSyncRace(unittest.TestCase):
    """A write on the other copy during a sync's round trip is never
    overwritten with the older merge: the import is refused, and run again."""

    def test_a_write_mid_sync_is_kept(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            def put(d, entry):
                with open(os.path.join(d, "nodes.json"), "w") as f:
                    json.dump(entry, f)
            put(a, {"scanner": {"at": "2026-12-01T10:00:00"}})
            put(b, {"hub": {"at": "2026-12-01T10:00:00", "email": False}})

            class Racy(sync.LocalTarget):
                raced = False

                def export(self):
                    got = super().export()
                    if not Racy.raced:          # the Pi writes while we merge
                        Racy.raced = True
                        put(b, {"hub": {"at": "2026-12-01T10:05:00", "email": True}})
                    return got
            t = Racy(b)
            # a file the Pi keeps rewriting is merged again there, not refused
            sync.sync(a, t, log=lambda m: None, scanner=True)
            got = json.load(open(os.path.join(b, "nodes.json")))
            self.assertTrue(got["hub"]["email"])                   # the Pi's write kept
            self.assertIn("scanner", got)                          # and the Mac's arrived
            sync.sync(a, t, log=lambda m: None, scanner=True)      # next time: the Mac too
            self.assertTrue(json.load(open(os.path.join(a, "nodes.json")))["hub"]["email"])

    def test_an_edit_mid_sync_is_still_refused(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            for d, room in ((a, "Office"), (b, "Office")):
                with open(os.path.join(d, "rooms.csv"), "w") as f:
                    f.write(f"Room;Floor\\n{room};1\\n")
            with open(os.path.join(a, "rooms.csv"), "w") as f:
                f.write("Room;Floor\\nOffice;2\\n")                # edited on the Mac

            class Racy(sync.LocalTarget):
                def export(self):
                    got = super().export()
                    with open(os.path.join(b, "rooms.csv"), "w") as f:   # edited there now
                        f.write("Room;Floor\\nOffice;3\\n")
                    return got
            with self.assertRaises(sync.Conflict):
                sync.sync(a, Racy(b), log=lambda m: None, scanner=True)
            self.assertIn("Office;3", open(os.path.join(b, "rooms.csv")).read())

    def test_ssh_target_conflict_and_an_older_copy(self):
        t = sync.SshTarget("pi@192.0.2.4", "/opt/x")
        t._seen = {"nodes.json": "abc"}
        with mock.patch.object(t, "_run", side_effect=RuntimeError(
                "ssh pi@192.0.2.4: CONFLICT: nodes.json")):
            with self.assertRaises(sync.Conflict):
                t.import_({"nodes.json": "{}"})
        calls = []

        def old_copy(sub, stdin=None):
            calls.append(json.loads(stdin))
            if sync.GUARDED in calls[-1]:
                raise RuntimeError("ssh pi@192.0.2.4: ValueError: refusing to write '__guarded__'")
            return ""
        with mock.patch.object(t, "_run", side_effect=old_copy):
            t.import_({"nodes.json": "{}"})
        self.assertEqual(calls[0]["expect"], {"nodes.json": "abc"})
        self.assertEqual(calls[1], {"nodes.json": "{}"})          # the old way

    def test_the_receiving_side_refuses_a_stale_merge(self):
        import subprocess
        engine = os.path.dirname(HERE)
        old, mine = "Room;Floor\nOffice;1\n", "Room;Floor\nOffice;2\n"
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "rooms.csv")
            with open(path, "w") as f:
                f.write(old)
            now = sync.fingerprint(old)
            env = dict(os.environ, NETINV_HOME=d, HOME=d)

            def run(body):
                return subprocess.run([sys.executable, "netinv.py", "sync-import"], cwd=engine,
                                      input=json.dumps(body), capture_output=True, text=True,
                                      env=env, timeout=60)
            r = run({sync.GUARDED: 1, "files": {"rooms.csv": mine},
                     "expect": {"rooms.csv": "stale"}})          # an edit here meanwhile
            self.assertEqual(r.returncode, 3)
            self.assertIn("CONFLICT: rooms.csv", r.stderr)
            self.assertEqual(open(path).read(), old)
            r = run({sync.GUARDED: 1, "files": {"rooms.csv": mine}, "expect": {"rooms.csv": now}})
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(open(path).read(), mine)
            self.assertEqual(run({"rooms.csv": old}).returncode, 0)       # an older copy's
            self.assertEqual(open(path).read(), old)


class TestLoginTokens(unittest.TestCase):
    def test_tokens_live_next_to_the_credentials_and_older_ones_move_there(self):
        with tempfile.TemporaryDirectory() as home:
            store_dir = os.path.join(home, ".netinv")
            with mock.patch.dict(os.environ, {"HOME": home, "NETINV_CREDENTIALS":
                                              os.path.join(store_dir, "credentials.json")}):
                legacy = os.path.join(home, ".netinv_blink.json")
                with open(legacy, "w") as f:
                    f.write('{"token": "t"}')
                p = connectors.token_path("blink")
                self.assertEqual(p, os.path.join(store_dir, "blink-token.json"))
                self.assertFalse(os.path.exists(legacy))            # moved
                self.assertEqual(open(p).read(), '{"token": "t"}')
                q = connectors.save_token("govee-app", '{"email": "a", "token": "g"}')
                self.assertEqual(os.stat(q).st_mode & 0o777, 0o600)
                # it travels under the old name, and lands at the new place
                with mock.patch("sys.stdout.isatty", return_value=False), \
                        mock.patch("connectors.kc_get", return_value=None), \
                        mock.patch("sys.stdout", new_callable=__import__("io").StringIO) as out:
                    netinv.cmd_creds(mock.Mock(action="export", only=""))
                tokens = json.loads(out.getvalue())["tokens"]
                self.assertEqual(sorted(tokens), [".netinv_blink.json", ".netinv_govee.json"])

    def test_a_read_only_home_still_reads_the_old_token(self):
        with tempfile.TemporaryDirectory() as home:
            with mock.patch.dict(os.environ, {"HOME": home, "NETINV_CREDENTIALS":
                                              os.path.join(home, ".netinv", "credentials.json")}):
                legacy = os.path.join(home, ".netinv_blink.json")
                with open(legacy, "w") as f:
                    f.write("{}")
                with mock.patch("os.replace", side_effect=OSError("read-only")):
                    self.assertEqual(connectors.token_path("blink"), legacy)


class TestMailer(_Files):
    """Email alerts as a source: one copy sends them all, or each its own."""

    def setUp(self):
        super().setUp()
        for k, v in (("OUTBOX", self.p("outbox.csv")),):
            m = mock.patch.object(netinv, k, v)
            m.start()
            self.addCleanup(m.stop)

    def test_routing(self):
        self.assertEqual(netinv.mail_route(), ("direct", ""))          # no row: as before
        sources.update(netinv.SOURCES_CSV, "email", runs_on="web")
        self.assertEqual(netinv.mail_route(), ("queue", "web"))         # the Mac hands it over
        sources.update(netinv.SOURCES_CSV, "email", runs_on="scanner")
        self.assertEqual(netinv.mail_route(), ("send", "scanner"))      # kept as said
        sources.update(netinv.SOURCES_CSV, "email", runs_on="")
        self.assertEqual(netinv.mail_route(), ("direct", ""))
        sources.update(netinv.SOURCES_CSV, "email", enabled=False)
        self.assertEqual(netinv.mail_route(), ("off", ""))
        self.assertFalse(netinv.send_email("s", "b")[0])

    def test_queued_on_one_copy_sent_by_the_mailer_once(self):
        sources.update(netinv.SOURCES_CSV, "email", runs_on="web")
        ok, msg = netinv.send_email("netinventory: x", "body\nline 2")
        self.assertEqual((ok, msg), (True, "queued for the website"))
        self.assertTrue(netinv._MAIL_QUEUED[0])
        self.assertEqual(netinv.outbox_pass(), 0)                      # not the mailer
        sent = []
        with mock.patch.object(netinv, "NODE", "web"), \
                mock.patch.object(netinv, "email_ready", return_value=True), \
                mock.patch.object(netinv, "email_settings", return_value={"smtp_host": "m"}), \
                mock.patch.object(netinv, "send_smtp",
                                  side_effect=lambda s, b, c: sent.append((s, b)) or (True, "sent")):
            self.assertEqual(netinv.outbox_pass(), 1)
            self.assertEqual(netinv.outbox_pass(), 0)                  # gone: sent once
        self.assertEqual(sent, [("netinventory: x", "body\nline 2")])
        self.assertEqual(health.load(netinv.SOURCE_HEALTH)["email"]["state"], "ok")

    def test_a_failed_send_stays_queued_with_why(self):
        sources.update(netinv.SOURCES_CSV, "email", runs_on="web")
        netinv.send_email("s", "b")
        with mock.patch.object(netinv, "NODE", "web"), \
                mock.patch.object(netinv, "email_ready", return_value=True), \
                mock.patch.object(netinv, "email_settings", return_value={}), \
                mock.patch.object(netinv, "send_smtp", return_value=(False, "535 auth failed")):
            netinv.outbox_pass()
        rows = store.read_rows(netinv.OUTBOX, netinv.OUTBOX_FIELDS)
        self.assertEqual((len(rows), rows[0]["Tries"], rows[0]["Error"]), (1, "1", "535 auth failed"))
        self.assertEqual(health.load(netinv.SOURCE_HEALTH)["email"]["state"], "failing")

    def test_the_page_lists_email_with_each_copy_by_default(self):
        s = {x["source"]: x for x in netinv.api_sources(local=True)["sources"]}["email"]
        self.assertEqual((s["runs_on"], s["runs_on_label"], s["account"]), ("", "each copy", True))
        self.assertEqual([f["name"] for f in s["fields"]][-1], "from")
        self.assertTrue(netinv.refreshable("email"))
        self.assertEqual(netinv.check_node("email"), "scanner")       # the copy asked
        self.assertEqual(sync.FILES["outbox.csv"][:2], ("merge3", ("Id",)))

    def test_queued_mail_keeps_its_writers_recipient(self):
        sources.update(netinv.SOURCES_CSV, "email", runs_on="web")
        with mock.patch.object(netinv, "email_settings", return_value={"to": "home@example.org"}):
            netinv.send_email("s", "b")
        sent = []
        with mock.patch.object(netinv, "NODE", "web"), \
                mock.patch.object(netinv, "email_ready", return_value=True), \
                mock.patch.object(netinv, "email_settings", return_value={"to": "changed@example.net"}), \
                mock.patch.object(netinv, "send_smtp",
                                  side_effect=lambda s, b, c: sent.append(c["to"]) or (True, "sent")):
            netinv.outbox_pass()
        self.assertEqual(sent, ["home@example.org"])     # not the website's own setting

    def test_a_message_that_breaks_the_sender_is_only_its_own_failure(self):
        c = {"smtp_host": "m", "smtp_port": "587", "username": "u", "password": "p", "to": "t"}
        with mock.patch.object(netinv, "smtp_connect", side_effect=RuntimeError("boom")):
            self.assertEqual(netinv.send_smtp("a\r\nBcc: x", "b", c), (False, "boom"))

    def test_the_website_connects_to_the_smtp_address_it_checked(self):
        import socket
        c = {"smtp_host": "mail.example.org", "smtp_port": "587"}
        inside = [(2, 1, 6, "", ("172.30.0.3", 587))]
        outside = [(2, 1, 6, "", ("93.184.216.34", 587))]
        with mock.patch.object(connectors, "PUBLIC_ONLY", True):
            with mock.patch("socket.getaddrinfo", return_value=inside), self.assertRaises(ValueError):
                netinv.smtp_connect(c)
            got = []
            with mock.patch("socket.getaddrinfo", return_value=outside), \
                    mock.patch("socket.create_connection",
                               side_effect=lambda sa, t=None: got.append(sa) or (_ for _ in ()).throw(
                                   OSError("stop here"))):
                with self.assertRaises(OSError):
                    netinv.smtp_connect(c)
            self.assertEqual(got, [("93.184.216.34", 587)])
        del socket

    def test_the_mac_says_when_email_alerts_change(self):
        sent = []
        with mock.patch.object(netinv, "EMAIL_SEEN", self.p(".seen")), \
                mock.patch.object(netinv, "email_settings", return_value={"to": "me@example.org"}), \
                mock.patch.object(netinv, "send_email",
                                  side_effect=lambda s, b, c=None: sent.append((s, b, c)) or (True, "")):
            self.assertFalse(netinv.email_change_pass())          # first look: remembers
            sources.update(netinv.SOURCES_CSV, "email", runs_on="web", who="alex@example.com")
            self.assertTrue(netinv.email_change_pass())
            self.assertFalse(netinv.email_change_pass())          # once
        subj, body, c = sent[0]
        self.assertIn("alex@example.com", body)
        self.assertIn("the website", body)
        self.assertEqual(c, {"to": "me@example.org"})            # straight from the Mac's login

    def test_the_website_sends_a_login_only_to_a_public_server(self):
        with mock.patch.object(netinv, "NODE", "web"), \
                mock.patch("socket.getaddrinfo",
                           return_value=[(2, 1, 6, "", ("172.30.0.3", 587))]):
            with self.assertRaises(ValueError):
                netinv.set_credentials("email", {"smtp_host": "inside", "smtp_port": "587",
                                                 "username": "u", "password": "p", "to": "t"})


class TestHubPages(_Files):
    node = "hub"

    def test_the_pis_pages_show_what_its_sources_service_reports(self):
        sources.put_node(dict(CAN_ALL, capture="captures on this machine (sudo)"), node="hub")
        with mock.patch.object(netinv, "TRAFFIC_VIA", ""), \
                mock.patch.object(netinv, "TRAFFIC_JSON", self.p("traffic.json")):
            t = netinv.api_traffic()          # this process can't capture; the service can
            s = netinv.api_sources()
        hub = next(p for p in t["places"] if p["node"] == "hub")
        self.assertEqual((hub["can"], hub["capture"]), (True, "captures on this machine (sudo)"))
        self.assertTrue(next(n for n in s["nodes"] if n["node"] == "hub")["traffic"])


class TestPage(unittest.TestCase):
    def test_sources_tab_badge_and_page_script(self):
        import shutil
        import subprocess
        html = netinv.render_page(netinv._SOURCES_PAGE, "sources", writable=True)
        self.assertIn('href="sources"', html)
        self.assertIn("id=navbad", html)                     # the Status tab's count
        self.assertNotIn("loadHealth", netinv._DASHBOARD)    # off the Devices page now
        self.assertNotIn("__WRITABLE__", html)
        pages = html + "".join(netinv.render_page(getattr(netinv, p), "x", writable=True)
                               for p in ("_TRAFFIC_PAGE", "_STATUS_PAGE", "_DASHBOARD", "_ROOMS_PAGE",
                                         "_HELP_PAGE", "_PEOPLE_PAGE", "_BATTERY_PAGE", "_SYNC_PAGE"))
        if shutil.which("node"):                 # a Python escape can break a JS string
            for sc in pages.split("<script>")[1:]:
                with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
                    f.write(sc.split("</script>")[0])
                self.addCleanup(os.remove, f.name)
                r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
