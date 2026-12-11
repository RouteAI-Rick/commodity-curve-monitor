# Commodity Curve Monitor

Tracks energy and agri futures prices and the shape of their futures curves (contango, flat,
backwardation) from the credit-risk view of a bank that finances physical commodity traders.
Personal pilot. Data: Yahoo Finance via yfinance (indicative, personal use).
In production this would move to licensed data (Bloomberg, LSEG or exchange APIs).

*Nederlandse samenvatting: zie `LEESMIJ.md`.*

## What is in the project

| Path | What it does |
|---|---|
| `scripts/monitor.py` | Fetches front-month and contract-month prices every hour, stores them in `data/monitor.db`, computes curve metrics, writes `site/data.json`, `site/snapshot.json`, `site/commentary.json` |
| `scripts/analyze.py` | Rule-based EN/NL assessment per commodity: carry risk, margin pressure, seasonality, stale quotes |
| `scripts/commodity_download.py` | One-off CSV download of history and curves |
| `site/` | The website (static). `index.html` reads the JSON files and refreshes every 5 minutes. EN/NL toggle, English by default |
| `data/eia_curves.json` | EIA history of WTI and Henry Hub futures contract 1–4 (1985–2024), the baseline for the seasonal z-score |
| `pilot/` | First prototype on public EIA/IMF data |
| `docs/analyst_task.md` | The daily Claude analyst task that writes `site/analyst_note.json` |
| `.github/workflows/update.yml` | Hourly GitHub Actions run: fetch, build, deploy to GitHub Pages |

## Curve metrics

- **Front contract**: the first contract still in the curve. Energy contracts leave on their last trading day, agri contracts the day before first notice (rules in `ROLL_RULES` in `monitor.py`; moving holidays are not modelled). The headline price and the day change come from this contract, not from Yahoo's continuous `=F` series, which jumps at every roll.
- **Slope**: log-linear slope of price against months to expiry over the first 6 contracts, annualised (%/yr). Positive = contango. Only describes the curve shape (flat band ±2 %/yr).
- **12-month spread**: front contract against the same calendar month one year later; seasonal patterns cancel out.
- **Carry**: what a hedged stock actually rolls through: old-crop contracts for grains, oilseeds and cotton (the old/new-crop step is left out), same-grade contracts for RBOB (winter vs summer grade), the 12-month spread for Henry Hub and heating oil, slope M1–M4 elsewhere. The next roll M1→M2 counts when it is worse.
- **Carry risk**: high below −2 %/yr (backwardation), elevated below the 6 %/yr cost of carry (financing + storage, `--hurdle`), low above it.
- **Margin pressure**: 5-day move of the roll-adjusted front contract in σ of its daily volatility over the past year; high ≥ 2 σ up, elevated ≥ 1 σ up. Separate from carry risk, because margin calls come from price rises, not from the curve shape.
- **Week/month comparisons** are computed on the same contracts as today, so a roll does not show as a change.
- **z-score**: M1–M4 slope against the same calendar month in the previous 10 years (EIA history for WTI and Henry Hub, plus the site's own history as it builds up).
- **Price history**: roll-adjusted from the contract data (about a year, growing) and Yahoo's unadjusted continuous series since 2000, including negative prices (WTI −37.63 on 20 April 2020).
- Stale quotes (unchanged for 3 sessions) are left out.

## Client profile tab

The second tab (`#profile`) lets a relationship manager describe a client archetype and read the market from that client's side:

- **Inputs**: commodity mix (weights scaled to 100%), average net position from −100% (sold forward, not yet bought) to +100% (holds stock), hedge ratio, trade-book size in EUR m, and geography. Four archetypes to start from. Profiles are stored in the browser (localStorage); Export/Import moves them as JSON.
- **Curve for this client**: long stock with short hedges is scored as in the monitor. Short physical with long hedges: contango is the roll cost (elevated above the cost of carry, high above twice that) and backwardation signals a tight market for covering forward sales (elevated below −band, high below −cost of carry). Between −10% and +10% the book counts as flat. Margin pressure looks at the 5-day move against the hedges (up for short hedges, down for long hedges).
- **Range of outcomes** (2 weeks = 10, 1 month = 21 trading days), price and curve simulated together on 2,000 paths. Models are fitted by `scripts/forecast.py` (see below) and written to `site/forecast.json`; the browser only simulates the client's mix. Shown as cash variation margin on the hedges (following the contract actually held, rolled at its roll date), P&L on the unhedged part, the price of the mix, carry ranges, the next hedge roll and the probability of a bad combination (price against the hedges and curve against the client in the same month). FX and physical basis are not modelled.
- **Model check**: the backtest results are shown on the page.
- **Discussion points**: rule-based questions from the profile and today's market, plus geography notes on benchmarks and basis.

## Range-of-outcomes model and backtest (`scripts/forecast.py`)

Runs after every update (called by `monitor.py`, a few seconds). The backtest re-runs once a week (about a minute) and is kept in `data/backtest.json` (Actions cache).

- **Returns**: front-contract log returns over 5 years; the last year from roll-adjusted contract data, before that Yahoo's continuous series with contract-roll days removed. A roll day is the largest move in a window around each contract's roll date (from `ROLL_RULES`), and only if it exceeds 3 robust σ, so real shocks outside roll windows are kept.
- **Price**: GARCH(1,1) with variance targeting (Gaussian quasi-likelihood), filtered historical simulation that draws whole historical days of standardised residuals across all markets (fat tails and co-movement kept). No drift: the model forecasts the width of outcomes, not the direction.
- **Curve**: shape = annualised log spreads of the next five contracts against the front. Two principal-component factors (slope, curvature), simulated as a random walk with shocks scaled by their own EWMA volatility (λ = 0.97), linked to the same-day price shock (β) and widened by 1.1. In the data a +1 σ price shock flattens every curve (towards backwardation), most in energy.
- **Backtest**, rolling origins every 21 trading days since December 2015, refits on past data only:

| | 2 weeks | 1 month |
|---|---|---|
| Price, all 15 markets (1,912 windows): 90% range missed | 10.8% | 9.8% |
| … in turbulent periods (20-day vol > 1.25 × 1-year vol) | 8.8% | 8.8% |
| Constant-volatility benchmark in turbulent periods | 16.7% | 16.2% |
| Curve slope, EIA monthly WTI / Henry Hub 1990–2024 | – | 9.5% / 10.0% |
| Curve slope, site's own daily curves (May–Nov 2026, short sample) | 11.5% | 10.4% |

  Misses are not clustered (Christoffersen test) for the price model; the constant-volatility benchmark and a mean-reverting constant-volatility curve model both failed that test and were dropped. Kupiec and Christoffersen p-values per market are in `data/backtest.json`.

```bash
python scripts/forecast.py                 # refit, write site/forecast.json
python scripts/forecast.py --backtest      # also re-run the backtest
```

## Run locally

```bash
pip install -r requirements.txt
python scripts/monitor.py --loop --serve 8000     # hourly updates, site on http://localhost:8000
python scripts/monitor.py --no-fetch              # rebuild site files from the database only
```

## Run on GitHub Pages

1. Create a public GitHub repository and push this folder (generated files are in `.gitignore`).
2. Settings → Pages → Source: **GitHub Actions**.
3. Start the workflow once by hand (Actions → *Update prices and deploy* → Run workflow). The first run loads the history (a few minutes); after that it runs every hour at :07 and :37 UTC (two slots, because GitHub may skip scheduled runs) and on every push to `site/` or `scripts/`.

Site: https://routeai-rick.github.io/commodity-curve-monitor/. For a public repository both the Actions
minutes and Pages deploys are free. (The site used to be on Netlify; on Netlify's credit-based plans every
production deploy costs credits, which does not work with hourly updates.)

The price database lives in the GitHub Actions cache, so it is not committed to git. If the cache is
ever evicted, the next run reloads the history automatically (hourly history older than a few days is
then lost).

**Note:** Yahoo sometimes rate-limits requests from cloud servers such as GitHub's. If runs fail with
empty downloads, run the updater on your own computer (`python scripts/monitor.py --loop --serve 8000`).
