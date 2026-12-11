#!/usr/bin/env python3
"""
Web dashboard for the bird station - bird sightings first, climate on the side.
Uses only the Python standard library (nothing to install).

Run on the Pi (can run at the same time as station.py, in a second terminal):
    python3 web.py
Then open in the laptop browser:
    http://<PI-IP>:8000        e.g. http://10.0.4.211:8000

The page loads once and then updates itself every 5 s (no full page reload).
"""

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DB_PATH = "data/station.db"
IMAGE_DIR = "data/images"
NO_BIRD_DIR = "data/no_bird"
PORT = 8000


def query(sql, args=()):
    if not os.path.exists(DB_PATH):
        return []
    db = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
    try:
        return db.execute(sql, args).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        db.close()


def one(sql, default):
    rows = query(sql)
    return rows[0] if rows else default


def url(path):
    return "/" + path.replace(os.sep, "/") if path else None


# ================================================================ Raspberry Pi system stats
# All read from /proc and /sys (Linux), so nothing extra to install.
# A background thread samples every 5 s and keeps the last 5 minutes for the small charts.

HISTORY = deque(maxlen=60)          # (time, cpu %, cpu °C)
_prev_cpu = None


def read_file(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def cpu_percent():
    """CPU usage since the previous call, from /proc/stat (all cores together)."""
    global _prev_cpu
    text = read_file("/proc/stat")
    if not text:
        return None
    values = [int(v) for v in text.splitlines()[0].split()[1:]]
    idle, total = values[3] + values[4], sum(values)        # idle + iowait
    if _prev_cpu is None:
        _prev_cpu = (idle, total)
        return None
    d_idle, d_total = idle - _prev_cpu[0], total - _prev_cpu[1]
    _prev_cpu = (idle, total)
    return round(100 * (1 - d_idle / d_total), 1) if d_total else 0.0


def cpu_temperature():
    text = read_file("/sys/class/thermal/thermal_zone0/temp")
    return round(int(text) / 1000, 1) if text else None


def memory():
    text = read_file("/proc/meminfo")
    if not text:
        return None
    m = {line.split(":")[0]: int(line.split()[1]) * 1024 for line in text.splitlines()}
    total, avail = m["MemTotal"], m.get("MemAvailable", m["MemFree"])
    return {"total": total, "used": total - avail, "available": avail, "free": m["MemFree"],
            "swap_total": m.get("SwapTotal", 0),
            "swap_used": m.get("SwapTotal", 0) - m.get("SwapFree", 0)}


def throttled():
    """Raspberry Pi firmware flags: under-voltage / overheating. None if not a Pi."""
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True,
                             text=True, timeout=2).stdout
        flags = int(out.strip().split("=")[1], 16)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None
    return {"undervoltage_now": bool(flags & 0x1), "throttled_now": bool(flags & 0x4),
            "undervoltage_seen": bool(flags & 0x10000), "throttled_seen": bool(flags & 0x40000)}


def station_process():
    """Is station.py running? Its memory (RSS) and how long it has been running."""
    for pid in filter(str.isdigit, os.listdir("/proc") if os.path.isdir("/proc") else []):
        parts = (read_file(f"/proc/{pid}/cmdline") or "").split("\0")
        cmd = " ".join(parts)
        is_python = "python" in os.path.basename(parts[0])
        if is_python and any(a.endswith("station.py") for a in parts) and "--capture" not in cmd:
            status = read_file(f"/proc/{pid}/status") or ""
            rss = next((int(l.split()[1]) * 1024 for l in status.splitlines()
                        if l.startswith("VmRSS")), None)
            uses_model = "--model" in cmd
            return {"running": True, "pid": int(pid), "memory": rss, "real_model": uses_model}
    return {"running": False}


def folder_size(path):
    total, count = 0, 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
                count += 1
            except OSError:
                pass
    return total, count


def own_memory():
    status = read_file("/proc/self/status") or ""
    return next((int(l.split()[1]) * 1024 for l in status.splitlines()
                 if l.startswith("VmRSS")), None)


def sampler():
    while True:
        HISTORY.append((time.time(), cpu_percent(), cpu_temperature()))
        time.sleep(5)


def system_stats():
    disk = shutil.disk_usage("/")
    uptime = read_file("/proc/uptime")
    model = (read_file("/proc/device-tree/model") or "").strip("\0 \n") or None
    photos_size, photos = folder_size(IMAGE_DIR)
    try:
        load = os.getloadavg()
    except OSError:
        load = None
    try:  # the address the Pi uses on the network (no data is actually sent)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.255.255.255", 1))
            ip = sock.getsockname()[0]
    except OSError:
        ip = None
    last = HISTORY[-1] if HISTORY else (None, None, None)
    return {
        "model": model,
        "hostname": socket.gethostname(),
        "ip": ip,
        "cores": os.cpu_count(),
        "cpu": last[1],
        "temperature": last[2],
        "history": [{"cpu": c, "temp": t} for _, c, t in HISTORY],
        "load": load,
        "memory": memory(),
        "disk": {"total": disk.total, "used": disk.used, "free": disk.free},
        "uptime": float(uptime.split()[0]) if uptime else None,
        "throttled": throttled(),
        "station": station_process(),
        "dashboard_memory": own_memory(),
        "photos": photos,
        "photos_size": photos_size,
        "db_size": os.path.getsize(DB_PATH) if os.path.exists(DB_PATH) else 0,
    }


def collect():
    """Everything the page needs, as one JSON-friendly dict."""
    visits = [
        {"start": s, "end": e, "duration": d, "confidence": c, "image": url(i)}
        for s, e, d, c, i in query(
            "SELECT start_time, end_time, duration_s, confidence, image_path "
            "FROM visits ORDER BY id DESC LIMIT 24")
    ]
    total, avg_dur = one("SELECT COUNT(*), AVG(duration_s) FROM visits", (0, None))
    today = one("SELECT COUNT(*) FROM visits "
                "WHERE date(start_time) = date('now', 'localtime')", (0,))[0]
    per_hour = dict(query("SELECT CAST(strftime('%H', start_time) AS INTEGER), COUNT(*) "
                          "FROM visits GROUP BY 1"))
    checks = dict(query("SELECT result, COUNT(*) FROM motion_events GROUP BY result"))
    recent_checks = [{"time": t, "result": r, "confidence": c} for t, r, c in query(
        "SELECT time, result, confidence FROM motion_events ORDER BY id DESC LIMIT 8")]

    # A visit is only written to the DB when it ENDS. If the newest motion check was
    # "bird" and it is newer than the last finished visit, a bird is there right now.
    last_bird_check = one("SELECT time, confidence FROM motion_events WHERE result = 'bird' "
                          "ORDER BY id DESC LIMIT 1", (None, None))
    last_check = one("SELECT result FROM motion_events ORDER BY id DESC LIMIT 1", (None,))[0]
    last_end = visits[0]["end"] if visits else None
    present = bool(last_bird_check[0] and last_check == "bird"
                   and (last_end is None or last_bird_check[0] > last_end))

    newest_photo = None
    if os.path.isdir(IMAGE_DIR):
        files = sorted(f for f in os.listdir(IMAGE_DIR) if f.endswith(".jpg"))
        newest_photo = url(os.path.join(IMAGE_DIR, files[-1])) if files else None

    climate = [
        {"sensor": s, "time": t, "temperature": te, "humidity": h, "pressure": p}
        for s, t, te, h, p in query(
            "SELECT sensor, time, temperature_c, humidity_pct, pressure_hpa FROM climate "
            "WHERE ok = 1 AND id IN (SELECT MAX(id) FROM climate WHERE ok = 1 GROUP BY sensor)")
    ]
    history = [{"time": t, "temperature": v} for t, v in reversed(query(
        "SELECT time, temperature_c FROM climate WHERE ok = 1 ORDER BY id DESC LIMIT 60"))]
    failed = one("SELECT COUNT(*) FROM climate WHERE ok = 0", (0,))[0]

    return {
        "present": present,
        "present_since": last_bird_check[0] if present else None,
        "present_confidence": last_bird_check[1] if present else None,
        "newest_photo": newest_photo,
        "visits": visits,
        "stats": {"total": total, "today": today, "avg_duration": avg_dur,
                  "last_seen": visits[0]["start"] if visits else last_bird_check[0]},
        "per_hour": [per_hour.get(h, 0) for h in range(24)],
        "checks": {"bird": checks.get("bird", 0), "no_bird": checks.get("no_bird", 0)},
        "recent_checks": recent_checks,
        "climate": climate,
        "history": history,
        "sensor_failures": failed,
        "system": system_stats(),
    }


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bird station</title>
<style>
  :root {
    --bg: #f6f5f1; --card: #ffffff; --ink: #1c1d1a; --muted: #8a8b84; --line: #ebe9e2;
    --accent: #2f7d5b; --accent-soft: #e4f1ea; --warn: #c4572e;
    --radius: 18px; --shadow: 0 1px 2px rgba(0,0,0,.04), 0 8px 24px rgba(0,0,0,.04);
  }
  @media (prefers-color-scheme: dark) {
    :root { --bg: #121311; --card: #1b1c1a; --ink: #ecebe6; --muted: #8d8e87; --line: #2a2b28;
            --accent: #5fbf91; --accent-soft: #1f3329; --shadow: none; }
  }
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  body { margin: 0; background: var(--bg); color: var(--ink);
         font: 15px/1.5 ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif;
         -webkit-font-smoothing: antialiased; }
  .wrap { max-width: 1440px; margin: 0 auto; padding: 32px 24px 64px; }
  .layout { display: grid; grid-template-columns: minmax(0, 1fr) 300px; gap: 24px; align-items: start; }
  aside { position: sticky; top: 24px; }
  aside .card { padding: 22px; }
  .sys-head { display: flex; justify-content: space-between; align-items: baseline; }
  .sys-head b { font-size: 15px; font-weight: 600; }
  .sys-model { font-size: 12px; color: var(--muted); margin: 2px 0 6px; }
  .metric { padding: 14px 0; border-top: 1px solid var(--line); }
  .metric:first-of-type { border-top: 0; }
  .metric-top { display: flex; justify-content: space-between; align-items: baseline; }
  .metric-name { font-size: 13px; color: var(--muted); }
  .metric-val { font-size: 20px; font-weight: 600; letter-spacing: -.01em; font-variant-numeric: tabular-nums; }
  .metric-val small { font-size: 12px; font-weight: 400; color: var(--muted); margin-left: 2px; }
  .metric-sub { font-size: 12px; color: var(--muted); margin-top: 4px; font-variant-numeric: tabular-nums; }
  .bar { height: 6px; border-radius: 99px; background: var(--line); margin-top: 8px; overflow: hidden; }
  .bar i { display: block; height: 100%; width: 0; border-radius: 99px; background: var(--accent);
           transition: width .8s ease, background .3s; }
  .bar i.warn { background: #d99a2b; } .bar i.bad { background: var(--warn); }
  svg.mini { width: 100%; height: 30px; display: block; margin-top: 8px; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
  .chip { font-size: 12px; padding: 3px 9px; border-radius: 999px; background: var(--accent-soft);
          color: var(--accent); }
  .chip.off { background: var(--line); color: var(--muted); }
  .chip.bad { background: rgba(196,87,46,.12); color: var(--warn); }

  header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 28px; }
  .brand { font-size: 15px; font-weight: 600; letter-spacing: .01em; }
  .brand span { color: var(--muted); font-weight: 400; margin-left: 6px; }
  .live { display: flex; align-items: center; gap: 8px; font-size: 13px; color: var(--muted); }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); }
  .dot.on { background: var(--accent); box-shadow: 0 0 0 0 var(--accent); animation: pulse 2s infinite; }
  @keyframes pulse { 0% { box-shadow: 0 0 0 0 rgba(47,125,91,.45); }
                     70% { box-shadow: 0 0 0 10px rgba(47,125,91,0); }
                     100% { box-shadow: 0 0 0 0 rgba(47,125,91,0); } }

  .hero { display: grid; grid-template-columns: 1.5fr 1fr; gap: 20px; margin-bottom: 20px; }
  .card { background: var(--card); border-radius: var(--radius); box-shadow: var(--shadow);
          border: 1px solid var(--line); }
  .photo { position: relative; overflow: hidden; aspect-ratio: 4 / 3; }
  .photo img { width: 100%; height: 100%; object-fit: cover; display: block;
               transition: opacity .6s ease; }
  .photo .empty { position: absolute; inset: 0; display: grid; place-items: center;
                  color: var(--muted); font-size: 14px; }
  .badge { position: absolute; left: 16px; bottom: 16px; padding: 7px 12px; border-radius: 999px;
           background: rgba(20,20,18,.62); color: #fff; font-size: 13px;
           backdrop-filter: blur(8px); -webkit-backdrop-filter: blur(8px); }

  .status { padding: 28px; display: flex; flex-direction: column; justify-content: space-between; }
  .label { font-size: 12px; text-transform: uppercase; letter-spacing: .08em; color: var(--muted); }
  .state { font-size: 34px; font-weight: 600; letter-spacing: -.02em; margin: 6px 0 2px; }
  .state.bird { color: var(--accent); }
  .sub { color: var(--muted); font-size: 14px; }
  .stats { display: grid; grid-template-columns: 1fr 1fr; gap: 18px 12px; margin-top: 28px; }
  .stat b { display: block; font-size: 26px; font-weight: 600; letter-spacing: -.02em; }
  .stat span { font-size: 13px; color: var(--muted); }

  h2 { font-size: 13px; font-weight: 600; text-transform: uppercase; letter-spacing: .08em;
       color: var(--muted); margin: 36px 4px 14px; }

  .gallery { display: grid; grid-template-columns: repeat(auto-fill, minmax(190px, 1fr)); gap: 14px; }
  .shot { margin: 0; overflow: hidden; cursor: zoom-in; animation: fade .5s ease both; }
  .shot img { width: 100%; aspect-ratio: 4 / 3; object-fit: cover; display: block;
              transition: transform .4s ease; }
  .shot:hover img { transform: scale(1.04); }
  .shot .meta { display: flex; justify-content: space-between; gap: 8px; padding: 10px 12px; white-space: nowrap;
                font-size: 13px; color: var(--muted); }
  .shot .meta b { color: var(--ink); font-weight: 500; }
  @keyframes fade { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: none; } }

  .row { display: grid; grid-template-columns: 1.3fr 1fr 1fr; gap: 20px; align-items: start; }
  .pad { padding: 22px 24px; }
  .hours { display: flex; align-items: flex-end; gap: 3px; height: 110px; margin-top: 14px; }
  .hours div { flex: 1; background: var(--accent-soft); border-radius: 4px 4px 2px 2px;
               min-height: 3px; transition: height .6s ease, background .3s; position: relative; }
  .hours div.has { background: var(--accent); }
  .hours div:hover::after { content: attr(data-tip); position: absolute; bottom: 100%; left: 50%;
               transform: translate(-50%, -6px); white-space: nowrap; font-size: 12px;
               background: var(--ink); color: var(--bg); padding: 3px 7px; border-radius: 6px; }
  .axis { display: flex; justify-content: space-between; font-size: 11px; color: var(--muted);
          margin-top: 6px; }

  .climate .big { font-size: 34px; font-weight: 600; letter-spacing: -.02em; margin-top: 8px; }
  .climate .line { display: flex; gap: 16px; color: var(--muted); font-size: 14px; margin-top: 2px; }
  svg.spark { width: 100%; height: 48px; margin-top: 14px; display: block; }

  .checks { list-style: none; padding: 0; margin: 12px 0 0; }
  .checks li { display: flex; justify-content: space-between; align-items: center;
               padding: 8px 0; border-top: 1px solid var(--line); font-size: 14px; }
  .checks li:first-child { border-top: 0; }
  .pill { font-size: 12px; padding: 2px 9px; border-radius: 999px; background: var(--line);
          color: var(--muted); }
  .pill.bird { background: var(--accent-soft); color: var(--accent); }
  .muted { color: var(--muted); }

  .lightbox { position: fixed; inset: 0; background: rgba(10,10,9,.86); display: none;
              place-items: center; z-index: 10; cursor: zoom-out; }
  .lightbox.open { display: grid; animation: fade .25s ease; }
  .lightbox img { max-width: 92vw; max-height: 82vh; border-radius: 12px; }
  .lightbox p { color: #ddd; text-align: center; font-size: 14px; }

  @media (max-width: 1180px) { .row { grid-template-columns: 1fr 1fr; } .row > :first-child { grid-column: 1 / -1; } }
  @media (max-width: 1000px) { .layout { grid-template-columns: 1fr; } aside { position: static; } }
  @media (max-width: 760px) { .hero, .row { grid-template-columns: 1fr; } }
</style></head>
<body><div class="wrap">

<header>
  <div class="brand">Bird station<span>team 4</span></div>
  <div class="live"><span class="dot" id="dot"></span><span id="updated">connecting…</span></div>
</header>

<div class="layout"><main>
<section class="hero">
  <div class="card photo">
    <img id="hero-img" alt="" style="opacity:0">
    <div class="empty" id="hero-empty">No bird photographed yet</div>
    <div class="badge" id="hero-badge" hidden></div>
  </div>
  <div class="card status">
    <div>
      <div class="label">At the feeder</div>
      <div class="state" id="state">—</div>
      <div class="sub" id="state-sub"></div>
    </div>
    <div class="stats">
      <div class="stat"><b id="s-today">0</b><span>visits today</span></div>
      <div class="stat"><b id="s-total">0</b><span>visits in total</span></div>
      <div class="stat"><b id="s-avg">—</b><span>average stay</span></div>
      <div class="stat"><b id="s-last">—</b><span>last bird</span></div>
    </div>
  </div>
</section>

<h2>Recent visitors</h2>
<div class="gallery" id="gallery"></div>
<p class="muted" id="gallery-empty" style="margin:4px">Birds will appear here after their first visit.</p>

<h2>Patterns</h2>
<section class="row">
  <div class="card pad">
    <div class="label">Mealtimes · visits per hour</div>
    <div class="hours" id="hours"></div>
    <div class="axis"><span>0</span><span>6</span><span>12</span><span>18</span><span>23</span></div>
  </div>
  <div class="card pad climate">
    <div class="label">Climate</div>
    <div class="big" id="temp">—</div>
    <div class="line"><span id="hum"></span><span id="pres"></span></div>
    <svg class="spark" id="spark" viewBox="0 0 200 48" preserveAspectRatio="none"></svg>
    <div class="sub" id="climate-sub"></div>
  </div>
  <div class="card pad">
    <div class="label">Camera checks · <span id="ratio"></span></div>
    <ul class="checks" id="checks"></ul>
  </div>
</section>
</main>

<aside><div class="card">
  <div class="sys-head"><b>Raspberry Pi</b><span class="sub" id="sys-up"></span></div>
  <div class="sys-model" id="sys-model"></div>

  <div class="metric">
    <div class="metric-top"><span class="metric-name">CPU load</span>
      <span class="metric-val" id="sys-cpu">—</span></div>
    <svg class="mini" id="cpu-spark" viewBox="0 0 200 30" preserveAspectRatio="none"></svg>
    <div class="metric-sub" id="sys-load"></div>
  </div>

  <div class="metric">
    <div class="metric-top"><span class="metric-name">CPU temperature</span>
      <span class="metric-val" id="sys-temp">—</span></div>
    <svg class="mini" id="temp-spark" viewBox="0 0 200 30" preserveAspectRatio="none"></svg>
    <div class="metric-sub" id="sys-temp-sub">throttles at 80–85 °C</div>
  </div>

  <div class="metric">
    <div class="metric-top"><span class="metric-name">Memory (RAM)</span>
      <span class="metric-val" id="sys-ram">—</span></div>
    <div class="bar"><i id="ram-bar"></i></div>
    <div class="metric-sub" id="sys-ram-sub"></div>
  </div>

  <div class="metric">
    <div class="metric-top"><span class="metric-name">Storage (SD card)</span>
      <span class="metric-val" id="sys-disk">—</span></div>
    <div class="bar"><i id="disk-bar"></i></div>
    <div class="metric-sub" id="sys-disk-sub"></div>
  </div>

  <div class="metric">
    <div class="metric-top"><span class="metric-name">Station program</span>
      <span class="metric-val" id="sys-proc">—</span></div>
    <div class="metric-sub" id="sys-proc-sub"></div>
  </div>

  <div class="metric">
    <div class="metric-top"><span class="metric-name">Station data</span>
      <span class="metric-val" id="sys-data">—</span></div>
    <div class="metric-sub" id="sys-data-sub"></div>
  </div>

  <div class="metric">
    <div class="metric-name">Power &amp; health</div>
    <div class="chips" id="sys-health"></div>
  </div>
</div></aside>
</div>

</div>
<div class="lightbox" id="lightbox"><div><img id="lb-img" alt=""><p id="lb-text"></p></div></div>

<script>
const $ = id => document.getElementById(id);
const parse = s => s ? new Date(s) : null;
function ago(s) {
  const d = parse(s); if (!d) return "—";
  const sec = Math.max(0, (Date.now() - d) / 1000);
  if (sec < 60) return "just now";
  if (sec < 3600) return Math.floor(sec / 60) + " min ago";
  if (sec < 86400) return Math.floor(sec / 3600) + " h ago";
  return d.toLocaleDateString();
}
const clock = s => s ? s.slice(11, 16) : "";
const dur = s => s == null ? "—" : s < 60 ? Math.round(s) + " s" : (s / 60).toFixed(1) + " min";

let shown = "";           // which gallery is on screen, to avoid re-rendering
let heroSrc = null;

function setHero(src, text) {
  const img = $("hero-img");
  $("hero-empty").hidden = !!src;
  if (src && src !== heroSrc) {
    const pre = new Image();
    pre.onload = () => { img.style.opacity = 0;
      setTimeout(() => { img.src = src; img.style.opacity = 1; }, 250); };
    pre.src = src; heroSrc = src;
  }
  $("hero-badge").hidden = !text; $("hero-badge").textContent = text || "";
}

function render(d) {
  // status
  const st = $("state");
  if (d.present) {
    st.textContent = "Bird visiting"; st.className = "state bird";
    $("state-sub").textContent = "since " + clock(d.present_since) +
      " · " + Math.round(d.present_confidence * 100) + "% sure";
  } else {
    st.textContent = "Quiet"; st.className = "state";
    $("state-sub").textContent = d.stats.last_seen ? "last bird " + ago(d.stats.last_seen) : "no birds yet";
  }
  $("s-today").textContent = d.stats.today;
  $("s-total").textContent = d.stats.total;
  $("s-avg").textContent = dur(d.stats.avg_duration);
  $("s-last").textContent = d.stats.last_seen ? clock(d.stats.last_seen) : "—";

  // hero photo: newest bird photo
  const latest = d.visits.find(v => v.image);
  const src = d.newest_photo || (latest && latest.image);
  setHero(src, d.present ? "Live · bird at the feeder"
                         : latest ? "Last visitor · " + ago(latest.start) : null);

  // gallery (only re-render if it changed, so it doesn't flicker)
  const key = d.visits.map(v => v.start).join();
  if (key !== shown) {
    shown = key;
    $("gallery").innerHTML = d.visits.filter(v => v.image).map(v => `
      <figure class="card shot" data-src="${v.image}"
              data-text="${v.start.replace('T', ' ')} · stayed ${dur(v.duration)} · ${Math.round(v.confidence*100)}% sure">
        <img src="${v.image}" loading="lazy" alt="bird visit">
        <figcaption class="meta"><b>${clock(v.start)}</b><span>${dur(v.duration)} · ${Math.round(v.confidence*100)}%</span></figcaption>
      </figure>`).join("");
    $("gallery-empty").hidden = d.visits.some(v => v.image);
  }

  // mealtimes
  const max = Math.max(1, ...d.per_hour);
  $("hours").innerHTML = d.per_hour.map((n, h) =>
    `<div class="${n ? "has" : ""}" style="height:${Math.max(3, n / max * 100)}%"
          data-tip="${String(h).padStart(2, "0")}:00 · ${n} visit${n === 1 ? "" : "s"}"></div>`).join("");

  // climate
  const c = d.climate[0];
  if (c) {
    $("temp").textContent = c.temperature.toFixed(1) + " °C";
    $("hum").textContent = c.humidity.toFixed(0) + " % humidity";
    $("pres").textContent = c.pressure != null ? c.pressure.toFixed(0) + " hPa" : "";
    $("climate-sub").textContent = "updated " + ago(c.time) +
      (d.sensor_failures ? " · " + d.sensor_failures + " failed readings" : "");
  }
  const t = d.history.map(h => h.temperature);
  if (t.length > 1) {
    const lo = Math.min(...t) - .3, hi = Math.max(...t) + .3;
    const pts = t.map((v, i) => `${(i / (t.length - 1) * 200).toFixed(1)},${(46 - (v - lo) / (hi - lo) * 44).toFixed(1)}`);
    $("spark").innerHTML = `<polyline points="${pts.join(" ")}" fill="none" stroke="var(--accent)"
      stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>`;
  }

  // camera checks
  const total = d.checks.bird + d.checks.no_bird;
  $("ratio").textContent = total ? `${d.checks.bird} bird / ${d.checks.no_bird} no bird` : "none yet";
  $("checks").innerHTML = d.recent_checks.map(r => `
    <li><span>${clock(r.time)}</span>
        <span class="muted">${Math.round(r.confidence * 100)}%</span>
        <span class="pill ${r.result === "bird" ? "bird" : ""}">${r.result === "bird" ? "bird" : "no bird"}</span></li>`
  ).join("") || '<li class="muted">Waiting for motion…</li>';
}

const fmtBytes = b => b == null ? "—" : b >= 1e9 ? (b / 1e9).toFixed(1) + " GB"
  : b >= 1e6 ? (b / 1e6).toFixed(0) + " MB" : (b / 1e3).toFixed(0) + " KB";
const level = (v, warn, bad) => v >= bad ? "bad" : v >= warn ? "warn" : "";
function uptime(s) {
  if (s == null) return "";
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  return "up " + (d ? d + "d " : "") + (d || h ? h + "h " : "") + m + "m";
}
function mini(id, values, lo, hi) {
  const v = values.filter(x => x != null);
  if (v.length < 2) { $(id).innerHTML = ""; return; }
  lo = Math.min(lo, ...v); hi = Math.max(hi, ...v);
  const pts = v.map((x, i) => `${(i / (v.length - 1) * 200).toFixed(1)},${(29 - (x - lo) / (hi - lo || 1) * 27).toFixed(1)}`);
  $(id).innerHTML = `<polyline points="${pts.join(" ")}" fill="none" stroke="var(--accent)" stroke-width="1.5"
    stroke-linejoin="round" vector-effect="non-scaling-stroke"/>`;
}
function renderSystem(s) {
  if (!s) return;
  $("sys-model").textContent = [s.model, s.hostname, s.ip].filter(Boolean).join(" · ");
  $("sys-up").textContent = uptime(s.uptime);

  $("sys-cpu").innerHTML = s.cpu == null ? "—" : `${s.cpu.toFixed(0)}<small>%</small>`;
  mini("cpu-spark", s.history.map(h => h.cpu), 0, 100);
  $("sys-load").textContent = (s.cores ? s.cores + " cores" : "") +
    (s.load ? " · load " + s.load.map(x => x.toFixed(2)).join(" / ") : "");

  $("sys-temp").innerHTML = s.temperature == null ? "—" : `${s.temperature.toFixed(1)}<small>°C</small>`;
  $("sys-temp").style.color = s.temperature >= 80 ? "var(--warn)" : "";
  mini("temp-spark", s.history.map(h => h.temp), 40, 60);

  const m = s.memory;
  if (m) {
    const pct = m.used / m.total * 100;
    $("sys-ram").innerHTML = `${pct.toFixed(0)}<small>%</small>`;
    $("ram-bar").style.width = pct + "%"; $("ram-bar").className = level(pct, 75, 90);
    $("sys-ram-sub").textContent = `${fmtBytes(m.used)} used · ${fmtBytes(m.available)} free of ${fmtBytes(m.total)}` +
      (m.swap_total ? ` · swap ${fmtBytes(m.swap_used)}` : "");
  }
  const d = s.disk, dp = d.used / d.total * 100;
  $("sys-disk").innerHTML = `${dp.toFixed(0)}<small>%</small>`;
  $("disk-bar").style.width = dp + "%"; $("disk-bar").className = level(dp, 80, 92);
  $("sys-disk-sub").textContent = `${fmtBytes(d.free)} free of ${fmtBytes(d.total)}`;

  const p = s.station;
  $("sys-proc").textContent = p.running ? "Running" : "Stopped";
  $("sys-proc").style.color = p.running ? "var(--accent)" : "var(--muted)";
  $("sys-proc-sub").textContent = p.running
    ? `${p.real_model ? "Edge Impulse model" : "simulated model"} · ${fmtBytes(p.memory)} RAM · dashboard ${fmtBytes(s.dashboard_memory)}`
    : "start with: python3 station.py --model modelfile.eim";

  $("sys-data").textContent = fmtBytes(s.photos_size + s.db_size);
  $("sys-data-sub").textContent = `${s.photos} photos (${fmtBytes(s.photos_size)}) · database ${fmtBytes(s.db_size)}`;

  const t = s.throttled, chips = [];
  if (t == null) chips.push('<span class="chip off">power status not available</span>');
  else {
    chips.push(t.undervoltage_now ? '<span class="chip bad">under-voltage now</span>' : '<span class="chip">power OK</span>');
    chips.push(t.throttled_now ? '<span class="chip bad">CPU throttled</span>' : '<span class="chip">full speed</span>');
    if (t.undervoltage_seen && !t.undervoltage_now) chips.push('<span class="chip off">under-voltage since boot</span>');
  }
  if (s.temperature != null) chips.push(s.temperature < 70 ? '<span class="chip">temperature OK</span>' : '<span class="chip bad">running hot</span>');
  $("sys-health").innerHTML = chips.join("");
}

async function refresh() {
  try {
    const r = await fetch("/api/data", { cache: "no-store" });
    const data = await r.json();
    render(data); renderSystem(data.system);
    $("dot").className = "dot on";
    $("updated").textContent = "live · " + new Date().toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"});
  } catch (e) {
    $("dot").className = "dot";
    $("updated").textContent = "station offline";
  }
}

$("gallery").addEventListener("click", e => {
  const f = e.target.closest(".shot"); if (!f) return;
  $("lb-img").src = f.dataset.src; $("lb-text").textContent = f.dataset.text;
  $("lightbox").classList.add("open");
});
$("lightbox").addEventListener("click", () => $("lightbox").classList.remove("open"));
document.addEventListener("keydown", e => { if (e.key === "Escape") $("lightbox").classList.remove("open"); });

refresh();
setInterval(refresh, 5000);
</script>
</body></html>
"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8", PAGE.encode("utf-8"))
        elif path == "/api/data":
            body = json.dumps(collect()).encode("utf-8")
            self._send(200, "application/json", body)
        elif path.startswith("/data/") and path.endswith(".jpg"):
            # only serve photos from our image folders, nothing else
            rel = os.path.normpath(path.lstrip("/"))
            allowed = (os.path.normpath(IMAGE_DIR), os.path.normpath(NO_BIRD_DIR))
            if os.path.dirname(rel) in allowed and os.path.isfile(rel):
                with open(rel, "rb") as f:
                    self._send(200, "image/jpeg", f.read(), cache=True)
            else:
                self._send(404, "text/plain", b"not found")
        else:
            self._send(404, "text/plain", b"not found")

    def _send(self, code, ctype, body, cache=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=86400" if cache else "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep the terminal quiet
        pass


if __name__ == "__main__":
    print(f"Dashboard running: open http://<PI-IP>:{PORT} in your browser (Ctrl+C to stop)")
    threading.Thread(target=sampler, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
