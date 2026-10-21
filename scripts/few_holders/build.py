"""Build the replay universe: every trimlite entry with a Jupiter price path, the entry-time features, and the
rug-wallet facts known BEFORE the entry. Saves few_holders_data.pkl next to this script."""
import bisect, collections, datetime as dt, json, os, pickle, sqlite3, sys
os.chdir("/Users/nyashatsika/pyt")
sys.path.insert(0, ".")
from solana_launch_guard.grad_take_shadow import is_real_pull

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "few_holders_data.pkl")
ts = lambda s: dt.datetime.fromisoformat(s).timestamp()
fast = sqlite3.connect("file:launch_guard_fast_prices.db?mode=ro", uri=True, timeout=60)
pool = sqlite3.connect("file:launch_guard_pool_ticks.db?mode=ro", uri=True, timeout=60)

grads = {}
for l in open("launch_guard_graduations.jsonl"):
    r = json.loads(l); grads.setdefault(r["mint"], r["at"])
ctx = {}
for l in open("launch_guard_entry_context.jsonl"):
    r = json.loads(l)
    if r.get("agent") == "grad-trimlite-v1":
        ctx.setdefault(r["mint"], r)
# holder looks (+75 s) for the rug-RATE denominator: tokens where a wallet held 9%+
looks = collections.defaultdict(list)          # wallet -> [time of look]
for l in open("launch_guard_holder_watch.jsonl"):
    r = json.loads(l)
    if 60 <= (r.get("offset_s") or 0) <= 90:
        for w, p in r.get("top_wallets") or []:
            if p >= 9:
                looks[w].append(r.get("at") or (grads.get(r["mint"], 0) + r["offset_s"]))
for v in looks.values(): v.sort()
pulls = []                                     # (closed_at, seller, mint)
for l in open("launch_guard_rug_autopsy.jsonl"):
    r = json.loads(l)
    if is_real_pull(r):
        pulls.append((r["closed_at"], r["seller"], r["mint"]))
pulls.sort()
pull_mints = {m for _, _, m in pulls}

led = list(json.load(open("launch_guard_grad_trimlite_capital.json"))["agents"].values())[0]["completed_trades"]
START = dt.datetime(2026, 10, 13, 21, 0).timestamp()
rows = []
for t in led:
    opened = ts(t["opened_at"])
    if opened < START:
        continue
    m = t["mint"]
    q = fast.execute("SELECT at, price FROM jup_prices WHERE mint=? AND at BETWEEN ? AND ? AND price>0 ORDER BY at",
                     (m, opened - 30, opened + 1830)).fetchall()
    if not q:
        continue
    times, prices = [a for a, _ in q], [p for _, p in q]
    i = bisect.bisect_right(times, opened) - 1
    if i < 0:
        continue
    entry = prices[i]
    last_t = times[-1]
    path = []
    for k in range(5, 1801, 5):
        if opened + k > last_t + 30:
            break
        path.append((prices[bisect.bisect_right(times, opened + k) - 1] / entry - 1) * 100)
    if len(path) < 24:
        continue
    c = ctx.get(m, {})
    g = grads.get(m)
    tk = pool.execute("SELECT at, quote_reserve, price_sol FROM pool_ticks WHERE mint=? AND at BETWEEN ? AND ? ORDER BY at",
                      (m, (g or opened) + 1, opened)).fetchall() if g else []
    known = [(s, cl) for cl, s, mm in pulls if cl < opened - 1]
    rows.append(dict(
        mint=m, opened=opened, grad=g, path=path, live_ret=t["return_pct"],
        top_wallets=c.get("hf_top_wallets") or [], features={k: c.get(k) for k in (
            "pool_usd", "buys_5m", "sells_5m", "traders_5m", "net_buyers_5m", "holder_count", "pool_inflow_sol",
            "pool_runup_since_grad_pct", "chg_60s_pct", "vol_30s_pct", "hf_top1_pct", "hf_wallets_pct", "hf_top5_pct",
            "rc_score", "organic_score", "dev_mints", "creator_sol", "buy_volume_5m", "fit_graduations_prior_2min",
            "holder_count_change", "buys_5m_change", "sells_5m_change", "traders_5m_change", "seconds_after_graduation",
            "hf_known_dumper_pct", "hf_late_known_dumper_pct", "jup_liquidity_usd", "early_buys_5m", "early_sells_5m")},
        pool_first=(tk[0][1], tk[0][2]) if tk else None, pool_now=(tk[-1][1], tk[-1][2]) if tk else None,
        pulled_later=m in pull_mints,
    ))
pickle.dump({"rows": rows, "pulls": pulls, "looks": dict(looks)}, open(OUT, "wb"))
print(len(rows), "trades;", sum(len(r["path"]) >= 120 for r in rows), "with 10+ min of path;",
      sum(len(r["path"]) >= 360 for r in rows), "with 30 min;", sum(r["pulled_later"] for r in rows), "autopsied pulls")
