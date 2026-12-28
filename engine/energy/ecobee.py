"""Daily runtime per ecobee thermostat from the portal's "Download Data" CSVs.

Put the CSVs (report-<id>-<start>-to-<end>.csv, 5-minute rows) in
data/ecobee/raw/. ecobee keeps about 15 months and serves at most 31 days per
download: Home IQ > System Monitor > Download Data, once per thermostat.

Writes data/ecobee_daily.csv, one row per thermostat per day:
  heat_h / cool_h / fan_h   hours the stage ran
  cold_unmet_h              hours indoor sat >= 2 F under the heat setpoint
                            while the system was set to heat or auto
  hot_unmet_h               same for >= 2 F over the cool setpoint
  heat_broken / cool_broken 1 when a day had >= 3 unmet hours and almost
                            no runtime: the equipment was down, not idle
"""
import csv
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import data_dir  # noqa: E402

STEP_H = 5 / 60


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def read(path):
    name = None
    with open(path, newline="", encoding="utf-8-sig") as fh:
        lines = fh.read().splitlines()
    for line in lines[:6]:
        if line.startswith("#,Thermostat,name,"):
            name = line.split(",", 3)[3].strip()
    start = next(i for i, l in enumerate(lines) if l.startswith("Date,Time"))
    for r in csv.DictReader(lines[start:]):
        yield name, r


def main():
    raw = data_dir("ecobee", "raw")
    rows = {}  # (name, date, time) -> row, later files win
    for f in sorted(raw.glob("*.csv")):
        for name, r in read(f):
            rows[(name, r["Date"], r["Time"])] = r
    day = defaultdict(lambda: defaultdict(float))
    for (name, date, _t), r in rows.items():
        d = day[(name, date)]
        d["samples"] += 1
        d["heat_h"] += (_f(r.get("Heat Stage 1 (sec)")) or 0) / 3600
        d["cool_h"] += (_f(r.get("Cool Stage 1 (sec)")) or 0) / 3600
        d["fan_h"] += (_f(r.get("Fan (sec)")) or 0) / 3600
        mode = (r.get("System Setting") or "").lower()
        t_in, hs, cs = _f(r.get("Current Temp (F)")), _f(r.get("Heat Set Temp (F)")), _f(r.get("Cool Set Temp (F)"))
        t_out = _f(r.get("Outdoor Temp (F)"))
        if t_in is not None:
            d["t_in_sum"] += t_in
            d["t_in_n"] += 1
            if mode in ("heat", "auto", "auxheatonly") and hs is not None and t_in <= hs - 2:
                d["cold_unmet_h"] += STEP_H
            if mode in ("cool", "auto") and cs is not None and t_in >= cs + 2:
                d["hot_unmet_h"] += STEP_H
            if hs is not None and mode in ("heat", "auto"):
                d["hs_sum"] += hs
                d["hs_n"] += 1
        if t_out is not None:
            d["t_out_sum"] += t_out
            d["t_out_n"] += 1
        if mode == "off":
            d["off_h"] += STEP_H
    fields = ["thermostat", "date", "samples", "heat_h", "cool_h", "fan_h", "off_h",
              "t_in_f", "heat_set_f", "t_out_f", "cold_unmet_h", "hot_unmet_h",
              "heat_broken", "cool_broken"]
    with open(data_dir() / "ecobee_daily.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(fields)
        for (name, date) in sorted(day, key=lambda k: (k[1], k[0])):
            d = day[(name, date)]
            avg = lambda s, n: round(d[s] / d[n], 1) if d[n] else ""  # noqa: E731
            hb = int(d["cold_unmet_h"] >= 3 and d["heat_h"] < 0.25)
            cb = int(d["hot_unmet_h"] >= 3 and d["cool_h"] < 0.25)
            w.writerow([name, date, int(d["samples"]), round(d["heat_h"], 2), round(d["cool_h"], 2),
                        round(d["fan_h"], 2), round(d["off_h"], 2), avg("t_in_sum", "t_in_n"),
                        avg("hs_sum", "hs_n"), avg("t_out_sum", "t_out_n"),
                        round(d["cold_unmet_h"], 2), round(d["hot_unmet_h"], 2), hb, cb])
    print(f"{len(day)} thermostat-days from {len(rows)} rows")


if __name__ == "__main__":
    main()
