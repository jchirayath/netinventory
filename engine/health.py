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

LABELS = {"gateway": "Xfinity gateway", "scan": "Network scan", "mdns": "mDNS",
          "ssdp": "SSDP", "ha": "Home Assistant", "smartthings": "SmartThings",
          "tuya": "Tuya / Smart Life", "blink": "Blink", "govee": "Govee",
          "govee-app": "Govee app", "flume": "Flume", "kasa": "Kasa", "myq": "myQ",
          "ble": "Bluetooth", "poolhound": "WaterGuru (poolhound)"}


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


def record(path, source, ok, *, count=None, message="", now=None):
    """One read of `source`: ok, or failed with `message`. Returns its entry."""
    t = _iso(_now(now))
    d = load(path)
    s = d.setdefault(source, {})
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


def summary(path, now=None):
    """Every source for the page, worst first: [{source, label, state,
    last_ok, last_try, failing_since, message, count}]; state is ok,
    failing or idle (not read in IDLE_AFTER_H)."""
    now = _now(now)
    out = []
    for src, s in load(path).items():
        if not isinstance(s, dict):
            continue
        state = s.get("state", "ok")
        tried = _parse(s.get("last_try"))
        if state == "ok" and tried and (now - tried).total_seconds() > IDLE_AFTER_H * 3600:
            state = "idle"
        out.append({"source": src, "label": LABELS.get(src, src), "state": state,
                    "last_ok": s.get("last_ok", ""), "last_try": s.get("last_try", ""),
                    "failing_since": s.get("failing_since", ""),
                    "message": s.get("message", ""), "count": s.get("count")})
    rank = {"failing": 0, "idle": 1, "ok": 2}
    return sorted(out, key=lambda x: (rank.get(x["state"], 3), x["label"]))


def due_alerts(path, now=None, after_h=ALERT_AFTER_H):
    """Sources failing for after_h hours that haven't been alerted on; marks
    them alerted (until they recover), so each outage alerts once."""
    now = _now(now)
    d = load(path)
    due = []
    for src, s in d.items():
        since = _parse(s.get("failing_since")) if isinstance(s, dict) else None
        if since and not s.get("alerted") and (now - since).total_seconds() >= after_h * 3600:
            s["alerted"] = _iso(now)
            due.append({"source": src, "label": LABELS.get(src, src),
                        "failing_since": s["failing_since"], "message": s.get("message", ""),
                        "last_ok": s.get("last_ok", "")})
    if due:
        store.write_text(path, json.dumps(d, indent=1, sort_keys=True))
    return due
