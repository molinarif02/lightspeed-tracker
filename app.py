#!/usr/bin/env python3
# Lightspeed Tracker - minimal hourly internet speed tracker
# Copyright (C) 2026 Federico Molinari
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Lightspeed Tracker: minimal hourly Ookla speedtest tracker. Stdlib only.

Storage policy:
  - samples: per-run results of the burst in progress (temporary, deleted after each hour)
  - results: one result per hour (best of the burst), kept for 25h (feeds the 24h chart)
  - daily:   per-day rollups (count, sum, min, max), kept for 30 days
             (feeds the 7-day and 30-day stats; avg is exact via sum/count)

30-day stats = rolling 7-day buckets back from today (last bucket partial),
               avg of weekly avgs, min of weekly mins, max of weekly maxes.
"""
import itertools
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

TZ = ZoneInfo(os.environ.get("DISPLAY_TZ", "UTC"))
DB = os.environ.get("DB_PATH", "/data/lightspeed.db")
PORT = int(os.environ.get("PORT", "8080"))
RUN_MINUTE = int(os.environ.get("RUN_MINUTE", "0"))
# One or more Ookla server IDs, comma- or space-separated; empty = Ookla picks automatically.
SERVERS = [x for x in re.split(r"[,\s]+", os.environ.get("SPEEDTEST_SERVER_ID", "")) if x]
MAX_ATTEMPTS = 3      # per run: servers tried in rotation before the run counts as failed
TEST_TIMEOUT = 120    # seconds per attempt
METRICS = ("down", "up", "ping")
KEEP_DAYS = 30        # daily rollups: today + 29 previous days (exactly what the stats use)
KEEP_RAW_HOURS = 25   # raw results: enough for the 24h chart
PRE_TESTS = max(0, int(os.environ.get("PRE_TESTS", "3")))  # extra runs before each scheduled one
BURST_INTERVAL = max(10, int(os.environ.get("BURST_INTERVAL", "60")))  # seconds between runs in a burst

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("lightspeed")
lock = threading.Lock()


def conn():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    cols = ", ".join(f"{m}_sum REAL, {m}_min REAL, {m}_max REAL" for m in METRICS)
    with closing(conn()) as c, c:
        c.execute("CREATE TABLE IF NOT EXISTS results "
                  "(ts INTEGER PRIMARY KEY, down REAL, up REAL, ping REAL)")
        c.execute(f"CREATE TABLE IF NOT EXISTS daily (day TEXT PRIMARY KEY, n INTEGER, {cols})")
        # Temporary per-run samples of the burst in progress; emptied once the result is saved.
        c.execute("CREATE TABLE IF NOT EXISTS samples "
                  "(target INTEGER, ts INTEGER, down REAL, up REAL, ping REAL)")


def run_speedtest(server_id=None):
    cmd = ["speedtest", "--accept-license", "--accept-gdpr", "-f", "json"]
    if server_id:
        cmd += ["-s", server_id]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=TEST_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"timed out after {TEST_TIMEOUT}s")
    lines = [l for l in p.stdout.splitlines() if l.lstrip().startswith("{")]
    if p.returncode != 0 or not lines:
        raise RuntimeError((p.stderr or p.stdout).strip() or f"exit {p.returncode}")
    r = json.loads(lines[-1])
    srv = r.get("server") or {}
    return {
        "down": r["download"]["bandwidth"] * 8 / 1e6,  # bytes/s -> Mbps
        "up": r["upload"]["bandwidth"] * 8 / 1e6,
        "ping": r["ping"]["latency"],
        "server": f"{srv.get('id', server_id or '?')} {srv.get('name', '')} {srv.get('location', '')}".strip(),
    }


_rr = itertools.count()   # round-robin position, shared by all runs


def test_once():
    """One run. With several servers, each attempt takes the next server in rotation, so a
    failing server is skipped and the next run starts from a different one."""
    if not SERVERS:
        return run_speedtest()
    attempts = min(len(SERVERS), MAX_ATTEMPTS)
    for i in range(1, attempts + 1):
        sid = SERVERS[next(_rr) % len(SERVERS)]
        try:
            return run_speedtest(sid)
        except Exception as e:
            log.warning("server %s failed (attempt %d/%d): %s", sid, i, attempts, e)
    raise RuntimeError(f"no server answered ({attempts} tried)")


def record(ts, res):
    day = datetime.fromtimestamp(ts, TZ).date().isoformat()
    upd = ", ".join(
        f"{m}_sum={m}_sum+excluded.{m}_sum, "
        f"{m}_min=MIN({m}_min, excluded.{m}_min), "
        f"{m}_max=MAX({m}_max, excluded.{m}_max)" for m in METRICS)
    vals = [v for m in METRICS for v in (res[m],) * 3]
    with lock, closing(conn()) as c, c:
        c.execute("INSERT OR REPLACE INTO results VALUES (?,?,?,?)",
                  (ts, res["down"], res["up"], res["ping"]))
        c.execute(f"INSERT INTO daily VALUES (?,1,?,?,?,?,?,?,?,?,?) "
                  f"ON CONFLICT(day) DO UPDATE SET n=n+1, {upd}", [day, *vals])


def prune():
    """Drop everything outside the retention windows, then reclaim space."""
    oldest_day = (datetime.now(TZ).date() - timedelta(days=KEEP_DAYS - 1)).isoformat()
    with lock, closing(conn()) as c:
        with c:
            r = c.execute("DELETE FROM results WHERE ts < ?", (int(time.time()) - KEEP_RAW_HOURS * 3600,)).rowcount
            d = c.execute("DELETE FROM daily WHERE day < ?", (oldest_day,)).rowcount
        if d:  # at most once a day: a day rolled out of the window
            c.execute("VACUUM")
    if r or d:
        log.info("pruned %d raw result(s), %d day(s) older than %s", r, d, oldest_day)


def run_burst(target):
    """Run PRE_TESTS + 1 tests, one per BURST_INTERVAL, ending at `target` (unix time).

    Every successful run is stored in `samples`. The saved result takes the best of each
    metric independently (highest download, highest upload, lowest ping), stamped at
    `target`; then this burst's samples are deleted. Slots already in the past are run
    immediately, and a run that overruns its slot just delays the next one.
    """
    slots = [target - i * BURST_INTERVAL for i in range(PRE_TESTS, -1, -1)]
    try:
        for n, slot in enumerate(slots, 1):
            wait = slot - time.time()
            if wait > 0:
                time.sleep(wait)
            try:
                res = test_once()
            except Exception as e:
                log.error("run %d/%d failed: %s", n, len(slots), e)
                continue
            with lock, closing(conn()) as c, c:
                c.execute("INSERT INTO samples VALUES (?,?,?,?,?)",
                          (target, int(time.time()), res["down"], res["up"], res["ping"]))
            log.info("run %d/%d: down %.1f Mbps, up %.1f Mbps, ping %.1f ms via %s",
                     n, len(slots), res["down"], res["up"], res["ping"], res["server"])

        with closing(conn()) as c:
            row = c.execute("SELECT COUNT(*) n, MAX(down) down, MAX(up) up, MIN(ping) ping "
                            "FROM samples WHERE target = ?", (target,)).fetchone()
        if not row["n"]:
            log.error("all %d runs failed, nothing recorded", len(slots))
            return
        best = {m: row[m] for m in METRICS}
        record(target, best)
        log.info("result (best of %d): down %.1f Mbps, up %.1f Mbps, ping %.1f ms",
                 row["n"], best["down"], best["up"], best["ping"])
    finally:
        with lock, closing(conn()) as c, c:
            c.execute("DELETE FROM samples WHERE target = ?", (target,))
        prune()


def next_target(after):
    """Next scheduled test time (UTC, minute RUN_MINUTE) strictly after `after`."""
    t = after.replace(minute=RUN_MINUTE, second=0, microsecond=0)
    return t if t > after else t + timedelta(hours=1)


def scheduler():
    with lock, closing(conn()) as c, c:   # leftovers from a burst interrupted by a restart
        c.execute("DELETE FROM samples")
    prune()
    lead = timedelta(seconds=PRE_TESTS * BURST_INTERVAL)
    with closing(conn()) as c:
        last = c.execute("SELECT MAX(ts) FROM results").fetchone()[0] or 0
    now = datetime.now(timezone.utc)
    # First result soon after startup, unless the next scheduled burst is about to start anyway.
    if time.time() - last > 55 * 60 and next_target(now) - lead - now > lead + timedelta(minutes=5):
        start = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        run_burst(int((start + lead).timestamp()))
    while True:
        # Schedule in UTC: no DST surprises. If the burst should already have started
        # (container started a minute before the hour), its missed slots run right away.
        target = next_target(datetime.now(timezone.utc))
        time.sleep(max(0, (target - lead - datetime.now(timezone.utc)).total_seconds()))
        run_burst(int(target.timestamp()))


# ---------- read side ----------

def _agg(rows):
    n = sum(r["n"] for r in rows)
    if not n:
        return None
    return {m: {"avg": sum(r[f"{m}_sum"] for r in rows) / n,
                "min": min(r[f"{m}_min"] for r in rows),
                "max": max(r[f"{m}_max"] for r in rows)} for m in METRICS}


def stats():
    today = datetime.now(TZ).date()
    with closing(conn()) as c:
        rows = {r["day"]: r for r in c.execute("SELECT * FROM daily")}

    def days(a, b):  # days-ago range, inclusive
        keys = ((today - timedelta(days=i)).isoformat() for i in range(a, b + 1))
        return [rows[k] for k in keys if k in rows]

    week = _agg(days(0, 6))
    weeks = [w for w in (_agg(days(s, min(s + 6, 29))) for s in range(0, 30, 7)) if w]
    month = None
    if weeks:
        month = {m: {"avg": sum(w[m]["avg"] for w in weeks) / len(weeks),
                     "min": min(w[m]["min"] for w in weeks),
                     "max": max(w[m]["max"] for w in weeks)} for m in METRICS}
    return {"last7": week, "last30": month, "weeks_in_30": len(weeks)}


def history():
    since = int(time.time()) - 24 * 3600
    with closing(conn()) as c:
        rows = c.execute("SELECT * FROM results WHERE ts > ? ORDER BY ts", (since,)).fetchall()
    out = []
    for r in rows:
        dt = datetime.fromtimestamp(r["ts"], TZ)
        out.append({"label": dt.strftime("%H:%M"), "full": dt.strftime("%a %d/%m %H:%M"),
                    "down": round(r["down"], 1), "up": round(r["up"], 1), "ping": round(r["ping"], 1)})
    return out


def daily_last7():
    """Per-day avg/min/max for today and the 6 previous days, oldest first."""
    today = datetime.now(TZ).date()
    with closing(conn()) as c:
        rows = {r["day"]: r for r in c.execute("SELECT * FROM daily")}
    out = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        r = rows.get(d.isoformat())
        out.append({"day": d.isoformat(),
                    "label": "Today" if i == 0 else d.strftime("%a %d"),
                    "n": r["n"] if r else 0,
                    **(_agg([r]) if r else {m: None for m in METRICS})})
    return out


def payload():
    return {"tz": str(TZ), "history": history(), "days": daily_last7(), **stats()}


PAGE_FILE = os.environ.get("PAGE_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html"))
with open(PAGE_FILE, encoding="utf-8") as f:
    PAGE = f.read()

# Icons are loaded into memory once; only these names are ever served (no path traversal).
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
STATIC = {}
for name, ctype in (("favicon.svg", "image/svg+xml"), ("favicon.ico", "image/x-icon"),
                    ("apple-touch-icon.png", "image/png")):
    try:
        with open(os.path.join(STATIC_DIR, name), "rb") as f:
            STATIC["/" + name] = (f.read(), ctype)
    except OSError:
        pass


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype, cache="no-store"):
        b = body if isinstance(body, bytes) else body.encode()
        head = self.command == "HEAD"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if not head:
            self.wfile.write(b)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            data = json.dumps(payload()).replace("</", "<\\/")
            self._send(200, PAGE.replace("__DATA__", data), "text/html; charset=utf-8")
        elif path == "/api":
            self._send(200, json.dumps(payload(), indent=2), "application/json")
        elif path == "/healthz":
            self._send(200, "ok", "text/plain")
        elif path in STATIC:
            body, ctype = STATIC[path]
            self._send(200, body, ctype, cache="public, max-age=604800")
        else:
            self._send(404, "not found", "text/plain")

    do_HEAD = do_GET

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    init_db()
    bad = [x for x in SERVERS if not x.isdigit()]
    if bad:
        log.warning("SPEEDTEST_SERVER_ID: ignoring non-numeric value(s) %s", ", ".join(bad))
        SERVERS[:] = [x for x in SERVERS if x.isdigit()]
    log.info("servers: %s", (", ".join(SERVERS) + " (round-robin)") if SERVERS else "automatic")
    if PRE_TESTS * BURST_INTERVAL >= 3600:
        raise SystemExit(f"PRE_TESTS ({PRE_TESTS}) x BURST_INTERVAL ({BURST_INTERVAL}s) must be under an hour")
    log.info("burst: %d run(s), %ds apart", PRE_TESTS + 1, BURST_INTERVAL)
    threading.Thread(target=scheduler, daemon=True).start()
    log.info("listening on :%d, tz %s, tests hourly at minute %02d", PORT, TZ, RUN_MINUTE)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
