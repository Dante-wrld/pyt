import bisect, collections, datetime as dt, os, pickle, statistics as st
HERE = os.path.dirname(os.path.abspath(__file__))
D = pickle.load(open(os.path.join(HERE, "few_holders_data.pkl"), "rb"))
ROWS = sorted(D["rows"], key=lambda r: r["opened"])
PULLS = D["pulls"]                     # (closed_at, seller, mint), real pulls only
LOOKS = D["looks"]                     # wallet -> sorted look times where it held 9%+
BIG = {"2w3nD9VdShyo1zTuoajtgQKKSRMQNPSHxHPwDwfB5Q3c", "5BrqtHWEmdy59MwENRXyJkmg6e15RkCDc3DxqmtcTEDm",
       "HfzLyTvZSxzG7gCASG4e98FjA1jp1pzm24guYn82EBHC"}
COST = 3.0
SPLIT = ROWS[int(len(ROWS) * 0.6)]["opened"]
TRAIN = [r for r in ROWS if r["opened"] < SPLIT]
TEST = [r for r in ROWS if r["opened"] >= SPLIT]
_pull_times = collections.defaultdict(list)
for cl, s, m in PULLS:
    _pull_times[s].append(cl)


def rugs_before(wallet, t):
    return bisect.bisect_left(_pull_times.get(wallet, []), t - 1)


def looks_before(wallet, t):
    return bisect.bisect_left(LOOKS.get(wallet, []), t - 1)


def creator_like(w, p):
    return p >= 60                      # the whole-curve buyer (~79%)


def listed(r, min_rugs=1, min_rate=None, min_hold=9.0):
    """A wallet holding min_hold%+ at entry with min_rugs+ real pulls known before the entry (and, with min_rate, a
    rug rate rugs / tokens held 9%+ at or above it)."""
    for w, p in r["top_wallets"]:
        if p < min_hold or w in BIG or creator_like(w, p):
            continue
        n = rugs_before(w, r["opened"])
        if n < min_rugs:
            continue
        if min_rate is not None and n / max(1, looks_before(w, r["opened"])) < min_rate:
            continue
        return True
    return False


def exit_net(path, take, stop, hold=600, guard=True, cost=COST, trail=None, time_stop=None):
    """Net % for one trade. trail=(arm, give): once up arm%, exit if it falls give points from the peak.
    time_stop=(secs, min_gain): at secs, exit if the gain is under min_gain."""
    peak = 0.0
    n = min(len(path), hold // 5)
    for k in range(n):
        g = path[k]
        if guard and g <= -15 and k + 1 < len(path) and path[k + 1] > -15:
            continue
        if g >= take:
            return g - cost
        if g <= -stop:
            return g - cost
        peak = max(peak, g)
        if trail and peak >= trail[0] and g <= peak - trail[1]:
            return g - cost
        if time_stop and (k + 1) * 5 == time_stop[0] and g < time_stop[1]:
            return g - cost
    return path[n - 1] - cost


def score(rows, keep, exit_fn, usd=10.0):
    kept = [r for r in rows if keep(r)]
    nets = [(r, exit_fn(r)) for r in kept]
    pnl = sum(n for _, n in nets) * usd / 100
    rugs = sum(n <= -20 for _, n in nets)
    wins = sum(n > 0 for _, n in nets)
    days = collections.defaultdict(float)
    for r, n in nets:
        days[dt.datetime.fromtimestamp(r["opened"]).strftime("%m-%d")] += n * usd / 100
    return dict(n=len(kept), pnl=pnl, rugs=rugs, wins=wins, days=dict(sorted(days.items())))


def fmt(name, s):
    return (f"{name:58s} {s['n']:4d} tr  ${s['pnl']:+7.2f}  rugs {s['rugs']:2d}  win {s['wins'] / max(1, s['n']):4.0%}  "
            f"${s['pnl'] / max(1, s['n']):+.3f}/tr")


def f(r, k):
    return r["features"].get(k)


def runup(r):
    v = f(r, "pool_runup_since_grad_pct")      # what the live book saw at the buy (pool ticks get thinned later)
    if v is not None:
        return v
    if r["pool_first"] and r["pool_now"] and r["pool_first"][1]:
        return (r["pool_now"][1] / r["pool_first"][1] - 1) * 100
    return f(r, "pool_runup_since_grad_pct")


def inflow(r):
    v = f(r, "pool_inflow_sol")
    if v is not None:
        return v
    if r["pool_first"] and r["pool_now"]:
        return r["pool_now"][0] - r["pool_first"][0]
    return f(r, "pool_inflow_sol")


BASELINES = {
    "trimlite (+5/-1, glitch guard)": (lambda r: True, lambda r: exit_net(r["path"], 5, 1)),
    "trimorig v2 (+5/-1, no guard)": (lambda r: True, lambda r: exit_net(r["path"], 5, 1, guard=False)),
    "trim6 (2% rug-rate list, $100k cap, +6/-2)": (
        lambda r: not listed(r, 1, 0.02) and (f(r, "pool_usd") or 0) <= 100000, lambda r: exit_net(r["path"], 6, 2)),
}


def hc(r):
    return f(r, "holder_count")


STUDENT = {
    "S1 quiet (holders<=250, +8/-2)": (lambda r: hc(r) is not None and hc(r) <= 250,
                                       lambda r: exit_net(r["path"], 8, 2)),
    "S2 quiet+list (S1 + 2% rug-rate list)": (lambda r: hc(r) is not None and hc(r) <= 250 and not listed(r, 1, 0.02),
                                              lambda r: exit_net(r["path"], 8, 2)),
    "S3 quiet-wide (S1, or unknown holders & inflow<=7 SOL)": (
        lambda r: (hc(r) is not None and hc(r) <= 250) or (hc(r) is None and inflow(r) <= 7.0),
        lambda r: exit_net(r["path"], 8, 2)),
}
