"""Keep the tests off this machine's real netinventory.

Every test module imports this before any engine module. The Pi's nightly
update runs the tests beside its live data, and netinv picks its data folder,
config, credentials and node when it is imported: without this, a test could
read the live sources.csv, or leave mail in the live outbox.
"""
import atexit
import os
import shutil
import sys
import tempfile

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

if "netinv" in sys.modules:
    raise RuntimeError("import isolated before netinv: it has already picked the live data folder")

HOME = tempfile.mkdtemp(prefix="netinv-tests-")
atexit.register(shutil.rmtree, HOME, ignore_errors=True)

for _k in [k for k in os.environ if k.startswith("NETINV_")]:
    del os.environ[_k]                   # this copy's node, agent URL, tokens
os.environ["NETINV_HOME"] = HOME
os.environ["NETINV_CONFIG"] = os.path.join(HOME, "no-config")
os.environ["NETINV_CREDENTIALS"] = os.path.join(HOME, "credentials", "credentials.json")

if ENGINE not in sys.path:
    sys.path.insert(0, ENGINE)
