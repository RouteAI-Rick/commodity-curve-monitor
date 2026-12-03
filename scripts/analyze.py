"""
Automated curve assessment (EN/NL) per commodity, from site/snapshot.json.

Used by monitor.py on every update; can also be run on its own:
  python scripts/analyze.py              # reads site/snapshot.json, writes site/commentary.json

Perspective: a bank lending to a physical trader that is long inventory and hedged with short futures.
Two separate risks are scored:

1. Carry risk (level: low / elevated / high) - what rolling the hedge costs or earns.
   The measure is `carry` from the snapshot: the slope over the contracts the trader actually rolls
   through (old-crop contracts for grains and cotton, same-grade contracts for RBOB), the 12-month
   spread for Henry Hub and heating oil (winter premium cancels out), otherwise the slope over M1-M4.
   The next roll (M1->M2, annualised) counts too when it is worse and in the same season window.
     high      carry < -band                 the curve is backwardated: rolling short hedges costs money
     elevated  -band <= carry < hurdle        contango below the cost of carry (financing + storage)
     low       carry >= hurdle                the curve pays for storage and financing
   A low level is raised to elevated when carry fell fast on the same contracts (1 week or 1 month).

2. Margin pressure (level: low / elevated / high) - variation margin on the short hedges.
   A rising front contract means cash margin calls today, while the gain on the stock only comes
   in when it is sold. Scored on the 5-day move of the roll-adjusted front contract in standard
   deviations of its own daily volatility over the past year (margin_z5):
     high >= 2, elevated >= 1, otherwise low. Falling prices do not trigger margin on short hedges.
"""
import json, math, os, sys

LEVEL_TXT = {"en": {"low": "low", "elevated": "elevated", "high": "high"},
             "nl": {"low": "laag", "elevated": "verhoogd", "high": "hoog"}}
SHAPE = {"en": {"contango": "contango", "flat": "flat", "backwardation": "backwardation"},
         "nl": {"contango": "contango", "flat": "vlak", "backwardation": "backwardation"}}
BASIS = {"en": {"season": "slope over the {w} contracts", "spread12": "12-month spread", "slope4": "slope M1–M4"},
         "nl": {"season": "slope over de contracten {w}", "spread12": "12-maandsspread", "slope4": "slope M1–M4"}}
STEP = {"en": {"crop": "old-crop/new-crop step", "grade": "winter/summer-grade step"},
        "nl": {"crop": "stap van oude naar nieuwe oogst", "grade": "stap tussen winter- en zomerkwaliteit"}}


MON = {"en": "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), "nl": "jan feb mrt apr mei jun jul aug sep okt nov dec".split()}


def cl(lbl, lang):
    """'2027-03' -> 'Mar 27'."""
    return f"{MON[lang][int(lbl[5:7]) - 1]} {lbl[2:4]}"


def ok(x):
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x)


def shape(x, band):
    if not ok(x):
        return None
    return "contango" if x > band else "backwardation" if x < -band else "flat"


def num(x, lang, d=1, sign=True):
    s = f"{x:+.{d}f}" if sign else f"{x:.{d}f}"
    s = s.replace("-", "−")
    return s.replace(".", ",") if lang == "nl" else s


def carry_level(carry, band, hurdle):
    return "high" if carry < -band else "elevated" if carry < hurdle else "low"


def margin_level(z):
    if not ok(z):
        return None
    return "high" if z >= 2 else "elevated" if z >= 1 else "low"


def assess_one(c, band, hurdle):
    if not ok(c.get("slope")):
        return None
    raw = shape(c["slope"], band)
    carry = c.get("carry") if ok(c.get("carry")) else c["slope"]
    basis = c.get("carry_basis") or "slope"
    roll1 = c.get("roll1")
    risk_val = min(carry, roll1) if ok(roll1) else carry
    level = carry_level(risk_val, band, hurdle)
    d1w = carry - c["carry_1w_ago"] if ok(c.get("carry_1w_ago")) else None
    d1m = carry - c["carry_1m_ago"] if ok(c.get("carry_1m_ago")) else None
    flattening = (ok(d1m) and d1m < -3 * band) or (ok(d1w) and d1w < -2 * band)
    if flattening and level == "low":
        level = "elevated"
    neu_shape = shape(carry, band)
    season_driven = neu_shape is not None and neu_shape != raw and abs(c["slope"] - carry) > 2 * band
    z = c.get("z_season")
    mz = c.get("margin_z5")
    mlevel = margin_level(mz)
    flags = []
    if season_driven:
        flags.append("seasonal")
    if flattening:
        flags.append("flattening")
    if c.get("stale_contracts"):
        flags.append("stale")
    if ok(z) and abs(z) >= 1.5:
        flags.append("unusual")
    if ok(roll1) and roll1 < carry and carry_level(roll1, band, hurdle) != carry_level(carry, band, hurdle):
        flags.append("front_roll")
    pts = c.get("curve") or []
    dups = [f"{a[0]}/{b[0]}" for a, b in zip(pts, pts[1:]) if a[1] == b[1]]
    if dups:
        flags.append("duplicate")
    step = c.get("season_step")
    n = len(pts)

    out = {}
    for lang in ("en", "nl"):
        S, name = SHAPE[lang], c["name"][lang]
        yr = "%/yr" if lang == "en" else "%/jaar"
        win = c.get("carry_window") or []
        w = f"{cl(win[0], lang)}–{cl(win[-1], lang)}" if win else ""
        btxt = BASIS[lang].get(basis, "slope").format(w=w)
        if lang == "en":
            t = f"{name}: {S[raw]} (slope {num(c['slope'], lang)}{yr} over {n} contracts, M1→M2 {num(c['m1m2'], lang, 2)}%)."
            t += f" Carry for a hedged stock: {num(carry, lang)}{yr} ({btxt})"
            t += "." if basis != "season" or not step else f"; the {STEP[lang][step['kind']]} {cl(step['from'], lang)}→{cl(step['to'], lang)} ({num(step['pct'], lang)}%) is seasonal and left out."
            if "front_roll" in flags:
                t += f" The next roll M1→M2 costs {num(roll1, lang)}{yr} annualised, which drives the level."
            if ok(z) and abs(z) >= 1.5:
                t += f" Compared with the same month in the previous {c.get('season_obs')} years the front is unusually {'steep' if z > 0 else 'flat or inverted'} (z = {num(z, lang)})."
            if ok(d1m):
                t += f" Carry moved {num(d1m, lang)} pp over the past month on the same contracts" + ("; it is eroding quickly." if flattening else ".")
            if c.get("stale_contracts"):
                t += f" Ignored stale quotes for {', '.join(c['stale_contracts'])} (unchanged for 3 sessions, probably not traded)."
            if dups:
                t += f" Identical prices for {', '.join(dups)}: the later month is probably not traded yet and Yahoo repeats a price."
            why = {"high": "rolling short hedges costs money", "elevated": f"carry below the {num(hurdle, lang, 0, False)}%/yr cost of financing and storage",
                   "low": "the curve pays for storage and financing"}[level]
            t += f" Carry risk: {LEVEL_TXT[lang][level]} ({why})."
            if mlevel:
                t += f" Margin pressure: {LEVEL_TXT[lang][mlevel]} (front contract {num(c.get('chg_5d') or 0, lang)}% in 5 days, {num(mz, lang)} σ)."
        else:
            t = f"{name}: {S[raw]} (slope {num(c['slope'], lang)}{yr} over {n} contracten, M1→M2 {num(c['m1m2'], lang, 2)}%)."
            t += f" Carry voor een afgedekte voorraad: {num(carry, lang)}{yr} ({btxt})"
            t += "." if basis != "season" or not step else f"; de {STEP[lang][step['kind']]} {cl(step['from'], lang)}→{cl(step['to'], lang)} ({num(step['pct'], lang)}%) is seizoen en telt niet mee."
            if "front_roll" in flags:
                t += f" De eerstvolgende rol M1→M2 kost {num(roll1, lang)}{yr} op jaarbasis en bepaalt het niveau."
            if ok(z) and abs(z) >= 1.5:
                t += f" Vergeleken met dezelfde maand in de {c.get('season_obs')} jaar ervoor is de voorkant ongewoon {'steil' if z > 0 else 'vlak of omgekeerd'} (z = {num(z, lang)})."
            if ok(d1m):
                t += f" De carry bewoog de afgelopen maand {num(d1m, lang)} pp op dezelfde contracten" + ("; de carry verdwijnt snel." if flattening else ".")
            if c.get("stale_contracts"):
                t += f" Verouderde koersen genegeerd voor {', '.join(c['stale_contracts'])} (3 sessies onveranderd, waarschijnlijk niet verhandeld)."
            if dups:
                t += f" Identieke prijzen voor {', '.join(dups)}: de latere maand wordt waarschijnlijk nog niet verhandeld en Yahoo herhaalt een prijs."
            why = {"high": "rollen van short hedges kost geld", "elevated": f"carry onder de {num(hurdle, lang, 0, False)}%/jaar aan financierings- en opslagkosten",
                   "low": "de curve betaalt opslag en financiering"}[level]
            t += f" Carry-risico: {LEVEL_TXT[lang][level]} ({why})."
            if mlevel:
                t += f" Margin-druk: {LEVEL_TXT[lang][mlevel]} (front-contract {num(c.get('chg_5d') or 0, lang)}% in 5 dagen, {num(mz, lang)} σ)."
        out[lang] = t
    return {"level": level, "margin": mlevel, "shape": raw, "shape_carry": neu_shape, "flags": flags, **out}


def assess(snapshot):
    band = snapshot.get("band", 2.0)
    hurdle = snapshot.get("hurdle", 6.0)
    items = {}
    for root, c in snapshot["commodities"].items():
        a = assess_one(c, band, hurdle)
        if a:
            items[root] = a
    nm = lambda r, lang: snapshot["commodities"][r]["name"][lang]
    names = lambda key, lvl, lang: [nm(r, lang) for r, a in items.items() if a[key] == lvl]
    seas = lambda lang: [nm(r, lang) for r, a in items.items() if "seasonal" in a["flags"]]
    summ = {}
    for lang in ("en", "nl"):
        hi, el, lo, se = names("level", "high", lang), names("level", "elevated", lang), names("level", "low", lang), seas(lang)
        mhi, mel = names("margin", "high", lang), names("margin", "elevated", lang)
        if lang == "en":
            s = f"{len(hi)} of {len(items)} curves signal high carry risk for hedged long positions"
            s += (": " + ", ".join(hi) + "." if hi else ".")
            if el:
                s += " Elevated (carry below the cost of carry): " + ", ".join(el) + "."
            if lo:
                s += " Curve pays for storage: " + ", ".join(lo) + "."
            if mhi or mel:
                s += " Margin pressure from rising prices: " + ", ".join([x + " (high)" for x in mhi] + mel) + "."
            if se:
                s += " Headline slope distorted by season (carry measure used instead): " + ", ".join(se) + "."
        else:
            s = f"{len(hi)} van {len(items)} curves geven een hoog carry-risico voor afgedekte long posities"
            s += (": " + ", ".join(hi) + "." if hi else ".")
            if el:
                s += " Verhoogd (carry onder de kosten van opslag en financiering): " + ", ".join(el) + "."
            if lo:
                s += " Curve betaalt de opslag: " + ", ".join(lo) + "."
            if mhi or mel:
                s += " Margin-druk door stijgende prijzen: " + ", ".join([x + " (hoog)" for x in mhi] + mel) + "."
            if se:
                s += " Slope vertekend door seizoen (carry-maatstaf gebruikt): " + ", ".join(se) + "."
        summ[lang] = s
    return {"generated": snapshot.get("generated"), "band": band, "hurdle": hurdle, "summary": summ, "items": items}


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
