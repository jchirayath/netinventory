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
from low to high is logged as an automatic 'replaced' entry.

A device nothing reports on (a keypad, a door sensor, a backup battery) is
tracked by hand: log its changes, and a 'checked' entry with a Level whenever
you know one. Those typed-in levels join the reported ones for its level,
trend and forecast, and summarize() lists each battery's life ('cycles'):
how long it lasted and how fast it drained, to show a pack wearing out.
Standard library only."""
import datetime as dt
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
LABEL_TO_AT_LEAST = 90         # ... and only up to the top one ('high' / 'full')
BOUNCE_DAYS = 14               # back to a level it showed this recently: a wobble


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
    word label (Flume high/medium/low, Tuya low/middle/high, Blink ok/low)
    only when it climbs from the bottom one to the top one: those labels
    wobble across a boundary, so medium -> high, or a door sensor flipping
    low -> middle and back, is a 40-50 point 'rise' that nobody made. Fresh
    batteries read 'high'."""
    if old.get("provider", "") != new.get("provider", ""):
        return False
    if old["pct"] > FROM_AT_MOST or new["pct"] - old["pct"] < JUMP:
        return False
    return (_numeric(old) and _numeric(new)) or (
        old["pct"] <= LABEL_FROM_AT_MOST and new["pct"] >= LABEL_TO_AT_LEAST)


def _bounce(history_rows, dev, new, now):
    """The device read this level (or higher) within BOUNCE_DAYS: the drop
    in between was a wobble of the reading, not a battery that ran down and
    was replaced (batteries don't go from full to flat in two weeks)."""
    try:
        since = (dt.datetime.fromisoformat(now) - dt.timedelta(days=BOUNCE_DAYS)).isoformat()
    except ValueError:
        return False
    return any(h["Device"] == dev and h.get("Provider", "") == new.get("provider", "")
               and since <= h["Time"] < now and str(h.get("Pct", "")).isdigit()
               and int(h["Pct"]) >= new["pct"] for h in history_rows)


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
        bounce = _bounce(history_rows, dev, b, now)
        h = {"Time": now, "Device": dev, "Provider": b.get("provider", ""),
             "Level": str(b.get("label") or b["pct"]), "Pct": str(b["pct"])}
        history_rows.append(h)
        new_hist.append(h)
        if old is not None and not bounce and _replaced(before.get(dev) or {}, b):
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


CHANGES = ("replaced", "charged")
MANUAL_WINDOW = 400        # days of typed-in levels a forecast may use


def manual_points(log_rows):
    """Levels typed into the log (a check, or what a change left it at) as
    history rows (Provider 'manual'), so a device nothing reports on, like a
    keypad or a door sensor, still gets a trend. Auto entries are skipped:
    their reading is in the history already. A change sorts after a check on
    the same day (the check came first)."""
    out = []
    for r in log_rows:
        lv = str(r.get("Level", "")).strip()
        if lv.isdigit() and r.get("Source") != "auto" and r.get("Date"):
            t = r["Date"] + ("T12:00:01" if r.get("Event") in CHANGES else "T12:00:00")
            out.append({"Time": t, "Device": r["Device"], "Provider": "manual",
                        "Level": lv, "Pct": lv})
    return out


def _measured(h):
    """A numeric reading: 'ok' / 'high' word labels are not measurements."""
    lvl = str(h.get("Level", ""))
    return str(h.get("Pct", "")).isdigit() and (not lvl or lvl.replace(".", "", 1).isdigit())


def _starts(change):
    """When a change's battery begins, as a history Time to compare against.
    A typed-in change counts from midday (manual_points' T12:00:01), so a
    check logged the same day, before it, belongs to the old battery. An
    auto change was dated by the very reading that showed it, so its whole
    day belongs to the new battery."""
    return change["Date"] + ("" if change.get("Source") == "auto" else "T12:00:01")


def cycles(entries, points, today):
    """One row per battery: from each change (replaced / charged) to the next,
    or to today for the one in now. 'days' is how long it lasted (so far);
    'per_month' how fast its level fell, from its first and last readings
    when they span a week or more. Shrinking days or a rising drain from one
    battery to the next is a battery (or a rechargeable pack) wearing out."""
    changes = sorted((r for r in entries if r["Event"] in CHANGES), key=lambda r: r["Date"])
    out, typ = [], ""
    for i, c in enumerate(changes):
        typ = c["Battery"] or typ          # a change that doesn't say keeps the last type
        end = changes[i + 1]["Date"] if i + 1 < len(changes) else ""
        lo = _starts(c)
        hi = _starts(changes[i + 1]) if end else "~"
        pts = [(h["Time"], int(h["Pct"])) for h in points
               if _measured(h) and lo <= h["Time"] < hi]
        per_month = None
        if len(pts) >= 2:
            span = (dt.datetime.fromisoformat(pts[-1][0])
                    - dt.datetime.fromisoformat(pts[0][0])).total_seconds() / 86400
            if span >= FORECAST_MIN_DAYS:
                per_month = round((pts[0][1] - pts[-1][1]) / span * 30, 1)
        out.append({"from": c["Date"], "to": end, "days": _days(c["Date"], end or today),
                    "event": c["Event"], "battery": typ, "ongoing": not end,
                    "per_month": per_month})
    return out


def forecast(history, since="", threshold=FORECAST_AT, today=None, window=90):
    """When a battery reaches `threshold`%, from a straight-line fit of its
    numeric readings since `since` (its last change) over the last `window`
    days (longer for typed-in levels, which come weeks apart).
    history: [{'Time', 'Pct', 'Level'}] oldest first. Returns {'date', 'days',
    'per_month'} or None: too few readings (3+ over FORECAST_MIN_DAYS), a
    word-only level (Blink 'ok'), not falling, or already below."""
    today = today or dt.date.today()
    start = max(since or "", (today - dt.timedelta(days=window)).isoformat())
    pts = []
    for h in history:
        if h.get("Time", "") < start or not _measured(h):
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
    hist, reported = {}, set()
    for h in history_rows:
        hist.setdefault(h["Device"], []).append(h)
        reported.add(h["Device"])
    for h in manual_points(log_rows):
        hist.setdefault(h["Device"], []).append(h)
    for pts in hist.values():
        pts.sort(key=lambda h: h["Time"])
    out = []
    for dev in sorted(set(devices) | set(by_dev)):
        entries = sorted(by_dev.get(dev, []), key=lambda r: r["Date"])
        changes = [r["Date"] for r in entries if r["Event"] in CHANGES]
        typ = next((r["Battery"] for r in reversed(entries) if r["Battery"]), "")
        gaps = [_days(a, b) for a, b in zip(changes, changes[1:]) if _days(a, b) > 0]
        avg = round(sum(gaps) / len(gaps)) if gaps else None
        last = changes[-1] if changes else ""
        lv = levels.get(dev) or {}
        if lv.get("pct") is None:
            # nothing reports this one: its latest typed-in level stands in,
            # but only one of the battery fitted now: a level from before the
            # last change says nothing about the new one, so it stays unknown
            fitted = max((_starts(r) for r in entries if r["Event"] in CHANGES), default="")
            typed = [h for h in hist.get(dev, [])
                     if h["Provider"] == "manual" and h["Time"] >= fitted]
            if typed:
                lv = {"pct": int(typed[-1]["Pct"]), "provider": "manual",
                      "at": typed[-1]["Time"][:10]}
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
                                 thresholds.get(dev) or FORECAST_AT, dt.date.fromisoformat(today),
                                 window=90 if dev in reported else MANUAL_WINDOW),
            "cycles": cycles(entries, hist.get(dev, []), today),
            # nothing reports it: its levels are typed in (the MyQ keypad)
            "hand_tracked": dev not in reported and any(
                h["Provider"] == "manual" for h in hist.get(dev, [])),
            "last_level": max((h["Time"][:10] for h in hist.get(dev, [])
                               if h["Provider"] == "manual"), default=""),
        })
    return sorted(out, key=lambda s: (s["pct"] is None, s["pct"] if s["pct"] is not None else 0,
                                      s["device"].lower()))


DEAD_AFTER_HOURS = 6      # offline this long with a word-only level: possibly dead


def possibly_dead(s, now=None, after_hours=DEAD_AFTER_HOURS):
    """True when a device whose app reports only a word ('ok'/'low': Blink,
    Tuya, Flume) has been offline for after_hours or more. Its app keeps the
    last word it heard, so a camera whose battery ran out still says 'ok';
    offline that long, a flat battery is the likely cause. s is a summary
    from summarize() with online / offline_since (netinv.battery_status)."""
    if s.get("online") is not False or not s.get("coarse"):
        return False
    since = str(s.get("offline_since") or "")
    if len(since) < 10:
        return False
    try:
        t = dt.datetime.fromisoformat(since if "T" in since else since[:10] + "T00:00:00")
    except ValueError:
        return False
    now = now or dt.datetime.now()
    return (now - t.replace(tzinfo=None)).total_seconds() >= after_hours * 3600


DUE_AHEAD_DAYS = 7        # remind this long before a change is due
CHECK_EVERY_DAYS = 30     # ask for a typed-in level this often


def reminders(summaries, today, ahead=DUE_AHEAD_DAYS, check_every=CHECK_EVERY_DAYS):
    """Reminders worth sending today: [{key, device, kind, title, message}].
    kind 'due': its changes come every ~N days and the next is within
    `ahead` days (or overdue), for devices with no level forecast (that one
    warns on its own: netinv.forecast_alerts). kind 'check': a device whose
    levels are typed in has had none logged (nor a change) for check_every
    days. `key` names the occasion, so each is sent once: the same change
    or the same last reading never reminds twice."""
    t = dt.date.fromisoformat(today)
    out = []
    for s in summaries:
        dev = s["device"]
        if s.get("next_due") and not s.get("forecast"):
            left = (dt.date.fromisoformat(s["next_due"]) - t).days
            if left <= ahead:
                when = (f"in {left} day{'s' if left != 1 else ''}" if left > 0
                        else "today" if left == 0 else f"{-left} days ago")
                out.append({
                    "key": f"due:{dev}:{s['last_changed']}", "device": dev, "kind": "due",
                    "title": f"netinventory: {dev} battery change due {s['next_due']}",
                    "message": (f"{dev}'s battery was last changed {s['last_changed']}; it is "
                                f"changed about every {s['avg_days']} days, so the next is due "
                                f"{when} ({s['next_due']})."
                                + (f" It takes {s['battery']}." if s.get("battery") else "")
                                + " Log it on the Batteries page when you change it.")})
        if s.get("hand_tracked"):
            anchor = max(s.get("last_level") or "", s.get("last_changed") or "")
            if anchor and (t - dt.date.fromisoformat(anchor)).days >= check_every:
                lvl = (f"its last level was {s['pct']}% on {s['at']}" if s.get("pct") is not None
                       else f"nothing has been logged since {anchor}")
                out.append({
                    "key": f"check:{dev}:{anchor}", "device": dev, "kind": "check",
                    "title": f"netinventory: time to check {dev}'s battery",
                    "message": (f"Nothing reports {dev}'s battery, and {lvl}. Look at its level "
                                f"in its app and log it as 'checked' on the Batteries page, so "
                                f"its drain and next change can be worked out.")})
    return out


# --------------------------------------------------------------------------- #
# backfill from Home Assistant's recorder
# --------------------------------------------------------------------------- #
BACKFILL_DAYS = 10        # Home Assistant's recorder keeps 10 days by default
BACKFILL_SLACK_H = 2      # a level we logged this soon before HA's change is the same change


def backfill_points(history_rows, device, points, provider="ha", now=None):
    """History rows to add for `device` from another record of its levels
    (Home Assistant's recorder): points [(time ISO, pct)], oldest first, each
    a change of level that holds until the next. One is added only when our
    history has no row at that level while it held (from BACKFILL_SLACK_H
    hours before it, since a pass can see a change before HA's timestamp
    rounds, until the next point): so a normal week adds nothing, and the
    hours the scanner was down get their changes back. A point repeating
    the previous level is not a change. Returns new rows; adds nothing to
    history_rows."""
    now = now or now_iso()
    ours = sorted((h["Time"], h["Pct"]) for h in history_rows if h["Device"] == device)
    # the level we already had going in: HA's first point is often just the
    # level carried into its window, not a change
    before = [p for t, p in ours if points and t < points[0][0]]
    out, prev = [], (int(before[-1]) if before and before[-1].isdigit() else None)
    for i, (t, pct) in enumerate(points):
        if pct == prev:
            continue
        prev = pct
        end = points[i + 1][0] if i + 1 < len(points) else now
        try:
            start = (dt.datetime.fromisoformat(t)
                     - dt.timedelta(hours=BACKFILL_SLACK_H)).isoformat(timespec="seconds")
        except ValueError:
            continue
        if any(start <= ot < end and op == str(pct) for ot, op in ours):
            continue
        out.append({"Time": t, "Device": device, "Provider": provider,
                    "Level": str(pct), "Pct": str(pct)})
    return out
