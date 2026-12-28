"""PG&E history from Home Assistant's Opower integration.

Opower reaches back further than the Green Button export (2022-12 vs
2023-12-26), but its older data is one total per bill, dated at the bill's
start; daily values begin in 2024. Writes data/opower_bills.csv:
  service, start, end, usage   (gas in therms, electric in kWh from the grid)
for each bill period Opower holds as a single value.

HA labels PG&E gas "CCF", but the values match PG&E's bills in therms to
within 1%, so they are used as therms.

Needs the Home Assistant credentials netinventory already uses
(connectors.creds("ha")). Usage: python3 opower.py
"""
import csv
import datetime as dt
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from common import data_dir  # noqa: E402

DAILY_FROM = "2024-01-26"   # first day Opower holds daily, not per bill


def stat_ids(c, C):
    (ids,) = C.ha_call(c, [{"type": "recorder/list_statistic_ids", "statistic_type": "sum"}], timeout=120)
    out = {}
    for s in ids:
        i = s["statistic_id"]
        if i.startswith("opower:pge_") and i.endswith("_energy_consumption"):
            out["gas" if "_gas_" in i else "electric"] = i
    return out


def bills_from(days):
    """Single-value bill periods: a value on day d covers d .. day before the next value."""
    starts = [d for d, v in days if d < DAILY_FROM and v]
    vals = dict(days)
    out = []
    for i, d in enumerate(starts):
        nxt = starts[i + 1] if i + 1 < len(starts) else DAILY_FROM
        end = (dt.date.fromisoformat(nxt) - dt.timedelta(days=1)).isoformat()
        out.append((d, end, round(vals[d], 2)))
    return out


def main():
    import connectors as C
    c = C.creds("ha")
    ids = stat_ids(c, C)
    if not ids:
        sys.exit("no Opower statistics in Home Assistant")
    rows = []
    for service, sid in sorted(ids.items()):
        (r,) = C.ha_call(c, [{"type": "recorder/statistics_during_period",
                              "start_time": "2022-01-01T08:00:00Z", "end_time": DAILY_FROM + "T08:00:00Z",
                              "statistic_ids": [sid], "period": "day", "types": ["change"]}], timeout=180)
        days = [(dt.datetime.fromtimestamp(x["start"] / 1000).date().isoformat(), x.get("change") or 0)
                for x in r.get(sid, [])]
        for start, end, usage in bills_from(days):
            rows.append({"service": service, "start": start, "end": end, "usage": usage})
    with open(data_dir() / "opower_bills.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["service", "start", "end", "usage"])
        w.writeheader()
        w.writerows(rows)
    for s in ("gas", "electric"):
        b = [r for r in rows if r["service"] == s]
        if b:
            print(f"{s}: {len(b)} bills {b[0]['start']}..{b[-1]['end']}")


if __name__ == "__main__":
    main()
