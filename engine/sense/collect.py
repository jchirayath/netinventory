"""Daily: save the last 26 h of Home Assistant history needed to identify
Sense's unknown loads: Sense on/off and watts, total house power, thermostats,
switches and lights, plug power and water flow. HA itself keeps only 3 days.

Writes data/ha-history/history-YYYY-MM-DD.json.gz. Run once a day (the launchd
job local.sense-loads.collect does). Stops collecting after STOP.
"""
import datetime as dt
import gzip
import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # engine/
import connectors as C  # noqa: E402
from sense_api import data_dir  # noqa: E402

STOP = dt.date(2027, 1, 12)
EXTRA = ("sensor.outside_flume_sensor_home_current",  # water flow
         "sensor.sense_233770_energy")                # total house power


def pick(entities):
    plain, climate = [], []
    for e in entities:
        if e.get("disabled_by"):
            continue
        i, p = e["entity_id"], e["platform"]
        if p == "sense" and (i.startswith("binary_sensor.") or (
                i.startswith("sensor.") and i.endswith(("_power", "_production", "_usage")))):
            plain.append(i)
        elif i.split(".")[0] in ("switch", "light", "fan", "water_heater"):
            plain.append(i)
        elif p == "tplink" and i.startswith("sensor.") and ("consumption" in i or i.endswith("_power")):
            plain.append(i)
        elif i in EXTRA:
            plain.append(i)
        elif i.startswith("climate."):
            climate.append(i)
    return plain, climate


def main():
    if dt.date.today() > STOP:
        print("collection period over")
        return
    c = C.creds("ha")
    base, h = c["url"].rstrip("/"), {"Authorization": "Bearer " + c["token"]}
    (ents,) = C.ha_call(c, [{"type": "config/entity_registry/list"}], timeout=120)
    plain, climate = pick(ents)
    end = dt.datetime.now(dt.timezone.utc)
    start = end - dt.timedelta(hours=26)

    def hist(ids, minimal):
        q = {"filter_entity_id": ",".join(ids), "end_time": end.isoformat(),
             "significant_changes_only": "0"}
        if minimal:
            q.update(minimal_response="", no_attributes="")
        u = (f"{base}/api/history/period/{urllib.parse.quote(start.isoformat())}"
             f"?{urllib.parse.urlencode(q)}")
        return json.loads(urllib.request.urlopen(urllib.request.Request(u, headers=h), timeout=300).read())

    data = {"start": start.isoformat(), "end": end.isoformat(), "plain": [], "climate": []}
    for k in range(0, len(plain), 80):
        data["plain"] += hist(plain[k:k + 80], True)
    data["climate"] = hist(climate, False) if climate else []
    fn = data_dir("ha-history") / f"history-{end.strftime('%Y-%m-%d')}.json.gz"
    with gzip.open(fn, "wt") as f:
        json.dump(data, f)
    print(fn, len(plain), "entities", sum(len(x) for x in data["plain"]), "changes")


if __name__ == "__main__":
    main()
