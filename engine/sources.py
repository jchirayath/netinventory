"""Which data sources run (sources.csv), and which are set up (source_setup.json).

sources.csv is the household's choice per source, edited on the Sources page
on any copy and synced like the other edits:

  Source       the source key (tuya, gateway, ble, ...)
  Enabled      "no" turns it off until someone turns it back on
  PausedUntil  an ISO time: off until then, on again by itself
  Note         why ("Wi-Fi swap this week")
  Updated, By  when and who changed it

A source with no row is on. Credentials never go in here: they stay in the
scanning Mac's Keychain (connectors.kc_*). What reaches the other copies is
source_setup.json, which the scanner writes: per source, which credential
fields are stored, never their values.

Standard library only.
"""
import datetime as dt
import json

import store

FIELDS = ("Source", "Enabled", "PausedUntil", "Note", "Updated", "By")

# Set by netinv at import; None (tests, other tools) means every source is on.
PATH = None

# Sources that run without an account: they can be turned off, not set up.
BUILTIN = ("gateway", "mdns", "ssdp", "ble", "internet", "ha-presence", "kasa")
# What each one is, for the page.
ABOUT = {
    "gateway": "Signal strength and band per device, read from the Xfinity gateway's admin page.",
    "mdns": "Device names announced over Bonjour / mDNS on the home network.",
    "ssdp": "Device names announced over UPnP / SSDP (TVs, speakers, media boxes).",
    "ble": "Battery levels this Mac hears over Bluetooth (Govee sensors).",
    "internet": "A connection check every scan and a download speed test every few hours.",
    "ha-presence": "Who is home, from the Home Assistant app's location on each phone.",
    "kasa": "TP-Link Kasa plugs found on the LAN (names and renames); no account.",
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
    """Whether src should run on its own schedule now."""
    return state(load(path).get(src), now) == "on"


def inactive(path=None, now=None):
    """{source: 'off' | 'paused'} for every source that shouldn't run."""
    out = {}
    for src, row in load(path).items():
        st = state(row, now)
        if st != "on":
            out[src] = st
    return out


def update(path, src, *, enabled=None, pause=None, note=None, who="", now=None):
    """Change one source's row; returns it. enabled: True/False; pause: a
    PAUSES key, an ISO time, or '' to resume; note: text. A row that ends
    up saying nothing (on, no pause, no note) is removed."""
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
    row.update(Updated=now.isoformat(), By=str(who or "")[:80])
    if not row["Enabled"] and not row["PausedUntil"] and not row["Note"]:
        rows.pop(src, None)
    else:
        rows[src] = row
    store.write_rows(path, FIELDS, sorted(rows.values(), key=lambda r: r["Source"]))
    return row


def forget(path, src):
    """Remove src's row (the source is deleted)."""
    rows = load(path)
    if rows.pop(src, None) is not None:
        store.write_rows(path, FIELDS, sorted(rows.values(), key=lambda r: r["Source"]))


def setup_snapshot(providers, stored):
    """{provider: {"fields": [names], "set": [names stored]}} from
    connectors.PROVIDERS and stored(provider, field) -> bool."""
    out = {}
    for prov, fields in providers.items():
        names = [f for f, _secret, _prompt in fields]
        out[prov] = {"fields": names, "set": [f for f in names if stored(prov, f)]}
    return out


def save_setup(path, snap, now=None):
    store.write_text(path, json.dumps({"at": _now(now).isoformat(), "sources": snap},
                                      indent=1, sort_keys=True))


def load_setup(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}
