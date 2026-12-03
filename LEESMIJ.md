# Commodity Curve Monitor (Nederlands)

Volgt de prijzen van energie- en agri-futures en de vorm van de futures-curve, bekeken vanuit het kredietrisico van een bank die fysieke commodity traders financiert. Het is een persoonlijke pilot met data van Yahoo Finance; volledige uitleg staat in `README.md`.

## Lokaal draaien

```bash
pip install -r requirements.txt
python scripts/monitor.py --loop --serve 8000
```

Open daarna http://localhost:8000. Het script werkt elk uur bij (om :05). Met de knop rechtsboven wissel je tussen Engels en Nederlands; Engels is de standaard.

## Wat er elk uur gebeurt

1. Prijzen van front-month futures en losse contractmaanden ophalen. Dat zijn 14 commodities met een curve, plus TTF (alleen front-month).
2. Opslaan in `data/monitor.db`.
3. Per commodity berekenen: front-contract en dagverandering op dat contract, slope, 12-maandsspread, carry (zonder de stap naar de nieuwe oogst of naar zomerbenzine), M1→M2, seizoens-z-score, margin-druk en verouderde koersen.
4. `analyze.py` schrijft per commodity een korte beoordeling met carry-risico en margin-druk, in het Engels en Nederlands.
5. Elke werkdag om 07:37 schrijft Claude een analistennotitie (`site/analyst_note.json`), zie `docs/analyst_task.md`.

## Online via GitHub Pages

De site staat op https://routeai-rick.github.io/commodity-curve-monitor/. De workflow haalt elk uur nieuwe prijzen op en zet de site online via GitHub Pages (Settings → Pages → Source: GitHub Actions). Voor een publieke repository is dat gratis en zonder limiet op het aantal deploys. Netlify wordt niet meer gebruikt, omdat elke deploy daar credits kost.
