"""The Apple device list: previewed, then saved without touching the inventory."""
import contextlib
import io
import os
import tempfile
import types
import unittest
from unittest import mock

import isolated  # noqa: F401  (keeps the tests off the real data)
import netinv

REF = "Provider;Name;Model;MAC;IP\ngovee;Lamp;H1;;\napple;Old Phone;iPhone 6;;\napple;Mac;Mac Studio;;\n"


class AppleImport(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.ref, self.file = os.path.join(d.name, "ref.csv"), os.path.join(d.name, "in.csv")
        self.write(self.ref, REF)
        master = {"AA:BB:CC:00:00:01": {"Device": "Kid’s iPad", "Hostname": "", "Status": "online"}}
        for p in (mock.patch.object(netinv, "CLOUD_REF", self.ref),
                  mock.patch.object(netinv, "load_master", return_value=master)):
            p.start()
            self.addCleanup(p.stop)

    def write(self, path, text):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def read(self):
        with open(self.ref, encoding="utf-8", newline="") as f:
            return f.read().replace("\r\n", "\n")

    def run_it(self, text, apply=False):
        self.write(self.file, text)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            netinv.cmd_apple_import(types.SimpleNamespace(file=self.file, apply=apply))
        return out.getvalue()

    def test_preview_changes_nothing(self):
        out = self.run_it("Name;Model\nMac;Mac Studio\nKid's iPad;iPad\n")
        self.assertEqual(self.read(), REF)
        self.assertIn("1 added, 1 removed", out)
        self.assertIn("Kid’s iPad [online]", out)      # matched despite the apostrophe

    def test_apply_replaces_only_apple(self):
        self.run_it("Name;Model;Owner\nMac;Mac Studio;Kid\nMac;Mac Studio\n", apply=True)
        self.assertEqual(self.read(), "Provider;Name;Model;MAC;IP;Owner\ngovee;Lamp;H1;;;\n"
                                      "apple;Mac;Mac Studio;;;Kid\napple;Mac;Mac Studio;;;\n")

    def test_bad_or_empty_list_is_refused(self):
        for text in ("", "Name;Model\n", "<html>\n", "Name,Model\nMac,Mac Studio\n"):
            with self.subTest(text), self.assertRaises(SystemExit):
                self.run_it(text, apply=True)
            self.assertEqual(self.read(), REF)


if __name__ == "__main__":
    unittest.main()
