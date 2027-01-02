"""The pages share one copy of their helpers (_SHARED_JS). A page with its
own copy is how the same device came to be amber here and grey there."""
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from html.parser import HTMLParser

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import netinv  # noqa: E402

PAGES = {k: getattr(netinv, k) for k in dir(netinv) if k.endswith("_PAGE") or k == "_DASHBOARD"}
SHARED = re.findall(r"^(?:let \w+;)?(?:async )?(?:function|const) (\w+)", netinv._SHARED_JS, re.M)


class _Scripts(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.found, self._in = [], False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self._in = True
            self.found.append("")

    def handle_endtag(self, tag):
        if tag == "script":
            self._in = False

    def handle_data(self, data):
        if self._in:
            self.found[-1] += data


def scripts(page):
    return _Scripts(netinv.render_page(page, "", True)).found


class TestSharedHelpers(unittest.TestCase):
    def test_no_page_has_its_own(self):
        self.assertGreater(len(PAGES), 8)
        self.assertTrue({"esc", "statusDot", "getJSON", "postJSON", "say", "live", "poll",
                         "fillSelect", "seenAt"} <= set(SHARED), SHARED)
        for name, page in {**PAGES, "history": netinv._HISTORY_JS}.items():
            for fn in SHARED:
                self.assertNotRegex(page, rf"(?:function|const|let|var) {fn}\b", name)
            self.assertNotRegex(page, r"(?<!\w)alert\(", name)
            self.assertNotRegex(page, r"(?<!\w)fetch\(", name)      # getJSON / postJSON say why
            self.assertNotRegex(page, r"#(34d399|fbbf24|f87171)", name)   # the theme's colours

    def test_css_variables_stand_alone(self):
        for name, page in PAGES.items():       # 'var(--surface)fff3d' is no colour at all
            self.assertEqual(re.findall(r"var\(--[\w-]+\)[0-9a-zA-Z]+", page), [], name)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_every_page_parses(self):
        for name, page in PAGES.items():
            found = scripts(page)
            self.assertGreater(len(found), 1, name)
            p = subprocess.run(["node", "--check", "-"], input="\n;".join(found), text=True,
                               capture_output=True)
            self.assertEqual(p.returncode, 0, (name, p.stderr[:500]))

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_behaviour(self):
        js = netinv._SHARED_JS + """
const out={};
out.esc=[esc(null),esc(0),esc('<a href="x">\\'&')];
out.color=['online','offline','defunct','',undefined].map(statusColor);
out.low=[{pct:20},{pct:21},{pct:35,threshold:40},{pct:null},{pct:100,possibly_dead:true}].map(batteryLow);
globalThis.fetch=async(p,o)=>{
 if(p=='down')throw new TypeError('x');
 if(p=='login')return new Response('<html>');
 if(p=='no')return new Response('{"error":"view only"}',{status:403});
 if(p=='bare')return new Response('oops',{status:500});
 return new Response(JSON.stringify({path:p,body:o&&JSON.parse(o.body)}))};
const why=f=>f.then(()=>'ok',e=>e.message);
const notes=[];stale=t=>notes.push(t);console.error=()=>{};
(async()=>{
 out.post=await postJSON('/api/x',{a:1});
 out.why=[await why(postJSON('no',{})),await why(postJSON('bare',{})),await why(getJSON('bare')),
  await why(getJSON('down')),await why(getJSON('login'))];
 // the answer to an older refresh is dropped, also when it fails late
 const drawn=[],wait=[];
 const load=live(async last=>{const v=await new Promise((ok,no)=>wait.push({ok,no}));if(last())drawn.push(v)});
 const a=load(),b=load();wait[1].ok('new');await b;wait[0].ok('old');await a;
 const c=load(),d=load();wait[3].ok('newer');await d;wait[2].no(new Error('late'));await c;
 const e=load();wait[4].no(new Error('boom'));await e;
 out.drawn=drawn;out.notes=notes.map(n=>n.replace(/\\d\\d:\\d\\d/,'HH:MM'));
 console.log(JSON.stringify(out))})();"""
        p = subprocess.run(["node", "-"], input=js, text=True, capture_output=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        got = json.loads(p.stdout)
        self.assertEqual(got["esc"], ["", "0", "&lt;a href=&quot;x&quot;&gt;&#39;&amp;"])
        self.assertEqual(got["color"], ["var(--good)", "var(--fair)"] + ["var(--faint)"] * 3)
        self.assertEqual(got["low"], [True, False, True, False, True])
        self.assertEqual(got["post"], {"path": "api/x", "body": {"a": 1}})
        self.assertEqual(got["why"][:3], ["view only", "the server answered 500", "the server answered 500"])
        self.assertIn("sign-in has expired", got["why"][3])
        self.assertIn("sign-in may have expired", got["why"][4])
        self.assertEqual(got["drawn"], ["new", "newer"])
        self.assertEqual(got["notes"], ["", "", "Couldn't refresh: boom. Showing HH:MM."])


if __name__ == "__main__":
    unittest.main()
