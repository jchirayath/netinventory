"""Save everything Sense knows about its devices into the data folder.

    python3 dump.py                 # fetch devices + new timeline, rebuild CSVs
    python3 dump.py --import FILE   # also merge an older raw timeline JSON list
    python3 dump.py --offline       # only rebuild the CSVs from what is stored

Writes, under data/:
    devices/YYYY-MM-DD.json  overview plus per-device details (usage, peer guesses)
    timeline.jsonl.gz        every timeline event ever captured, merged by guid
    runs.csv                 on/off runs per device, rebuilt from the timeline
    devices.csv              one row per device, current names and usage

Sense keeps only about 30 days of timeline, so run this at least every few
weeks or older runs are lost. Identities we have confirmed live separately in
data/identities.csv, which this script never overwrites.
"""
import argparse
import csv
import datetime as dt
import gzip
import json
import time
import urllib.parse
from collections import defaultdict

from sense_api import Sense, data_dir


def event_key(e):
    return e.get("guid") or f"{e.get('time')}|{e.get('type')}|{e.get('device_id')}"


def load_timeline(path):
    if not path.exists():
        return {}
    with gzip.open(path, "rt") as f:
        return {event_key(e): e for e in map(json.loads, f)}


def save_timeline(path, events):
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt") as f:
        for e in sorted(events.values(), key=lambda e: e.get("time", ""), reverse=True):
            f.write(json.dumps(e, separators=(",", ":")) + "\n")
    tmp.replace(path)


def fetch_timeline(s, stop_before):
    """Page back from now until we pass stop_before (ISO time) or run out."""
    items, prior = [], None
    while True:
        q = {"n_items": 100}
        if prior:
            q["prior_to_item"] = prior
        page = s.get(f"users/{s.user_id}/timeline?" + urllib.parse.urlencode(q))
        new = [i for i in page.get("items", []) if not prior or i["time"] < prior]
        if not new:
            break
        items += new
        prior = new[-1]["time"]
        if not page.get("more_items") or (stop_before and prior < stop_before):
            break
        time.sleep(0.2)
    return items


def fetch_devices(s):
    ov = s.get(f"app/monitors/{s.monitor_id}/devices/overview")
    details = {}
    for d in ov["devices"]:
        try:
            details[d["id"]] = s.get(f"app/monitors/{s.monitor_id}/devices/{d['id']}")
        except RuntimeError as e:
            details[d["id"]] = {"error": str(e)}
        time.sleep(0.1)
    return {"fetched": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "overview": ov, "details": details}


def parse_t(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def build_runs(events, names):
    """On/off runs per device from DeviceWasOn summaries and On/Off pairs."""
    runs, onoff, seen_name = defaultdict(set), defaultdict(list), {}
    for e in events.values():
        did = e.get("device_id")
        if not did:
            continue
        seen_name.setdefault(did, e.get("body"))
        if e["type"] == "DeviceWasOn":
            for k in (e.get("children") or [e]):
                if k.get("start_time"):
                    runs[did].add((k["start_time"], k["time"]))
        elif e["type"] in ("DeviceOn", "DeviceOff"):
            onoff[did].append((e["time"], e["type"]))
    for did, ev in onoff.items():
        on = None
        for t, kind in sorted(ev):
            if kind == "DeviceOn":
                on = on or t
            elif on:
                runs[did].add((on, t))
                on = None
        if on:
            runs[did].add((on, None))
    out = []
    for did, rs in runs.items():
        keep = []
        for s, e in sorted(rs, key=lambda r: (r[0], r[1] or "~")):
            last = keep[-1] if keep else None
            if last and e and last[1] and s >= last[0] and e <= last[1]:
                continue  # nested inside the previous run
            keep.append((s, e))
        for s, e in keep:
            on_l = parse_t(s).astimezone()
            off_l = parse_t(e).astimezone() if e else None
            out.append({
                "device": names.get(did) or seen_name.get(did) or did, "id": did,
                "on": on_l.strftime("%Y-%m-%d %H:%M:%S"),
                "off": off_l.strftime("%Y-%m-%d %H:%M:%S") if off_l else "still on",
                "minutes": round((off_l - on_l).total_seconds() / 60, 1) if off_l else ""})
    out.sort(key=lambda r: (r["device"].lower(), r["on"]))
    return out


def write_csv(path, rows, fields):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def device_rows(snap, runs):
    by_id = defaultdict(list)
    for r in runs:
        by_id[r["id"]].append(r)
    rows = []
    for d in snap["overview"]["devices"]:
        det = snap["details"].get(d["id"], {})
        tags, u = d.get("tags", {}), det.get("usage") or {}
        dev = det.get("device") or {}
        rs = by_id.get(d["id"], [])
        peers = "; ".join(f"{p['Name']} {p['Percent']:.0f}%" for p in tags.get("PeerNames", [])[:3])
        rows.append({
            "id": d["id"], "name": d["name"],
            "original_name": tags.get("OriginalName", ""),
            "type": tags.get("UserDeviceTypeDisplayString") or tags.get("Type", ""),
            "location": dev.get("location", ""),
            "last_state": dev.get("last_state", ""),
            "in_timeline": tags.get("TimelineDefault", ""),
            "avg_watts": round(u["avg_watts"]) if u.get("avg_watts") else "",
            "avg_minutes": round(u["avg_duration"] / 60, 1) if u.get("avg_duration") else "",
            "runs_per_month": u.get("avg_monthly_runs", ""),
            "kwh_per_month": round(u["avg_monthly_KWH"], 1) if u.get("avg_monthly_KWH") else "",
            "kwh_this_month": round(u.get("current_month_KWH") or 0, 1),
            "kwh_per_year": round(u["yearly_KWH"]) if u.get("yearly_KWH") else "",
            "runs_captured": len(rs),
            "first_run_captured": rs[0]["on"] if rs else "",
            "last_run_captured": rs[-1]["on"] if rs else "",
            "sense_guesses": peers,
            "first_usage": tags.get("DateFirstUsage", ""),
        })
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--import", dest="imports", action="append", default=[],
                    help="raw timeline JSON (a list of events) to merge in")
    ap.add_argument("--offline", action="store_true", help="don't call Sense")
    a = ap.parse_args()

    root = data_dir()
    tl_path = root / "timeline.jsonl.gz"
    events = load_timeline(tl_path)
    before = len(events)
    for f in a.imports:
        for e in json.load(open(f)):
            events.setdefault(event_key(e), e)

    snaps = sorted(data_dir("devices").glob("*.json"))
    if a.offline:
        if not snaps:
            raise SystemExit("no device snapshot yet; run without --offline first")
        snap = json.loads(snaps[-1].read_text())
    else:
        s = Sense()
        newest = max((e["time"] for e in events.values()), default=None)
        stop = None
        if newest:  # overlap a day so late summaries (DeviceWasOn) are caught
            stop = (parse_t(newest) - dt.timedelta(days=1)).isoformat().replace("+00:00", "Z")
        for e in fetch_timeline(s, stop):
            events[event_key(e)] = e
        snap = fetch_devices(s)
        day = dt.date.today().isoformat()
        (data_dir("devices") / f"{day}.json").write_text(json.dumps(snap, indent=1))

    save_timeline(tl_path, events)
    names = {d["id"]: d["name"] for d in snap["overview"]["devices"]}
    runs = build_runs(events, names)
    write_csv(root / "runs.csv", runs, ["device", "id", "on", "off", "minutes"])
    rows = device_rows(snap, runs)
    write_csv(root / "devices.csv", rows, list(rows[0]))
    times = sorted(e["time"] for e in events.values() if e.get("time"))
    print(f"devices {len(rows)} | timeline events {len(events)} (+{len(events) - before}) "
          f"from {times[0][:10]} to {times[-1][:10]} | runs {len(runs)} | {root}")


if __name__ == "__main__":
    main()
