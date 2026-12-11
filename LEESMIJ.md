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

## Tabblad Klantprofiel

Op het tweede tabblad (`#profile`) beschrijft een relatiemanager een klant-archetype: commodity-mix, gemiddelde netto positie (−100% vooruit verkocht tot +100% voorraad), hedge ratio, omvang van het handelsboek en geografie. De pagina beoordeelt de curves van vandaag vanuit die klant, toont een bandbreedte van uitkomsten voor 2 weken en 1 maand (GARCH(1,1) met filtered historical simulation: cash margin op de hedges, resultaat op het niet-afgedekte deel, prijs van de mix) en stelt gesprekspunten voor. Profielen blijven in de browser; Exporteren/Importeren werkt met JSON.

De modellen achter de bandbreedtes staan in `scripts/forecast.py`: GARCH(1,1) voor de prijs en een twee-factormodel (helling, kromming) voor de curve, samen gesimuleerd. Ze worden elk uur opnieuw geschat; de backtest draait wekelijks. Sinds december 2015 werd de 90%-bandbreedte voor de prijs 10,8% (2 weken) en 9,8% (1 maand) van de keren gemist, ook in onrustige periodes rond de 9%; een model met constante volatiliteit miste daar 16%. Zie `README.md` voor de details.

## Online via GitHub Pages

De site staat op https://routeai-rick.github.io/commodity-curve-monitor/. De workflow haalt elk uur nieuwe prijzen op en zet de site online via GitHub Pages (Settings → Pages → Source: GitHub Actions). Voor een publieke repository is dat gratis en zonder limiet op het aantal deploys. Netlify wordt niet meer gebruikt, omdat elke deploy daar credits kost.
