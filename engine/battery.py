"""Battery tracking: a log of battery changes with notes, and each battery
device's level over time.

battery_log.csv (semicolon CSV next to devices.csv), one row per event:

    Id       random, so entries made on two synced copies never collide
    Date     YYYY-MM-DD the change happened
    Device   the device's name (as in monitors.csv / devices.csv)
    Event    replaced | charged | checked | note
    Battery  what went in ('2x CR123A', 'built-in Li-ion')
    Level    percent at the time, if known
    Notes    free text
    Source   manual, or auto when a jump in level was detected
    Updated  when the row was last written (sync: the newer edit wins)
    Deleted  'yes' marks a removed entry, so the removal syncs too

battery_history.csv gets a row for a monitored device's first reading and
whenever its reported level changes (Time;Device;Provider;Level;Pct), so it
stays small. A rise
from low to high is logged as an automatic 'replaced' entry. Standard
library only."""
import csv
import datetime as dt
import os
import uuid

import store

LOG_FIELDS = ["Id", "Date", "Device", "Event", "Battery", "Level", "Notes",
              "Source", "Updated", "Deleted"]
HISTORY_FIELDS = ["Time", "Device", "Provider", "Level", "Pct"]
EVENTS = ("replaced", "charged", "checked", "note")
EDITABLE = ("Date", "Device", "Event", "Battery", "Level", "Notes")
# A jump this big, from this low or lower, means fresh batteries.
JUMP, FROM_AT_MOST = 40, 50
LABEL_FROM_AT_MOST = 10        # a word label counts only from 'low' / 'critical' / 'empty'


def now_iso():
    return dt.datetime.now().replace(microsecond=0).isoformat()


_read = store.read_rows
_write = store.write_rows


def load_log(path, include_deleted=False):
    rows = _read(path, LOG_FIELDS)
    return rows if include_deleted else [r for r in rows if r["Deleted"] != "yes"]


def save_log(path, rows):
    _write(path, LOG_FIELDS, sorted(rows, key=lambda r: (r["Date"], r["Updated"])))


def load_history(path):
    return _read(path, HISTORY_FIELDS)


# --------------------------------------------------------------------------- #
# log entries
# --------------------------------------------------------------------------- #
def clean_entry(fields):
    """Validate and normalize user-supplied entry fields; raises ValueError."""
    out = {}
    if "Device" in fields:
        out["Device"] = " ".join(str(fields["Device"]).split())
        if not out["Device"]:
            raise ValueError("device is required")
    if "Event" in fields:
        out["Event"] = str(fields["Event"]).strip().lower() or "replaced"
        if out["Event"] not in EVENTS:
            raise ValueError(f"event must be one of: {', '.join(EVENTS)}")
    if "Date" in fields:
        d = str(fields["Date"]).strip() or dt.date.today().isoformat()
        try:
            out["Date"] = dt.date.fromisoformat(d[:10]).isoformat()
        except ValueError:
            raise ValueError(f"date '{d}' is not YYYY-MM-DD") from None
        if out["Date"] > dt.date.today().isoformat():
            raise ValueError("date is in the future")
    if "Level" in fields:
        lv = str(fields["Level"]).strip().rstrip("%")
        if lv and not (lv.isdigit() and 0 <= int(lv) <= 100):
            raise ValueError("level must be 0-100")
        out["Level"] = lv
    for k in ("Battery", "Notes"):
        if k in fields:
            # one line each: the CSV stays readable and greppable
            out[k] = " ".join(str(fields[k]).split())
    return out


def add_entry(rows, device, event="replaced", date="", battery="", level="", notes="",
              source="manual"):
    """Append a new entry to rows (in memory) and return it."""
    e = {k: "" for k in LOG_FIELDS}
    e.update(clean_entry({"Device": device, "Event": event, "Date": date,
                          "Battery": battery, "Level": level, "Notes": notes}))
    e.update(Id=uuid.uuid4().hex[:12], Source=source, Updated=now_iso())
    rows.append(e)
    return e


def edit_entry(rows, entry_id, fields):
    """Change the editable fields of one entry; returns it, or None."""
    for r in rows:
        if r["Id"] == entry_id and r["Deleted"] != "yes":
            r.update(clean_entry({k: v for k, v in fields.items() if k in EDITABLE}))
            r["Updated"] = now_iso()
            return r
    return None


def delete_entry(rows, entry_id):
    """Mark an entry deleted (a tombstone, so the deletion syncs)."""
    for r in rows:
        if r["Id"] == entry_id and r["Deleted"] != "yes":
            r["Deleted"], r["Updated"] = "yes", now_iso()
            return True
    return False


# --------------------------------------------------------------------------- #
# readings -> history + automatic 'replaced' entries
# --------------------------------------------------------------------------- #
def _numeric(r):
    label = str(r.get("label") or "")
    return label in ("", str(r.get("pct"))) or label.isdigit()


def _replaced(old, new):
    """A rise big enough to mean new batteries. Only within one provider (a
    switch from HA's 30% to Tuya's 'high' is not a replacement), and from a
    word label (Flume high/medium/low, Blink ok/low) only when it climbs from
    the bottom one: those labels wobble across a boundary, and medium -> high
    is a 50-point 'rise' that nobody made."""
    if old.get("provider", "") != new.get("provider", ""):
        return False
    if old["pct"] > FROM_AT_MOST or new["pct"] - old["pct"] < JUMP:
        return False
    return (_numeric(old) and _numeric(new)) or old["pct"] <= LABEL_FROM_AT_MOST


def record_levels(log_rows, history_rows, before, after, now=None):
    """Fold one monitor pass into the history and the log.
    before / after: {device: {'pct', 'label', 'provider'}} from the monitor
    state before and after the pass. Appends a history row per changed level
    and an automatic 'replaced' entry per big rise. Returns (new history
    rows, new log entries)."""
    now = now or now_iso()
    new_hist, new_log = [], []
    known = {h["Device"] for h in history_rows}   # a first reading is always kept
    for dev, b in after.items():
        if not b or b.get("pct") is None:
            continue
        old = (before.get(dev) or {}).get("pct")
        if old == b["pct"] and dev in known:
            continue
        h = {"Time": now, "Device": dev, "Provider": b.get("provider", ""),
             "Level": str(b.get("label") or b["pct"]), "Pct": str(b["pct"])}
        history_rows.append(h)
        new_hist.append(h)
        if old is not None and _replaced(before.get(dev) or {}, b):
            new_log.append(add_entry(
                log_rows, dev, "replaced", now[:10], level=str(b["pct"]),
                notes=f"detected: {b.get('provider', '')} level rose from {old}% to {b['pct']}%",
                source="auto"))
    return new_hist, new_log


# --------------------------------------------------------------------------- #
# per-device summary
# --------------------------------------------------------------------------- #
def _days(a, b):
    return (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days


FORECAST_AT = 20          # % at which a forecast says "replace by"
FORECAST_MIN_DAYS = 7     # readings must span at least this long
FORECAST_MAX_DAYS = 400   # further out than this is "not for a long time"


def forecast(history, since="", threshold=FORECAST_AT, today=None):
    """When a battery reaches `threshold`%, from a straight-line fit of its
    numeric readings since `since` (its last change) over the last 90 days.
    history: [{'Time', 'Pct', 'Level'}] oldest first. Returns {'date', 'days',
    'per_month'} or None: too few readings (3+ over FORECAST_MIN_DAYS), a
    word-only level (Blink 'ok'), not falling, or already below."""
    today = today or dt.date.today()
    start = max(since or "", (today - dt.timedelta(days=90)).isoformat())
    pts = []
    for h in history:
        if h.get("Time", "") < start or not str(h.get("Pct", "")).isdigit():
            continue
        lvl = str(h.get("Level", ""))
        if lvl and not lvl.replace(".", "", 1).isdigit():
            continue                              # 'ok', 'high': not a measurement
        try:
            t = dt.datetime.fromisoformat(h["Time"])
        except ValueError:
            continue
        pts.append(((t - dt.datetime(2000, 1, 1)).total_seconds() / 86400, int(h["Pct"])))
    if len(pts) < 3 or pts[-1][0] - pts[0][0] < FORECAST_MIN_DAYS:
        return None
    n = len(pts)
    mx, my = sum(x for x, _ in pts) / n, sum(y for _, y in pts) / n
    var = sum((x - mx) ** 2 for x, _ in pts)
    slope = sum((x - mx) * (y - my) for x, y in pts) / var if var else 0
    if slope >= -0.01:                            # under 0.3 points a month: steady
        return None
    now_x = (dt.datetime.combine(today, dt.time()) - dt.datetime(2000, 1, 1)).total_seconds() / 86400
    level_now = my + slope * (now_x - mx)
    if level_now <= threshold:
        return None                               # already low: the alarm covers it
    days = int((threshold - level_now) / slope)
    if days > FORECAST_MAX_DAYS:
        return None
    return {"date": (today + dt.timedelta(days=days)).isoformat(), "days": days,
            "per_month": round(-slope * 30, 1), "at": threshold}


def summarize(devices, log_rows, history_rows, levels, today=None, thresholds=None):
    """One summary per battery device, worst first.
    devices: names to include (monitored battery devices plus any with log
    entries); levels: {device: {'pct', 'label', 'provider', 'at'}} now.
    thresholds: {device: its low-battery %} for the forecast."""
    today = today or dt.date.today().isoformat()
    thresholds = thresholds or {}
    by_dev = {}
    for r in log_rows:
        by_dev.setdefault(r["Device"], []).append(r)
    hist = {}
    for h in history_rows:
        hist.setdefault(h["Device"], []).append(h)
    out = []
    for dev in sorted(set(devices) | set(by_dev)):
        entries = sorted(by_dev.get(dev, []), key=lambda r: r["Date"])
        changes = [r["Date"] for r in entries if r["Event"] in ("replaced", "charged")]
        typ = next((r["Battery"] for r in reversed(entries) if r["Battery"]), "")
        gaps = [_days(a, b) for a, b in zip(changes, changes[1:]) if _days(a, b) > 0]
        avg = round(sum(gaps) / len(gaps)) if gaps else None
        last = changes[-1] if changes else ""
        lv = levels.get(dev) or {}
        next_due = ((dt.date.fromisoformat(last) + dt.timedelta(days=avg)).isoformat()
                    if last and avg else "")
        label = str(lv.get("label", "") or "")
        out.append({
            "device": dev, "pct": lv.get("pct"), "label": label,
            # Blink says only 'ok'/'low', Flume 'high'/'medium'/'low': pct is a
            # stand-in for sorting and colour, so show the word, not '100%'.
            "coarse": bool(label) and not label.replace(".", "", 1).isdigit(),
            "provider": lv.get("provider", ""), "at": lv.get("at", ""),
            "battery": typ, "last_changed": last,
            "days_since": _days(last, today) if last else None,
            "avg_days": avg, "next_due": next_due, "changes": len(changes),
            "entries": len(entries),
            "trend": [{"t": h["Time"], "pct": int(h["Pct"])} for h in hist.get(dev, [])[-60:]
                      if h["Pct"].isdigit()],
            "forecast": forecast(hist.get(dev, []), last,
                                 thresholds.get(dev) or FORECAST_AT, dt.date.fromisoformat(today)),
        })
    return sorted(out, key=lambda s: (s["pct"] is None, s["pct"] if s["pct"] is not None else 0,
                                      s["device"].lower()))
