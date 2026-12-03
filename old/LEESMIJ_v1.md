# Commodity Curve Monitor: uurlijkse updater

Elk uur haalt `monitor.py` via Yahoo Finance de prijzen op van front-month futures en losse contractmaanden. Het gaat om energie (WTI, Brent, Henry Hub, heating oil, RBOB en TTF front-month) en agri (tarwe, maïs, soja, sojaolie, sojameel, koffie, cacao, suiker en katoen). Het script slaat alles op in `monitor.db`, berekent per commodity de curve-slope en de classificatie, en werkt `site/data.json` bij. De website in `site/` ververst zichzelf elke 5 minuten.

## Eenmalig installeren

```
pip install yfinance pandas
```

## Starten

```
python monitor.py --loop --serve 8000
```

Open daarna **http://localhost:8000**. De eerste run haalt de historie op en duurt een paar minuten. Daarna volgt elk uur (om :05) een korte update. Stoppen doe je met Ctrl+C.

## Automatisch laten draaien

- **Windows (Taakplanner):** maak een taak "Bij aanmelden" met als actie `pythonw.exe` en als argumenten `C:\pad\naar\monitor.py --loop --serve 8000`.
- **Mac/Linux:** zet in `crontab -e` de regel `@reboot cd /pad/naar/commodity_monitor && python3 monitor.py --loop --serve 8000`. Je kunt ook elk uur `python3 monitor.py --once` laten draaien en de map `site/` met een webserver naar keuze aanbieden.

De computer moet aan staan; gemiste uren worden bij de volgende run aangevuld (tot 2 dagen terug).

## Opties

| Optie | Betekenis |
|---|---|
| `--band 3` | Vlakke band in %/jaar voor de classificatie contango, vlak of backwardation |
| `--contracts 6` | Aantal contracten in de curve |
| `--dir pad` | Map voor de database en de site |
| `--once` | Eén update en stoppen (voor Taakplanner of cron) |

## Goed om te weten

- Yahoo-data is bedoeld voor persoonlijk gebruik en is indicatief: deels vertraagd en geen officiële settlement.
- Uurdata wordt 90 dagen bewaard; de daghistorie blijft groeien.
- Contractmaanden rollen automatisch mee met de kalender.
- Geeft Yahoo voor een ticker geen data, dan slaat het script die over en gaat het verder.
