"""Daily outdoor temperature and degree days from the Open-Meteo archive.

Uses a city-level point, never the house address: ENERGY_LAT/ENERGY_LON, or
data/location.json {"lat": .., "lon": ..} (private, like the rest of data/). Writes data/weather_daily.csv:
  date, tmax_f, tmin_f, tmean_f, hdd65, cdd65
Degree days use the daily mean against 65 F, the US utility convention.
"""
import csv
import datetime as dt
import json
import os
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import data_dir  # noqa: E402



def location():
    if os.environ.get("ENERGY_LAT") and os.environ.get("ENERGY_LON"):
        return float(os.environ["ENERGY_LAT"]), float(os.environ["ENERGY_LON"])
    f = data_dir() / "location.json"
    if not f.exists():
        sys.exit("Set ENERGY_LAT/ENERGY_LON or write data/location.json with a city-level lat/lon")
    loc = json.loads(f.read_text())
    return round(float(loc["lat"]), 2), round(float(loc["lon"]), 2)

BASE_F = 65.0


def main(start="2022-01-01"):
    lat, lon = location()
    end = (dt.date.today() - dt.timedelta(days=1)).isoformat()
    url = ("https://archive-api.open-meteo.com/v1/archive?"
           f"latitude={lat}&longitude={lon}&start_date={start}&end_date={end}"
           "&daily=temperature_2m_max,temperature_2m_min,temperature_2m_mean"
           "&temperature_unit=fahrenheit&timezone=America%2FLos_Angeles")
    req = urllib.request.Request(url, headers={"User-Agent": "netinventory-energy/1.0"})
    d = json.loads(urllib.request.urlopen(req, timeout=60).read())["daily"]
    rows = []
    for day, hi, lo, mean in zip(d["time"], d["temperature_2m_max"],
                                 d["temperature_2m_min"], d["temperature_2m_mean"]):
        if mean is None:
            continue
        rows.append([day, hi, lo, mean, round(max(0, BASE_F - mean), 2), round(max(0, mean - BASE_F), 2)])
    with open(data_dir() / "weather_daily.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "tmax_f", "tmin_f", "tmean_f", "hdd65", "cdd65"])
        w.writerows(rows)
    print(f"weather {len(rows)} days {rows[0][0]}..{rows[-1][0]}")


if __name__ == "__main__":
    main(*sys.argv[1:])
