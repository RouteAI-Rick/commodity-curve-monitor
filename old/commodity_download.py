"""
Commodity Curve Monitor - data downloader (pilot, persoonlijk gebruik)

Haalt via Yahoo Finance (yfinance) op:
  1. Dagelijkse historie van de doorlopende front-month futures (zo ver terug als Yahoo heeft)
  2. Losse contractmaanden (bijv. CLF27.NYM) voor het komende jaar of twee -> futures-curve
  3. Per handelsdag: slope van de curve (%/jaar), M1->M2-spread en classificatie

Uitvoer (in de map ./output):
  continuous.csv     datum x commodity, slotkoers front-month
  contracts.csv      lange tabel: datum, root, contract, expiratiemaand, slotkoers
  curve_metrics.csv  datum, root, aantal contracten, slope %/jaar, M1->M2 %, classificatie
  monitor.json       alles in één bestand, om in de Commodity Curve Monitor te laden

Gebruik:
  pip install yfinance pandas
  python commodity_download.py            # standaard
  python commodity_download.py --band 3 --contracts 6 --curve-period 2y

Let op: Yahoo-data is voor persoonlijk gebruik; front-month '=F' reeksen zijn niet
roll-gecorrigeerd en losse contracten hebben vaak maar beperkte historie.
"""
import argparse, datetime as dt, json, math, os, sys

try:
    import pandas as pd
    import yfinance as yf
except ImportError:
    sys.exit("Installeer eerst: pip install yfinance pandas")

MONTH_CODES = "FGHJKMNQUVXZ"  # jan..dec
ALL = list(range(1, 13))

# root: (naam, eenheid, yahoo-suffix, geldige contractmaanden, continu-ticker)
COMMODITIES = {
    "CL": ("WTI ruwe olie", "$/bbl", "NYM", ALL, "CL=F"),
    "BZ": ("Brent ruwe olie", "$/bbl", "NYM", ALL, "BZ=F"),
    "NG": ("Aardgas Henry Hub", "$/MMBtu", "NYM", ALL, "NG=F"),
    "HO": ("Heating oil / diesel", "$/gal", "NYM", ALL, "HO=F"),
    "RB": ("RBOB benzine", "$/gal", "NYM", ALL, "RB=F"),
    "ZW": ("Tarwe (CBOT SRW)", "¢/bu", "CBT", [3, 5, 7, 9, 12], "ZW=F"),
    "ZC": ("Maïs", "¢/bu", "CBT", [3, 5, 7, 9, 12], "ZC=F"),
    "ZS": ("Sojabonen", "¢/bu", "CBT", [1, 3, 5, 7, 8, 9, 11], "ZS=F"),
    "ZL": ("Sojaolie", "¢/lb", "CBT", [1, 3, 5, 7, 8, 9, 10, 12], "ZL=F"),
    "ZM": ("Sojameel", "$/short ton", "CBT", [1, 3, 5, 7, 8, 9, 10, 12], "ZM=F"),
    "KC": ("Koffie arabica", "¢/lb", "NYB", [3, 5, 7, 9, 12], "KC=F"),
    "CC": ("Cacao", "$/t", "NYB", [3, 5, 7, 9, 12], "CC=F"),
    "SB": ("Suiker nr. 11", "¢/lb", "NYB", [3, 5, 7, 10], "SB=F"),
    "CT": ("Katoen", "¢/lb", "NYB", [3, 5, 7, 10, 12], "CT=F"),
}
EXTRA_CONTINUOUS = {"TTF": ("Aardgas TTF (Dutch)", "€/MWh", "TTF=F")}  # alleen front-month, indien beschikbaar


def contract_tickers(root, months_ahead=26):
    name, unit, suffix, valid, _ = COMMODITIES[root]
    today = dt.date.today()
    out = []
    for i in range(months_ahead):
        y, m = today.year + (today.month - 1 + i) // 12, (today.month - 1 + i) % 12 + 1
        if m in valid:
            out.append((f"{root}{MONTH_CODES[m-1]}{y % 100:02d}.{suffix}", y * 12 + (m - 1)))
    return out


def closes(tickers, period):
    """Download slotkoersen; geeft DataFrame (datum x ticker)."""
    df = yf.download(tickers, period=period, interval="1d", auto_adjust=False,
                     progress=False, group_by="column", threads=True)
    if df is None or df.empty:
        return pd.DataFrame()
    c = df["Close"] if isinstance(df.columns, pd.MultiIndex) else df[["Close"]].rename(columns={"Close": tickers[0]})
    if isinstance(c, pd.Series):
        c = c.to_frame(tickers[0])
    c.index = pd.to_datetime(c.index).tz_localize(None).normalize()
    return c.dropna(how="all")


def log_slope(prices, months):
    """Helling van ln(prijs) tegen looptijd in maanden, geannualiseerd in %."""
    n = len(prices)
    if n < 2:
        return float("nan")
    y = [math.log(p) for p in prices]
    mt, my = sum(months) / n, sum(y) / n
    sxx = sum((t - mt) ** 2 for t in months)
    return sum((t - mt) * (v - my) for t, v in zip(months, y)) / sxx * 1200 if sxx else float("nan")


def classify(s, band):
    return "contango" if s > band else "backwardation" if s < -band else "vlak"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--band", type=float, default=3.0, help="vlakke band in %%/jaar (standaard 3)")
    ap.add_argument("--contracts", type=int, default=6, help="aantal contracten in de curve (standaard 6)")
    ap.add_argument("--curve-period", default="1y", help="historie losse contracten: 6mo, 1y, 2y, max")
    ap.add_argument("--out", default="output")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)

    # 1. doorlopende front-month reeksen
    cont_map = {r: v[4] for r, v in COMMODITIES.items()} | {k: v[2] for k, v in EXTRA_CONTINUOUS.items()}
    print("Front-month historie ophalen ...")
    cont = closes(list(cont_map.values()), "max")
    cont = cont.rename(columns={v: k for k, v in cont_map.items()})
    cont.round(4).to_csv(os.path.join(a.out, "continuous.csv"), index_label="date")
    print(f"  {cont.shape[1]} reeksen, {cont.index.min():%Y-%m-%d} t/m {cont.index.max():%Y-%m-%d}")

    # 2. losse contracten en 3. curve-maatstaven
    long_rows, metric_rows = [], []
    for root in COMMODITIES:
        tick = contract_tickers(root)
        px = closes([t for t, _ in tick], a.curve_period)
        if px.empty:
            print(f"  {root}: geen contractdata gevonden"); continue
        exp = dict(tick)
        found = [t for t in px.columns if px[t].notna().any()]
        print(f"  {root}: {len(found)} contracten met data")
        for t in found:
            for d, v in px[t].dropna().items():
                long_rows.append((d.strftime("%Y-%m-%d"), root, t, f"{exp[t]//12}-{exp[t]%12+1:02d}", round(float(v), 4)))
        for d, row in px.iterrows():
            pts = sorted(((exp[t], float(row[t])) for t in found if pd.notna(row[t]) and row[t] > 0
                          and exp[t] >= d.year * 12 + d.month - 1), key=lambda x: x[0])[: a.contracts]
            if len(pts) < 3:
                continue
            m0 = pts[0][0]
            s = log_slope([p for _, p in pts], [m - m0 for m, _ in pts])
            metric_rows.append((d.strftime("%Y-%m-%d"), root, len(pts), round(s, 3),
                                round((pts[1][1] / pts[0][1] - 1) * 100, 3), classify(s, a.band),
                                ";".join(f"{m//12}-{m%12+1:02d}:{p:g}" for m, p in pts)))

    contracts = pd.DataFrame(long_rows, columns=["date", "root", "contract", "expiry", "close"])
    metrics = pd.DataFrame(metric_rows, columns=["date", "root", "n", "slope_pct_yr", "m1_m2_pct", "class", "curve"])
    contracts.to_csv(os.path.join(a.out, "contracts.csv"), index=False)
    metrics.to_csv(os.path.join(a.out, "curve_metrics.csv"), index=False)

    # monitor.json voor het dashboard
    js = {"generated": dt.datetime.now().isoformat(timespec="minutes"), "source": "Yahoo Finance via yfinance",
          "band": a.band, "meta": {r: {"name": v[0], "unit": v[1]} for r, v in COMMODITIES.items()}
          | {k: {"name": v[0], "unit": v[1]} for k, v in EXTRA_CONTINUOUS.items()},
          "continuous": {c: {"d": [x.strftime("%Y-%m-%d") for x in s.dropna().index],
                             "v": [round(float(x), 4) for x in s.dropna()]} for c, s in cont.items()},
          "curves": {}}
    for root, g in metrics.groupby("root"):
        js["curves"][root] = {"d": g["date"].tolist(), "slope": g["slope_pct_yr"].tolist(),
                              "m1m2": g["m1_m2_pct"].tolist(), "curve": g["curve"].tolist()}
    with open(os.path.join(a.out, "monitor.json"), "w", encoding="utf-8") as f:
        json.dump(js, f, ensure_ascii=False, separators=(",", ":"))

    # samenvatting laatste dag
    if not metrics.empty:
        last = metrics.sort_values("date").groupby("root").tail(1)
        print("\nLaatste curve per commodity:")
        for _, r in last.iterrows():
            print(f"  {r['root']:3} {COMMODITIES[r['root']][0]:24} {r['date']}  slope {r['slope_pct_yr']:+7.1f}%/jr  "
                  f"M1->M2 {r['m1_m2_pct']:+6.2f}%  {r['class']}")
    print(f"\nKlaar. Bestanden in {os.path.abspath(a.out)}")


if __name__ == "__main__":
    main()
