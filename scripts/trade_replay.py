"""Build the trade-replay data: the worst and best closed trade of every active paper book,
with each token's price path around the trade. Writes replay_out/data.json and replay_out/index.html.

Read-only on the ledgers and price databases; run it as often as you like:
    python3 scripts/trade_replay.py
"""
import datetime as dt
import glob
import json
import os
import shutil
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
OUT = "replay_out"
NOW = time.time()
MAX_POINTS = 110
RETIRED = {"grad-filter-v1", "grad-combo-v1", "grad-trimbig-v1", "grad-latepool-v1"}   # stopped books are not replayed
WINDOWS_HOURS = (4, 12)     # worst and best come from the first window holding two trades; a book with none in 12 h is left out
SLOW_WINDOWS_HOURS = (24,)   # old-swing closes a trade every few hours
MAX_AGE_HOURS = 30          # a book whose newest trade is older than this is not shown
INVEST = 10.0

VERSIONS = {k: v for k, v in json.load(open("scripts/book_versions.json")).items() if not k.startswith("_")}
RETIRED |= {k for k, v in VERSIONS.items() if "RETIRED" in v.get("label", "")}    # any book marked retired there too
SHORT = {"grad-shadow-v1": "grad shadow", "grad-late-v1": "grad late", "grad-trim-v1": "grad trim",
         "grad-trimlite-v1": "grad trimlite", "grad-trimbig-v1": "grad trimbig", "grad-combo-v1": "grad combo", "grad-runner-v1": "grad runner", "grad-latepool-v1": "grad latepool", "grad-trimcreator-v1": "grad trimcreator", "grad-trimlow-v1": "grad trimlow", "grad-trimdump-v1": "grad trimdump", "grad-trimbigwallet-v1": "grad trimbigwallet", "grad-trimquiet-v1": "grad trimquiet", "grad-trimboth-v1": "grad trimboth", "grad-trimbigpool-v1": "grad trimbigpool", "grad-trimorig-v1": "grad trimorig", "grad-trim6-v1": "grad trim6", "grad-trimwallet-v1": "grad trimwallet", "old-swing-trail-v1": "old swing trail",
         "young-big-v1": "young big", "young-trail-v1": "young trail", "young-dip-v1": "young dip",
         "young-combo-v1": "young combo", "momentum-take-v1": "momentum", "old-swing-v1": "old swing",
         "copy-v1": "copy", "copy-lowliq-v1": "copy lowliq"}


def ts(s):
    return dt.datetime.fromisoformat(s).timestamp()


def ro(path):
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=20)


def thin(pts, keep_t):
    """Reduce to MAX_POINTS, always keeping the highest, lowest and the points next to keep_t."""
    if len(pts) <= MAX_POINTS:
        return pts
    step = len(pts) / (MAX_POINTS - 6)
    keep = {int(i * step) for i in range(MAX_POINTS - 6)} | {0, len(pts) - 1}
    keep.add(max(range(len(pts)), key=lambda i: pts[i][1]))
    keep.add(min(range(len(pts)), key=lambda i: pts[i][1]))
    for k in keep_t:
        keep.add(min(range(len(pts)), key=lambda i: abs(pts[i][0] - k)))
    return [pts[i] for i in sorted(keep)]


def jup_path(db, mint, a, b):
    rows = db.execute("select at, price from jup_prices where mint=? and at between ? and ? and price>0 order by at",
                      (mint, a, b)).fetchall()
    return [[r[0], r[1]] for r in rows]


def obs_path(db, mint, a, b):
    rows = db.execute("select observed_at, price_usd from observations where mint=? and observed_at between ? and ? "
                      "and price_usd>0 and found=1 order by observed_at", (mint, a, b)).fetchall()
    return [[r[0], r[1]] for r in rows]


def old_path(db, mint, a, b):
    rows = db.execute("select at, price, liquidity from older_ticks where mint=? and at between ? and ? and price>0 "
                      "order by at", (mint, a, b)).fetchall()
    return [[r[0], r[1], r[2] or 0] for r in rows]


def clock(s):
    s = abs(round(s))
    return f"{s}s" if s < 90 else (f"{round(s / 60)} min" if s < 5400 else f"{s / 3600:.1f} h")


def build_trade(book, kind, t, dbs, meta, takes):
    opened, closed = ts(t["opened_at"]), ts(t["closed_at"])
    hold = closed - opened
    entry = float(t["entry_price"])
    old = book.startswith("old-swing")
    pre = 900 if old else max(60.0, hold * 0.4)
    post = 1800 if old else max(60.0, hold * 0.5)
    a, b = opened - pre, closed + post
    if old:
        raw = old_path(dbs["older"], t["mint"], a, b)
    else:
        raw = jup_path(dbs["fast"], t["mint"], a, b)
        if len(raw) < 8:
            raw = obs_path(dbs["out"], t["mint"], a, b)
    if len(raw) < 8 or not any(abs(r[0] - opened) < max(30, pre) for r in raw):
        return None
    peak, floors, lines = entry, [], []
    m = meta.get(t["mint"]) if old else None
    if m and m.get("step_pct"):
        from solana_launch_guard.old_swing_shadow import exit_floor
        step = float(m["step_pct"])
        for r in raw:
            if opened <= r[0] <= closed:
                peak = max(peak, r[1])
            fl = exit_floor(entry, peak, step, stop_pct=30.0, cost_buffer_pct=1.0)[0] if opened <= r[0] <= closed + 60 else None
            floors.append(fl)
    elif book.startswith("grad-"):
        take = takes.get(t["mint"], 5.0) if book == "grad-trimbig-v1" else 5.0
        lines = [{"v": entry * (1 + take / 100), "c": "up", "l": f"take +{take:g}%"},
                 {"v": entry * 0.99, "c": "dn", "l": "stop -1%"}]
    pts = []
    for i, r in enumerate(raw):
        row = [round(r[0] - opened, 1), float("%.5g" % r[1])]
        row.append(None if not floors or floors[i] is None else float("%.5g" % floors[i]))
        row.append(round(r[2] / 1000, 1) if old else None)
        pts.append(row)
    pts = thin(pts, [0, hold])
    path_in = [p for p in pts if 0 <= p[0] <= hold]
    exit_p = float("%.5g" % (entry * (1 + t["return_pct"] / 100)))
    top = max(path_in, key=lambda p: p[1]) if path_in else None
    low = min(path_in, key=lambda p: p[1]) if path_in else None
    ms = [[pts[0][0], "Before the buy. The bot is only watching this token."],
          [0, f"Bought $10 at about {fmt_price(entry)}."]]
    if book.startswith("grad-"):
        ms[1][1] += " Exit rule: sell at the take target, or at -1%."
    if old:
        ms[1][1] += " Protection to start with: a -30% stop (red). The floor steps up as the price makes new highs."
    if top and top[1] / entry - 1 >= 0.03 and top[0] > 0:
        ms.append([top[0], f"Highest point: {(top[1] / entry - 1) * 100:+.0f}% over the entry."])
    if low and low[1] / entry - 1 <= -0.05 and low[0] > 0 and (not top or low[0] != top[0]):
        ms.append([low[0], f"Lowest point: {(low[1] / entry - 1) * 100:+.0f}% under the entry."])
    ms.sort(key=lambda x: x[0])
    why = (t.get("decision") or "").strip()
    ms.append([round(hold, 1), f"Sold after {clock(hold)} at {t['return_pct']:+.1f}% (${t['realized_pnl_usd']:+.2f} on $10)."
                               + (f" Reason: {why}." if why else "")])
    local = dt.datetime.fromtimestamp(opened).astimezone()
    return {"book": book, "short": SHORT.get(book, book), "kind": kind, "mint": t["mint"][:6],
            "sym": (t.get("symbol") or "").strip() or t["mint"][:6], "when": local.strftime("%b %-d, %-I:%M %p"),
            "hold": round(hold, 1), "closed": round(closed), "entry": entry, "exit_p": exit_p, "ret": round(t["return_pct"], 1),
            "pnl": round(t["realized_pnl_usd"], 2), "lines": lines, "ms": ms, "pts": pts,
            "slow": bool(old), "floor": bool(floors)}


def fmt_price(v):
    return f"${v:.2f}" if v >= 1 else f"${v:.3g}"


def pick(trades):
    """Worst and best trade; two wins (or two losses) when the book has only one kind."""
    s = sorted(trades, key=lambda x: x["return_pct"])
    if not s:
        return []
    if len(s) == 1:
        return [("best" if s[0]["return_pct"] >= 0 else "worst", s[0])]
    lo, hi = s[0], s[-1]
    out = []
    if lo["return_pct"] < 0:
        out.append(("rug" if lo["return_pct"] <= -20 else "worst", lo))
    else:
        out.append(("worst", lo))
    out.append(("best", hi))
    if lo["return_pct"] >= 0 and len(s) >= 2:
        out[0] = ("second", s[-2])
    return out


def main():
    dbs = {"fast": ro("launch_guard_fast_prices.db"), "out": ro("launch_guard_outcomes.db"),
           "older": ro("launch_guard_older_ticks.db")}
    try:
        meta = json.load(open("launch_guard_old_swing_meta.json"))
    except (OSError, ValueError):
        meta = {}
    try:
        takes = json.load(open("launch_guard_grad_trimbig_takes.json"))
    except (OSError, ValueError):
        takes = {}
    result, summary = [], []
    for f in sorted(glob.glob("launch_guard_*_capital.json")):
        for book, d in json.load(open(f)).get("agents", {}).items():
            done = d.get("completed_trades", [])
            if book in RETIRED or not done or NOW - ts(done[-1]["closed_at"]) > MAX_AGE_HOURS * 3600:
                continue
            ver = VERSIONS.get(book)
            cur = [x for x in done if x["opened_at"][:19] >= ver["since"]] if ver else \
                  [x for x in done if NOW - ts(x["opened_at"]) < 3 * 86400]
            cur = [x for x in cur if not (book.startswith("grad-") and x["return_pct"] > 100
                                          and x.get("holding_seconds", 1e9) < 120)]
            cur = [x for x in cur if x.get("entry_price")]
            for hours in (SLOW_WINDOWS_HOURS if book.startswith("old-swing") else WINDOWS_HOURS):
                recent = [x for x in cur if NOW - ts(x["closed_at"]) <= hours * 3600]
                if len(recent) >= 2:
                    break
            cur = recent
            made = []
            chosen = pick(cur)
            if cur:     # the newest close is always there too, so the page shows what just happened
                newest = max(cur, key=lambda x: x["closed_at"])
                if all(newest is not t for _, t in chosen):
                    chosen.append(("latest", newest))
            for kind, t in chosen:
                tr = build_trade(book, kind, t, dbs, meta, takes)
                if tr is None:      # no usable price path: try the next best trade of the same kind
                    pool = sorted(cur, key=lambda x: x["return_pct"] if kind != "latest" else x["closed_at"],
                                  reverse=(kind in ("best", "second", "latest")))
                    for alt in pool[1:6]:
                        tr = build_trade(book, kind, alt, dbs, meta, takes)
                        if tr:
                            break
                if tr:
                    made.append(tr)
            result.extend(made)
            summary.append(f"{book}: {len(cur)} trades, {len(made)} replays")
    newest = {}
    for x in result:
        newest[x["short"]] = max(newest.get(x["short"], 0), x["closed"])
    result.sort(key=lambda x: (-newest[x["short"]], x["short"], {"rug": 0, "worst": 0, "second": 1, "best": 2, "latest": 3}[x["kind"]]))
    os.makedirs(OUT, exist_ok=True)
    payload = {"made": NOW, "made_text": dt.datetime.now().strftime("%b %-d, %-I:%M %p"),
               "trades": result}
    with open(f"{OUT}/data.json", "w") as fh:
        json.dump(payload, fh, separators=(",", ":"))
    shutil.copy("scripts/trade_replay_template.html", f"{OUT}/index.html")
    print("\n".join(summary))
    print(f"{len(result)} replays, {os.path.getsize(OUT + '/data.json') / 1024:.0f} KB -> {OUT}/")


if __name__ == "__main__":
    main()
