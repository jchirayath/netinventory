# Sense device identification

Tools for capturing what the Sense energy monitor knows about the house and
for working out which real appliance each Sense "device" is.

Sense learns devices from their electrical signature and names them with
guesses ("Heat 8", "AC 3", "Water heater 2"). Many guesses are wrong. We
confirm each device by switching the real appliance on and off while watching
Sense, then rename it in the Sense app. Home Assistant follows the name, and we
set the HA area by hand.

## Data (private, never committed)

Everything lands in `data/`, which is gitignored twice: here in the root
`.gitignore` and by a `data/.gitignore` that ignores itself. This repo is
public, and power readings show when people are home.

| File | What it is | Written by |
|---|---|---|
| `identities.csv` | **The tracking table.** One row per Sense device: status, real appliance, room, evidence, date confirmed, next test | by hand |
| `tests.csv` | Log of every on/off test: when, what was switched, what Sense did | by hand |
| `known-loads.csv` | Appliances measured but not (yet) detected by Sense, with their wattage, for matching later | by hand |
| `devices.csv` | Sense's current view of each device: name, type, location, watts, usage, guesses | `dump.py` |
| `runs.csv` | Every on/off run per device in the captured timeline | `dump.py` |
| `timeline.jsonl.gz` | Every Sense timeline event ever captured, merged across dumps | `dump.py` |
| `devices/YYYY-MM-DD.json` | Raw Sense device overview + details for that day | `dump.py` |
| `live/YYYY-MM-DD.log` | Live-feed log from `watch.py` sessions | `watch.py` |
| `ha-history/history-*.json.gz` | Daily Home Assistant history (Sense, switches, thermostats, water flow, house power) | `collect.py` |

`identities.csv` statuses: `confirmed` (a live test matched), `likely`
(the pattern fits but no test yet), `wrong-label` (Sense's name was disproved;
renamed "Mystery …" until found), `unknown`, `seasonal` (doesn't run this time
of year), `junk` (left alone on purpose).

## Tools

```sh
python3 dump.py          # capture devices + new timeline, rebuild devices.csv / runs.csv
python3 watch.py 30      # watch the live feed for 30 min while you switch things
python3 collect.py       # save the last 26 h of HA history (run daily)
```

Sense keeps only about 30 days of timeline, so run `dump.py` at least every
few weeks; each run merges into `timeline.jsonl.gz`, so history only grows.

Credentials live in `~/.sense/sense.json` (mode 600): `email`, `password`,
`device_id`, plus the token fields `sense_api.sign_in()` refreshes. The tools
sign in again by themselves when the token expires. `collect.py` uses the
Home Assistant credentials from `connectors.py`.

Set `SENSE_DATA` to write somewhere other than `./data`.

## A test, step by step

1. `python3 watch.py 20`
2. Switch the appliance on, note the time, wait a minute or two, switch it off.
3. In the log, a `STEP +N W` gives its draw; an `ON <name>` at the same moment
   names the Sense device that is it. No `ON` line means Sense hasn't learned it
   yet: add it to `known-loads.csv`.
4. Rename in the Sense app (device → settings → name, location), set the HA
   device's area, then update `identities.csv` and `tests.csv`.
