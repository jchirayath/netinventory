"""Which data sources run, and where (sources.csv); what each copy can run
(nodes.json); what a source read on another copy found (source_results.json).

There are up to three copies, each a "node": the scanner (the Mac: it scans
the network), the hub (the Pi, on the home network too) and web (the server
copy behind net.aspl.net). Any source but the scan itself can run on any node
able to run it: a cloud from anywhere with its library installed, the gateway
or Bluetooth only from the home network.

sources.csv is the household's choice per source, edited on the Sources page
on any copy and synced like the other edits:

  Source       the source key (tuya, gateway, ble, ...)
  Enabled      "no" turns it off until someone turns it back on
  PausedUntil  an ISO time: off until then, on again by itself
  RunsOn       scanner, hub or web; blank is the scanner
  Note         why ("Wi-Fi swap this week")
  Updated, By  when and who changed it

A source with no row is on, on the scanner. Credentials never go in here:
they stay on the node that runs the source (the Mac's Keychain, or that
copy's owner-only credentials.json). nodes.json says, per node, which
libraries it has, whether it's on the home network and which credential
fields it holds, never their values.

Standard library only.
"""
import datetime as dt
import json

import store

FIELDS = ("Source", "Enabled", "PausedUntil", "RunsOn", "Note", "Updated", "By")

# Set by netinv at import. PATH None (tests, other tools): every source is
# on, on the scanner.
PATH = None
NODE = "scanner"                 # the node this process is
RESULTS = None                   # source_results.json
NODES = None                     # nodes.json

NODE_NAMES = ("scanner", "hub", "web")
NODE_LABELS = {"scanner": "the Mac", "hub": "the Pi", "web": "the website"}
# Part of the scan itself (they say who is online): only on the scanner.
FIXED = ("scan", "mdns", "ssdp")
# Read from the home network (a LAN address, multicast, the radio, the
# gateway's admin page, or the home connection itself).
LAN_ONLY = ("gateway", "kasa", "ble", "internet", "ha", "ha-presence", "ha-rooms", "traffic")
# Python libraries a source needs beyond the standard library.
REQUIRES = {"tuya": ["tinytuya"], "wyze": ["wyze_sdk"], "blink": ["blinkpy", "aiohttp"],
            "ha": ["aiohttp"], "ha-presence": ["aiohttp"], "ha-rooms": ["aiohttp"],
            "ble": ["bleak"]}
LIBS = sorted({m for v in REQUIRES.values() for m in v})
# A reading from another node older than this is ignored (hours): a source
# that stopped there shouldn't keep feeding old levels to the monitors.
RESULT_MAX_AGE_H = 6

# Sources that run without an account: they can be turned off, not set up.
BUILTIN = ("gateway", "mdns", "ssdp", "ble", "internet", "ha-presence", "ha-rooms", "kasa",
           "traffic")
# What each one is, for the page.
ABOUT = {
    "gateway": "Signal strength and band per device, read from the Xfinity gateway's admin page.",
    "mdns": "Device names announced over Bonjour / mDNS on the home network.",
    "ssdp": "Device names announced over UPnP / SSDP (TVs, speakers, media boxes).",
    "ble": "Battery levels this Mac hears over Bluetooth (Govee sensors).",
    "internet": "A connection check every scan and a download speed test every few hours.",
    "ha-presence": "Who is home, from the Home Assistant app's location on each phone.",
    "ha-rooms": "Puts each device in its netinventory room in Home Assistant (areas), "
                "every 10 minutes. Rooms only, never names.",
    "kasa": "TP-Link Kasa plugs found on the LAN (names and renames); no account.",
    "traffic": "A packet capture every hour or so: who talks to whom, and what looks wrong.",
    "email": "Sends the alerts. Runs on picks one copy to send them all (the others hand "
             "theirs over), or each copy sends its own. Its account is the SMTP login.",
    "tuya": "Smart Life / Tuya devices: names, rooms and batteries.",
    "wyze": "Wyze cameras and sensors: names.",
    "blink": "Blink cameras: names and batteries.",
    "smartthings": "SmartThings devices: names and rooms.",
    "apple": "Apple devices on the iCloud account.",
    "govee": "Govee devices from Govee's developer API: names.",
    "govee-app": "Govee app account: leak sensors' batteries and online state behind a hub.",
    "flume": "The Flume water meter: name and battery.",
    "waterguru": "The WaterGuru pool pod's battery, via Poolhound.",
    "ha": "Home Assistant: device names and batteries.",
}
# How long the page's Pause button offers.
PAUSES = {"1h": 1, "1d": 24, "1w": 24 * 7}


def _now(now=None):
    return (now or dt.datetime.now()).replace(microsecond=0)


def _parse(s):
    try:
        return dt.datetime.fromisoformat(s) if s else None
    except ValueError:
        return None


def load(path=None):
    """{source: row}."""
    path = path or PATH
    if not path:
        return {}
    return {r["Source"]: r for r in store.read_rows(path, FIELDS) if r["Source"]}


def state(row, now=None):
    """'on', 'off' or 'paused' for a sources.csv row (None: no row, on)."""
    if not row:
        return "on"
    if (row.get("Enabled") or "").lower() in ("no", "off", "false", "0"):
        return "off"
    until = _parse(row.get("PausedUntil"))
    if until and until > _now(now):
        return "paused"
    return "on"


def active(src, path=None, now=None):
    """Whether src should run on its own schedule now (on some node)."""
    return state(load(path).get(src), now) == "on"


def runner(src, row=None, path=None):
    """The node that runs src."""
    if src in FIXED:
        return "scanner"
    if row is None:
        row = load(path).get(src)
    r = ((row or {}).get("RunsOn") or "").strip().lower()
    return r if r in NODE_NAMES else "scanner"


def runs_here(src, path=None, node=None, now=None):
    """Whether src should run on its own schedule, on this node, now."""
    row = load(path).get(src)
    return state(row, now) == "on" and runner(src, row) == (node or NODE)


def can_run(src, info):
    """(whether a node with nodes.json entry `info` can run src, why not)."""
    if not info:
        return False, "not heard from yet"
    if src in FIXED and info.get("node") != "scanner":
        return False, "part of the network scan"
    if src in LAN_ONLY and not info.get("lan"):
        return False, "not on the home network"
    if src == "ble" and not info.get("ble"):
        return False, "no Bluetooth"
    if src == "traffic" and not info.get("traffic"):
        return False, "can't capture (traffic_via)"
    missing = [m for m in REQUIRES.get(src, []) if not (info.get("libs") or {}).get(m)]
    if missing:
        return False, "needs " + ", ".join(missing)
    return True, ""


def inactive(path=None, now=None):
    """{source: 'off' | 'paused'} for every source that shouldn't run."""
    out = {}
    for src, row in load(path).items():
        st = state(row, now)
        if st != "on":
            out[src] = st
    return out


@store.locked
def update(path, src, *, enabled=None, pause=None, note=None, runs_on=None, who="",
           now=None):
    """Change one source's row; returns it. enabled: True/False; pause: a
    PAUSES key, an ISO time, or '' to resume; note: text; runs_on: a node
    ('' or 'scanner' for the default). A row that ends up saying nothing
    (on, on the scanner, no pause, no note) is removed."""
    now = _now(now)
    rows = load(path)
    row = dict(rows.get(src) or {k: "" for k in FIELDS}, Source=src)
    if enabled is not None:
        row["Enabled"] = "" if enabled else "no"
        if enabled:
            row["PausedUntil"] = ""
    if pause is not None:
        if pause in PAUSES:
            row["PausedUntil"] = (now + dt.timedelta(hours=PAUSES[pause])).isoformat()
        elif pause == "":
            row["PausedUntil"] = ""
        else:
            t = _parse(pause)
            if not t:
                raise ValueError("pause: 1h, 1d, 1w, an ISO time or '' to resume")
            if t <= now:
                raise ValueError("pause: that time has passed")
            row["PausedUntil"] = t.replace(microsecond=0).isoformat()
    if note is not None:
        row["Note"] = " ".join(str(note).split())[:200]
    if runs_on is not None:
        r = str(runs_on).strip().lower()
        if r not in ("", *NODE_NAMES):
            raise ValueError("runs_on: scanner, hub or web")
        if src in FIXED and r not in ("", "scanner"):
            raise ValueError(f"{src} is part of the network scan: it runs on the scanner")
        # email keeps "scanner" as said: blank there means each copy sends its own
        row["RunsOn"] = "" if r == "scanner" and src != "email" else r
    row.update(Updated=now.isoformat(), By=str(who or "")[:80])
    if not any(row.get(k) for k in ("Enabled", "PausedUntil", "RunsOn", "Note")):
        rows.pop(src, None)
    else:
        rows[src] = row
    store.write_rows(path, FIELDS, sorted(rows.values(), key=lambda r: r["Source"]))
    return row


@store.locked
def forget(path, src):
    """Remove src's row (the source is deleted)."""
    rows = load(path)
    if rows.pop(src, None) is not None:
        store.write_rows(path, FIELDS, sorted(rows.values(), key=lambda r: r["Source"]))


# --------------------------------------------------------------------------- #
# results from another node, and what each node can do
# --------------------------------------------------------------------------- #
def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


@store.locked
def _save_entry(path, key, entry):
    d = _load_json(path)
    d[key] = entry
    store.write_text(path, json.dumps(d, indent=1, sort_keys=True))


def put_result(src, data, path=None, node=None, now=None):
    """What src found on this node ({readings, items, rows, ...}), for the
    node that uses it (the scanner merges names and feeds the monitors)."""
    path = path or RESULTS
    if path:
        _save_entry(path, src, dict(data, node=node or NODE, at=_now(now).isoformat()))


def remote_results(kind, path=None, now=None, max_age_h=RESULT_MAX_AGE_H):
    """{source: [entries of `kind`]} read on another node for sources that
    run there now, no older than max_age_h."""
    d = _load_json(path or RESULTS) if (path or RESULTS) else {}
    if not d:
        return {}
    rows = load()
    cut = _now(now) - dt.timedelta(hours=max_age_h)
    out = {}
    for src, e in d.items():
        if not isinstance(e, dict) or kind not in e:
            continue
        row = rows.get(src)
        if state(row, now) != "on" or runner(src, row) == NODE or e.get("node") != runner(src, row):
            continue
        at = _parse(e.get("at"))
        if at and at >= cut and isinstance(e[kind], list):
            out[src] = e[kind]
    return out


def load_nodes(path=None):
    """{node: info} from nodes.json."""
    return {k: v for k, v in _load_json(path or NODES).items() if isinstance(v, dict)} \
        if (path or NODES) else {}


def put_node(info, path=None, node=None, now=None):
    path = path or NODES
    if path:
        n = node or NODE
        _save_entry(path, n, dict(info, node=n, at=_now(now).isoformat()))
