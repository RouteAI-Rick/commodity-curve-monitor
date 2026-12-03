"""
Commodity Curve Monitor - uurlijkse updater (persoonlijk gebruik)

Elk uur:
  1. haalt het via Yahoo Finance (yfinance) de prijzen op van de front-month futures en van de
     losse contractmaanden (de curve) voor energie en agri;
  2. slaat alles op in een lokale SQLite-database (monitor.db), zodat de historie groeit;
  3. berekent per commodity de curve-slope (%/jaar), de M1->M2-spread en de classificatie;
  4. schrijft site/data.json. De website (site/index.html) leest dat bestand en ververst zichzelf.

Gebruik:
  pip install yfinance pandas
  python monitor.py --once                 # één update (bijv. vanuit Taakplanner/cron)
  python monitor.py --loop --serve 8000    # blijft draaien: elk uur updaten + website op http://localhost:8000

Opties: --band 3 (vlakke band in %/jaar), --contracts 6 (contracten in de curve), --dir pad
"""
import argparse, datetime as dt, json, logging, math, os, shutil, sqlite3, sys, threading, time
import http.server, functools

try:
    import pandas as pd
    import yfinance as yf
except ImportError:
    sys.exit("Installeer eerst: pip install yfinance pandas")

TZ = "Europe/Amsterdam"
MONTH_CODES = "FGHJKMNQUVXZ"
ALL = list(range(1, 13))
# root: naam, eenheid, groep, yahoo-suffix, contractmaanden, front-month ticker
COMMODITIES = {
    "CL": ("WTI ruwe olie", "$/bbl", "Energie", "NYM", ALL, "CL=F"),
    "BZ": ("Brent ruwe olie", "$/bbl", "Energie", "NYM", ALL, "BZ=F"),
    "NG": ("Aardgas Henry Hub", "$/MMBtu", "Energie", "NYM", ALL, "NG=F"),
    "HO": ("Heating oil / diesel", "$/gal", "Energie", "NYM", ALL, "HO=F"),
    "RB": ("RBOB benzine", "$/gal", "Energie", "NYM", ALL, "RB=F"),
    "ZW": ("Tarwe (CBOT)", "¢/bu", "Agri", "CBT", [3, 5, 7, 9, 12], "ZW=F"),
    "ZC": ("Maïs", "¢/bu", "Agri", "CBT", [3, 5, 7, 9, 12], "ZC=F"),
    "ZS": ("Sojabonen", "¢/bu", "Agri", "CBT", [1, 3, 5, 7, 8, 9, 11], "ZS=F"),
    "ZL": ("Sojaolie", "¢/lb", "Agri", "CBT", [1, 3, 5, 7, 8, 9, 10, 12], "ZL=F"),
    "ZM": ("Sojameel", "$/short ton", "Agri", "CBT", [1, 3, 5, 7, 8, 9, 10, 12], "ZM=F"),
    "KC": ("Koffie arabica", "¢/lb", "Agri", "NYB", [3, 5, 7, 9, 12], "KC=F"),
    "CC": ("Cacao", "$/t", "Agri", "NYB", [3, 5, 7, 9, 12], "CC=F"),
    "SB": ("Suiker nr. 11", "¢/lb", "Agri", "NYB", [3, 5, 7, 10], "SB=F"),
    "CT": ("Katoen", "¢/lb", "Agri", "NYB", [3, 5, 7, 10, 12], "CT=F"),
}
FRONT_ONLY = {"TTF": ("Aardgas TTF (Dutch)", "€/MWh", "Energie", "TTF=F")}
HERE = os.path.dirname(os.path.abspath(__file__))
log = logging.getLogger("monitor")


# ---------- tickers ----------
def ticker_map():
    """ticker -> (root, expiry-index of None voor front-month). Rolt automatisch mee met de kalender."""
    today = dt.date.today()
    m = {}
    for root, (_, _, _, suf, valid, front) in COMMODITIES.items():
        m[front] = (root, None)
        for i in range(20):
            y, mo = today.year + (today.month - 1 + i) // 12, (today.month - 1 + i) % 12 + 1
            if mo in valid:
                m[f"{root}{MONTH_CODES[mo-1]}{y % 100:02d}.{suf}"] = (root, y * 12 + mo - 1)
    for root, v in FRONT_ONLY.items():
        m[v[3]] = (root, None)
    return m


def fetch(tickers, period, interval):
    """Slotkoersen als lange lijst (ts, ticker, prijs). Batches houden de requests beheersbaar."""
    rows = []
    for i in range(0, len(tickers), 60):
        batch = tickers[i:i + 60]
        try:
            df = yf.download(batch, period=period, interval=interval, auto_adjust=False,
                             progress=False, group_by="column", threads=True)
        except Exception as e:  # netwerk, rate limit
            log.warning("download mislukt (%s): %s", interval, e); continue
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


# ---------- opslag ----------
def db(path):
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
        log.info("eerste run: historie ophalen (kan enkele minuten duren)")
        n = store(con, "daily", fetch(fronts, "max", "1d"), tmap)
        n += store(con, "daily", fetch(contracts, "1y", "1d"), tmap)
    else:
        n = store(con, "daily", fetch(fronts + contracts, "5d", "1d"), tmap)
    hrows = fetch(fronts + contracts, "5d" if first else "2d", "60m")
    h = store(con, "hourly", hrows, tmap)
    log.info("%d van %d tickers gaven uurdata (verre of verlopen contracten hebben vaak geen notering)", len({t for _, t, _ in hrows}), len(tmap))
    con.execute("DELETE FROM hourly WHERE ts < ?", ((dt.datetime.now() - dt.timedelta(days=90)).strftime("%Y-%m-%d"),))
    con.commit()
    log.info("opgeslagen: %d dagkoersen, %d uurkoersen", n, h)


# ---------- curve-maatstaven ----------
def log_slope(prices, months):
    n = len(prices)
    y = [math.log(p) for p in prices]
    mt, my = sum(months) / n, sum(y) / n
    sxx = sum((t - mt) ** 2 for t in months)
    return sum((t - mt) * (v - my) for t, v in zip(months, y)) / sxx * 1200 if sxx else float("nan")


def curves(con, tbl, root, ncon, ffill):
    df = pd.read_sql_query(f"SELECT ts, expiry, price FROM {tbl} WHERE root=? AND expiry IS NOT NULL", con, params=(root,))
    if df.empty:
        return {"d": [], "slope": [], "m1m2": [], "curve": []}
    piv = df.pivot_table(index="ts", columns="expiry", values="price", aggfunc="last").sort_index().ffill(limit=ffill)
    out = {"d": [], "slope": [], "m1m2": [], "curve": []}
    for ts, row in piv.iterrows():
        cur = int(ts[:4]) * 12 + int(ts[5:7]) - 1
        pts = [(int(e), float(p)) for e, p in row.items() if pd.notna(p) and int(e) > cur][:ncon]  # leveringsmaand overslaan
        if len(pts) < 3:
            continue
        m0 = pts[0][0]
        out["d"].append(ts)
        out["slope"].append(round(log_slope([p for _, p in pts], [e - m0 for e, _ in pts]), 3))
        out["m1m2"].append(round((pts[1][1] / pts[0][1] - 1) * 100, 3))
        out["curve"].append(";".join(f"{e//12}-{e%12+1:02d}:{p:g}" for e, p in pts))
    return out


def series(con, tbl, ticker):
    rows = con.execute(f"SELECT ts, price FROM {tbl} WHERE ticker=? ORDER BY ts", (ticker,)).fetchall()
    return {"d": [r[0] for r in rows], "v": [round(r[1], 4) for r in rows]}


def build(con, site, band, ncon):
    tmap = ticker_map()
    meta, cont, intra, cd, ch = {}, {}, {}, {}, {}
    for root, v in COMMODITIES.items():
        meta[root] = {"name": v[0], "unit": v[1], "group": v[2], "curve": True}
        cont[root], intra[root] = series(con, "daily", v[5]), series(con, "hourly", v[5])
        cd[root], ch[root] = curves(con, "daily", root, ncon, 3), curves(con, "hourly", root, ncon, 24)
    for root, v in FRONT_ONLY.items():
        meta[root] = {"name": v[0], "unit": v[1], "group": v[2], "curve": False}
        cont[root], intra[root] = series(con, "daily", v[3]), series(con, "hourly", v[3])
    data = {"generated": dt.datetime.now().strftime("%Y-%m-%dT%H:%M"), "source": "Yahoo Finance via yfinance",
            "band": band, "meta": meta, "daily": cont, "hourly": intra, "curves": {"daily": cd, "hourly": ch}}
    os.makedirs(site, exist_ok=True)
    tmp = os.path.join(site, "data.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, os.path.join(site, "data.json"))  # atomair: de website leest nooit een half bestand
    src = os.path.join(HERE, "index.html")
    if os.path.exists(src):
        shutil.copyfile(src, os.path.join(site, "index.html"))
    log.info("site bijgewerkt: %s", os.path.join(site, "data.json"))


def run_once(a):
    os.makedirs(a.dir, exist_ok=True)
    con = db(os.path.join(a.dir, "monitor.db"))
    try:
        update(con)
        build(con, os.path.join(a.dir, "site"), a.band, a.contracts)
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
    ap = argparse.ArgumentParser(description="Commodity Curve Monitor - uurlijkse updater")
    ap.add_argument("--once", action="store_true", help="één update en stoppen")
    ap.add_argument("--loop", action="store_true", help="elk uur updaten tot je stopt (Ctrl+C)")
    ap.add_argument("--serve", type=int, metavar="POORT", help="lokale website aanbieden, bijv. 8000")
    ap.add_argument("--band", type=float, default=3.0)
    ap.add_argument("--contracts", type=int, default=6)
    ap.add_argument("--dir", default=HERE, help="map voor database en site")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M")
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)  # geen meldingen per ontbrekende ticker
    if a.serve:
        serve(os.path.join(a.dir, "site"), a.serve)
    if a.loop:
        while True:
            try:
                run_once(a)
            except Exception as e:
                log.exception("update mislukt, volgende poging over een uur: %s", e)
            now = dt.datetime.now()
            nxt = (now + dt.timedelta(hours=1)).replace(minute=5, second=0, microsecond=0)
            log.info("volgende update om %s", nxt.strftime("%H:%M"))
            time.sleep(max(60, (nxt - now).total_seconds()))
    else:
        run_once(a)
        if a.serve:
            log.info("Ctrl+C om te stoppen"); threading.Event().wait()


if __name__ == "__main__":
    main()
