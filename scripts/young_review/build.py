"""Pool-price paths (5 s grid) for every graduation the pool recorder watched: price and SOL from the first tick to
+740 s. Saves young_pool.pkl next to this script."""
import bisect, json, os, pickle, sqlite3
os.chdir("/Users/nyashatsika/pyt")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "young_pool.pkl")
grads = {}
for l in open("launch_guard_graduations.jsonl"):
    r = json.loads(l)
    grads.setdefault(r["mint"], r["at"])
db = sqlite3.connect("file:launch_guard_pool_ticks.db?mode=ro", uri=True, timeout=60)
mints = [m for (m,) in db.execute("SELECT DISTINCT mint FROM pool_ticks")]
rows = []
for m in mints:
    g = grads.get(m)
    if not g:
        continue
    tk = db.execute("SELECT at, price_sol, quote_reserve FROM pool_ticks WHERE mint=? AND at BETWEEN ? AND ? ORDER BY at",
                    (m, g, g + 745)).fetchall()
    tk = [t for t in tk if t[1] and t[1] > 0]
    if len(tk) < 10 or tk[0][0] - g > 30:
        continue
    times = [t[0] for t in tk]
    grid = []
    for s in range(5, 741, 5):
        i = bisect.bisect_right(times, g + s) - 1
        grid.append((tk[i][1], tk[i][2]) if i >= 0 else None)
    # activity: ticks per 5 s bucket (thinned history keeps at most one per 5 s, so only compare like with like)
    rows.append({"mint": m, "grad": g, "first": (tk[0][1], tk[0][2]), "first_s": tk[0][0] - g, "grid": grid,
                 "last_tick_s": tk[-1][0] - g})
pickle.dump(rows, open(OUT, "wb"))
print(len(rows), "graduations with pool paths")
