"""The Tree page (/tree): what goes under what (_TREE_JS, run in node on a
small board), and that the page is served, exported and parses."""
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
from test_links import _scripts  # noqa: E402

ALL = {"room": "*", "app": "*", "type": "*", "hub": "*"}


def _board():
    """A Hue bridge in the Office with a bulb there and one in the Den (no
    MACs), a Kasa plug Home Assistant also lists, and a device with nothing set."""
    def net(i, dev, **kw):
        return {**{k: "" for k in netinv.FIELDS}, "MAC": f"00:00:5E:00:53:{i:02X}",
                "Device": dev, "Status": "online", **kw}

    def row(**kw):
        return {**{k: "" for k in home.HOME_FIELDS}, **kw}
    return home.board(
        [net(1, "Bridge"), net(2, "Plug", AppNames="kasa=Desk; ha=Desk Plug", Status="offline"),
         net(3, "Thing")],
        [{"Room": r, "Floor": "", "Aliases": ""} for r in ("Office", "Den")],
        [row(Device="Bridge", Room="Office", Type="hub", Native="hue"),
         row(Name="Office Bulb", Room="Office", Type="light", Native="hue", Via="Bridge",
             Protocol="zigbee"),
         row(Name="Den Bulb", Room="Den", Type="light", Native="hue", Via="Bridge"),
         row(Device="Plug", Room="Den", Type="plug", Native="kasa")])


class TestTreeModel(unittest.TestCase):
    def tree(self, by, then="", q="", board=None, **f):
        """The tree as nested lists: 'Name (n)' for a branch, 'name' for a
        device, '~name' for one shown only under its hub."""
        js = netinv._TREE_JS + """
const [B,S]=JSON.parse(require('fs').readFileSync(0,'utf8'));
const out=n=>{const t=n.kind=='dev'?(n.ctx?'~':'')+label(n.d):`${n.name} (${n.n})`;
 return n.kids.length?[t,n.kids.map(out)]:t};
console.log(JSON.stringify(buildTree(B,S).kids.map(out)))"""
        state = {"by": by, "then": then, "q": q, "F": {**ALL, **f}}
        try:
            r = subprocess.run(["node", "-e", js], capture_output=True, text=True,
                               input=json.dumps([board or _board(), state]))
        except FileNotFoundError:
            self.skipTest("node not installed")
        self.assertEqual(r.returncode, 0, r.stderr[:600])
        return json.loads(r.stdout)

    def test_by_room_nests_linked_devices_under_their_hub(self):
        self.assertEqual(self.tree("room"), [
            ["Office (2)", [["Bridge", ["~Den Bulb", "Office Bulb"]]]],
            ["Den (2)", ["Den Bulb", "Plug"]],
            ["Unassigned (1)", ["Thing"]]])

    def test_by_app_lists_a_device_under_each_app_and_a_filter_keeps_one_branch(self):
        t = {n[0]: n[1] for n in self.tree("app")}
        self.assertEqual(t["Home Assistant (1)"], ["Plug"])
        self.assertEqual(t["Kasa (TP-Link) (1)"], ["Plug"])
        self.assertEqual(self.tree("app", app="kasa"), [["Kasa (TP-Link) (1)", ["Plug"]]])

    def test_lights_then_by_app(self):
        self.assertEqual(self.tree("type", "app", type="light"),
                         [["light (2)", [["Philips Hue (2)", ["Den Bulb", "Office Bulb"]]]]])

    def test_by_hub(self):
        self.assertEqual(self.tree("hub"), [["Bridge", ["Den Bulb", "Office Bulb"]],
                                            ["Not through a hub (2)", ["Plug", "Thing"]]])
        # a match brings its hub along, but not the hub's other devices
        self.assertEqual(self.tree("hub", room="Den", type="light"), [["~Bridge", ["Den Bulb"]]])

    def test_search_takes_every_word_and_app_names(self):
        self.assertEqual(self.tree("room", q="hue den"), [["Den (1)", ["Den Bulb"]]])
        self.assertEqual(self.tree("room", q="desk"), [["Den (1)", ["Plug"]]])
        self.assertEqual(self.tree("room", q="nothing here"), [])

    def test_devices_linked_to_each_other_still_show(self):
        b = _board()
        for d in b["devices"]:
            if d["id"] in ("Plug", "Thing"):
                d["via_id"] = {"Plug": "Thing", "Thing": "Plug"}[d["id"]]
        for by in ("room", "hub"):
            self.assertIn("Plug", json.dumps(self.tree(by, board=b)))


class TestTreePage(_ServerCase):
    def test_served_with_its_tab(self):
        self.start(allow_write=False)
        page = self.get("/tree")
        self.assertIn('<a href="tree" class=on aria-current=page>Tree</a>', page)
        self.assertIn("const WRITABLE=false;", page)
        self.assertNotIn("__TREEJS__", page)

    def test_exported(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(netinv, "api_payload", side_effect=lambda p: {"path": p}):
            self.assertIn("tree/index.html", netinv.export_site(d))

    def test_scripts_parse(self):
        for js in _scripts(netinv.render_page(netinv._TREE_PAGE, "tree", writable=True)):
            try:
                r = subprocess.run(["node", "--check", "-"], input=js, capture_output=True, text=True)
            except FileNotFoundError:
                self.skipTest("node not installed")
            self.assertEqual(r.returncode, 0, r.stderr[:400])


if __name__ == "__main__":
    unittest.main()
