"""Turn PG&E Green Button CSV exports into daily tables.

Put the unzipped exports under data/pge/raw/ (any depth). Reads:
  *natural_gas_usage_interval_data*.csv  -> daily therms + cost
  *electric_usage_interval_data*.csv     -> 15-min import/export, summed per day
  *billing_data*.csv                     -> one row per bill (gas and electric)
Writes data/pge_gas_daily.csv, data/pge_elec_daily.csv (with night_import_kwh:
22:00-05:00, when solar is zero, so it is the house's own load), data/pge_bills.csv.

PG&E caps a usage export at one year, so download it in yearly pieces from
myaccount.pge.com > Usage and Rates > Energy Usage Details > Green Button.
"""
import csv
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import data_dir  # noqa: E402


NIGHT_FROM, NIGHT_TO = 22, 5   # 22:00-04:59


def _money(s):
    s = (s or "").replace("$", "").replace(",", "").strip()
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    return float(s) if s else 0.0


def _rows(path):
    """Yield dict rows after the TYPE,... header line (skips the personal preamble)."""
    with open(path, newline="", encoding="utf-8-sig") as fh:
        lines = fh.read().splitlines()
    for i, line in enumerate(lines):
        if line.startswith("TYPE,"):
            yield from csv.DictReader(lines[i:])
            return


def main():
    raw = data_dir("pge", "raw")
    gas, elec, bills = {}, defaultdict(lambda: [0.0, 0.0, 0.0, 0, 0.0]), {}
    for f in sorted(raw.rglob("*.csv")):
        n = f.name
        if "natural_gas_usage" in n:
            for r in _rows(f):
                gas[r["DATE"]] = (_money(r["USAGE (therms)"]), _money(r["COST"]))
        elif "electric_usage" in n:
            seen = set()
            for r in _rows(f):
                key = (r["DATE"], r["START TIME"])
                if key in seen:
                    continue
                seen.add(key)
                d = elec[r["DATE"]]
                if "IMPORT (kWh)" in r:
                    imp = _money(r["IMPORT (kWh)"])
                    d[1] += _money(r["EXPORT (kWh)"])
                else:  # before 2024-04-15 PG&E gave one signed net column
                    net = _money(r["USAGE (kWh)"])
                    imp = max(net, 0.0)
                    d[1] += max(-net, 0.0)
                d[0] += imp
                hour = int(r["START TIME"][:2])
                if hour >= NIGHT_FROM or hour < NIGHT_TO:  # no solar: import is the house's own load
                    d[4] += imp
                d[2] += _money(r["COST"])
                d[3] += 1
        elif "billing_data" in n:
            kind = "gas" if "natural_gas" in n else "electric"
            for r in _rows(f):
                use = r.get("USAGE (therms)") if kind == "gas" else r.get("IMPORT (kWh)")
                bills[(kind, r["START DATE"])] = {
                    "service": kind, "start": r["START DATE"], "end": r["END DATE"],
                    "usage": _money(use),
                    "export_kwh": _money(r.get("EXPORT (kWh)")) if kind == "electric" else "",
                    "cost": _money(r["COST"])}
    out = data_dir()
    with open(out / "pge_gas_daily.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "therms", "cost"])
        for d in sorted(gas):
            w.writerow([d, gas[d][0], round(gas[d][1], 2)])
    with open(out / "pge_elec_daily.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "import_kwh", "export_kwh", "cost", "intervals", "night_import_kwh"])
        for d in sorted(elec):
            i, e, c, n, night = elec[d]
            w.writerow([d, round(i, 3), round(e, 3), round(c, 2), n, round(night, 3)])
    with open(out / "pge_bills.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["service", "start", "end", "usage", "export_kwh", "cost"])
        w.writeheader()
        w.writerows(bills[k] for k in sorted(bills, key=lambda k: (k[1], k[0])))
    print(f"gas {len(gas)} days ({min(gas)}..{max(gas)}), electric {len(elec)} days, {len(bills)} bills")


if __name__ == "__main__":
    main()
