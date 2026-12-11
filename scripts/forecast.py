"""
Commodity Curve Monitor - range-of-outcomes model and its backtest

Reads site/data.json (written by monitor.py) and writes site/forecast.json, which the
Client profile tab uses to simulate 2-week and 1-month outcomes for a client's commodity mix.

Price model (per commodity)
  Daily log returns of the front contract: roll-adjusted contract data where available (about a
  year), before that Yahoo's continuous series with the contract-roll days removed. A roll day
  is the largest move inside a window around each contract's roll date (ROLL_RULES in
  monitor.py), and only when that move is unusual (> ROLL_Z robust sigmas). Genuine shocks
  outside roll windows stay in, so the tails are not cut off.
  GARCH(1,1) with variance targeting, fitted by Gaussian quasi-likelihood on the last 5 years.
  Simulation (in the browser): filtered historical simulation - whole days of standardised
  residuals are drawn from history, which keeps fat tails and the co-movement of commodities.

Curve model (per commodity with curve history)
  Shape of the curve: annualised log spread of each later contract against the front contract.
  Two factors (principal components of the shape: slope and curvature). Over 2-4 weeks they are
  simulated as a random walk with shocks scaled by their own EWMA volatility (curve volatility
  comes in waves, like price volatility). Each shock is linked to the same-day price shock (beta),
  so a price spike comes with a move towards backwardation, as it does in tight markets.
  (A mean-reverting AR(1) version with constant volatility gave ranges that were too narrow and
  misses that clustered in the backtest.) Shocks are widened by CURVE_SCALE = 1.1, chosen on the
  EIA history 1990-2024 and checked out-of-sample on the site's own daily curves.

Backtest (python scripts/forecast.py --backtest)
  Rolling origins every 21 trading days since BT_START, refit every 3 origins on the previous
  5 years only (no look-ahead). For each origin: the 90% range for 10 and 21 trading days,
  then whether the realised move fell outside. A well-calibrated range is missed 10% of the time,
  with misses not clustered (Kupiec and Christoffersen tests).

Usage
  python scripts/forecast.py               # fit models, write site/forecast.json (reuses data/backtest.json)
  python scripts/forecast.py --backtest    # also re-run the backtest (about a minute), write data/backtest.json
  python scripts/forecast.py --backtest-days 7   # re-run it only when the saved one is older than 7 days
"""
import argparse, datetime as dt, json, math, os, sys

import numpy as np
from scipy.signal import lfilter
from scipy.stats import chi2

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(SCRIPTS)
sys.path.insert(0, SCRIPTS)
import monitor  # noqa: E402  (calendar rules)

FIT_YEARS = 5
ROLL_Z = 3.0
BT_START = "2015-12-01"
BT_STEP = 21
BT_REFIT = 3
NSIM = 2000
CURVE_LAM = 0.97          # EWMA decay for curve-shape volatility (daily)
CURVE_SCALE = 1.1         # widening of curve shocks, set on EIA 1990-2024 (WTI, Henry Hub); checked on the site's own daily curves
H2W, H1M = 10, 21
TTF_RULE = ("bd_before_first_bd", 2)   # ICE TTF futures expire 2 business days before the delivery month


# ---------- data ----------
def _d(s):
    return dt.date.fromisoformat(s[:10])


def roll_windows(root, first, last):
    """(start, end) date windows in which Yahoo's continuous series can switch contract."""
    if root in monitor.COMMODITIES:
        months = monitor.COMMODITIES[root][5]
        group = monitor.COMMODITIES[root][3]
    else:
        months, group = monitor.ALL, "energy"
    out = []
    for y in range(first.year - 1, last.year + 2):
        for m in months:
            e = y * 12 + m - 1
            if root in monitor.ROLL_RULES:
                r = monitor.last_in_curve(root, e)
            else:  # TTF
                d = monitor._month_start(e)
                while not monitor._bd(d):
                    d += dt.timedelta(days=1)
                r = monitor._prev_bd(d, TTF_RULE[1])
            if group == "energy":
                out.append((monitor._prev_bd(r, 1), r + dt.timedelta(days=5)))
            else:  # agri: Yahoo moves on somewhere between first notice and the end of the delivery month
                out.append((monitor._prev_bd(r, 2), monitor._last_bd(e)))
    return out


def clean_returns(D, root):
    """Daily log returns of the front contract with roll days removed.
    Returns (dates[list str], returns[np.array], n_removed)."""
    raw = D["daily"].get(root)
    if not raw or len(raw["d"]) < 100:
        return [], np.array([]), 0
    d, v = raw["d"], raw["v"]
    rd, rr = [], []
    for i in range(1, len(d)):
        if v[i] > 0 and v[i - 1] > 0 and (_d(d[i]) - _d(d[i - 1])).days <= 7:
            rd.append(d[i]); rr.append(math.log(v[i] / v[i - 1]))
    rr = np.array(rr)
    # robust daily sigma: 60-day median absolute return
    a = np.abs(rr)
    sig = np.array([1.4826 * np.median(a[max(0, i - 60):i]) if i > 10 else np.nan for i in range(len(a))])
    sig = np.where(np.isfinite(sig) & (sig > 0), sig, np.nanmedian(a) * 1.4826)
    z = a / sig
    drop = set()
    dd = [_d(x) for x in rd]
    idx = 0
    for ws, we in roll_windows(root, dd[0], dd[-1]):
        while idx < len(dd) and dd[idx] < ws:
            idx += 1
        j, best = idx, None
        while j < len(dd) and dd[j] <= we:
            if best is None or z[j] > z[best]:
                best = j
            j += 1
        if best is not None and z[best] > ROLL_Z:
            drop.add(best)
    keep = [i for i in range(len(rd)) if i not in drop]
    dates = [rd[i] for i in keep]
    rets = rr[keep]
    # the last year: exact same-contract returns from the roll-adjusted series
    adj = D.get("adj", {}).get(root)
    if adj and len(adj["d"]) > 20:
        a0 = adj["d"][0]
        cut = [i for i, x in enumerate(dates) if x <= a0]
        dates = [dates[i] for i in cut]
        rets = rets[cut]
        ad, av = adj["d"], adj["v"]
        extra_d, extra_r = [], []
        for i in range(1, len(ad)):
            if av[i] > 0 and av[i - 1] > 0:
                extra_d.append(ad[i]); extra_r.append(math.log(av[i] / av[i - 1]))
        dates += extra_d
        rets = np.concatenate([rets, np.array(extra_r)])
    return dates, rets, len(drop)


# ---------- GARCH(1,1), variance targeting ----------
def _cond_var(e, w, a, b, vl):
    """h[t] = w + a e[t-1]^2 + b h[t-1], h[0] = vl; returns h (len n) and h_next."""
    n = len(e)
    u = w + a * e[:-1] ** 2
    h = np.empty(n)
    h[0] = vl
    if n > 1:
        h[1:], _ = lfilter([1.0], [1.0, -b], u, zi=[b * vl])
    return h, w + a * e[-1] ** 2 + b * h[-1]


def _nelder(f, x0, it=250):
    S = [np.array(x0, float), np.array([x0[0] + .6, x0[1]]), np.array([x0[0], x0[1] + .6])]
    F = [f(x) for x in S]
    for _ in range(it):
        o = np.argsort(F); S = [S[i] for i in o]; F = [F[i] for i in o]
        c = (S[0] + S[1]) / 2
        at = lambda q: c + q * (S[2] - c)
        r = at(-1); fr = f(r)
        if fr < F[0]:
            e = at(-2); fe = f(e)
            S[2], F[2] = (e, fe) if fe < fr else (r, fr)
        elif fr < F[1]:
            S[2], F[2] = r, fr
        else:
            ct = at(.5); fc = f(ct)
            if fc < F[2]:
                S[2], F[2] = ct, fc
            else:
                S[1] = (S[0] + S[1]) / 2; F[1] = f(S[1])
                S[2] = (S[0] + S[2]) / 2; F[2] = f(S[2])
        if abs(F[2] - F[0]) < 1e-8:
            break
    return S[int(np.argmin(F))]


def garch_fit(x):
    x = np.asarray(x, float)
    mu = x.mean(); e = x - mu; vl = float(np.mean(e * e))
    sg = lambda u: 1 / (1 + math.exp(-u))

    def nll(u):
        P = .999 * sg(u[0]); s = sg(u[1])
        h, _ = _cond_var(e, vl * (1 - P), P * s, P * (1 - s), vl)
        return float(np.sum(np.log(h) + e * e / h))
    u = _nelder(nll, [2.5, -2.0])
    P = .999 * sg(u[0]); s = sg(u[1])
    a, b, w = P * s, P * (1 - s), vl * (1 - P)
    h, hn = _cond_var(e, w, a, b, vl)
    return {"mu": mu, "vl": vl, "a": a, "b": b, "w": w, "h": h, "h_next": hn, "z": e / np.sqrt(h)}


def fhs(params, h1, pool, hmax, n=NSIM, rng=None):
    """Univariate filtered historical simulation: cumulative log returns, shape (n, hmax)."""
    rng = rng or np.random.default_rng(1)
    h = np.full(n, h1)
    cum = np.zeros(n); out = np.empty((n, hmax))
    for t in range(hmax):
        z = pool[rng.integers(0, len(pool), n)]
        x = np.sqrt(h) * z
        cum += x; out[:, t] = cum
        h = params["w"] + params["a"] * x * x + params["b"] * h
    return out


# ---------- curve factors ----------
def curve_obs(D, root):
    """Daily curves as (date, [(month index, log price)]) from data.json."""
    c = D["curves"]["daily"].get(root)
    if not c:
        return []
    out = []
    for d, s in zip(c["d"], c["curve"]):
        if not s:
            continue
        pts = []
        for item in s.split(";"):
            lab, p = item.split(":")
            p = float(p)
            if p > 0:
                pts.append((int(lab[:4]) * 12 + int(lab[5:7]) - 1, math.log(p)))
        if len(pts) >= 3:
            out.append((d, pts))
    return out


def shape_of(pts, k):
    """Annualised log spread (%/yr) of contracts 2..k+1 against the front, by position."""
    e0, l0 = pts[0]
    return [(l - l0) / (e - e0) * 1200 if e > e0 else np.nan for e, l in pts[1:k + 1]]


def ewma_scale(dF, lam):
    """Causal EWMA volatility of factor changes (one scale for all factors).
    Returns sigma before each row and sigma for the next day."""
    v = float(np.mean(dF ** 2)); sd = np.empty(len(dF))
    for i, r in enumerate(dF):
        sd[i] = math.sqrt(v); v = lam * v + (1 - lam) * float(np.mean(r ** 2))
    return sd, math.sqrt(v)


def curve_model(D, root, price_dates, price_z, lam=CURVE_LAM, nf=2):
    """Curve shape = annualised log spreads of contracts 2..k+1 vs the front (by position).
    Two principal-component factors, random walk over the horizon, shocks scaled by their own
    EWMA volatility and linked to the same-day price shock (beta)."""
    obs = curve_obs(D, root)
    if len(obs) < 120:
        return None
    k = min(5, min(len(p) for _, p in obs[-60:]) - 1)
    if k < 2:
        return None
    obs = [(d, p) for d, p in obs if len(p) >= k + 1]
    S = np.array([shape_of(p, k) for _, p in obs])
    ok = np.all(np.isfinite(S), axis=1)
    obs = [obs[i] for i in range(len(obs)) if ok[i]]; S = S[ok]
    mu = S.mean(axis=0); X = S - mu
    _, sv, Vt = np.linalg.svd(X, full_matrices=False)
    nf = min(nf, k); V = Vt[:nf].T; F = X @ V
    expl = float((sv[:nf] ** 2).sum() / (sv ** 2).sum())
    dF = np.diff(F, axis=0); dd = [d for d, _ in obs[1:]]
    sd, s_now = ewma_scale(dF, lam)
    U = dF / sd[:, None]
    zmap = dict(zip(price_dates, price_z)); zz = np.array([zmap.get(d, np.nan) for d in dd]); m = np.isfinite(zz)
    beta = [float(np.dot(zz[m], U[m, j]) / np.dot(zz[m], zz[m])) if m.sum() > 30 else 0.0 for j in range(nf)]
    nu = U - np.outer(np.where(m, zz, 0), beta)
    r0 = X[-1] - V @ F[-1]   # part of today's shape outside the two factors; kept so the simulation starts from today's curve
    return {"k": k, "mu": mu, "V": V, "f_now": F[-1], "s_now": s_now, "s_med": float(np.median(sd)), "lam": lam, "beta": beta,
            "nu": nu, "r0": r0, "expl": expl, "n": len(F)}


# ---------- tests ----------
def kupiec(x, n, p=.10):
    if n == 0:
        return None
    ph = x / n
    l0 = (n - x) * math.log(1 - p) + x * math.log(p)
    l1 = (n - x) * math.log(1 - ph) if ph < 1 else 0
    l1 += x * math.log(ph) if ph > 0 else 0
    return float(chi2.sf(-2 * (l0 - l1), 1))


def christoffersen(hits):
    h = [int(x) for x in hits]
    n00 = n01 = n10 = n11 = 0
    for a, b in zip(h[:-1], h[1:]):
        n00 += a == 0 and b == 0; n01 += a == 0 and b == 1; n10 += a == 1 and b == 0; n11 += a == 1 and b == 1
    if n01 + n11 == 0 or n00 + n10 == 0:
        return None
    p01 = n01 / max(1, n00 + n01); p11 = n11 / max(1, n10 + n11); p = (n01 + n11) / (n00 + n01 + n10 + n11)
    L = lambda q, a, b: (a * math.log(1 - q) if a and q < 1 else 0) + (b * math.log(q) if b and q > 0 else 0)
    lr = -2 * (L(p, n00 + n10, n01 + n11) - L(p01, n00, n01) - L(p11, n10, n11))
    return float(chi2.sf(lr, 1))


def backtest_price(D, root, variant="garch"):
    """variant: 'garch' (this model), 'capped' (previous browser model: no roll removal, 5-sigma cap),
    'const' (normal distribution with last year's volatility)."""
    dates, r, _ = clean_returns(D, root)
    if variant == "capped":
        raw = D["daily"][root]
        rd, rr = [], []
        for i in range(1, len(raw["d"])):
            v0, v1 = raw["v"][i - 1], raw["v"][i]
            if v0 > 0 and v1 > 0:
                rd.append(raw["d"][i]); rr.append(math.log(v1 / v0))
        rr = np.array(rr); a = np.abs(rr)
        cap = np.array([5 * 1.4826 * np.median(a[max(0, i - 60):i + 1]) for i in range(len(a))])
        fit_d, fit_r = rd, np.clip(rr, -cap, cap)
    else:
        fit_d, fit_r = dates, r
    fidx = {d: i for i, d in enumerate(fit_d)}
    n = len(dates)
    start = next((i for i, d in enumerate(dates) if d >= BT_START), None)
    if start is None or n - start < 60:
        return None
    rng = np.random.default_rng(7)
    rows, params = [], None
    for c, o in enumerate(range(start, n - H1M, BT_STEP)):
        od = dates[o]
        # model inputs strictly before the origin (origin day = last known close)
        fi = fidx.get(od)
        if fi is None:
            fi = max(i for i, d in enumerate(fit_d) if d <= od)
        lo = next(i for i, d in enumerate(fit_d) if d >= (_d(od) - dt.timedelta(days=round(FIT_YEARS * 365.25))).isoformat())
        x = fit_r[lo:fi + 1]
        if len(x) < 500:
            continue
        real = {h: float(r[o + 1:o + 1 + h].sum()) for h in (H2W, H1M)}
        ri = dates.index(od)
        reg = float(np.std(r[ri - 20:ri + 1]) / np.std(r[ri - 251:ri + 1]))  # recent vs 1-year volatility
        if variant == "const":
            sd = float(np.std(x[-252:], ddof=1))
            q = {h: (-1.6449 * sd * math.sqrt(h), 1.6449 * sd * math.sqrt(h)) for h in (H2W, H1M)}
            pit = {h: float(0.5 * (1 + math.erf(real[h] / (sd * math.sqrt(2 * h))))) for h in (H2W, H1M)}
        else:
            if params is None or c % BT_REFIT == 0:
                params = garch_fit(x)
                pool = params["z"]
            e = x - params["mu"]
            _, hn = _cond_var(e, params["w"], params["a"], params["b"], params["vl"])
            sim = fhs(params, hn, pool, H1M, rng=rng)
            q, pit = {}, {}
            for h in (H2W, H1M):
                s = sim[:, h - 1]
                q[h] = (float(np.quantile(s, .05)), float(np.quantile(s, .95)))
                pit[h] = float((s < real[h]).mean())
        rows.append({"d": od, "reg": reg, **{f"lo{h}": q[h][0] for h in q}, **{f"hi{h}": q[h][1] for h in q},
                     **{f"r{h}": real[h] for h in real}, **{f"pit{h}": pit[h] for h in pit}})
    return rows


def summarise(rows):
    out = {}
    for h in (H2W, H1M):
        hits = [not (x[f"lo{h}"] <= x[f"r{h}"] <= x[f"hi{h}"]) for x in rows]
        lo = sum(x[f"r{h}"] < x[f"lo{h}"] for x in rows); hi = sum(x[f"r{h}"] > x[f"hi{h}"] for x in rows)
        n, k = len(hits), sum(hits)
        width = float(np.median([x[f"hi{h}"] - x[f"lo{h}"] for x in rows])) * 100
        out[str(h)] = {"n": n, "miss": k, "miss_pct": round(100 * k / n, 1) if n else None, "below": lo, "above": hi,
                       "p_kupiec": round(kupiec(k, n), 3) if n else None,
                       "p_indep": (lambda v: None if v is None else round(v, 3))(christoffersen(hits)),
                       "width_pct": round(width, 1)}
        # interval (Winkler) score: width plus a penalty for misses; lower is better
        a = .10
        ws = [x[f"hi{h}"] - x[f"lo{h}"] + 2 / a * max(0, x[f"lo{h}"] - x[f"r{h}"]) + 2 / a * max(0, x[f"r{h}"] - x[f"hi{h}"]) for x in rows]
        out[str(h)]["score"] = round(float(np.mean(ws)) * 100, 2)
        for lab, sel in (("calm", lambda x: x["reg"] < .8), ("turbulent", lambda x: x["reg"] > 1.25)):
            rr = [x for x in rows if sel(x)]
            if rr:
                m = sum(not (x[f"lo{h}"] <= x[f"r{h}"] <= x[f"hi{h}"]) for x in rr)
                out[str(h)][lab] = {"n": len(rr), "miss_pct": round(100 * m / len(rr), 1)}
    return out


def run_backtest(D, roots, variants=("garch", "capped", "const")):
    res = {"generated": dt.datetime.now().strftime("%Y-%m-%dT%H:%M"), "start": BT_START, "step": BT_STEP,
           "variants": list(variants), "items": {}, "pooled": {}, "pit": {}}
    pooled = {v: [] for v in variants}
    for root in roots:
        res["items"][root] = {}
        for v in variants:
            rows = backtest_price(D, root, v)
            if not rows:
                continue
            res["items"][root][v] = summarise(rows)
            pooled[v] += rows
            if v == "garch":
                res["pit"][root] = [round(x[f"pit{H1M}"], 3) for x in rows]
            print(f"{root:4s} {v:7s} " + "  ".join(
                f"{h}d miss {s['miss_pct']:5.1f}% ({s['below']}↓/{s['above']}↑ of {s['n']}) pK={s['p_kupiec']} pI={s['p_indep']} w={s['width_pct']}%"
                for h, s in res["items"][root][v].items()), flush=True)
    for v in variants:
        if pooled[v]:
            res["pooled"][v] = summarise(pooled[v])
    return res


# ---------- curve backtests ----------
def slope_from_shape(s, x):
    """Log-linear slope (%/yr) through the front (0,0) and later contracts at month offsets x with
    annualised spreads s."""
    x = np.asarray(x, float); y = np.asarray(s) * x / 1200
    X = np.concatenate([[0.0], x]); Y = np.concatenate([np.zeros(y.shape[:-1] + (1,)), y], axis=-1) if y.ndim > 1 else np.concatenate([[0.0], y])
    xm = X.mean()
    return 1200 * ((Y - Y.mean(axis=-1, keepdims=True)) * (X - xm)).sum(axis=-1) / ((X - xm) ** 2).sum()


def _factor_fit(S, nf=2):
    mu = S.mean(axis=0); X = S - mu
    _, _, Vt = np.linalg.svd(X, full_matrices=False)
    V = Vt[:nf].T; F = X @ V
    return mu, V, np.diff(F, axis=0), F[-1]


def _sim_rw(f0, dF, h, lam, n=NSIM, rng=None):
    """Random-walk factors with EWMA-filtered bootstrapped shocks; returns list of (n, nf) per day."""
    rng = rng or np.random.default_rng(3)
    sd, s_now = ewma_scale(dF, lam); Z = dF / sd[:, None]
    f = np.tile(f0, (n, 1)).astype(float); v = np.full(n, s_now ** 2); out = []
    for _ in range(h):
        e = CURVE_SCALE * np.sqrt(v)[:, None] * Z[rng.integers(0, len(Z), n)]
        f = f + e; v = lam * v + (1 - lam) * np.mean(e ** 2, axis=1); out.append(f.copy())
    return out


def backtest_curve_daily(D, root, min_fit=120, step=5):
    """Walk-forward on the site's own daily curves (about a year, so few and overlapping windows)."""
    obs = curve_obs(D, root)
    if len(obs) < min_fit + H1M + 20:
        return None
    k = min(5, min(len(p) for _, p in obs) - 1)
    S = np.array([shape_of(p, k) for _, p in obs]); X = [[e - p[0][0] for e, _ in p[1:k + 1]] for _, p in obs]
    sl = np.array([slope_from_shape(S[i], X[i]) for i in range(len(S))])
    rng = np.random.default_rng(5); rows = []
    for o in range(min_fit, len(obs) - H2W, step):
        mu, V, dF, f0 = _factor_fit(S[:o + 1])
        paths = _sim_rw(f0, dF, H1M, CURVE_LAM, rng=rng)
        row = {"d": obs[o][0]}
        for h in (H2W, H1M):
            if o + h < len(obs):
                sim = slope_from_shape(mu + paths[h - 1] @ V.T, X[o])
                row[f"lo{h}"], row[f"hi{h}"] = float(np.quantile(sim, .05)), float(np.quantile(sim, .95))
                row[f"r{h}"] = float(sl[o + h])
        rows.append(row)
    out = {}
    for h in (H2W, H1M):
        rr = [x for x in rows if f"r{h}" in x]
        m = sum(not (x[f"lo{h}"] <= x[f"r{h}"] <= x[f"hi{h}"]) for x in rr)
        out[str(h)] = {"n": len(rr), "miss": m, "miss_pct": round(100 * m / len(rr), 1) if rr else None,
                       "width": round(float(np.median([x[f"hi{h}"] - x[f"lo{h}"] for x in rr])), 2) if rr else None}
    out["from"], out["to"] = rows[0]["d"], rows[-1]["d"]
    return out


def backtest_curve_eia(root, window=60, lam=0.7):
    """Same model on EIA monthly averages of contracts 1-4 (WTI, Henry Hub), one month ahead."""
    e = json.load(open(os.path.join(ROOT, "data", "eia_curves.json")))[root]
    m, c = e["m"], np.array(e["c"], float)
    ok = np.all(c > 0, axis=1); m = [m[i] for i in range(len(m)) if ok[i]]; c = c[ok]
    L = np.log(c); S = (L[:, 1:] - L[:, :1]) / np.array([1, 2, 3]) * 1200
    sl = np.array([slope_from_shape(x, [1, 2, 3]) for x in S])
    rng = np.random.default_rng(11); hits, widths = [], []
    for o in range(window, len(S) - 1):
        mu, V, dF, f0 = _factor_fit(S[o - window + 1:o + 1])
        sim = slope_from_shape(mu + _sim_rw(f0, dF, 1, lam, rng=rng)[0] @ V.T, [1, 2, 3])
        lo, hi = np.quantile(sim, [.05, .95])
        hits.append(not (lo <= sl[o + 1] <= hi)); widths.append(hi - lo)
    n, k = len(hits), sum(hits)
    return {"n": n, "miss": k, "miss_pct": round(100 * k / n, 1), "p_kupiec": round(kupiec(k, n), 3),
            "p_indep": (lambda v: None if v is None else round(v, 3))(christoffersen(hits)),
            "width": round(float(np.median(widths)), 2), "from": m[window + 1], "to": m[-1]}


def run_curve_backtest(D, roots):
    out = {"daily": {}, "eia": {}}
    for r in roots:
        x = backtest_curve_daily(D, r)
        if x:
            out["daily"][r] = x
            print(f"curve {r:4s} daily  2w miss {x['10']['miss_pct']}% of {x['10']['n']}, 1m miss {x['21']['miss_pct']}% of {x['21']['n']}  ({x['from']}..{x['to']})", flush=True)
    for r in ("CL", "NG"):
        x = backtest_curve_eia(r)
        out["eia"][r] = x
        print(f"curve {r} EIA monthly 1m miss {x['miss_pct']}% of {x['n']} pK={x['p_kupiec']} pI={x['p_indep']} width {x['width']}", flush=True)
    d = [v for v in out["daily"].values()]
    out["daily_pooled"] = {str(h): {"n": sum(v[str(h)]["n"] for v in d), "miss_pct": round(100 * sum(v[str(h)]["miss"] for v in d) / max(1, sum(v[str(h)]["n"] for v in d)), 1)} for h in (H2W, H1M)}
    return out


# ---------- live model for the site ----------
def build(D, bt=None):
    out = {"generated": D.get("generated"), "h": [H2W, H1M], "price": {}, "curve": {}, "backtest": None}
    zrows = {}
    for root in D["meta"]:
        dates, r, nroll = clean_returns(D, root)
        if len(r) < 500:
            continue
        cut = (_d(dates[-1]) - dt.timedelta(days=round(FIT_YEARS * 365.25))).isoformat()
        i0 = next(i for i, d in enumerate(dates) if d >= cut)
        g = garch_fit(r[i0:])
        d5 = dates[i0:]
        out["price"][root] = {"a": round(g["a"], 5), "b": round(g["b"], 5), "w": g["w"], "vl": g["vl"], "h1": g["h_next"],
                              "vol_now": round(math.sqrt(g["h_next"] * 252) * 100, 1),
                              "vol_lr": round(math.sqrt(g["vl"] * 252) * 100, 1),
                              "vol_1y": round(float(np.std(r[-252:], ddof=1)) * math.sqrt(252) * 100, 1),
                              "n": len(d5), "rolls_removed": nroll}
        zrows[root] = dict(zip(d5, g["z"]))
        cm = curve_model(D, root, d5, g["z"])
        if cm:
            snap = curve_obs(D, root)[-1][1][:cm["k"] + 1]
            e0 = snap[0][0]
            sc = D.get("_snap", {}).get(root, {})
            out["curve"][root] = {"k": cm["k"], "mu": [round(x, 4) for x in cm["mu"]],
                                  "V": [[round(x, 5) for x in row] for row in cm["V"]],
                                  "f_now": [round(x, 4) for x in cm["f_now"]], "s_now": round(cm["s_now"], 5), "s_med": round(cm["s_med"], 5), "lam": cm["lam"], "scale": CURVE_SCALE,
                                  "r0": [round(x, 4) for x in cm["r0"]],
                                  "beta": [round(x, 4) for x in cm["beta"]], "expl": round(cm["expl"], 3), "n": cm["n"],
                                  "nu": [[round(x, 3) for x in row] for row in cm["nu"]],
                                  # today's contracts: label, months after the front, last day in the curve
                                  "contracts": [[monitor.label(e), e - e0, monitor.last_in_curve(root, e).isoformat()] for e, _ in snap],
                                  "carry_window": sc.get("carry_window"), "carry_basis": sc.get("carry_basis")}
    # standardised residuals on a shared date index (null where a market had no session)
    alld = sorted(set().union(*[set(z) for z in zrows.values()]))
    out["z_d"] = alld
    out["z"] = {r: [None if d not in z else round(float(z[d]), 3) for d in alld] for r, z in zrows.items()}
    if bt:
        out["backtest"] = {"generated": bt["generated"], "start": bt["start"],
                           "items": {r: v.get("garch") for r, v in bt["items"].items() if v.get("garch")},
                           "pooled": bt["pooled"], "curve": bt.get("curve")}
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=os.path.join(ROOT, "site", "data.json"))
    ap.add_argument("--out", default=os.path.join(ROOT, "site", "forecast.json"))
    ap.add_argument("--bt", default=os.path.join(ROOT, "data", "backtest.json"))
    ap.add_argument("--backtest", action="store_true", help="re-run the backtest")
    ap.add_argument("--backtest-days", type=float, help="re-run the backtest when the saved one is older than this many days")
    ap.add_argument("--only", nargs="*")
    a = ap.parse_args()
    D = json.load(open(a.data, encoding="utf-8"))
    sp = os.path.join(os.path.dirname(a.data), "snapshot.json")
    if os.path.exists(sp):
        D["_snap"] = json.load(open(sp, encoding="utf-8")).get("commodities", {})
    bt = None
    if a.backtest_days is not None:
        a.backtest = not os.path.exists(a.bt) or (dt.datetime.now().timestamp() - os.path.getmtime(a.bt)) > a.backtest_days * 86400
    if a.backtest:
        bt = run_backtest(D, a.only or list(D["meta"]))
        bt["curve"] = run_curve_backtest(D, [r for r in (a.only or list(D["meta"])) if D["meta"][r].get("curve")])
        json.dump(bt, open(a.bt, "w"), separators=(",", ":"))
    elif os.path.exists(a.bt):
        bt = json.load(open(a.bt))
    out = build(D, bt)
    json.dump(out, open(a.out, "w", encoding="utf-8"), separators=(",", ":"), allow_nan=False)
    print(f"wrote {a.out} ({os.path.getsize(a.out) // 1024} KB)")


if __name__ == "__main__":
    main()
