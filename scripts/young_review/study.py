"""Young-token study on pool paths: buy a graduate at +E s if it passes a filter, exit at take/stop/time.
Rules are CHOSEN ON TRAIN ONLY (older 60% of graduations by time) and then reported on TEST (newest 40%)."""
import itertools, os, pickle, datetime as dt
import numpy as np
HERE = os.path.dirname(os.path.abspath(__file__))
rows = sorted(pickle.load(open(os.path.join(HERE, "young_pool.pkl"), "rb")), key=lambda r: r["grad"])
COST = 3.0
split = rows[int(len(rows) * 0.6)]["grad"]
print(len(rows), "graduations;", "TRAIN to", dt.datetime.fromtimestamp(split).strftime("%m-%d %H:%M"), "TEST after")
STEPS = 148                                    # 5 s steps to +740 s

def matrices(E):
    k0 = E // 5 - 1                            # grid index of +E s
    price = np.full((len(rows), STEPS), np.nan); sol = np.full((len(rows), STEPS), np.nan)
    for i, r in enumerate(rows):
        for j, c in enumerate(r["grid"][:STEPS]):
            if c:
                price[i, j], sol[i, j] = c
    entry = price[:, k0]
    ret = (price[:, k0 + 1:] / entry[:, None] - 1) * 100          # after the buy
    first_p = np.array([r["first"][0] for r in rows]); first_s = np.array([r["first"][1] for r in rows])
    runup = (entry / first_p - 1) * 100
    sol_e = sol[:, k0]
    maxsol = np.nanmax(sol[:, :k0 + 1], axis=1)
    minret_pre = np.nanmin(price[:, :k0 + 1] / first_p[:, None] - 1, axis=1) * 100
    chg60 = (entry / price[:, max(0, k0 - 12)] - 1) * 100
    feats = {"runup": runup, "sol_in": sol_e - first_s, "keep": sol_e / maxsol, "low_pre": minret_pre, "chg60": chg60,
             "first_sol": first_s}
    return ret, feats

def exits(ret, T, S, H):
    n = min(ret.shape[1], H // 5)
    r = ret[:, :n]
    r = np.where(np.isnan(r), np.nan, r)
    hit_t = r >= T; hit_s = r <= -S
    hit = hit_t | hit_s
    first = np.where(hit.any(axis=1), hit.argmax(axis=1), n - 1)
    out = r[np.arange(len(r)), first]
    # no reading at the exit step: carry the last known reading
    last = np.array([row[~np.isnan(row)][-1] if (~np.isnan(row)).any() else np.nan for row in r])
    out = np.where(np.isnan(out), last, out)
    return out - COST

grads = np.array([r["grad"] for r in rows]); TR = grads < split; TE = ~TR
FILTERS = {
    "all": lambda f: np.ones(len(rows), bool),
    "no dump yet (pool SOL >= 80% of its max)": lambda f: f["keep"] >= 0.8,
    "no dump & price up 0-10%": lambda f: (f["keep"] >= 0.8) & (f["runup"] >= 0) & (f["runup"] <= 10),
    "no dump & price up 10%+": lambda f: (f["keep"] >= 0.8) & (f["runup"] > 10),
    "no dump & price below first": lambda f: (f["keep"] >= 0.8) & (f["runup"] < 0),
    "no dump & buyers added 10+ SOL": lambda f: (f["keep"] >= 0.8) & (f["sol_in"] >= 10),
    "no dump & normal pool (<400 SOL)": lambda f: (f["keep"] >= 0.8) & (f["first_sol"] < 400),
    "no dump & normal pool & up 0-10%": lambda f: (f["keep"] >= 0.8) & (f["first_sol"] < 400) & (f["runup"] >= 0) & (f["runup"] <= 10),
    "no dump & normal pool & last minute down": lambda f: (f["keep"] >= 0.8) & (f["first_sol"] < 400) & (f["chg60"] < 0),
    "no dump & normal pool & last minute up": lambda f: (f["keep"] >= 0.8) & (f["first_sol"] < 400) & (f["chg60"] > 0),
    "dumped already (SOL < 60% of max)": lambda f: f["keep"] < 0.6,
}
results = []
for E in (90, 120, 180, 240, 300, 360):
    ret, feats = matrices(E)
    ok = ~np.isnan(ret[:, 0]) & ~np.isnan(feats["runup"])
    for fname, flt in FILTERS.items():
        mask = ok & flt(feats)
        for T, S, H in itertools.product((5, 8, 10, 15, 20), (3, 5, 10), (120, 300, 600)):
            if E + H > 745:
                H2 = 740 - E
            else:
                H2 = H
            net = exits(ret[mask], T, S, H2)
            g = grads[mask]
            tr, te = net[g < split], net[g >= split]
            if len(tr) < 100:
                continue
            results.append(dict(E=E, f=fname, T=T, S=S, H=H2, ntr=len(tr), tr=tr.sum() / 10, rug_tr=(tr <= -20).mean(),
                                nte=len(te), te=te.sum() / 10, rug_te=(te <= -20).mean(), half=None))
results.sort(key=lambda x: -x["tr"])
print("\nTOP 15 BY TRAIN P&L ($10 a trade, 3% cost); TEST shown alongside (never used to choose)")
for x in results[:15]:
    print(f" buy +{x['E']}s {x['f']:42s} +{x['T']}/-{x['S']} {x['H']}s | TRAIN {x['ntr']:4d} ${x['tr']:+8.2f} rugs {x['rug_tr']:.1%} | TEST {x['nte']:4d} ${x['te']:+8.2f} rugs {x['rug_te']:.1%}")
pick = results[0]
print("\nPICK (best on TRAIN):", pick)
print("\nneighbours of the pick (same filter, other settings) on TEST:")
for x in results:
    if x["f"] == pick["f"] and abs(x["E"] - pick["E"]) <= 60 and (x["T"], x["S"]) != (pick["T"], pick["S"]) and x["H"] == pick["H"]:
        print(f"   +{x['E']}s +{x['T']}/-{x['S']}: TRAIN ${x['tr']:+7.2f} TEST ${x['te']:+7.2f} ({x['nte']} tr)")
print("\nhow many settings are positive in BOTH periods:", sum(1 for x in results if x["tr"] > 0 and x["te"] > 0), "of", len(results))
pickle.dump(results, open(os.path.join(HERE, "young_pool_results.pkl"), "wb"))
