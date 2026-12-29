"""Casita thermostat days from Home Assistant's long-term statistics.

The Casita's Amazon Smart Thermostat reaches HA through the alexa_thermostat
custom integration. homehub's configuration.yaml turns it into three sensors
with a state_class, so the recorder keeps their hourly statistics for good:
  sensor.casita_hvac_on      1 while the mode is not off, else 0
  sensor.casita_temperature  the room temperature (°F)
  sensor.casita_setpoint     the setpoint while on (°F)
Amazon reports no heating/cooling action, so "on" is the hours the system was
switched on, not the hours the heat pump ran. The Casita is a heat pump: it
adds to electricity, never to gas. Nothing exists before 2026-12-28.

Writes data/casita_daily.csv: date, on_h, t_in_f, set_f. Rows already in the
file are kept, so the table grows past whatever HA still holds.

Needs the Home Assistant credentials netinventory already uses
(connectors.creds("ha")). Usage: python3 casita.py
"""
import csv
import datetime as dt
import sys
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from common import data_dir  # noqa: E402

TZ = ZoneInfo("America/Los_Angeles")
FIRST_DAY = "2026-12-28"
STATS = {"on": "sensor.casita_hvac_on", "t_in": "sensor.casita_temperature", "set": "sensor.casita_setpoint"}
COLS = ["date", "on_h", "t_in_f", "set_f"]


def daily(hours):
    """Fold hourly means into local days.

    hours: {name: [(start_ms, mean), ...]}. on_h is the sum of the hourly
    means of the 0/1 sensor (one hour at mean 0.5 is half an hour on);
    temperatures are the mean of the hours that have one."""
    acc = defaultdict(lambda: defaultdict(list))
    for name, rows in hours.items():
        for start, mean in rows:
            if mean is None:
                continue
            day = dt.datetime.fromtimestamp(start / 1000, TZ).date().isoformat()
            acc[day][name].append(float(mean))
    out = []
    for day in sorted(acc):
        a = acc[day]
        out.append({
            "date": day,
            "on_h": round(sum(a["on"]), 2) if a["on"] else None,
            "t_in_f": round(sum(a["t_in"]) / len(a["t_in"]), 1) if a["t_in"] else None,
            "set_f": round(sum(a["set"]) / len(a["set"]), 1) if a["set"] else None,
        })
    return out


def merge(old, new):
    """New rows replace old ones for the same day; the rest of old is kept."""
    by = {r["date"]: r for r in old}
    by.update({r["date"]: r for r in new})
    return [by[d] for d in sorted(by)]


def main():
    import connectors as C
    c = C.creds("ha")
    start = dt.datetime.fromisoformat(FIRST_DAY).replace(tzinfo=TZ).astimezone(dt.timezone.utc)
    (r,) = C.ha_call(c, [{"type": "recorder/statistics_during_period",
                          "start_time": start.isoformat().replace("+00:00", "Z"),
                          "statistic_ids": list(STATS.values()), "period": "hour", "types": ["mean"]}],
                     timeout=180)
    hours = {name: [(p["start"], p.get("mean")) for p in r.get(sid, [])] for name, sid in STATS.items()}
    if not any(hours.values()):
        sys.exit("no Casita statistics in Home Assistant yet (they start an hour after the sensors exist)")
    # the current day is still filling in: leave it out until it is over
    today = dt.datetime.now(TZ).date().isoformat()
    new = [row for row in daily(hours) if row["date"] < today]
    path = data_dir() / "casita_daily.csv"
    old = []
    if path.exists():
        old = [{k: (v if v != "" else None) for k, v in row.items()} for row in csv.DictReader(path.open())]
    rows = merge(old, new)
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS)
        w.writeheader()
        w.writerows(rows)
    on_days = sum(1 for row in rows if row["on_h"] and float(row["on_h"]) > 0)
    print(f"casita: {len(rows)} days ({rows[0]['date'] if rows else '-'}..{rows[-1]['date'] if rows else '-'}), "
          f"switched on {on_days} of them")


if __name__ == "__main__":
    main()
