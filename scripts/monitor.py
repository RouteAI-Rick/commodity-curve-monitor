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

Which contracts are in the curve
  A contract stays in the curve until its last trading day (energy) or until the day before
  first notice (agri), when hedgers have rolled out of it. The rules per market are in
  ROLL_RULES (weekends and fixed-date holidays are skipped; moving holidays such as Thanksgiving are not
  modelled, so a date can be a day off).
  The front contract is the first contract still in the curve; the headline price and the
  day change are taken from that contract, not from Yahoo's continuous "=F" series, which jumps
  at every roll.

Curve metrics
  slope      log-linear slope over the first N contracts, annualised (%/yr). + = contango
  slope4     same over the first 4 contracts (comparable to the EIA history 1985-2024)
  spread12   ln(F[m+12] / F[m]) x 100: front vs the same calendar month one year later.
             Seasonal effects cancel out, so this is the seasonally neutral curve measure.
  carry      the curve measure a hedged inventory holder actually rolls through (%/yr):
             - grains, oilseeds, cotton: slope over the old-crop contracts only (before the new crop)
             - RBOB: slope over contracts of the same grade as the front (winter or summer grade)
             - Henry Hub, heating oil: 12-month spread (winter premium cancels out)
             - other markets: slope4
  roll1      the next roll, M1 -> M2, annualised (%/yr); only counted when M1 and M2 are in the
             same season window
  *_1w_ago / *_1m_ago  the same measures one week / month ago, computed on the SAME contracts
             as today, so that a roll does not show up as a change
  z          slope4 vs the same calendar month in the previous 10 years
             (EIA history for WTI and Henry Hub, plus this database's own history as it grows)
  margin     5-day move of the front contract (roll-adjusted) in standard deviations of its own
             daily volatility over the past year; a rise means variation margin on short hedges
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
HIST_VERSION = 2        # bump to re-download the full front-month history once (v2: keep negative prices)

# Last day a contract counts in the curve, relative to its delivery month (approximate exchange rules):
#   ("bd_before_day", day, n, month_offset): n business days before calendar day `day` of the month
#        `month_offset` months before delivery (if that day is not a business day, start from the business day before it)
#   ("last_bd", month_offset, n): n business days before the last business day of the month `month_offset` before delivery
#   ("bd_before_first_bd", n): n business days before the first business day of the delivery month
# Energy: last trading day. Agri: the business day before first notice day (hedgers roll before notice).
ROLL_RULES = {
    "CL": ("bd_before_day", 25, 3, 1),   # 3 business days before the 25th of the month before delivery
    "BZ": ("last_bd", 2, 0),             # last business day of the second month before delivery
    "NG": ("bd_before_first_bd", 3),     # 3 business days before the first day of the delivery month
    "HO": ("last_bd", 1, 0),             # last business day of the month before delivery
    "RB": ("last_bd", 1, 0),
    "ZW": ("last_bd", 1, 1),             # first notice = last business day of the prior month; roll the day before
    "ZC": ("last_bd", 1, 1), "ZS": ("last_bd", 1, 1), "ZL": ("last_bd", 1, 1), "ZM": ("last_bd", 1, 1),
    "KC": ("bd_before_first_bd", 8),     # first notice 7 business days before the first business day; roll the day before
    "CC": ("bd_before_first_bd", 11),    # first notice 10 business days before the first business day
    "CT": ("bd_before_first_bd", 6),     # first notice 5 business days before the first business day
    "SB": ("last_bd", 1, 0),             # expires on the last business day of the prior month
}
# Season windows for the carry measure.
#   ("crop", m): new crop starts with the contract for calendar month m; carry uses the contracts before it
#   ("grade", summer_months): RBOB summer grade (Apr-Sep) vs winter grade
#   ("spread12",): strongly seasonal markets, carry = 12-month spread
SEASON = {
    "ZW": ("crop", 7), "ZC": ("crop", 9), "ZS": ("crop", 8), "ZL": ("crop", 10), "ZM": ("crop", 10), "CT": ("crop", 10),
    "RB": ("grade", set(range(4, 10))),
    "NG": ("spread12",), "HO": ("spread12",),
}
log = logging.getLogger("monitor")


# ---------- calendar ----------
FIXED_HOLIDAYS = {(1, 1), (7, 4), (12, 25)}   # US exchange holidays on a fixed date; moving holidays are not modelled


def _bd(d):
    return d.weekday() < 5 and (d.month, d.day) not in FIXED_HOLIDAYS


def _prev_bd(d, n=1):
    while n > 0:
        d -= dt.timedelta(days=1)
        if _bd(d):
            n -= 1
    return d


def _month_start(e):
    return dt.date(e // 12, e % 12 + 1, 1)


def _last_bd(e):
    d = _month_start(e + 1) - dt.timedelta(days=1)
    while not _bd(d):
        d -= dt.timedelta(days=1)
    return d


@functools.lru_cache(maxsize=None)
def last_in_curve(root, e):
    """Last date on which contract `e` (delivery month index y*12+m-1) is part of the curve."""
    r = ROLL_RULES[root]
    if r[0] == "bd_before_day":
        _, day, n, off = r
        m = _month_start(e - off)
        d = dt.date(m.year, m.month, day)
        if not _bd(d):
            d = _prev_bd(d)
        return _prev_bd(d, n)
    if r[0] == "last_bd":
        _, off, n = r
        return _prev_bd(_last_bd(e - off), n) if n else _last_bd(e - off)
    first = _month_start(e)
    while not _bd(first):
        first += dt.timedelta(days=1)
    return _prev_bd(first, r[1])


def in_curve(root, e, day):
    """day: date or 'YYYY-MM-DD...' string."""
    if isinstance(day, str):
        day = dt.date.fromisoformat(day[:10])
    return day <= last_in_curve(root, e)


def label(e):
    return f"{e // 12}-{e % 12 + 1:02d}"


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
            # keep negative prices (WTI closed at -37.63 on 2020-04-20); only zero is treated as a missing quote
            rows += [(d.strftime(fmt), t, float(v)) for d, v in s.items() if math.isfinite(v) and v != 0]
    return rows


# ---------- storage ----------
def db(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path)
    for tbl in ("daily", "hourly"):
        con.execute(f"CREATE TABLE IF NOT EXISTS {tbl}(ts TEXT, ticker TEXT, root TEXT, expiry INT, price REAL, PRIMARY KEY(ts, ticker))")
    con.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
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
    hv = con.execute("SELECT v FROM meta WHERE k='hist_version'").fetchone()
    if first:
        log.info("first run: fetching history (takes a few minutes)")
        n = store(con, "daily", fetch(fronts, "max", "1d"), tmap)
        n += store(con, "daily", fetch(contracts, "1y", "1d"), tmap)
    else:
        if not hv or int(hv[0]) < HIST_VERSION:
            log.info("refreshing full front-month history (history version %d)", HIST_VERSION)
            store(con, "daily", fetch(fronts, "max", "1d"), tmap)
        n = store(con, "daily", fetch(fronts + contracts, "5d", "1d"), tmap)
    con.execute("INSERT OR REPLACE INTO meta VALUES('hist_version', ?)", (str(HIST_VERSION),))
    hrows = fetch(fronts + contracts, "5d" if first else "2d", "60m")
    h = store(con, "hourly", hrows, tmap)
    con.execute("DELETE FROM hourly WHERE ts < ?", ((dt.datetime.now() - dt.timedelta(days=90)).strftime("%Y-%m-%d"),))
    con.commit()
    log.info("stored %d daily and %d hourly prices; %d of %d tickers returned hourly data "
             "(far-dated or expired contracts often have no quote)", n, h, len({t for _, t, _ in hrows}), len(tmap))


# ---------- curve metrics ----------
def log_slope(prices, months):
    n = len(prices)
    if n < 2 or any(p <= 0 for p in prices):
        return float("nan")
    y = [math.log(p) for p in prices]
    mt, my = sum(months) / n, sum(y) / n
    sxx = sum((t - mt) ** 2 for t in months)
    return sum((t - mt) * (v - my) for t, v in zip(months, y)) / sxx * 1200 if sxx else float("nan")


def slope_of(pts):
    return log_slope([p for _, p in pts], [e - pts[0][0] for e, _ in pts]) if len(pts) >= 2 else float("nan")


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


def season_window(root, pts):
    """The leading contracts a hedged inventory holder rolls through before the season changes."""
    s = SEASON.get(root)
    if not s or s[0] == "spread12" or not pts:
        return pts[:4], None
    if s[0] == "crop":
        nc = s[1]
        # the crop year boundary: the first contract after the front whose month is the new-crop month
        for i, (e, _) in enumerate(pts[1:], start=1):
            if e % 12 + 1 == nc:
                return pts[:i][:4], i
        return pts[:4], None
    summer = s[1]
    grade = (pts[0][0] % 12 + 1) in summer
    for i, (e, _) in enumerate(pts[1:], start=1):
        if ((e % 12 + 1) in summer) != grade:
            return pts[:i][:4], i
    return pts[:4], None


def metrics_from(root, row_pts, ncon):
    """row_pts: sorted [(expiry, price)] of valid contracts. Returns metric dict or None."""
    row_pts = [(e, p) for e, p in row_pts if p > 0]
    if len(row_pts) < 3:
        return None
    pts = row_pts[:ncon]
    out = {"slope": slope_of(pts), "m1m2": (pts[1][1] / pts[0][1] - 1) * 100, "pts": pts}
    out["slope4"] = slope_of(row_pts[:4]) if len(row_pts) >= 4 else float("nan")
    lookup = dict(row_pts)
    out["spread12"] = float("nan")
    for e, p in row_pts[:2]:
        if e + 12 in lookup:
            out["spread12"] = math.log(lookup[e + 12] / p) * 100
            out["spread12_pair"] = (e, e + 12)
            break
    # carry: what an inventory holder rolls through
    win, boundary = season_window(root, row_pts)
    s = SEASON.get(root)
    if s and s[0] == "spread12":
        basis, carry = "spread12", out["spread12"]
        if not math.isfinite(carry):
            basis, carry = "slope4", out["slope4"]
    elif s and len(win) >= 2:
        basis, carry = "season", slope_of(win)
    elif s and math.isfinite(out["spread12"]):
        basis, carry = "spread12", out["spread12"]      # only one old-crop / same-grade contract left
    else:
        basis, carry = "slope4", out["slope4"] if math.isfinite(out["slope4"]) else out["slope"]
    out.update(carry=carry, carry_basis=basis, carry_window=[e for e, _ in win] if basis == "season" else None)
    # the next roll, annualised, if M1 and M2 are in the same season window
    same = not (s and s[0] == "spread12") and (boundary is None or boundary > 1)
    gap = row_pts[1][0] - row_pts[0][0]
    out["roll1"] = math.log(row_pts[1][1] / row_pts[0][1]) * 1200 / gap if same and gap > 0 else float("nan")
    # the step into the new crop / other grade, in %
    out["season_step"] = None
    if boundary is not None:
        a, b = row_pts[boundary - 1], row_pts[boundary]
        out["season_step"] = {"from": label(a[0]), "to": label(b[0]), "pct": round((b[1] / a[1] - 1) * 100, 2),
                              "kind": SEASON[root][0]}
    return out


def same_contract_metrics(root, piv, day, expiries, window):
    """Slope and carry on a past day, computed on today's contracts, so a roll does not look like a change."""
    rows = piv[piv.index.str[:10] <= day]
    if rows.empty:
        return None, None
    row = rows.iloc[-1]
    pts = [(e, float(row[e])) for e in expiries if e in row.index and pd.notna(row[e]) and row[e] > 0]
    slope = slope_of(pts) if len(pts) >= 3 else float("nan")
    s = SEASON.get(root)
    if s and s[0] == "spread12":
        e0 = pts[0][0] if pts else None
        lookup = {e: float(row[e]) for e in row.index if pd.notna(row[e]) and row[e] > 0}
        carry = math.log(lookup[e0 + 12] / lookup[e0]) * 100 if e0 is not None and e0 + 12 in lookup else float("nan")
    elif window:
        wp = [(e, p) for e, p in pts if e in window]
        carry = slope_of(wp) if len(wp) == len(window) else float("nan")
    else:
        carry = slope_of(pts[:4]) if len(pts) >= 4 else float("nan")
    fin = lambda x: round(x, 3) if math.isfinite(x) else None
    return fin(slope), fin(carry)


def pivot(con, tbl, root, ffill):
    df = pd.read_sql_query(f"SELECT ts, expiry, price FROM {tbl} WHERE root=? AND expiry IS NOT NULL", con, params=(root,))
    if df.empty:
        return None
    piv = df.pivot_table(index="ts", columns="expiry", values="price", aggfunc="last").sort_index().ffill(limit=ffill)
    piv.columns = [int(c) for c in piv.columns]
    return piv


def row_points(root, ts, row, excl=()):
    return sorted((int(e), float(p)) for e, p in row.items()
                  if pd.notna(p) and in_curve(root, int(e), ts) and int(e) not in excl)


def curves(root, piv, ncon, stale):
    keys = ["d", "slope", "slope4", "spread12", "m1m2", "carry", "curve"]
    out = {k: [] for k in keys}
    if piv is None:
        return out, None
    last_ts = piv.index[-1]
    latest = None
    for ts, row in piv.iterrows():
        excl = stale if ts[:10] >= last_ts[:10] else set()   # stale filter only applies to the latest session
        m = metrics_from(root, row_points(root, ts, row, excl), ncon)
        if not m:
            continue
        out["d"].append(ts)
        for k in ("slope", "slope4", "spread12", "m1m2", "carry"):
            out[k].append(None if not math.isfinite(m[k]) else round(m[k], 3))
        out["curve"].append(";".join(f"{label(e)}:{p:g}" for e, p in m["pts"]))
        latest = m
    return out, latest


def front_series(root, piv):
    """Front contract per session, its price and the roll-adjusted level series.
    Returns (adj {d, v}, rolls [dates], front info for the last session)."""
    adj = {"d": [], "v": []}
    if piv is None or len(piv) < 2:
        return adj, [], None
    dates, rets, rolls, prev_front = [], [], [], None
    fronts = []
    for ts, row in piv.iterrows():
        pts = row_points(root, ts, row)
        pts = [(e, p) for e, p in pts if p != 0]
        fronts.append(pts[0] if pts else None)
    idx = list(piv.index)
    for i in range(1, len(idx)):
        f = fronts[i]
        if not f:
            continue
        e, p = f
        p0 = piv.iloc[i - 1].get(e)
        r = p / p0 if p0 is not None and pd.notna(p0) and p0 > 0 and p > 0 else 1.0
        if prev_front is not None and e != prev_front:
            rolls.append(idx[i][:10])
        prev_front = e
        dates.append(idx[i][:10]); rets.append(r)
    if not dates:
        return adj, rolls, None
    # anchor: the last value equals today's front price, earlier values are scaled back by the returns
    level = fronts[-1][1] if fronts[-1] else None
    if level is None:
        return adj, rolls, None
    vals = [level]
    for r in reversed(rets[1:]):
        vals.append(vals[-1] / r if r else vals[-1])
    vals.reverse()
    adj = {"d": dates, "v": [round(v, 4) for v in vals]}
    e, p = fronts[-1]
    prev = piv.iloc[-2].get(e)
    info = {"front": label(e), "price": round(p, 4),
            "day_change_pct": round((p / prev - 1) * 100, 3) if prev is not None and pd.notna(prev) and prev > 0 else None,
            "price_date": idx[-1][:10]}
    return adj, rolls, info


def margin_stats(adj):
    """Moves of the roll-adjusted front contract and how unusual the 5-day move is."""
    v = adj["v"]
    out = {"chg_1d": None, "chg_5d": None, "chg_20d": None, "vol_ann": None, "margin_z5": None}
    if len(v) < 2:
        return out
    pct = lambda a, b: round((v[-1] / v[-1 - a] - 1) * 100, 2) if len(v) > a and v[-1 - a] > 0 else None
    out.update(chg_1d=pct(1, 0), chg_5d=pct(5, 0), chg_20d=pct(20, 0))
    lr = [math.log(v[i] / v[i - 1]) for i in range(max(1, len(v) - 250), len(v)) if v[i] > 0 and v[i - 1] > 0]
    if len(lr) >= 40 and len(v) > 5 and v[-6] > 0:
        mu = sum(lr) / len(lr)
        sd = (sum((x - mu) ** 2 for x in lr) / (len(lr) - 1)) ** 0.5
        if sd > 0:
            out["vol_ann"] = round(sd * math.sqrt(252) * 100, 1)
            out["margin_z5"] = round(math.log(v[-1] / v[-6]) / (sd * math.sqrt(5)), 2)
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
    vals = [v for (y, m), v in base.items() if m == month and year - 10 <= y < year and math.isfinite(v)]
    if len(vals) < 5 or value is None:
        return None, None, len(vals)
    mu = sum(vals) / len(vals)
    sd = (sum((v - mu) ** 2 for v in vals) / (len(vals) - 1)) ** 0.5
    return (round((value - mu) / sd, 2) if sd else None), round(mu, 2), len(vals)


def series(con, tbl, ticker):
    rows = con.execute(f"SELECT ts, price FROM {tbl} WHERE ticker=? ORDER BY ts", (ticker,)).fetchall()
    return {"d": [r[0] for r in rows], "v": [round(r[1], 4) for r in rows]}


def last_change(s):
    if len(s["v"]) < 2 or not s["v"][-2]:
        return None
    return round((s["v"][-1] / s["v"][-2] - 1) * 100, 3)


def fin(x, d=3):
    return round(x, d) if x is not None and isinstance(x, (int, float)) and math.isfinite(x) else None


def build(con, root_dir, band, ncon, hurdle):
    site = os.path.join(root_dir, "site")
    meta, daily, hourly, cd, ch, snap, adjs, rolls_all = {}, {}, {}, {}, {}, {}, {}, {}
    today = dt.date.today()
    for root, v in COMMODITIES.items():
        meta[root] = {"name": {"en": v[0], "nl": v[1]}, "unit": v[2], "group": v[3], "curve": True}
        daily[root], hourly[root] = series(con, "daily", v[6]), series(con, "hourly", v[6])
        stale = stale_expiries(con, root)
        pd_daily, pd_hourly = pivot(con, "daily", root, 3), pivot(con, "hourly", root, 24)
        cd[root], latest_d = curves(root, pd_daily, ncon, stale)
        ch[root], latest_h = curves(root, pd_hourly, ncon, stale)
        adj, rolls, front = front_series(root, pd_daily)
        adjs[root], rolls_all[root] = adj, rolls
        # headline price: the front contract (hourly if available), day change on that same contract
        s = {"name": meta[root]["name"], "unit": v[2], "group": v[3],
             "price": daily[root]["v"][-1] if daily[root]["v"] else None,
             "price_date": daily[root]["d"][-1] if daily[root]["d"] else None,
             "day_change_pct": last_change(daily[root]), "price_basis": "continuous",
             "stale_contracts": [label(e) for e in sorted(stale)]}
        if front:
            s.update(front=front["front"], price=front["price"], price_date=front["price_date"],
                     day_change_pct=front["day_change_pct"], price_basis="front_contract")
            if pd_hourly is not None:
                e = int(front["front"][:4]) * 12 + int(front["front"][5:7]) - 1
                if e in pd_hourly.columns:
                    hs = pd_hourly[e].dropna()
                    if len(hs) and hs.index[-1][:10] >= front["price_date"]:
                        s["price"], s["price_time"] = round(float(hs.iloc[-1]), 4), hs.index[-1]
                        prev = pd_daily[pd_daily.index.str[:10] < hs.index[-1][:10]][e].dropna() if e in pd_daily.columns else []
                        if len(prev) and prev.iloc[-1] > 0:
                            s["day_change_pct"] = round((s["price"] / float(prev.iloc[-1]) - 1) * 100, 3)
        src, m = (ch[root], latest_h) if ch[root]["d"] else (cd[root], latest_d)
        if src["d"] and m:
            i = len(src["d"]) - 1
            ts = src["d"][i]
            s.update({"curve_time": ts, "slope": src["slope"][i], "slope4": src["slope4"][i],
                      "spread12": src["spread12"][i], "m1m2": src["m1m2"][i],
                      "carry": fin(m["carry"]), "carry_basis": m["carry_basis"],
                      "carry_window": [label(e) for e in m["carry_window"]] if m["carry_window"] else None,
                      "roll1": fin(m["roll1"]), "season_step": m["season_step"],
                      "curve": [[c.split(":")[0], float(c.split(":")[1])] for c in src["curve"][i].split(";")]})
            expiries = [e for e, _ in m["pts"]]
            for lbl, days in (("1w_ago", 7), ("1m_ago", 30)):
                day = (dt.date.fromisoformat(ts[:10]) - dt.timedelta(days=days)).isoformat()
                sl, ca = same_contract_metrics(root, pd_daily, day, expiries, m["carry_window"]) if pd_daily is not None else (None, None)
                s["slope_" + lbl], s["carry_" + lbl] = sl, ca
            base = seasonal_baseline(root, cd[root])
            z, mu, n = zscore(base, today.year, today.month, s["slope4"])
            s.update({"z_season": z, "season_mean_slope4": mu, "season_obs": n})
        s.update(margin_stats(adj))
        snap[root] = s
    for root, v in FRONT_ONLY.items():
        meta[root] = {"name": {"en": v[0], "nl": v[1]}, "unit": v[2], "group": v[3], "curve": False}
        daily[root], hourly[root] = series(con, "daily", v[4]), series(con, "hourly", v[4])
        snap[root] = {"name": meta[root]["name"], "unit": v[2], "group": v[3],
                      "price": daily[root]["v"][-1] if daily[root]["v"] else None,
                      "price_date": daily[root]["d"][-1] if daily[root]["d"] else None,
                      "day_change_pct": last_change(daily[root]), "price_basis": "continuous"}
    gen = dt.datetime.now().strftime("%Y-%m-%dT%H:%M")
    data = {"generated": gen, "source": "Yahoo Finance via yfinance", "band": band, "hurdle": hurdle, "meta": meta,
            "daily": daily, "hourly": hourly, "adj": adjs, "rolls": rolls_all, "curves": {"daily": cd, "hourly": ch}}
    snapshot = {"generated": gen, "band": band, "hurdle": hurdle, "commodities": snap}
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
        build(con, a.dir, a.band, a.contracts, a.hurdle)
    finally:
        con.close()
    try:  # range-of-outcomes models for the Client profile tab (backtest re-run weekly)
        import subprocess
        subprocess.run([sys.executable, os.path.join(SCRIPTS, "forecast.py"), "--backtest-days", "7",
                        "--data", os.path.join(a.dir, "site", "data.json"), "--out", os.path.join(a.dir, "site", "forecast.json"),
                        "--bt", os.path.join(a.dir, "data", "backtest.json")], check=True)
    except Exception as e:
        log.warning("forecast models not updated: %s", e)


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
    ap.add_argument("--band", type=float, default=2.0, help="flat band for the curve shape in %%/yr (default 2)")
    ap.add_argument("--hurdle", type=float, default=6.0,
                    help="cost of carry in %%/yr (financing + storage); carry below it is not 'low risk' (default 6)")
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
