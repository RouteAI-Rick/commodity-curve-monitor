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
| `scripts/analyze.py` | Rule-based EN/NL assessment per commodity (risk level, seasonality, stale quotes) |
| `scripts/commodity_download.py` | One-off CSV download of history and curves |
| `site/` | The website (static). `index.html` reads the JSON files and refreshes every 5 minutes. EN/NL toggle, English by default |
| `data/eia_curves.json` | EIA history of WTI and Henry Hub futures contract 1–4 (1985–2024), the baseline for the seasonal z-score |
| `pilot/` | First prototype on public EIA/IMF data |
| `docs/analyst_task.md` | The daily Claude analyst task that writes `site/analyst_note.json` |
| `.github/workflows/update.yml` | Hourly GitHub Actions run: fetch, build, deploy to Netlify |
| `netlify.toml` | Netlify settings (publish `site/`, no caching of JSON) |

## Curve metrics

- **Slope**: log-linear slope of price against months to expiry over the first 6 valid contracts, annualised (%/yr). Positive = contango.
- **12-month spread**: front contract against the same calendar month one year later. Seasonal patterns cancel out, so this drives the risk level when available.
- **z-score**: M1–M4 slope against the same calendar month in the previous 10 years (EIA history for WTI and Henry Hub, plus the site's own history as it builds up).
- Contracts in their delivery month and stale quotes (unchanged for 3 sessions) are left out.

## Run locally

```bash
pip install -r requirements.txt
python scripts/monitor.py --loop --serve 8000     # hourly updates, site on http://localhost:8000
python scripts/monitor.py --no-fetch              # rebuild site files from the database only
```

## Run on GitHub + Netlify

1. Create a GitHub repository and push this folder (generated files are in `.gitignore`).
2. Create a Netlify site without linking it to git (Netlify UI: *Add new site → Deploy manually*, or `npx netlify-cli sites:create`). Note its **Site ID** (Site settings → General).
3. Create a Netlify **personal access token** (User settings → Applications).
4. In the GitHub repository, add two secrets (Settings → Secrets and variables → Actions):
   `NETLIFY_AUTH_TOKEN` and `NETLIFY_SITE_ID`.
5. Start the workflow once by hand (Actions → *Update prices and deploy* → Run workflow). The first run loads the history (a few minutes); after that it runs every hour at :07.

The price database lives in the GitHub Actions cache, so it is not committed to git. If the cache is
ever evicted, the next run reloads the history automatically (hourly history older than a few days is
then lost).

**Note:** Yahoo sometimes rate-limits requests from cloud servers such as GitHub's. If runs fail with
empty downloads, run the updater on your own computer and deploy from there:

```bash
python scripts/monitor.py --once && npx netlify-cli deploy --prod --dir site --no-build
```
