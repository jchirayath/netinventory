# Attic insulation energy study

Does the house use less energy with attic insulation? The original insulation
came out on 2025-08-20; new insulation went into both attics (with the ducts
repaired) on 2026-12-27. These tools gather the history, adjust it for
weather, and track the year after the install against what the house did
before.

Everything is compared in **therms and kWh**, not dollars. PG&E prices move on
their own (the March 2026 Base Services Charge moved money from kWh to a fixed
fee), so a bill can rise while the house uses less.

## Data (private, never committed)

Everything lands in `data/`, which ignores itself in git (`common.data_dir`)
and is also listed in the root `.gitignore`. Set `ENERGY_DATA` to keep it
elsewhere.

| File | What it is | From |
|---|---|---|
| `sense/YYYY-MM.json`, `sense_daily.csv`, `sense_devices.csv` | Whole-house use and solar per day since 2022; kWh per Sense device per month (EV, AC, furnace fans) | `sense_history.py` (Sense API) |
| `pge/raw/` | Green Button CSV exports, unzipped | downloaded by hand, below |
| `pge_gas_daily.csv`, `pge_elec_daily.csv`, `pge_bills.csv` | Daily therms, daily grid import/export (from 15-minute data), every bill | `pge.py` |
| `opower_bills.csv` | PG&E gas (therms) and grid kWh per bill from Home Assistant's Opower integration, back to 2022-01, for the bills before Green Button's daily data | `opower.py` (Home Assistant) |
| `ecobee/raw/` | ecobee "Download Data" CSVs, 5-minute rows | downloaded by hand, below |
| `ecobee_daily.csv` | Furnace/AC/fan hours per thermostat per day, hours the room missed its setpoint | `ecobee.py` |
| `location.json` | `{"lat": .., "lon": ..}` of the town center (city level, never the house) | by hand |
| `weather_daily.csv` | Daily temperature and degree days at that point | `weather.py` (Open-Meteo archive) |
| `energy_monthly.csv`, `findings.json`, `report.html` | The study | `analyze.py` |

## Refresh

```sh
cd engine/energy
python3 sense_history.py      # new months only; current + previous refetched
python3 weather.py
python3 opower.py             # older PG&E bills, from Home Assistant
python3 pge.py                # after dropping new Green Button exports in data/pge/raw/
python3 ecobee.py             # after dropping new ecobee CSVs in data/ecobee/raw/
python3 analyze.py            # prints the models, writes report.html
open data/report.html
```

**PG&E:** myaccount.pge.com → Usage and Rates → Energy Usage Details → Green
Button (or `myaccount.pge.com/myaccount/apex/myAcct_VF_GreenButton`). "Export
usage for a range of days", CSV, at most one year per export; history starts
2023-12-26. "Export all bill totals" for the bills.

**ecobee:** ecobee.com → thermostat → Home IQ → System Monitor → Download
Data. 31 days per download and about 15 months of history, so download each
month before it ages out. Pick each thermostat from My Devices: changing the
thermostat id in the URL still downloads the previous thermostat. Chrome must
be allowed to download multiple files from www.ecobee.com.

The Casita's Amazon thermostat has no export. Its electric draw is in Sense
("AC Down" is the Casita HVAC).

## Method

- **Gas** is fitted per day: `therms = base + slope × max(0, Tb − Tmean)`. The
  balance point Tb (59 °F) is the one that best fits both full periods. The
  slope is the furnace's gas per degree day and the headline number; the base
  is water heater and stove, which the attic doesn't touch. "Normal year" uses
  each calendar month's mean degree days over 2022–2026.
- **Every bill since 2022** gets the same model per day (therms/day vs degree
  days/day), so the Opower bills from 2022–23 and PG&E's later ones compare
  whole winters on one footing. HA labels the gas "CCF", but the values are
  therms (they match PG&E's bills).
- **Electricity** uses Sense consumption (solar included, so it is what the
  house used, not what the meter saw), minus EV charging. Summers are mild and
  the upstairs AC was broken in Jul–Aug 2026 (`OUTAGES` in `analyze.py`), so
  cooling is the weaker test.
- **ecobee** runtime per degree day per zone exists only from Sep 2025 (no
  insulation), so it is the yardstick for winter 2026-27.

Results stay in `data/findings.json` and `data/report.html`, not here: this
repo is public.
