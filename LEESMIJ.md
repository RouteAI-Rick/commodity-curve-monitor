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
3. Per commodity berekenen: slope, 12-maandsspread (seizoensneutraal), M1→M2, seizoens-z-score en verouderde koersen.
4. `analyze.py` schrijft per commodity een korte beoordeling met risiconiveau, in het Engels en Nederlands.
5. Elke werkdag om 07:37 schrijft Claude een analistennotitie (`site/analyst_note.json`), zie `docs/analyst_task.md`.

## Online via GitHub en Netlify

De stappen staan in `README.md`, onder "Run on GitHub + Netlify". Kort samengevat:
1. Zet de map in een GitHub-repository.
2. Maak een Netlify-site aan.
3. Zet `NETLIFY_AUTH_TOKEN` en `NETLIFY_SITE_ID` als secrets in GitHub.

De workflow haalt daarna elk uur nieuwe prijzen op en zet de site online.
