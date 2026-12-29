"""Unit tests for the attic-insulation energy tools (engine/energy).
Run: python -m unittest -v. Synthetic files in a temp ENERGY_DATA; no network."""
import csv
import importlib
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ENERGY = os.path.join(os.path.dirname(HERE), "energy")


class EnergyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["ENERGY_DATA"] = self.tmp.name
        sys.path.insert(0, ENERGY)
        import common
        importlib.reload(common)
        self.common = common
        for name in ("pge", "ecobee", "analyze", "casita"):
            if name in sys.modules:
                importlib.reload(sys.modules[name])

    def tearDown(self):
        sys.path.remove(ENERGY)
        os.environ.pop("ENERGY_DATA", None)
        self.tmp.cleanup()

    def write(self, rel, text):
        p = os.path.join(self.tmp.name, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(text)

    def read(self, rel):
        with open(os.path.join(self.tmp.name, rel), newline="") as fh:
            return list(csv.DictReader(fh))

    def test_data_dir_ignores_itself(self):
        self.common.data_dir()
        with open(os.path.join(self.tmp.name, ".gitignore")) as fh:
            self.assertIn("*", fh.read())

    def test_pge_parses_both_electric_formats_and_commas(self):
        pre = "\ufeff\nName,Test\nAddress,\"1 Main\"\n\n"
        self.write("pge/raw/a/pge_natural_gas_usage_interval_data_1.csv", pre +
                   "TYPE,DATE,START TIME,END TIME,USAGE (therms),COST,NOTES\n"
                   "Natural gas usage,2025-01-01,00:00,23:59,6.19,$17.81\n")
        self.write("pge/raw/a/pge_electric_usage_interval_data_old.csv", pre +
                   "TYPE,DATE,START TIME,END TIME,USAGE (kWh),COST,NOTES\n"
                   "Electric usage,2024-01-01,00:00,00:14,1.50,$0.40\n"
                   "Electric usage,2024-01-01,00:15,00:29,-0.50,$0.00\n")
        self.write("pge/raw/a/pge_electric_usage_interval_data_new.csv", pre +
                   "TYPE,DATE,START TIME,END TIME,IMPORT (kWh),EXPORT (kWh),COST,NOTES\n"
                   "Electric usage,2025-01-01,00:00,00:14,2.00,0.25,$0.50\n"
                   "Electric usage,2025-01-01,00:00,00:14,2.00,0.25,$0.50\n")  # duplicate row
        self.write("pge/raw/a/pge_natural_gas_billing_billing_data_1.csv", pre +
                   "TYPE,START DATE,END DATE,USAGE (therms),COST,NOTES\n"
                   "Natural gas billing,2025-01-01,2025-01-31,\"1,192.05\",\"$3,100.00\"\n")
        import pge
        pge.main()
        gas = self.read("pge_gas_daily.csv")
        self.assertEqual(gas[0]["therms"], "6.19")
        elec = {r["date"]: r for r in self.read("pge_elec_daily.csv")}
        self.assertEqual(float(elec["2024-01-01"]["import_kwh"]), 1.5)
        self.assertEqual(float(elec["2024-01-01"]["export_kwh"]), 0.5)
        self.assertEqual(float(elec["2025-01-01"]["import_kwh"]), 2.0)  # duplicate counted once
        bill = self.read("pge_bills.csv")[0]
        self.assertEqual(float(bill["usage"]), 1192.05)
        self.assertEqual(float(bill["cost"]), 3100.0)

    def test_ecobee_daily_runtime_and_unmet(self):
        head = ("#,Thermostat,identifier,1\n#,Thermostat,name,Upstairs\n#,Start,date,2026-01-01\n"
                "#,End,date,2026-01-01\n\nDate,Time,System Setting,System Mode,Calendar Event,Program Mode,"
                "Cool Set Temp (F),Heat Set Temp (F),Current Temp (F),Current Humidity (%RH),"
                "Requested Compressor Capacity (%),Requested Aux Capacity (%),Outdoor Temp (F),"
                "Wind Speed (km/h),Cool Stage 1 (sec),Heat Stage 1 (sec),Fan (sec)\n")
        rows = []
        for i in range(288):  # one day of 5-minute rows, 4 F under setpoint, furnace off
            h, m = divmod(i * 5, 60)
            rows.append(f"2026-01-01,{h:02d}:{m:02d}:00,heat,heatOff,,Home,76,68,64,40,0,0,40,0,0,0,0")
        self.write("ecobee/raw/report-1-2026-01-01-to-2026-01-01.csv", head + "\n".join(rows) + "\n")
        import ecobee
        ecobee.main()
        d = self.read("ecobee_daily.csv")[0]
        self.assertEqual(d["thermostat"], "Upstairs")
        self.assertAlmostEqual(float(d["cold_unmet_h"]), 24.0, places=1)
        self.assertEqual(d["heat_broken"], "1")

    def test_fit_recovers_line(self):
        import analyze
        f = analyze.fit([0, 1, 2, 3, 4], [1, 3, 5, 7, 9])
        self.assertAlmostEqual(f["a"], 1.0)
        self.assertAlmostEqual(f["b"], 2.0)
        self.assertAlmostEqual(f["r2"], 1.0)

    def test_opower_bills_from_single_values(self):
        import opower
        days = [("2023-11-28", 124.0), ("2023-11-29", 0), ("2023-12-27", 155.0), ("2024-01-26", 4.1)]
        self.assertEqual(opower.bills_from(days),
                         [("2023-11-28", "2023-12-26", 124.0), ("2023-12-27", "2024-01-25", 155.0)])

    def test_periods(self):
        import analyze
        self.assertEqual(analyze.period("2025-08-19"), "insulated")
        self.assertEqual(analyze.period("2025-08-20"), "none")
        self.assertEqual(analyze.period("2026-12-26"), "none")
        self.assertEqual(analyze.period("2026-12-27"), "new")

    def test_casita_daily_and_merge(self):
        import datetime as dt
        import casita
        def ms(local):  # a local (Pacific) hour as epoch milliseconds
            return int(dt.datetime.fromisoformat(local).replace(tzinfo=casita.TZ).timestamp() * 1000)
        hours = {"on": [(ms("2026-12-29T09:00"), 1.0), (ms("2026-12-29T10:00"), 0.5), (ms("2026-12-29T23:00"), 0.0),
                        (ms("2026-12-30T00:00"), 0.0)],
                 "t_in": [(ms("2026-12-29T09:00"), 60.0), (ms("2026-12-29T10:00"), 64.0)],
                 "set": [(ms("2026-12-29T09:00"), 70.0), (ms("2026-12-29T10:00"), None)]}
        rows = casita.daily(hours)
        self.assertEqual([r["date"] for r in rows], ["2026-12-29", "2026-12-30"])  # 23:00 stays on the 29th
        self.assertEqual(rows[0], {"date": "2026-12-29", "on_h": 1.5, "t_in_f": 62.0, "set_f": 70.0})
        self.assertEqual(rows[1]["on_h"], 0.0)
        self.assertIsNone(rows[1]["t_in_f"])
        merged = casita.merge([{"date": "2026-12-28", "on_h": "2"}, {"date": "2026-12-29", "on_h": "9"}], rows)
        self.assertEqual([r["date"] for r in merged], ["2026-12-28", "2026-12-29", "2026-12-30"])
        self.assertEqual(merged[1]["on_h"], 1.5)  # the new pull wins for a day both have

    def test_payback(self):
        import json
        from pathlib import Path
        import analyze
        f = Path(self.tmp.name) / "project.json"
        self.assertIsNone(analyze.payback(f, 3.0, 1000, {}, {}))
        f.write_text(json.dumps({"cost": 1000, "gas_price_rise_per_year": 0.0}))
        fits = {"insulated": {"b": 0.3}, "none": {"b": 0.4}}  # 0.1 therm/dd x 1000 dd x $3 = $300/yr
        out = analyze.payback(f, 3.0, 1000, fits, fits)
        self.assertEqual(out["low"]["dollars_per_year"], 300)
        self.assertEqual(out["low"]["simple_years"], 3.3)
        self.assertEqual(out["low"]["years_with_price_rise"], 4)


if __name__ == "__main__":
    unittest.main()
