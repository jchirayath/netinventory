"""Fixes salvaged from the October portal branch: spreadsheet cells stay
text, and app patterns can't make matching hang."""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated  # noqa: E402,F401  (first: keeps the tests off live data)
import home  # noqa: E402
import netinv  # noqa: E402


class TestSpreadsheetCellsStayText(unittest.TestCase):
    def test_the_workbook_never_turns_text_into_formulas_or_links(self):
        fake = mock.MagicMock()
        row = {k: "" for k in netinv.FIELDS}
        row.update(MAC="6A:00:00:00:00:01", Device='=HYPERLINK("http://x.example","hi")',
                   Status="online")
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(sys.modules, {"xlsxwriter": fake}), \
                mock.patch.object(netinv, "REPORT_XLSX", os.path.join(d, "r.xlsx")):
            netinv.write_xlsx({row["MAC"]: row})
        opts = fake.Workbook.call_args.args[1]
        self.assertEqual((opts["strings_to_formulas"], opts["strings_to_urls"]), (False, False))


class TestAppPatterns(unittest.TestCase):
    def test_risky_patterns_are_refused_and_never_run(self):
        for bad in ("(a+)+$", "(a|ab)*c", r"(x)\1", "(?=a)b", "(?<!a)b",
                    "(?x)(a +)+",                      # verbose mode can't hide it
                    "(?P<n>a)(?P=n)", "(?:a*)*", "((ab)*)+",
                    r"\d*\d*\d*x",                     # three long repeats side by side
                    "(?:a++)+", "(?>a*)*"):            # possessive and atomic repeats
            with self.assertRaises(ValueError, msg=bad):
                home.add_app([], "Evil", "", bad)
            self.assertFalse(home._match(bad, "a" * 40 + "!"))
        self.assertTrue(home._match("tuya|smart life", "tuya smart plug"))

    def test_a_long_name_is_cut_before_matching(self):
        t = time.monotonic()
        home._match("z$", "a" * 100000)
        self.assertLess(time.monotonic() - t, 0.5)
        self.assertFalse(home._match("needle", "a" * 600 + "needle"))  # past the cap


class TestHelpAndVersion(unittest.TestCase):
    def test_help_serves_only_the_listed_docs(self):
        idx = netinv.api_help()
        self.assertIn("engine", [d["id"] for d in idx])
        doc = netinv.api_help("engine")
        self.assertIn("netinventory", doc["markdown"])
        for bad in ("../../etc/passwd", "README.md", "nope", ""):
            self.assertIsNone(netinv.api_help(bad))

    def test_every_page_shows_the_version(self):
        with mock.patch.object(netinv, "running_version", return_value="abc1234"):
            html = netinv.render_page(netinv._HELP_PAGE, "help")
        self.assertIn(">abc1234</a>", html)
        self.assertIn('href="help"', html)


class TestSyncToApps(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        p = lambda n: os.path.join(self._td.name, n)  # noqa: E731
        import sources
        for target, k, v in ((netinv, "PUSH_REQUESTS", p("push_requests.csv")),
                             (netinv, "PUSH_RESULTS", p("push_results.json")),
                             (netinv, "SOURCES_CSV", p("sources.csv")),
                             (netinv, "NODE", "hub"), (sources, "PATH", p("sources.csv")),
                             (sources, "NODE", "hub")):
            m = mock.patch.object(target, k, v)
            m.start()
            self.addCleanup(m.stop)
        sources.update(netinv.SOURCES_CSV, "tuya", runs_on="hub")

    def test_argv_is_fixed_and_the_device_never_an_option(self):
        argv = netinv.push_argv("ha", "areas", False, "--evil; rm -rf /", True)
        self.assertEqual(argv[2:], ["home", "push", "--to=ha", "--rooms-only", "--dry-run",
                                    "--device=--evil; rm -rf /", "--create-areas"])
        for bad in (("tuya", "delete"), ("hue", "names"), ("smartthings", "names")):
            with self.assertRaises(ValueError):
                netinv.push_argv(*bad, False)
        with self.assertRaises(ValueError):
            netinv.request_push("tuya", "names", device="a\x00b")

    def test_the_copy_that_runs_the_app_runs_it_and_keeps_the_output(self):
        netinv.request_push("tuya", "names", who="alex@example.com")
        netinv.request_push("kasa", "names")                   # the scanner's: left alone
        done = mock.Mock(returncode=0, stdout="  would rename 'a' -> 'b'\n", stderr="")
        with mock.patch("subprocess.run", return_value=done) as run, \
                mock.patch("connectors.creds", return_value=None), mock.patch("builtins.print"):
            self.assertEqual(netinv.push_requests_pass(), 1)
        self.assertIn("--dry-run", run.call_args.args[0])
        import store
        left = [r["App"] for r in store.read_rows(netinv.PUSH_REQUESTS, netinv.PUSH_FIELDS)]
        self.assertEqual(left, ["kasa"])
        res = netinv.api_push(editor=True)["results"][0]
        self.assertEqual((res["app"], res["ok"], res["apply"], res["lines"]),
                         ("tuya", True, False, ["  would rename 'a' -> 'b'"]))
        seen = netinv.api_push()["results"][0]                 # a view-only visitor
        self.assertEqual((seen["ok"], "lines" in seen, "by" in seen), (True, False, False))

    def test_output_hides_credentials(self):
        with mock.patch("connectors.creds", return_value={"access_secret": "s3cr3t-value"}):
            line = netinv._push_redact("tuya", "auth failed for s3cr3t-value; Bearer abcdefghijk "
                                               "http://u:pw123@h/x")
        self.assertNotIn("s3cr3t-value", line)
        self.assertNotIn("abcdefghijk", line)
        self.assertNotIn("pw123", line)


if __name__ == "__main__":
    unittest.main()
