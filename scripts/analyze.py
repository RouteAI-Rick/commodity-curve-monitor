"""
Automated curve assessment (EN/NL) per commodity, from site/snapshot.json.

Used by monitor.py on every update; can also be run on its own:
  python scripts/analyze.py              # reads site/snapshot.json, writes site/commentary.json

Risk perspective: a physical trader that is long inventory and hedged with short futures.
  backwardation  -> rolling short hedges costs money and a rising front month triggers margin calls -> high
  flat           -> little carry left, small buffer against a flip                                -> elevated
  contango       -> rolling earns carry, storage is financed by the curve                         -> low
The seasonally neutral 12-month spread is used for the risk level when available, so that a
normal winter premium (gas, heating oil) or harvest pattern (grains) is not read as scarcity.
"""
import json, math, os, sys

LEVELS = ["low", "elevated", "high"]
LEVEL_TXT = {"en": {"low": "low", "elevated": "elevated", "high": "high"},
             "nl": {"low": "laag", "elevated": "verhoogd", "high": "hoog"}}
SHAPE = {"en": {"contango": "contango", "flat": "flat", "backwardation": "backwardation"},
         "nl": {"contango": "contango", "flat": "vlak", "backwardation": "backwardation"}}


def ok(x):
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x)


def shape(x, band):
    if not ok(x):
        return None
    return "contango" if x > band else "backwardation" if x < -band else "flat"


def f1(x):
    return f"{x:+.1f}".replace("-", "−")


def nlnum(s):
    return s.replace(".", ",")


def assess_one(c, band):
    if not ok(c.get("slope")):
        return None
    raw = shape(c["slope"], band)
    neu = shape(c.get("spread12"), band)
    basis = neu or raw
    level = {"backwardation": "high", "flat": "elevated", "contango": "low"}[basis]
    d1w = c["slope"] - c["slope_1w_ago"] if ok(c.get("slope_1w_ago")) else None
    d1m = c["slope"] - c["slope_1m_ago"] if ok(c.get("slope_1m_ago")) else None
    flattening = (ok(d1m) and d1m < -2 * band) or (ok(d1w) and d1w < -2 * band)
    if flattening and level == "low":
        level = "elevated"
    season_driven = neu is not None and neu != raw and abs(c["slope"] - c["spread12"]) > 2 * band
    z = c.get("z_season")
    n = len(c.get("curve") or [])
    flags = []
    if season_driven:
        flags.append("seasonal")
    if flattening:
        flags.append("flattening")
    if c.get("stale_contracts"):
        flags.append("stale")
    if ok(z) and abs(z) >= 1.5:
        flags.append("unusual")
    pts = c.get("curve") or []
    dups = [f"{a[0]}/{b[0]}" for a, b in zip(pts, pts[1:]) if a[1] == b[1]]
    if dups:
        flags.append("duplicate")

    m12 = f"{c['m1m2']:+.2f}".replace("-", "−")
    zs = f"{z:+.1f}".replace("-", "−") if ok(z) else ""
    out = {}
    for lang in ("en", "nl"):
        S = SHAPE[lang]
        name = c["name"][lang]
        if lang == "en":
            t = f"{name}: {S[raw]} (slope {f1(c['slope'])}%/yr over {n} contracts, M1→M2 {m12}%)."
            if neu:
                t += f" The seasonally neutral 12-month spread is {f1(c['spread12'])}% ({S[neu]})."
                if season_driven:
                    t += f" The headline slope is distorted by seasonal or front-month effects; {S[neu]} is the better read."
            if ok(z) and abs(z) >= 1.5:
                t += f" Compared with the same month in the previous {c.get('season_obs')} years the front of the curve is unusually {'steep' if z > 0 else 'flat or inverted'} (z = {zs})."
            if ok(d1m):
                t += f" Over the past month the slope moved {f1(d1m)} pp" + ("; the carry is eroding quickly." if flattening else ".")
            if c.get("stale_contracts"):
                t += f" Ignored stale quotes for {', '.join(c['stale_contracts'])} (unchanged for 3 sessions, probably not traded)."
            if dups:
                t += f" Identical prices for {', '.join(dups)}: the later month is probably not traded yet and Yahoo repeats a price, so treat that part of the curve with care."
            why = {"high": "roll costs and margin calls on short hedges", "elevated": "little carry left as a buffer",
                   "low": "rolling hedges earns carry"}[level]
            t += f" Risk for long-physical traders with short hedges: {LEVEL_TXT[lang][level]} ({why})."
        else:
            t = f"{name}: {S[raw]} (slope {nlnum(f1(c['slope']))}%/jaar over {n} contracten, M1→M2 {nlnum(m12)}%)."
            if neu:
                t += f" De seizoensneutrale 12-maandsspread is {nlnum(f1(c['spread12']))}% ({S[neu]})."
                if season_driven:
                    t += f" De slope wordt vertekend door seizoens- of front-maandeffecten; {S[neu]} is de betere lezing."
            if ok(z) and abs(z) >= 1.5:
                t += f" Vergeleken met dezelfde maand in de {c.get('season_obs')} jaar ervoor is de voorkant van de curve ongewoon {'steil' if z > 0 else 'vlak of omgekeerd'} (z = {nlnum(zs)})."
            if ok(d1m):
                t += f" De slope bewoog de afgelopen maand {nlnum(f1(d1m))} pp" + ("; de carry verdwijnt snel." if flattening else ".")
            if c.get("stale_contracts"):
                t += f" Verouderde koersen genegeerd voor {', '.join(c['stale_contracts'])} (3 sessies onveranderd, waarschijnlijk niet verhandeld)."
            if dups:
                t += f" Identieke prijzen voor {', '.join(dups)}: de latere maand is waarschijnlijk nog niet verhandeld en Yahoo herhaalt een prijs; lees dat deel van de curve met voorzichtigheid."
            why = {"high": "rolkosten en margin calls op short hedges", "elevated": "weinig carry als buffer",
                   "low": "rollen van hedges levert carry op"}[level]
            t += f" Risico voor traders die long fysiek en short futures zitten: {LEVEL_TXT[lang][level]} ({why})."
        out[lang] = t
    return {"level": level, "shape": raw, "shape_seasonal": neu, "flags": flags, **out}


def assess(snapshot):
    band = snapshot.get("band", 3.0)
    items = {}
    for root, c in snapshot["commodities"].items():
        a = assess_one(c, band)
        if a:
            items[root] = a
    names = lambda lvl, lang: [snapshot["commodities"][r]["name"][lang] for r, a in items.items() if a["level"] == lvl]
    seas = lambda lang: [snapshot["commodities"][r]["name"][lang] for r, a in items.items() if "seasonal" in a["flags"]]
    summ = {}
    for lang in ("en", "nl"):
        hi, el, lo, se = names("high", lang), names("elevated", lang), names("low", lang), seas(lang)
        if lang == "en":
            s = f"{len(hi)} of {len(items)} curves signal high roll and margin risk for hedged long positions"
            s += (": " + ", ".join(hi) + "." if hi else ".")
            if el:
                s += " Elevated: " + ", ".join(el) + "."
            if lo:
                s += " Comfortable contango: " + ", ".join(lo) + "."
            if se:
                s += " Headline slope distorted by seasonal or front-month effects (12-month spread used instead): " + ", ".join(se) + "."
        else:
            s = f"{len(hi)} van {len(items)} curves geven een hoog rol- en margin-risico voor afgedekte long posities"
            s += (": " + ", ".join(hi) + "." if hi else ".")
            if el:
                s += " Verhoogd: " + ", ".join(el) + "."
            if lo:
                s += " Ruime contango: " + ", ".join(lo) + "."
            if se:
                s += " Slope vertekend door seizoens- of front-maandeffecten (12-maandsspread gebruikt): " + ", ".join(se) + "."
        summ[lang] = s
    return {"generated": snapshot.get("generated"), "band": band, "summary": summ, "items": items}


if __name__ == "__main__":
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    site = os.path.join(root, "site")
    snap = json.load(open(os.path.join(site, "snapshot.json"), encoding="utf-8"))
    res = assess(snap)
    with open(os.path.join(site, "commentary.json"), "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    lang = sys.argv[1] if len(sys.argv) > 1 else "en"
    print(res["summary"][lang])
    for r, a in res["items"].items():
        print("-", a[lang])
