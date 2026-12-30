"""Linked devices: the hub a device connects through and its protocol, set
from the board (/api/link), and devices with no MAC added under a hub
(/api/link-add)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import home  # noqa: E402
import netinv  # noqa: E402
from test_battery import _ServerCase  # noqa: E402


class TestLinkEndpoints(_ServerCase):
    def setUp(self):
        self.tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp2.cleanup)
        j = lambda n: os.path.join(self.tmp2.name, n)  # noqa: E731
        with open(j("rooms.csv"), "w") as f:
            f.write("Room;Floor;Aliases\nWashRoom;Downstairs;\nGarage;Downstairs;\n")
        hub = {k: "" for k in netinv.FIELDS}
        hub.update(MAC="00:00:5E:00:53:D1", Device="Leak Hub", Status="online", IP="10.0.0.8")
        for name, val in (("HOME_CSV", j("home.csv")), ("ROOMS_CSV", j("rooms.csv")),
                          ("TYPES_CSV", j("types.csv")), ("APPS_CSV", j("apps.csv")),
                          ("load_master", lambda: {hub["MAC"]: dict(hub)})):
            p = mock.patch.object(netinv, name, val)
            p.start()
            self.addCleanup(p.stop)
        home.write_csv(netinv.HOME_CSV, home.HOME_FIELDS,
                       [{**{k: "" for k in home.HOME_FIELDS}, "Device": "Leak Hub",
                         "Room": "WashRoom", "Type": "hub", "Name": "WashRoom Leak Hub"}])
        self.start()

    def test_add_a_device_with_no_mac_then_change_its_link(self):
        code, body = self.post("/api/link-add", {"name": "WashRoom Washer Leak Sensor",
                                                 "via": "leak hub", "protocol": "RF",
                                                 "room": "WashRoom", "type": "sensor"})
        self.assertEqual(code, 200, body)
        self.assertEqual((body["id"], body["via"], body["protocol"]),
                         ("name:WashRoom Washer Leak Sensor", "Leak Hub", "rf"))
        row = home.load_home(netinv.HOME_CSV)[-1]
        self.assertEqual((row["Device"], row["Room"], row["Via"], row["Protocol"]),
                         ("", "WashRoom", "Leak Hub", "rf"))
        b = json.loads(self.get("/api/board"))
        hub = next(d for d in b["devices"] if d["id"] == "Leak Hub")
        self.assertEqual([x["name"] for x in hub["linked"]], ["WashRoom Washer Leak Sensor"])
        self.assertIn("Leak Hub", b["hubs"])
        # the same name again, an unknown hub, an unknown protocol: refused
        for req in ({"name": "washroom washer leak sensor", "via": "Leak Hub"},
                    {"name": "Garage Leak Sensor", "via": "Nowhere"},
                    {"name": "Garage Leak Sensor", "via": "Leak Hub", "protocol": "smoke"}):
            self.assertEqual(self.post("/api/link-add", req)[0], 400, req)
        code, body = self.post("/api/link", {"id": "name:WashRoom Washer Leak Sensor",
                                             "via": "", "protocol": "zigbee"})
        self.assertEqual((code, body["via"], body["protocol"]), (200, "", "zigbee"))
        self.assertEqual(self.post("/api/link", {"id": "name:Ghost", "via": "Leak Hub"})[0], 404)
        self.assertEqual(self.post("/api/link", {"id": "Leak Hub", "via": "Leak Hub"})[0], 400)


def _scripts(html):
    """The text of every <script> in a page, read by the HTML parser."""
    from html.parser import HTMLParser
    out = []

    class P(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag == "script":
                out.append("")

        def handle_data(self, data):
            if self.lasttag == "script" and out:
                out[-1] += data

    P().feed(html)
    return out


class TestPagesParse(unittest.TestCase):
    def test_every_page_with_the_device_dialog_parses(self):
        for page in (netinv._DASHBOARD, netinv._ROOMS_PAGE, netinv._PEOPLE_PAGE):
            for writable in (True, False):
                html = netinv.render_page(page, "x", writable=writable)
                self.assertIn("function viaOptions(", html)
                for js in _scripts(html):
                    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
                        f.write(js)
                    try:
                        r = subprocess.run(["node", "--check", f.name], capture_output=True,
                                           text=True)
                    except FileNotFoundError:
                        self.skipTest("node not installed")
                    finally:
                        os.unlink(f.name)
                    self.assertEqual(r.returncode, 0, r.stderr[:400])


if __name__ == "__main__":
    unittest.main()
