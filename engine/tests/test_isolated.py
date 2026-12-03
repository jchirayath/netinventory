"""The tests never touch the data of the machine they run on (isolated.py)."""
import glob
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated  # noqa: E402
import connectors  # noqa: E402
import netinv  # noqa: E402
import sources  # noqa: E402


class TestIsolated(unittest.TestCase):
    def test_data_config_and_credentials_are_temporary(self):
        self.assertEqual(netinv.DATA_DIR, isolated.HOME)
        self.assertNotEqual(os.path.realpath(netinv.DATA_DIR), os.path.realpath(netinv.HERE))
        for p in (netinv.OUTBOX, netinv.SOURCES_CSV, netinv.MASTER, netinv.HOME_CSV,
                  sources.PATH, connectors._cred_file()):
            self.assertTrue(p.startswith(isolated.HOME + os.sep), p)

    def test_every_test_module_isolates_before_the_engine(self):
        here = os.path.dirname(os.path.abspath(__file__))
        engine = {os.path.basename(p)[:-3] for p in glob.glob(os.path.join(isolated.ENGINE, "*.py"))}
        for path in sorted(glob.glob(os.path.join(here, "test_*.py"))):
            with open(path) as f:
                names = re.findall(r"^(?:import|from) (\w+)", f.read(), re.M)
            first = next((n for n in names if n in engine or n.startswith("test_")), None)
            if first is None:
                continue
            self.assertIn("isolated", names, os.path.basename(path))
            self.assertLess(names.index("isolated"), names.index(first), os.path.basename(path))


if __name__ == "__main__":
    unittest.main()
