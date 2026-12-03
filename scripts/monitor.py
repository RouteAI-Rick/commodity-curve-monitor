"""
Commodity Curve Monitor - data updater

Fetches front-month and individual contract-month futures prices for energy and agri
commodities from Yahoo Finance (yfinance), stores them in SQLite (data/monitor.db),
computes curve metrics and writes the website data:

  site/data.json        full history for the charts
  site/snapshot.json    latest metrics per commodity (small; also read by the daily analyst task)
  site/commentary.json  automated EN/NL assessment (scripts/analyze.py)

Usage (from the project folder):
  pip install -r requirements.txt
  python scripts/monitor.py --once                 # one update (GitHub Actions, cron)
  python scripts/monitor.py --loop --serve 8000    # hourly updates + local site on http://localhost:8000

Curve metrics
  slope      log-linear slope over the first N contracts, annualised (%/yr). + = contango
  slope4     same over the first 4 contracts (comparable to the EIA history 1985-2024)
  spread12   ln(F[m+12] / F[m]) x 100: front vs the same calendar month one year later.
             Seasonal effects cancel out, so this is the seasonally neutral curve measure.
  z          slope4 vs the same calendar month in the previous 10 years
             (EIA history for WTI and Henry Hub, plus this database's own history as it grows)
Personal use: Yahoo data is indicative, partly delayed and not an official settlement.
"""
import argparse, datetime as dt, functools, http.server, json, logging, math, os, sqlite3, sys, threading, time

try:
    import pandas as pd
except ImportError:
    sys.exit("Install first: pip install -r requirements.txt")
yf = None  # yfinance is imported on first download, so --no-fetch works without it

TZ = "Europe/Amsterdam"
MONTH_CODES = "FGHJKMNQUVXZ"
ALL = list(range(1, 13))
SCRIPTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(SCRIPTS)
# root: (name EN, name NL, unit, group, yahoo suffix, contract months, front-month ticker)
COMMODITIES = {
    "CL": ("WTI crude oil", "WTI ruwe olie", "$/bbl", "energy", "NYM", ALL, "CL=F"),
    "BZ": ("Brent crude oil", "Brent ruwe olie", "$/bbl", "energy", "NYM", ALL, "BZ=F"),
    "NG": ("Henry Hub natural gas", "Aardgas Henry Hub", "$/MMBtu", "energy", "NYM", ALL, "NG=F"),
    "HO": ("Heating oil / diesel", "Heating oil / diesel", "$/gal", "energy", "NYM", ALL, "HO=F"),
    "RB": ("RBOB gasoline", "RBOB benzine", "$/gal", "energy", "NYM", ALL, "RB=F"),
    "ZW": ("Wheat (CBOT)", "Tarwe (CBOT)", "¢/bu", "agri", "CBT", [3, 5, 7, 9, 12], "ZW=F"),
    "ZC": ("Corn", "Maïs", "¢/bu", "agri", "CBT", [3, 5, 7, 9, 12], "ZC=F"),
    "ZS": ("Soybeans", "Sojabonen", "¢/bu", "agri", "CBT", [1, 3, 5, 7, 8, 9, 11], "ZS=F"),
    "ZL": ("Soybean oil", "Sojaolie", "¢/lb", "agri", "CBT", [1, 3, 5, 7, 8, 9, 10, 12], "ZL=F"),
    "ZM": ("Soybean meal", "Sojameel", "$/short ton", "agri", "CBT", [1, 3, 5, 7, 8, 9, 10, 12], "ZM=F"),
    "KC": ("Coffee arabica", "Koffie arabica", "¢/lb", "agri", "NYB", [3, 5, 7, 9, 12], "KC=F"),
    "CC": ("Cocoa", "Cacao", "$/t", "agri", "NYB", [3, 5, 7, 9, 12], "CC=F"),
    "SB": ("Sugar no. 11", "Suiker nr. 11", "¢/lb", "agri", "NYB", [3, 5, 7, 10], "SB=F"),
    "CT": ("Cotton", "Katoen", "¢/lb", "agri", "NYB", [3, 5, 7, 10, 12], "CT=F"),
}
FRONT_ONLY = {"TTF": ("Dutch TTF natural gas", "Aardgas TTF", "€/MWh", "energy", "TTF=F")}
MONTHS_AHEAD = 20
STALE_DAYS = 3          # a contract whose daily close has not changed for this many sessions is ignored
log = logging.getLogger("monitor")


# ---------- tickers ----------
def ticker_map():
    """ticker -> (root, expiry index y*12+m-1, or None for front-month). Rolls with the calendar."""
    today = dt.date.today()
    m = {}
    for root, v in COMMODITIES.items():
        suf, valid, front = v[4], v[5], v[6]
        m[front] = (root, None)
        for i in range(MONTHS_AHEAD):
            y, mo = today.year + (today.month - 1 + i) // 12, (today.month - 1 + i) % 12 + 1
            if mo in valid:
                m[f"{root}{MONTH_CODES[mo-1]}{y % 100:02d}.{suf}"] = (root, y * 12 + mo - 1)
    for root, v in FRONT_ONLY.items():
        m[v[4]] = (root, None)
    return m


def fetch(tickers, period, interval):
    global yf
    if yf is None:
        try:
            import yfinance as yf
        except ImportError:
            sys.exit("Install first: pip install -r requirements.txt")
    rows = []
    for i in range(0, len(tickers), 60):
        batch = tickers[i:i + 60]
        try:
            df = yf.download(batch, period=period, interval=interval, auto_adjust=False,
                             progress=False, group_by="column", threads=True)
        except Exception as e:
            log.warning("download failed (%s): %s", interval, e); continue
        if df is None or df.empty:
            continue
        c = df["Close"] if isinstance(df.columns, pd.MultiIndex) else df[["Close"]].set_axis(batch[:1], axis=1)
        idx = pd.to_datetime(c.index)
        if interval == "1d":
            c.index = idx.tz_localize(None) if idx.tz is not None else idx
            fmt = "%Y-%m-%d"
        else:
            c.index = (idx.tz_convert(TZ) if idx.tz is not None else idx.tz_localize("UTC").tz_convert(TZ)).tz_localize(None)
            fmt = "%Y-%m-%dT%H:00"
        for t in c.columns:
            s = c[t].dropna()
            rows += [(d.strftime(fmt), t, float(v)) for d, v in s.items() if v > 0]
    return rows


# ---------- storage ----------
def db(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path)
    for tbl in ("daily", "hourly"):
        con.execute(f"CREATE TABLE IF NOT EXISTS {tbl}(ts TEXT, ticker TEXT, root TEXT, expiry INT, price REAL, PRIMARY KEY(ts, ticker))")
    return con


def store(con, tbl, rows, tmap):
    con.executemany(f"INSERT OR REPLACE INTO {tbl} VALUES(?,?,?,?,?)",
                    [(ts, t, tmap[t][0], tmap[t][1], p) for ts, t, p in rows if t in tmap])
    con.commit()
    return len(rows)


def update(con):
    tmap = ticker_map()
    fronts = [t for t, (_, e) in tmap.items() if e is None]
    contracts = [t for t, (_, e) in tmap.items() if e is not None]
    first = con.execute("SELECT COUNT(*) FROM daily").fetchone()[0] == 0
    if first:
        log.info("first run: fetching history (takes a few minutes)")
        n = store(con, "daily", fetch(fronts, "max", "1d"), tmap)
        n += store(con, "daily", fetch(contracts, "1y", "1d"), tmap)
    else:
        n = store(con, "daily", fetch(fronts + contracts, "5d", "1d"), tmap)
    hrows = fetch(fronts + contracts, "5d" if first else "2d", "60m")
    h = store(con, "hourly", hrows, tmap)
    con.execute("DELETE FROM hourly WHERE ts < ?", ((dt.datetime.now() - dt.timedelta(days=90)).strftime("%Y-%m-%d"),))
    con.commit()
    log.info("stored %d daily and %d hourly prices; %d of %d tickers returned hourly data "
             "(far-dated or expired contracts often have no quote)", n, h, len({t for _, t, _ in hrows}), len(tmap))


# ---------- curve metrics ----------
def log_slope(prices, months):
    n = len(prices)
    if n < 2:
        return float("nan")
    y = [math.log(p) for p in prices]
    mt, my = sum(months) / n, sum(y) / n
    sxx = sum((t - mt) ** 2 for t in months)
    return sum((t - mt) * (v - my) for t, v in zip(months, y)) / sxx * 1200 if sxx else float("nan")


def stale_expiries(con, root):
    """Contracts whose daily close has been identical for STALE_DAYS sessions: no real trading, Yahoo repeats an old price."""
    df = pd.read_sql_query("SELECT ts, expiry, price FROM daily WHERE root=? AND expiry IS NOT NULL ORDER BY ts", con, params=(root,))
    out = set()
    if df.empty:
        return out
    last_day = df["ts"].max()
    for e, g in df.groupby("expiry"):
        tail = g.tail(STALE_DAYS)
        if len(tail) == STALE_DAYS and tail["ts"].iloc[-1] == last_day and tail["price"].nunique() == 1:
            out.add(int(e))
    return out


def metrics_from(row_pts, ncon):
    """row_pts: sorted [(expiry, price)] of valid contracts. Returns metric dict or None."""
    if len(row_pts) < 3:
        return None
    pts = row_pts[:ncon]
    m0 = pts[0][0]
    out = {"slope": log_slope([p for _, p in pts], [e - m0 for e, _ in pts]),
           "m1m2": (pts[1][1] / pts[0][1] - 1) * 100, "pts": pts}
    p4 = row_pts[:4]
    out["slope4"] = log_slope([p for _, p in p4], [e - p4[0][0] for e, _ in p4]) if len(p4) == 4 else float("nan")
    lookup = dict(row_pts)
    out["spread12"] = float("nan")
    for e, p in row_pts[:2]:
        if e + 12 in lookup:
            out["spread12"] = math.log(lookup[e + 12] / p) * 100
            out["spread12_pair"] = (e, e + 12)
            break
    return out


def curves(con, tbl, root, ncon, ffill, stale):
    df = pd.read_sql_query(f"SELECT ts, expiry, price FROM {tbl} WHERE root=? AND expiry IS NOT NULL", con, params=(root,))
    keys = ["d", "slope", "slope4", "spread12", "m1m2", "curve"]
    out = {k: [] for k in keys}
    if df.empty:
        return out
    piv = df.pivot_table(index="ts", columns="expiry", values="price", aggfunc="last").sort_index().ffill(limit=ffill)
    last_ts = piv.index[-1]
    for ts, row in piv.iterrows():
        cur = int(ts[:4]) * 12 + int(ts[5:7]) - 1
        excl = stale if ts[:10] >= last_ts[:10] else set()   # stale filter only applies to the latest session
        pts = sorted((int(e), float(p)) for e, p in row.items() if pd.notna(p) and int(e) > cur and int(e) not in excl)
        m = metrics_from(pts, ncon)
        if not m:
            continue
        out["d"].append(ts)
        for k in ("slope", "slope4", "spread12", "m1m2"):
            out[k].append(None if not math.isfinite(m[k]) else round(m[k], 3))
        out["curve"].append(";".join(f"{e//12}-{e%12+1:02d}:{p:g}" for e, p in m["pts"]))
    return out


def seasonal_baseline(root, daily_curve):
    """slope4 per (year, calendar month): EIA history (WTI, Henry Hub) + own daily history (monthly mean)."""
    base = {}
    eia_key = {"CL": "CL", "NG": "NG"}.get(root)
    path = os.path.join(ROOT, "data", "eia_curves.json")
    if eia_key and os.path.exists(path):
        e = json.load(open(path))[eia_key]
        for m, F in zip(e["m"], e["c"]):
            base[(int(m[:4]), int(m[5:7]))] = log_slope(F, [0, 1, 2, 3])
    own = {}
    for d, s in zip(daily_curve["d"], daily_curve["slope4"]):
        if s is not None:
            own.setdefault((int(d[:4]), int(d[5:7])), []).append(s)
    for k, v in own.items():
        base[k] = sum(v) / len(v)      # own data overrides EIA for overlapping months
    return base


def zscore(base, year, month, value):
    vals = [v for (y, m), v in base.items() if m == month and year - 10 <= y < year]
    if len(vals) < 5 or value is None:
        return None, None, len(vals)
    mu = sum(vals) / len(vals)
    sd = (sum((v - mu) ** 2 for v in vals) / (len(vals) - 1)) ** 0.5
    return (round((value - mu) / sd, 2) if sd else None), round(mu, 2), len(vals)


def series(con, tbl, ticker):
    rows = con.execute(f"SELECT ts, price FROM {tbl} WHERE ticker=? ORDER BY ts", (ticker,)).fetchall()
    return {"d": [r[0] for r in rows], "v": [round(r[1], 4) for r in rows]}


def last_change(s):
    if len(s["v"]) < 2:
        return None
    return round((s["v"][-1] / s["v"][-2] - 1) * 100, 3)


def value_at(curve, key, ts_back):
    """value of curve[key] at the last point on or before ts_back (string compare)."""
    for d, v in zip(reversed(curve["d"]), reversed(curve[key])):
        if d[:10] <= ts_back:
            return v
    return None


def build(con, root_dir, band, ncon):
    site = os.path.join(root_dir, "site")
    meta, daily, hourly, cd, ch, snap = {}, {}, {}, {}, {}, {}
    today = dt.date.today()
    for root, v in COMMODITIES.items():
        meta[root] = {"name": {"en": v[0], "nl": v[1]}, "unit": v[2], "group": v[3], "curve": True}
        daily[root], hourly[root] = series(con, "daily", v[6]), series(con, "hourly", v[6])
        stale = stale_expiries(con, root)
        cd[root] = curves(con, "daily", root, ncon, 3, stale)
        ch[root] = curves(con, "hourly", root, ncon, 24, stale)
        src = ch[root] if ch[root]["d"] else cd[root]
        s = {"name": meta[root]["name"], "unit": v[2], "group": v[3],
             "price": daily[root]["v"][-1] if daily[root]["v"] else None,
             "price_date": daily[root]["d"][-1] if daily[root]["d"] else None,
             "day_change_pct": last_change(daily[root]),
             "stale_contracts": [f"{e//12}-{e%12+1:02d}" for e in sorted(stale)]}
        if src["d"]:
            i = len(src["d"]) - 1
            ts = src["d"][i]
            s.update({"curve_time": ts, "slope": src["slope"][i], "slope4": src["slope4"][i],
                      "spread12": src["spread12"][i], "m1m2": src["m1m2"][i],
                      "curve": [[c.split(":")[0], float(c.split(":")[1])] for c in src["curve"][i].split(";")]})
            for lbl, days in (("slope_1w_ago", 7), ("slope_1m_ago", 30)):
                s[lbl] = value_at(cd[root], "slope", (dt.date.fromisoformat(ts[:10]) - dt.timedelta(days=days)).isoformat())
            base = seasonal_baseline(root, cd[root])
            z, mu, n = zscore(base, today.year, today.month, s["slope4"])
            s.update({"z_season": z, "season_mean_slope4": mu, "season_obs": n})
        snap[root] = s
    for root, v in FRONT_ONLY.items():
        meta[root] = {"name": {"en": v[0], "nl": v[1]}, "unit": v[2], "group": v[3], "curve": False}
        daily[root], hourly[root] = series(con, "daily", v[4]), series(con, "hourly", v[4])
        snap[root] = {"name": meta[root]["name"], "unit": v[2], "group": v[3],
                      "price": daily[root]["v"][-1] if daily[root]["v"] else None,
                      "price_date": daily[root]["d"][-1] if daily[root]["d"] else None,
                      "day_change_pct": last_change(daily[root])}
    gen = dt.datetime.now().strftime("%Y-%m-%dT%H:%M")
    data = {"generated": gen, "source": "Yahoo Finance via yfinance", "band": band, "meta": meta,
            "daily": daily, "hourly": hourly, "curves": {"daily": cd, "hourly": ch}}
    snapshot = {"generated": gen, "band": band, "commodities": snap}
    os.makedirs(site, exist_ok=True)
    write_json(os.path.join(site, "data.json"), data)
    write_json(os.path.join(site, "snapshot.json"), snapshot, indent=1)
    sys.path.insert(0, SCRIPTS)
    import analyze
    write_json(os.path.join(site, "commentary.json"), analyze.assess(snapshot), indent=1)
    log.info("site updated: %s", site)


def write_json(path, obj, indent=None):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=indent, separators=None if indent else (",", ":"), allow_nan=False)
    os.replace(tmp, path)   # atomic: the site never reads a half-written file


def run_once(a):
    con = db(os.path.join(a.dir, "data", "monitor.db"))
    try:
        if not a.no_fetch:
            update(con)
        build(con, a.dir, a.band, a.contracts)
    finally:
        con.close()


def serve(site, port):
    os.makedirs(site, exist_ok=True)
    h = functools.partial(http.server.SimpleHTTPRequestHandler, directory=site)
    h.log_message = lambda *x: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), h)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("website: http://localhost:%d", port)


def main():
    ap = argparse.ArgumentParser(description="Commodity Curve Monitor - data updater")
    ap.add_argument("--once", action="store_true", help="one update, then stop")
    ap.add_argument("--loop", action="store_true", help="update every hour until stopped (Ctrl+C)")
    ap.add_argument("--serve", type=int, metavar="PORT", help="serve the site locally, e.g. 8000")
    ap.add_argument("--no-fetch", action="store_true", help="rebuild the site from the database without downloading")
    ap.add_argument("--band", type=float, default=3.0, help="flat band in %%/yr (default 3)")
    ap.add_argument("--contracts", type=int, default=6, help="contracts in the curve (default 6)")
    ap.add_argument("--dir", default=ROOT, help="project folder (default: parent of scripts/)")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M")
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    if a.serve:
        serve(os.path.join(a.dir, "site"), a.serve)
    if a.loop:
        while True:
            try:
                run_once(a)
            except Exception as e:
                log.exception("update failed, retrying in an hour: %s", e)
            now = dt.datetime.now()
            nxt = (now + dt.timedelta(hours=1)).replace(minute=5, second=0, microsecond=0)
            log.info("next update at %s", nxt.strftime("%H:%M"))
            time.sleep(max(60, (nxt - now).total_seconds()))
    else:
        run_once(a)
        if a.serve:
            log.info("Ctrl+C to stop"); threading.Event().wait()


if __name__ == "__main__":
    main()
