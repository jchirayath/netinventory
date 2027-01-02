"""Failures say what failed, where and when; a slow name server can't hold a
scan up. Fictional data only."""
import contextlib
import io
import json
import os
import subprocess
import sys
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import connectors  # noqa: E402
import logs  # noqa: E402
import netinv  # noqa: E402
from test_battery import _ServerCase  # noqa: E402

DATED = r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d "


def said(f, *a, **kw):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        got = f(*a, **kw)
    return got, out.getvalue()


class ServiceMode(unittest.TestCase):
    def tearDown(self):
        logs.service(False)

    def test_terminal_and_log_file(self):
        self.assertEqual(said(logs.problem, "arp failed: x")[1], "  ! arp failed: x\n")
        self.assertEqual(said(logs.note, "wrote y")[1], "  wrote y\n")
        logs.service()
        self.assertRegex(said(logs.problem, "arp failed:\n    x")[1], DATED + r"WARN  arp failed: x\n$")
        self.assertEqual(said(logs.note, "wrote y")[1], "")

    def test_a_thread_that_dies_says_where(self):
        logs.service()

        def boom():
            raise KeyError("room")
        t = threading.Thread(target=boom, name="speed check")
        _, out = said(lambda: (t.start(), t.join()))
        self.assertRegex(out, DATED + r"ERROR speed check died: KeyError: 'room' "
                                      r"\(test_logging.py:\d+ boom < ")
        self.assertEqual(out.count("\n"), 1)


    def test_a_command_line_is_never_logged(self):
        for e in (subprocess.CalledProcessError(44, ["/usr/bin/security", "-w", "hunter22"]),
                  subprocess.TimeoutExpired("security -w hunter22", 5)):
            self.assertNotIn("hunter22", logs.why(e))
            self.assertIn("security", logs.why(e))

    def test_a_refused_keychain_save_keeps_the_secret(self):
        refused = subprocess.CompletedProcess([], 36, "", "locked: hunter22")
        with mock.patch.object(connectors, "_keychain", lambda: True), \
                mock.patch.object(connectors.subprocess, "run", return_value=refused):
            with self.assertRaises(OSError) as got:
                connectors.kc_set("wyze", "password", "hunter22")
        self.assertNotIn("hunter22", str(got.exception) + logs.why(got.exception))
        self.assertIn("status 36", str(got.exception))


class NameLookups(unittest.TestCase):
    def test_side_by_side(self):
        def slow(ip):
            time.sleep(.05)
            return (f"host{ip[-1]}.example.net", [], [ip])
        ips = [f"192.0.2.{n}" for n in range(40)]
        t = time.monotonic()
        with mock.patch("socket.gethostbyaddr", slow):
            got = netinv.reverse_names(ips)
        self.assertLess(time.monotonic() - t, 1)         # one by one: 2 s
        self.assertEqual((len(got), got["192.0.2.7"]), (40, "host7"))

    def test_a_dead_name_server_costs_the_deadline_once(self):
        gate, asked = threading.Event(), []

        def stuck(ip):
            asked.append(ip)
            if ip == "192.0.2.1":
                return ("printer.example.net", [], [ip])
            gate.wait(20)
            raise OSError("no answer")
        t = time.monotonic()
        try:
            with mock.patch("socket.gethostbyaddr", stuck):
                got, out = said(netinv.reverse_names, [f"192.0.2.{n}" for n in range(1, 60)],
                                wait=.3, workers=4)
                self.assertLess(time.monotonic() - t, 2)
                self.assertEqual(got, {"192.0.2.1": "printer"})   # what did answer is kept
                self.assertIn("no answer for 58 of 59", out)
        finally:
            gate.set()
        time.sleep(.1)
        self.assertLessEqual(len(asked), 5)              # the stuck ones take no more work

    def test_no_names_and_no_hosts(self):
        self.assertEqual(said(netinv.reverse_names, [])[0], {})
        with mock.patch("socket.gethostbyaddr", side_effect=OSError):
            self.assertEqual(said(netinv.reverse_names, ["192.0.2.1"]), ({}, ""))


class FailedSources(unittest.TestCase):
    """A source that can't be read is failing, never 'working, 0 found'."""
    def read(self, fn, provider, account):
        seen = []
        with mock.patch.object(connectors, "creds", lambda p: account), \
                mock.patch.object(connectors, "_guard_account", lambda *a: None):
            _, out = said(fn, [provider], report=lambda *a: seen.append(a))
        return seen, out

    def test_each_connector(self):
        def no(*a, **kw):
            raise urllib.error.URLError("no route to host")
        cases = [("ha", "ha_registry"), ("flume", "flume_devices")]
        for p, f in cases:
            with mock.patch.object(connectors, f, no):
                seen, out = self.read(connectors.discover, p, {"url": "x"})
            self.assertEqual([(s[0], s[1], s[2]) for s in seen], [(p, False, None)])
            self.assertIn("no route to host", seen[0][3])
            self.assertIn(f"! {p}: ", out)
        with mock.patch("urllib.request.urlopen", no):
            seen, _ = self.read(connectors.discover, "govee", {"api_key": "k"})
            self.assertEqual(seen[0][1], False)
        for p in ("wyze", "apple", "blink"):       # the library isn't there
            with mock.patch.dict(sys.modules, {"wyze_sdk": None, "pyicloud": None, "blinkpy": None,
                                               "blinkpy.blinkpy": None}):
                seen, _ = self.read(connectors.discover, p, {})
            self.assertEqual(seen[0][1], False, p)
            self.assertIn("pip install", seen[0][3])

    def test_a_tuya_error_is_not_an_empty_account(self):
        for answer, ok in (({"result": []}, True), ({"success": False, "msg": "sign invalid"}, False),
                           ({"Error": "Error from Tuya Cloud", "Payload": "sign invalid"}, False)):
            cloud = types.SimpleNamespace(getdevices=lambda verbose, a=answer: a)
            with mock.patch.object(connectors, "_tuya_cloud", lambda c, cl=cloud: cl):
                seen, _ = self.read(lambda p, report: connectors.batteries(p, ble=False, report=report),
                                    "tuya", {})
            self.assertEqual(seen[0][1], ok, answer)
            if not ok:
                self.assertIn("sign invalid", seen[0][3])

    def test_the_account_stays_out_of_the_message(self):
        def no(c):
            raise RuntimeError("login for alex@example.com with hunter22 refused at http://ha.test")
        with mock.patch.dict(connectors.DISCOVERERS, ha=no):
            seen, out = self.read(connectors.discover, "ha", {
                "username": "alex@example.com", "password": "hunter22", "url": "http://ha.test"})
        self.assertEqual(seen[0][3], "login for *** with *** refused at http://ha.test")
        self.assertNotIn("hunter22", out)


class ServerErrors(_ServerCase):
    def get(self, path, data=None):
        req = urllib.request.Request(self.base + path, data=data,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_a_bug_gets_an_answer_and_a_line(self):
        self.start()
        lines = []

        def broken(dev):
            raise KeyError("Level")
        with mock.patch.object(netinv, "api_battery", broken), \
                mock.patch.object(netinv, "log", lambda m, level="INFO": lines.append((level, m))):
            code, body = self.get("/api/battery?device=Secret%20Lock")
        self.assertEqual(code, 500)
        self.assertIn("log", body["error"])
        bug = [m for level, m in lines if level == "ERROR"]
        self.assertEqual(len(bug), 1)
        self.assertRegex(bug[0], r"^serve: GET /api/battery failed: KeyError: 'Level' \(.*_do_get")
        self.assertNotIn("Secret", bug[0])               # the path, not the query
        self.assertEqual(self.get("/api/summary")[0], 200)   # and the server goes on


if __name__ == "__main__":
    unittest.main()
