"""Pull Sense's monthly trends (daily kWh + per-device kWh) into data/sense/.

One raw JSON per month (data/sense/YYYY-MM.json), then two CSVs:
  data/sense_daily.csv    date, consumption_kwh, production_kwh, from_grid_kwh, to_grid_kwh
  data/sense_devices.csv  month, device_id, device_name, kwh

Months already saved are skipped unless they are the current or previous
month (still filling in). Usage: python3 sense_history.py [START_YYYY-MM]
"""
import csv
import datetime as dt
import json
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "sense"))
import sense_api  # noqa: E402

from common import data_dir  # noqa: E402

TZ = ZoneInfo("America/Los_Angeles")


def months(start, end):
    y, m = start
    while (y, m) <= end:
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def fetch(client, y, m):
    # Sense reads `start` as an instant inside the month; mid-month noon is unambiguous.
    start = dt.datetime(y, m, 15, 12, tzinfo=TZ).astimezone(dt.timezone.utc)
    path = (f"app/history/trends?monitor_id={client.monitor_id}&scale=MONTH"
            f"&start={start:%Y-%m-%dT%H:%M:%SZ}")
    return client.get(path)


def daily_rows(r):
    first = dt.datetime.fromisoformat(r["start"].replace("Z", "+00:00")).astimezone(TZ).date()
    cons = r["consumption"].get("totals") or []
    prod = (r.get("production") or {}).get("totals") or []
    # from_grid/to_grid come only as month totals; per day: net = cons - prod
    for i, c in enumerate(cons):
        p = prod[i] if i < len(prod) else None
        yield {"date": (first + dt.timedelta(days=i)).isoformat(),
               "consumption_kwh": round(c, 3) if c is not None else "",
               "production_kwh": round(p, 3) if p is not None else "",
               "net_kwh": round(c - p, 3) if c is not None and p is not None else ""}


def main():
    start = tuple(int(x) for x in (sys.argv[1] if len(sys.argv) > 1 else "2022-01").split("-"))
    today = dt.date.today()
    raw = data_dir("sense")
    client = sense_api.Sense()
    fresh = {(today.year, today.month)}
    prev = today.replace(day=1) - dt.timedelta(days=1)
    fresh.add((prev.year, prev.month))
    for y, m in months(start, (today.year, today.month)):
        f = raw / f"{y:04d}-{m:02d}.json"
        if f.exists() and (y, m) not in fresh:
            continue
        r = fetch(client, y, m)
        f.write_text(json.dumps(r))
        print(f"{y}-{m:02d}: {r['consumption'].get('total') or 0:.0f} kWh used, "
              f"{(r.get('production') or {}).get('total') or 0:.0f} kWh solar")
        time.sleep(3)

    daily, devices = [], []
    for f in sorted(raw.glob("*.json")):
        r = json.loads(f.read_text())
        daily.extend(daily_rows(r))
        for d in r["consumption"].get("devices") or []:
            devices.append({"month": f.stem, "device_id": d.get("id"), "device_name": d.get("name"),
                            "kwh": round(d.get("total_kwh") or 0, 3)})
    out = data_dir()
    seen = {}
    for row in daily:  # later files win if months overlap
        if row["date"] <= today.isoformat():
            seen[row["date"]] = row
    with open(out / "sense_daily.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["date", "consumption_kwh", "production_kwh", "net_kwh"])
        w.writeheader()
        w.writerows(seen[k] for k in sorted(seen))
    with open(out / "sense_devices.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["month", "device_id", "device_name", "kwh"])
        w.writeheader()
        w.writerows(devices)
    print(f"{len(seen)} days, {len(devices)} device-months -> {out}")


if __name__ == "__main__":
    main()
