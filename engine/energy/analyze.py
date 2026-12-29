"""Attic insulation study: does the house use less energy with insulation?

Reads the daily tables the other scripts write (sense_daily, sense_devices,
pge_gas_daily, pge_bills, weather_daily, ecobee_daily) and writes:
  data/energy_monthly.csv   one row per month, all sources side by side
  data/findings.json        the period models and headline numbers
  data/report.html          charts (open in a browser; private, not committed)

Three periods (see common.py):
  insulated   ... 2025-08-19   original insulation
  none        2025-08-20 ...   attic stripped
  new         2026-12-27 ...   new insulation in both attics, ducts repaired

Usage counts, not dollars: PG&E prices change (the March 2026 Base Services
Charge moved money from kWh to a fixed fee), so every comparison is in therms
and kWh, adjusted for weather with degree days. Dollars appear only as
context and as "what the change is worth at today's price".
"""
import csv
import datetime as dt
import json
import statistics as st
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import INSULATION_INSTALLED, INSULATION_REMOVED, data_dir  # noqa: E402

D = data_dir()
EV_DEVICES = {"Electric Vehicle", "Tesla"}
AC_DEVICES = {"AC UP", "AC 3"}            # AC 3 = downstairs condenser (Sense guess name)
# Zone outages to leave out (from ecobee + owner): (zone, system, first, last)
OUTAGES = [("Upstairs", "cool", "2026-07-01", "2026-08-31")]
PERIODS = [("insulated", "0000-00-00", "2025-08-19"),
           ("none", INSULATION_REMOVED, "2026-12-26"),
           ("new", INSULATION_INSTALLED, "9999-99-99")]


def period(day):
    for name, lo, hi in PERIODS:
        if lo <= day <= hi:
            return name


def load(name, key="date"):
    p = D / name
    return {r[key]: r for r in csv.DictReader(open(p))} if p.exists() else {}


def fnum(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def fit(xs, ys):
    """Least squares y = a + b x; returns a, b, r2, n."""
    n = len(xs)
    if n < 3:
        return None
    mx, my = st.mean(xs), st.mean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if not sxx:
        return None
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    a = my - b * mx
    ss = sum((y - my) ** 2 for y in ys)
    r2 = 1 - sum((y - a - b * x) ** 2 for x, y in zip(xs, ys)) / ss if ss else 0
    # standard error of the slope, for an honest +/- on the headline
    resid = sum((y - a - b * x) ** 2 for x, y in zip(xs, ys))
    se = (resid / (n - 2) / sxx) ** 0.5 if n > 2 else None
    return {"a": a, "b": b, "r2": r2, "n": n, "b_se": se}


def month_of(day):
    return day[:7]


def payback(path, price, hdd, daily, bills):
    """Years for the project to pay for itself in gas saved, vs leaving the attic bare.

    data/project.json (private): {"cost": dollars, "gas_price_rise_per_year": 0.05}. Savings use
    the two heating slopes (daily model = low, bill model = high) in a normal-weather year."""
    if not path.exists():
        return None
    cfg = json.loads(path.read_text())
    cost, rise = float(cfg["cost"]), float(cfg.get("gas_price_rise_per_year", 0))
    out = {"cost": cost, "gas_price_rise_per_year": rise}
    for name, fit in (("low", daily), ("high", bills)):
        if not (fit.get("insulated") and fit.get("none")):
            continue
        save = (fit["none"]["b"] - fit["insulated"]["b"]) * hdd * price
        years, paid = 0, 0.0
        while paid < cost and years < 100:
            paid += save * (1 + rise) ** years
            years += 1
        out[name] = {"dollars_per_year": round(save), "simple_years": round(cost / save, 1) if save > 0 else None,
                     "years_with_price_rise": years if paid >= cost else None}
    return out


def main():
    weather = load("weather_daily.csv")
    gas = load("pge_gas_daily.csv")
    sense = load("sense_daily.csv")
    elec = load("pge_elec_daily.csv")
    bills = list(csv.DictReader(open(D / "pge_bills.csv"))) if (D / "pge_bills.csv").exists() else []
    eco = list(csv.DictReader(open(D / "ecobee_daily.csv"))) if (D / "ecobee_daily.csv").exists() else []
    devices = list(csv.DictReader(open(D / "sense_devices.csv"))) if (D / "sense_devices.csv").exists() else []

    # ---- monthly table -------------------------------------------------
    M = defaultdict(lambda: defaultdict(float))
    for day, w in weather.items():
        m = M[month_of(day)]
        m["hdd"] += float(w["hdd65"])
        m["cdd"] += float(w["cdd65"])
        m["days_weather"] += 1
    for day, g in gas.items():
        M[month_of(day)]["therms"] += float(g["therms"])
        M[month_of(day)]["gas_cost"] += float(g["cost"])
        M[month_of(day)]["days_gas"] += 1
    for day, s in sense.items():
        c, p = fnum(s["consumption_kwh"]), fnum(s["production_kwh"])
        if c is not None:
            M[month_of(day)]["house_kwh"] += c
            M[month_of(day)]["days_sense"] += 1
        if p is not None:
            M[month_of(day)]["solar_kwh"] += p
    for day, e in elec.items():
        M[month_of(day)]["grid_import_kwh"] += float(e["import_kwh"])
        M[month_of(day)]["grid_export_kwh"] += float(e["export_kwh"])
        M[month_of(day)]["elec_cost"] += float(e["cost"])
    for d in devices:
        if d["device_name"] in EV_DEVICES:
            M[d["month"]]["ev_kwh"] += float(d["kwh"])
        if d["device_name"] in AC_DEVICES:
            M[d["month"]]["ac_kwh"] += float(d["kwh"])
    for r in eco:
        m = M[month_of(r["date"])]
        m[f"{r['thermostat'].lower()}_heat_h"] += float(r["heat_h"])
        m[f"{r['thermostat'].lower()}_cool_h"] += float(r["cool_h"])
    today = dt.date.today().isoformat()
    months = sorted(k for k in M if "2022-01" <= k <= today[:7])
    for k in months:
        m = M[k]
        m["base_kwh"] = m["house_kwh"] - m["ev_kwh"]   # house without EV charging
    cols = ["month", "period", "hdd", "hddb", "cdd", "therms", "gas_cost", "house_kwh", "ev_kwh", "base_kwh",
            "ac_kwh", "solar_kwh", "grid_import_kwh", "grid_export_kwh", "elec_cost",
            "downstairs_heat_h", "upstairs_heat_h", "downstairs_cool_h", "upstairs_cool_h",
            "days_gas", "days_sense"]
    # ---- gas: daily therms vs heating degree days, per period ----------
    # The furnace starts below a balance temperature (below 65 F: the house
    # gains heat from people, appliances and sun). Find the one balance point
    # that fits both full periods best, then fit each period at it:
    #   therms/day = base (water heater, stove) + slope * max(0, Tb - Tmean)
    tmean = {d: float(w["tmean_f"]) for d, w in weather.items()}

    def gas_points(tb):
        out = defaultdict(lambda: ([], [], []))
        for day, g in sorted(gas.items()):
            if day in tmean:
                xs, ys, ds = out[period(day)]
                xs.append(max(0.0, tb - tmean[day]))
                ys.append(float(g["therms"]))
                ds.append(day)
        return out

    def sse(tb):
        tot = 0.0
        for p, (xs, ys, _) in gas_points(tb).items():
            f = fit(xs, ys)
            if f and p != "new":
                tot += (1 - f["r2"]) * sum((y - st.mean(ys)) ** 2 for y in ys)
        return tot
    balance = min(range(50, 66), key=sse)
    pts = gas_points(balance)
    gas_fit = {p: fit(xs, ys) for p, (xs, ys, _) in pts.items()}
    for day, t in tmean.items():
        M[month_of(day)]["hddb"] += max(0.0, balance - t)

    # normal year: mean balance-point HDD / CDD by calendar month, full record
    by_cal = defaultdict(lambda: defaultdict(list))
    for k in months:
        if M[k]["days_weather"] >= 28:
            by_cal[k[5:]]["hdd"].append(M[k]["hddb"])
            by_cal[k[5:]]["cdd"].append(M[k]["cdd"])
            by_cal[k[5:]]["days"].append(M[k]["days_weather"])
    normal = {c: {"hdd": st.mean(v["hdd"]), "cdd": st.mean(v["cdd"]),
                  "days": round(st.mean(v["days"]))} for c, v in by_cal.items()}
    normal_hdd = sum(v["hdd"] for v in normal.values())

    with open(D / "energy_monthly.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for k in months:
            m = M[k]
            w.writerow([k, period(k + "-15")] + [round(m[c], 2) for c in cols[2:]])

    # ---- gas per bill: the long record (Opower to 2022, PG&E after) ------
    # Before 2023-12-26 there is no daily gas, only one total per bill (from
    # Home Assistant's Opower, opower.py). Treat every bill alike:
    #   therms/day = base + slope * (degree days below the balance point)/day
    # and compare whole winters on the same footing.
    ob = list(csv.DictReader(open(D / "opower_bills.csv"))) if (D / "opower_bills.csv").exists() else []
    first_pge = min((b["start"] for b in bills if b["service"] == "gas"), default="9999")
    gas_bills = [b for b in ob if b["service"] == "gas" and b["start"] < first_pge] + \
                [b for b in bills if b["service"] == "gas"]
    bill_rows = []
    for b in sorted(gas_bills, key=lambda b: b["start"]):
        d0, d1 = dt.date.fromisoformat(b["start"]), dt.date.fromisoformat(b["end"])
        days = [(d0 + dt.timedelta(n)).isoformat() for n in range((d1 - d0).days + 1)]
        if not all(d in tmean for d in days):
            continue
        p0, p1 = period(days[0]), period(days[-1])
        hdd = sum(max(0.0, balance - tmean[d]) for d in days)
        bill_rows.append({"start": b["start"], "end": b["end"], "days": len(days), "therms": float(b["usage"]),
                          "hddb": round(hdd, 1), "period": p0 if p0 == p1 else "mixed",
                          "source": "opower" if b in ob else "pge"})
    bill_fit = {}
    for p in ("insulated", "none", "new"):
        rs = [r for r in bill_rows if r["period"] == p]
        f = fit([r["hddb"] / r["days"] for r in rs], [r["therms"] / r["days"] for r in rs])
        if f:
            bill_fit[p] = f
    # one number per winter (bills starting Nov..Feb): heating therms per degree day,
    # after taking out the water heater/stove base from the insulated bill fit
    base_day = bill_fit["insulated"]["a"] if "insulated" in bill_fit else 0
    winters = defaultdict(lambda: {"therms": 0.0, "hddb": 0.0, "days": 0, "periods": set(), "sources": set()})
    for r in bill_rows:
        mo = int(r["start"][5:7])
        if mo in (11, 12, 1, 2):
            y = int(r["start"][:4]) - (1 if mo <= 2 else 0)
            w = winters[f"{y}-{str(y + 1)[2:]}"]
            w["therms"] += r["therms"]
            w["hddb"] += r["hddb"]
            w["days"] += r["days"]
            w["periods"].add(r["period"])
            w["sources"].add(r["source"])
    winter_rows = []
    for k in sorted(winters):
        w = winters[k]
        if w["days"] < 90:   # a winter needs all four bills
            continue
        heat = w["therms"] - base_day * w["days"]
        winter_rows.append({"winter": k, "therms": round(w["therms"]), "hddb": round(w["hddb"]),
                            "days": w["days"], "heat_per_dd": round(heat / w["hddb"], 3) if w["hddb"] else None,
                            "period": "/".join(sorted(w["periods"])), "source": "/".join(sorted(w["sources"]))})

    # price of gas over the last 12 bills (for "what it is worth")
    gb = [b for b in bills if b["service"] == "gas"][-12:]
    gas_price = sum(float(b["cost"]) for b in gb) / max(1, sum(float(b["usage"]) for b in gb))

    def annual_gas(f):
        return f["a"] * 365 + f["b"] * normal_hdd if f else None

    # ---- electric: monthly base kWh (no EV) vs CDD, per period -----------
    def excluded_cool(k):
        return any(z and s == "cool" and lo[:7] <= k <= hi[:7] for z, s, lo, hi in OUTAGES)
    ep = defaultdict(lambda: ([], [], []))
    for k in months:
        m = M[k]
        if m["days_sense"] < 28 or k == INSULATION_REMOVED[:7] or k == INSULATION_INSTALLED[:7]:
            continue
        p = period(k + "-15")
        if excluded_cool(k):
            continue
        xs, ys, ks = ep[p]
        days = m["days_sense"]
        xs.append(m["cdd"] / days)
        ys.append(m["base_kwh"] / days)
        ks.append(k)
    elec_fit = {p: fit(xs, ys) for p, (xs, ys, _) in ep.items()}
    # AC only: Sense AC devices kWh/day vs CDD/day in cooling months
    ap = defaultdict(lambda: ([], []))
    for k in months:
        m = M[k]
        if m["cdd"] < 20 or excluded_cool(k) or m["days_sense"] < 28:
            continue
        p = period(k + "-15")
        ap[p][0].append(m["cdd"] / m["days_sense"])
        ap[p][1].append(m["ac_kwh"] / m["days_sense"])
    ac_fit = {p: fit(xs, ys) for p, (xs, ys) in ap.items()}

    # ---- ecobee: furnace hours per balance-point degree day, per zone -----
    # Only the "none" period exists (ecobee keeps ~15 months), so this is the
    # yardstick the new insulation gets measured against next winter.
    zp = defaultdict(lambda: ([], []))
    for r in eco:
        if r["date"] in tmean and float(r["samples"] or 0) >= 250 and float(r["off_h"] or 0) < 1:
            zp[(r["thermostat"], period(r["date"]))][0].append(max(0.0, balance - tmean[r["date"]]))
            zp[(r["thermostat"], period(r["date"]))][1].append(float(r["heat_h"]))
    runtime_fit = {f"{z}|{p}": fit(xs, ys) for (z, p), (xs, ys) in zp.items()}

    # ---- forecast: next 12 months under each model ----------------------
    start = dt.date.fromisoformat(INSULATION_INSTALLED).replace(day=1)
    forecast = []
    for i in range(13):
        y, mo = start.year + (start.month - 1 + i) // 12, (start.month - 1 + i) % 12 + 1
        key = f"{y:04d}-{mo:02d}"
        nm = normal.get(key[5:])
        if not nm:
            continue
        row = {"month": key, "hdd_normal": round(nm["hdd"], 1)}
        for z in ("Downstairs", "Upstairs"):
            f = runtime_fit.get(f"{z}|none")
            row[f"{z.lower()}_heat_h_if_none"] = round(max(0, f["a"] * nm["days"] + f["b"] * nm["hdd"]), 1) if f else None
        for p in ("insulated", "none"):
            f = gas_fit.get(p)
            row[f"therms_if_{p}"] = round(f["a"] * nm["days"] + f["b"] * nm["hdd"], 1) if f else None
        forecast.append(row)

    ins, non = gas_fit.get("insulated"), gas_fit.get("none")
    findings = {
        "generated": today,
        "periods": PERIODS,
        "outages_excluded": OUTAGES,
        "balance_point_f": balance,
        "gas_fit": gas_fit,
        "runtime_fit": runtime_fit,
        "bill_fit": bill_fit,
        "winters": winter_rows,
        "profile": None,  # filled below once the daily table exists
        "gas_history_from": bill_rows[0]["start"] if bill_rows else None,
        "elec_fit": elec_fit,
        "ac_fit": ac_fit,
        "normal_year_hdd": round(normal_hdd),
        "gas_price_per_therm": round(gas_price, 3),
        "annual_therms_normal_weather": {p: round(annual_gas(f)) for p, f in gas_fit.items() if f},
        "annual_heating_therms_normal_weather": {p: round(f["b"] * normal_hdd) for p, f in gas_fit.items() if f},
        "heating_slope_change_pct": round(100 * (non["b"] / ins["b"] - 1), 1) if ins and non else None,
        # heating only: the water heater and stove don't care about the attic
        "annual_gas_dollars_at_stake": round((non["b"] - ins["b"]) * normal_hdd * gas_price) if ins and non else None,
        "forecast": forecast,
        "payback": payback(D / "project.json", gas_price, normal_hdd, gas_fit, bill_fit),
    }
    (D / "findings.json").write_text(json.dumps(findings, indent=2))

    # ---- analytics tables: one row per day, every source side by side ------
    eco_day = defaultdict(dict)
    for r in eco:
        z = r["thermostat"].lower()
        for k in ("heat_h", "cool_h", "fan_h", "off_h", "t_in_f", "heat_set_f"):
            eco_day[r["date"]][f"{z}_{k}"] = fnum(r[k])
    # Casita (heat pump, electric only; from 2026-12-28): hours switched on, room and setpoint
    casita = {}
    if (D / "casita_daily.csv").exists():
        casita = {r["date"]: r for r in csv.DictReader((D / "casita_daily.csv").open())}
    daily_cols = ["date", "period", "month", "weekday", "tmean_f", "tmax_f", "tmin_f", f"hdd{balance}", "cdd65",
                  "therms", "gas_cost", "house_kwh", "solar_kwh", "grid_import_kwh", "grid_export_kwh",
                  "night_import_kwh", "elec_cost",
                  "downstairs_heat_h", "upstairs_heat_h", "downstairs_cool_h", "upstairs_cool_h",
                  "downstairs_fan_h", "upstairs_fan_h", "downstairs_off_h", "upstairs_off_h",
                  "downstairs_t_in_f", "upstairs_t_in_f", "downstairs_heat_set_f", "upstairs_heat_set_f",
                  "upstairs_ac_outage", "casita_on_h", "casita_t_in_f", "casita_set_f"]
    daily = []
    for day in sorted(set(weather) | set(gas) | set(sense)):
        if day < "2022-01-01" or day > today:
            continue
        wd = weather.get(day, {})
        t = fnum(wd.get("tmean_f"))
        s, e, g = sense.get(day, {}), elec.get(day, {}), gas.get(day, {})
        row = {"date": day, "period": period(day), "month": day[:7],
               "weekday": dt.date.fromisoformat(day).strftime("%a"),
               "tmean_f": t, "tmax_f": fnum(wd.get("tmax_f")), "tmin_f": fnum(wd.get("tmin_f")),
               f"hdd{balance}": round(max(0.0, balance - t), 2) if t is not None else None,
               "cdd65": fnum(wd.get("cdd65")),
               "therms": fnum(g.get("therms")), "gas_cost": fnum(g.get("cost")),
               "house_kwh": fnum(s.get("consumption_kwh")), "solar_kwh": fnum(s.get("production_kwh")),
               "grid_import_kwh": fnum(e.get("import_kwh")), "grid_export_kwh": fnum(e.get("export_kwh")),
               "night_import_kwh": fnum(e.get("night_import_kwh")), "elec_cost": fnum(e.get("cost")),
               "upstairs_ac_outage": int(any(z == "Upstairs" and s_ == "cool" and lo <= day <= hi
                                             for z, s_, lo, hi in OUTAGES))}
        row.update({k: eco_day[day].get(k) for k in daily_cols if k.startswith(("downstairs_", "upstairs_")) and k != "upstairs_ac_outage"})
        cs = casita.get(day, {})
        row.update({"casita_on_h": fnum(cs.get("on_h")), "casita_t_in_f": fnum(cs.get("t_in_f")),
                    "casita_set_f": fnum(cs.get("set_f"))})
        daily.append(row)
    with open(D / "energy_daily.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=daily_cols)
        w.writeheader()
        w.writerows(daily)

    # ---- profile: how use responds to temperature, per period -------------
    def bands(key, width, lo=30, hi=90, min_n=5):
        out = []
        for b in range(lo, hi, width):
            row = {"band_f": f"{b}-{b + width}"}
            for p in ("insulated", "none", "new"):
                v = [r[key] for r in daily if r["period"] == p and r[key] is not None
                     and r["tmean_f"] is not None and b <= r["tmean_f"] < b + width]
                row[p] = round(st.mean(v), 2) if len(v) >= min_n else None
                row[f"n_{p}"] = len(v)
            if row["insulated"] is not None and row["none"] is not None:
                row["change_pct"] = round(100 * (row["none"] / row["insulated"] - 1), 1) if row["insulated"] else None
                out.append(row)
        return out
    profile = {"gas_by_temp": bands("therms", 4), "night_kwh_by_temp": bands("night_import_kwh", 5)}
    per_balance = {}
    for p in ("insulated", "none"):
        rows_p = [r for r in daily if r["period"] == p and r["therms"] is not None and r["tmean_f"] is not None]
        def sse_p(tb):
            f = fit([max(0.0, tb - r["tmean_f"]) for r in rows_p], [r["therms"] for r in rows_p])
            return (1 - f["r2"]) if f else 9
        per_balance[p] = min(range(50, 68), key=sse_p) if rows_p else None
    profile["balance_point_by_period"] = per_balance
    cold = {}
    for p in ("insulated", "none", "new"):
        v = [r["therms"] for r in daily if r["period"] == p and r["therms"] is not None
             and r["tmean_f"] is not None and r["tmean_f"] < 45]
        cold[p] = {"days": len(v), "therms_per_day": round(st.mean(v), 2) if v else None}
    profile["coldest_days_below_45f"] = cold

    # SQLite for analytics tools (pandas, DB Browser, Excel via ODBC)
    import sqlite3
    dbp = D / "energy.sqlite"
    if dbp.exists():
        dbp.unlink()
    db = sqlite3.connect(dbp)
    def table(name, rows, colnames):
        cols = ", ".join('"' + c + '"' for c in colnames)
        db.execute(f"CREATE TABLE {name} ({cols})")
        db.executemany(f"INSERT INTO {name} VALUES ({', '.join('?' * len(colnames))})",
                       [[r.get(c) for c in colnames] for r in rows])
    table("daily", daily, daily_cols)
    table("monthly", [{"month": k, "period": period(k + "-15"), **{c: round(M[k][c], 2) for c in cols[2:]}} for k in months], cols)
    table("gas_bills", bill_rows, ["start", "end", "days", "therms", "hddb", "period", "source"])
    table("winters", winter_rows, ["winter", "therms", "hddb", "days", "heat_per_dd", "period", "source"])
    table("gas_by_temp", profile["gas_by_temp"], list(profile["gas_by_temp"][0].keys()) if profile["gas_by_temp"] else ["band_f"])
    table("night_kwh_by_temp", profile["night_kwh_by_temp"], list(profile["night_kwh_by_temp"][0].keys()) if profile["night_kwh_by_temp"] else ["band_f"])
    db.execute("CREATE TABLE periods (name, first_day, last_day)")
    db.executemany("INSERT INTO periods VALUES (?,?,?)", PERIODS)
    db.commit()
    db.close()

    findings["profile"] = profile
    # What the bare attic cost over the months it was bare: extra furnace gas from each
    # model's heating slope, against the gas and electric money actually spent then.
    bare = [r for r in daily if r["period"] == "none"]
    hdd_bare = sum(r[f"hdd{balance}"] or 0 for r in bare if r["therms"] is not None)
    gas_spend = sum(r["gas_cost"] or 0 for r in bare)
    elec_spend = sum(r["elec_cost"] or 0 for r in bare)
    cost = {"first_day": bare[0]["date"] if bare else None, "last_day": bare[-1]["date"] if bare else None,
            "hdd": round(hdd_bare), "gas_dollars": round(gas_spend), "elec_dollars": round(elec_spend)}
    for name, m in (("low", gas_fit), ("high", bill_fit)):
        if m.get("insulated") and m.get("none") and gas_spend:
            th = (m["none"]["b"] - m["insulated"]["b"]) * hdd_bare
            cost[name] = {"therms": round(th), "dollars": round(th * gas_price),
                          "pct_of_gas": round(100 * th * gas_price / gas_spend, 1),
                          "pct_of_pge": round(100 * th * gas_price / (gas_spend + elec_spend), 1)}
    findings["bare_attic_cost"] = cost
    # Casita: how often it was on, and the house's electricity on those days vs the others
    cd = [r for r in daily if r["casita_on_h"] is not None]
    on = [r for r in cd if r["casita_on_h"] > 0]
    off = [r for r in cd if r["casita_on_h"] == 0]
    def mean_kwh(rows):
        v = [r["house_kwh"] for r in rows if r["house_kwh"] is not None]
        return round(sum(v) / len(v), 1) if v else None
    findings["casita"] = {"days": len(cd), "on_days": len(on), "on_hours": round(sum(r["casita_on_h"] for r in on), 1),
                          "first_day": cd[0]["date"] if cd else None,
                          "house_kwh_on_days": mean_kwh(on), "house_kwh_off_days": mean_kwh(off)}
    (D / "findings.json").write_text(json.dumps(findings, indent=2))

    # ---- report ----------------------------------------------------------
    chart_months = [k for k in months if k >= "2024-08"]
    payload = {
        "findings": findings,
        "monthly": [{"month": k, "period": period(k + "-15"),
                     **{c: round(M[k][c], 2) for c in cols[2:]}} for k in chart_months],
        "gas_points": {p: [[x, y, d] for x, y, d in zip(*pts[p])] for p in pts},
        "elec_points": {p: [[x, y, k] for x, y, k in zip(*ep[p])] for p in ep},
        "gas_bills": bill_rows,
    }
    html = (Path(__file__).resolve().parent / "report_template.html").read_text()
    # Values come from downloaded files: escape so nothing can close the <script>.
    blob = (json.dumps(payload).replace("<", "\\u003c").replace(">", "\\u003e")
            .replace("&", "\\u0026").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))
    (D / "report.html").write_text(html.replace("/*DATA*/null", blob))

    # ---- console summary -------------------------------------------------
    print(f"balance point {balance} F; normal year {normal_hdd:.0f} HDD{balance}; gas ${gas_price:.2f}/therm (last 12 bills)")
    for p, f in gas_fit.items():
        if f:
            print(f"gas  {p:9s} n={f['n']:4d}  {f['a']:.2f} + {f['b']:.3f}±{f['b_se']:.3f} therms/HDD{balance}  "
                  f"r2={f['r2']:.2f}  normal-year {annual_gas(f):.0f} therms")
    for p, f in bill_fit.items():
        print(f"bill {p:9s} n={f['n']:4d}  {f['a']:.2f} + {f['b']:.3f}±{f['b_se']:.3f} therms/HDD{balance} per day  r2={f['r2']:.2f}")
    for w in winter_rows:
        print(f"winter {w['winter']}  {w['therms']:5d} therms  {w['hddb']:5d} HDD{balance}  heating {w['heat_per_dd']} therms/dd  [{w['period']}, {w['source']}]")
    for p, f in elec_fit.items():
        if f:
            print(f"elec {p:9s} n={f['n']:4d}  {f['a']:.1f} + {f['b']:.2f} kWh/CDD (base, no EV, per day) r2={f['r2']:.2f}")
    for p, f in ac_fit.items():
        if f:
            print(f"AC   {p:9s} n={f['n']:4d}  {f['a']:.2f} + {f['b']:.2f} AC kWh per CDD r2={f['r2']:.2f}")
    for k, f in runtime_fit.items():
        if f:
            print(f"runtime {k:20s} n={f['n']:4d}  {f['a']:.2f} + {f['b']:.3f} furnace h per HDD{balance}  r2={f['r2']:.2f}")
    print(f"heating slope change {findings['heating_slope_change_pct']}%, "
          f"worth ${findings['annual_gas_dollars_at_stake']}/yr at today's gas price")


if __name__ == "__main__":
    main()
