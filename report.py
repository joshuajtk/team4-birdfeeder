#!/usr/bin/env python3
"""Quick check of data/station.db: visits, climate, sensor errors, bird vs no_bird."""

import sqlite3
import sys

DB_PATH = sys.argv[1] if len(sys.argv) > 1 else "data/station.db"
db = sqlite3.connect(DB_PATH)


def one(sql):
    return db.execute(sql).fetchone()


print(f"=== Report for {DB_PATH} ===\n")

# --- visits
total, avg_dur, avg_conf = one("SELECT COUNT(*), AVG(duration_s), AVG(confidence) FROM visits")
today = one("SELECT COUNT(*) FROM visits WHERE date(start_time) = date('now', 'localtime')")[0]
print("VISITS")
print(f"  total: {total}   today: {today}")
if total:
    print(f"  average duration: {avg_dur:.1f} s   average confidence: {avg_conf:.2f}")
    print("  last 5:")
    for row in db.execute("SELECT start_time, duration_s, confidence FROM visits "
                          "ORDER BY id DESC LIMIT 5"):
        print(f"    {row[0]}  {row[1]:5.1f} s  conf {row[2]:.2f}")
    print("  visits per hour of day (mealtimes):")
    for hour, n in db.execute("SELECT strftime('%H', start_time) h, COUNT(*) FROM visits "
                              "GROUP BY h ORDER BY h"):
        print(f"    {hour}:00  {'#' * n} {n}")

# --- motion gate results
print("\nMOTION CHECKS (classifier only runs after motion)")
for result, n in db.execute("SELECT result, COUNT(*) FROM motion_events GROUP BY result"):
    print(f"  {result:8s}: {n}")

# --- climate
print("\nCLIMATE (latest reading per sensor)")
for sensor, t, temp, hum, pres in db.execute(
        "SELECT sensor, time, temperature_c, humidity_pct, pressure_hpa FROM climate "
        "WHERE ok = 1 AND id IN (SELECT MAX(id) FROM climate WHERE ok = 1 GROUP BY sensor)"):
    extra = f"  {pres:.1f} hPa" if pres is not None else ""
    print(f"  {sensor}: {temp:.1f} °C  {hum:.1f} %{extra}   ({t})")
ok, failed = one("SELECT SUM(ok = 1), SUM(ok = 0) FROM climate")
print(f"  readings ok: {ok or 0}   failed: {failed or 0}")
for sensor, t, err in db.execute("SELECT sensor, time, error FROM climate WHERE ok = 0 "
                                 "ORDER BY id DESC LIMIT 3"):
    print(f"    failure {sensor} at {t}: {err}")

db.close()
