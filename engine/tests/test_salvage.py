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


if __name__ == "__main__":
    unittest.main()
