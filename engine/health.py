"""Is each data source still answering? (source_health.json)

Every read of a source (the gateway, the LAN scan, each cloud) records how
it went: when it last worked, and since when it has been failing. A source
that quietly breaks (a changed gateway password, an expired cloud token)
shows on the Devices page, and alerts once when it has been failing for
ALERT_AFTER_H hours. Pure stdlib; the file is small and rewritten whole.
"""
import datetime as dt
import json

import store

ALERT_AFTER_H = 24
# A source not read for this long is "idle": nothing is wrong with it, but
# its data is old (the gateway when watch runs with router=off).
IDLE_AFTER_H = 48
# Sources read every poll go quiet much sooner when something upstream
# breaks: on net.aspl.net a scan with no news for 20 minutes means the Mac,
# its sync to the Pi or the Pi's agent has stopped.
IDLE_AFTER = {"scan": 1 / 3, "internet": 1 / 3, "sync": 1, "ha-presence": 1, "ha-rooms": 1,
              "code": 3, "backup": 30}
# Some failures matter within the hour, not the day.
ALERT_AFTER = {"sync": 1, "backup": 48}

LABELS = {"gateway": "Xfinity gateway", "scan": "Network scan", "mdns": "mDNS",
          "ssdp": "SSDP", "ha": "Home Assistant", "smartthings": "SmartThings",
          "tuya": "Tuya / Smart Life", "blink": "Blink", "govee": "Govee",
          "govee-app": "Govee app", "flume": "Flume", "kasa": "Kasa", "myq": "myQ",
          "ble": "Bluetooth", "poolhound": "WaterGuru (poolhound)",
          "waterguru": "WaterGuru", "wyze": "Wyze", "apple": "Apple (iCloud)",
          "sync": "Sync to the Pi", "code": "Code version", "backup": "Backups",
          "internet": "Internet", "ha-presence": "Home Assistant phones",
          "ha-rooms": "Home Assistant rooms",
          "email": "Email alerts"}
# What each source is for, on the Status page.
KINDS = {"gateway": "network", "scan": "network", "mdns": "network", "ssdp": "network",
         "sync": "system", "code": "system", "backup": "system", "internet": "system",
         "ha-presence": "people", "ha-rooms": "system", "email": "system"}


def parent(src):
    """The source that records src: each Home Assistant integration
    (ha/<integration>) is read by the ha-presence pass, so it runs, idles
    and is turned off with it."""
    return "ha-presence" if src.startswith("ha/") else src


def label(src):
    if src.startswith("ha/"):
        return "Home Assistant: " + LABELS.get(src[3:], src[3:].replace("_", " "))
    return LABELS.get(src, src)


def _now(now=None):
    return (now or dt.datetime.now()).replace(microsecond=0)


def _iso(t):
    return t.isoformat(timespec="seconds")


def _parse(s):
    try:
        return dt.datetime.fromisoformat(s) if s else None
    except ValueError:
        return None


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def forget(path, source, now=None):
    """Forget source's status (its account was deleted). The entry becomes a
    stamped tombstone, so the sync (newest entry wins) carries the deletion
    to the other copies instead of bringing the old entry back."""
    with store.LOCK:
        d = load(path)
        if source in d:
            d[source] = {"deleted": True, "last_try": _iso(_now(now))}
            store.write_text(path, json.dumps(d, indent=1, sort_keys=True))


def record(path, source, ok, *, count=None, message="", now=None):
    """One read of `source`: ok, or failed with `message`. Returns its entry."""
    t = _iso(_now(now))
    with store.LOCK:                     # the watch syncs this file while it scans
        d = load(path)
        s = d.setdefault(source, {})
        if s.get("deleted"):
            s.clear()
        s.update(last_try=t, message=str(message or "")[:300])
        if count is not None:
            s["count"] = count
        if ok:
            s.update(state="ok", last_ok=t)
            s.pop("failing_since", None)
            s.pop("alerted", None)
        else:
            s["state"] = "failing"
            s.setdefault("failing_since", t)
        store.write_text(path, json.dumps(d, indent=1, sort_keys=True))
        return s


def summary(path, now=None, off=None):
    """Every source for the page, worst first: [{source, label, state,
    last_ok, last_try, failing_since, message, count}]; state is ok,
    failing, idle (not read in IDLE_AFTER_H), or off / paused for the
    sources in `off` ({source: 'off' | 'paused'}, from sources.inactive):
    nothing is wrong with those, they were turned off."""
    now = _now(now)
    off = off or {}
    out = []
    for src, s in load(path).items():
        if not isinstance(s, dict) or s.get("deleted"):
            continue
        state = s.get("state", "ok")
        tried = _parse(s.get("last_try"))
        idle_h = IDLE_AFTER.get(parent(src), IDLE_AFTER_H)
        if src in off or parent(src) in off:
            state = off.get(src) or off[parent(src)]
        elif state == "ok" and tried and (now - tried).total_seconds() > idle_h * 3600:
            state = "idle"
        out.append({"source": src, "label": label(src), "state": state,
                    "kind": KINDS.get(parent(src), "cloud"),
                    "last_ok": s.get("last_ok", ""), "last_try": s.get("last_try", ""),
                    "failing_since": s.get("failing_since", ""),
                    "message": s.get("message", ""), "count": s.get("count")})
    rank = {"failing": 0, "idle": 1, "ok": 2, "paused": 3, "off": 4}
    return sorted(out, key=lambda x: (rank.get(x["state"], 3), x["label"]))


@store.locked
def due_alerts(path, now=None, after_h=None, off=()):
    """Sources failing for after_h hours that haven't been alerted on; marks
    them alerted (until they recover), so each outage alerts once. Sources
    in `off` (turned off or paused) don't alert."""
    now = _now(now)
    d = load(path)
    due = []
    for src, s in d.items():
        if src in off or parent(src) in off or not isinstance(s, dict) or s.get("deleted"):
            continue
        since = _parse(s.get("failing_since")) if isinstance(s, dict) else None
        wait = after_h if after_h is not None else ALERT_AFTER.get(src, ALERT_AFTER_H)
        if since and not s.get("alerted") and (now - since).total_seconds() >= wait * 3600:
            s["alerted"] = _iso(now)
            due.append({"source": src, "label": label(src),
                        "failing_since": s["failing_since"], "message": s.get("message", ""),
                        "last_ok": s.get("last_ok", "")})
    if due:
        store.write_text(path, json.dumps(d, indent=1, sort_keys=True))
    return due
