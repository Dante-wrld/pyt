"""attention-watch: where memecoin attention is moving, from free data (log-only, never trades).

Why (2026-12-06): the owner's wallet made its money in July on StonkFun coins, in the weeks around that launchpad's
opening (STONK's pool opened 2026-07-23, the platform 2026-08-03), on GTA VI ahead of its release, and on CLAUDIA when it
went viral; it lost once those were no longer new. None of that shows in holder counts or RugCheck; it shows as attention
moving. Most of that attention starts on X, whose data costs money (HANDOFF: no paid services until a book is profitable),
so this watches the free echoes of it:

  launchpads (hourly): DefiLlama's daily revenue of every Solana launchpad. A launchpad whose share of the last 24 h is
      ATTENTION_LP_MULT (2) x its 30-day share, at ATTENTION_LP_MIN_SHARE (5)% or more and ATTENTION_LP_MIN_USD ($5,000)
      a day, is a venue taking off: StonkFun's opening season looked like this.
  themes (every ATTENTION_SECONDS, 600): DexScreener's latest token profiles, paid boosts and community takeovers on
      Solana; nearly all link an X account. A word that turns up in ATTENTION_THEME_MIN_TOKENS (3) different new tokens'
      names or descriptions within ATTENTION_THEME_HOURS (6) is a theme people are pushing (GTA, an AI character, a
      celebrity): the echo of an X trend.

Logs: launch_guard_attention_launchpads.jsonl and launch_guard_attention_tokens.jsonl. Alerts: a Mac notification for
each launchpad surge or new theme, at most once a day for each. Report: python3 scripts/attention_report.py.

    python -m solana_launch_guard.attention_watch [--once]
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from .momentum_take_shadow import _env_float
from .wallet_watch import notify
from .xstock_hold_shadow import _get

LOGGER = logging.getLogger("solana_launch_guard.attention_watch")
LAUNCHPADS_URL = ("https://api.llama.fi/overview/fees/solana?excludeTotalDataChart=true"
                  "&excludeTotalDataChartBreakdown=true&dataType=dailyRevenue")
FEEDS = {
    "profile": "https://api.dexscreener.com/token-profiles/latest/v1",
    "boost": "https://api.dexscreener.com/token-boosts/latest/v1",
    "takeover": "https://api.dexscreener.com/community-takeovers/latest/v1",
}
TOKENS_URL = "https://api.dexscreener.com/tokens/v1/solana/"
LP_PATH = "launch_guard_attention_launchpads.jsonl"
TOKENS_PATH = "launch_guard_attention_tokens.jsonl"
STOP = set("""the and for with you your this that from are our has have was will just not but all its it's coin token
meme memes solana sol pump fun community official first only more new get now who what when how why can one out
about into than then them they their there here been were also over most best real every like made make time
takeover dev devs holders holder chart website twitter telegram discord project launch launched going
""".split())


def launchpad_rows(data: dict[str, Any], now: float) -> list[dict[str, Any]]:
    """One row per Solana launchpad with its 24 h / 30 d revenue and its share of all launchpads' revenue."""
    pads = [p for p in (data or {}).get("protocols", []) if re.search("launchpad", p.get("category") or "", re.I)]
    day = sum(float(p.get("total24h") or 0) for p in pads) or 1.0
    month = sum(float(p.get("total30d") or 0) for p in pads) or 1.0
    return [{"at": round(now, 1), "name": p.get("name"), "slug": p.get("slug"),
             "rev_24h": float(p.get("total24h") or 0), "rev_7d": float(p.get("total7d") or 0),
             "rev_30d": float(p.get("total30d") or 0),
             "share_24h": float(p.get("total24h") or 0) / day * 100, "share_30d": float(p.get("total30d") or 0) / month * 100}
            for p in pads]


def launchpad_surges(rows: Iterable[dict[str, Any]], *, mult: float, min_share: float, min_usd: float) -> list[str]:
    out = []
    for r in rows:
        if r["rev_24h"] >= min_usd and r["share_24h"] >= min_share and r["share_24h"] >= mult * max(r["share_30d"], 0.01):
            out.append(f"{r['name']} is taking off: {r['share_24h']:.0f}% of Solana launchpad revenue today "
                       f"(${r['rev_24h']:,.0f}) vs {r['share_30d']:.0f}% over 30 days")
    return out


def words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z0-9]{2,}", (text or "").lower()) if w not in STOP and not w.isdigit()}


def token_rows(feeds: dict[str, list[dict[str, Any]]], names: dict[str, str], now: float) -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for kind, items in feeds.items():
        for item in items or []:
            if item.get("chainId") != "solana" or not item.get("tokenAddress"):
                continue
            mint = item["tokenAddress"]
            row = rows.setdefault(mint, {"at": round(now, 1), "mint": mint, "kinds": [], "name": names.get(mint, ""),
                                         "description": (item.get("description") or "")[:300], "x": None, "boost": 0.0})
            if kind not in row["kinds"]:
                row["kinds"].append(kind)
            row["boost"] = max(row["boost"], float(item.get("totalAmount") or 0))
            for link in item.get("links") or []:
                if re.search(r"(x|twitter)\.com/", link.get("url") or "") and not row["x"]:
                    row["x"] = link["url"]
    return list(rows.values())


def hot_themes(rows: Iterable[dict[str, Any]], *, now: float, hours: float, min_tokens: int) -> dict[str, list[str]]:
    """word -> the distinct tokens that used it in their name or description in the last `hours`."""
    seen: dict[str, set[str]] = {}
    for r in rows:
        if r["at"] < now - hours * 3600:
            continue
        for w in words(r.get("name", "") + " " + r.get("description", "")):
            seen.setdefault(w, set()).add(r["mint"])
    return {w: sorted(m) for w, m in seen.items() if len(m) >= min_tokens}


def _read(path: str | Path, since: float) -> list[dict[str, Any]]:
    if not Path(path).exists():
        return []
    out = []
    for line in Path(path).read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("at", 0) >= since:
            out.append(row)
    return out


def _append(path: str | Path, rows: Iterable[dict[str, Any]]) -> None:
    with Path(path).open("a") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def names_of(mints: list[str], get: Callable[[str], Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for i in range(0, len(mints), 30):
        for pair in get(TOKENS_URL + ",".join(mints[i:i + 30])) or []:
            base = pair.get("baseToken") or {}
            if base.get("address"):
                out.setdefault(base["address"], f"{base.get('name', '')} {base.get('symbol', '')}".strip())
    return out


def theme_cycle(get: Callable[[str], Any], *, now: float, path: str | Path, hours: float, min_tokens: int,
                alerted: dict[str, float], alert: Callable[[str], None] = notify) -> dict[str, list[str]]:
    feeds = {kind: (get(url) or []) for kind, url in FEEDS.items()}
    earlier = _read(path, now - hours * 3600)
    known = {r["mint"] for r in earlier}
    fresh_mints = sorted({i.get("tokenAddress") for items in feeds.values() for i in items
                          if i.get("chainId") == "solana" and i.get("tokenAddress")} - known)
    rows = token_rows(feeds, names_of(fresh_mints, get) if fresh_mints else {}, now)
    rows = [r for r in rows if r["mint"] not in known]
    _append(path, rows)
    themes = hot_themes(earlier + rows, now=now, hours=hours, min_tokens=min_tokens)
    for word, mints in themes.items():
        if "theme:" + word not in alerted or now - alerted["theme:" + word] >= 86400:
            alerted["theme:" + word] = now
            alert(f"Theme heating up: '{word}' in {len(mints)} new promoted tokens in {hours:g} h")
    return themes


def launchpad_cycle(get: Callable[[str], Any], *, now: float, path: str | Path, mult: float, min_share: float,
                    min_usd: float, alerted: dict[str, float], alert: Callable[[str], None] = notify) -> list[str]:
    rows = launchpad_rows(get(LAUNCHPADS_URL), now)
    _append(path, rows)
    surges = launchpad_surges(rows, mult=mult, min_share=min_share, min_usd=min_usd)
    for msg in surges:
        key = "lp:" + msg.split(" is taking off")[0]
        if key not in alerted or now - alerted[key] >= 86400:
            alerted[key] = now
            alert(msg)
    return surges


def main(argv: list[str] | None = None) -> None:
    from .eval_cli import _load_dotenv

    _load_dotenv()
    parser = argparse.ArgumentParser(prog="attention-watch", description="log where memecoin attention is moving")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    every = max(120.0, _env_float("ATTENTION_SECONDS", 600.0))
    hours = _env_float("ATTENTION_THEME_HOURS", 6.0)
    min_tokens = int(_env_float("ATTENTION_THEME_MIN_TOKENS", 3))
    mult, min_share, min_usd = (_env_float("ATTENTION_LP_MULT", 2.0), _env_float("ATTENTION_LP_MIN_SHARE", 5.0),
                                _env_float("ATTENTION_LP_MIN_USD", 5000.0))
    alerted: dict[str, float] = {}
    last_lp = 0.0
    LOGGER.warning("attention-watch (log only): themes every %gs (%d+ tokens in %g h), launchpads hourly", every,
                   min_tokens, hours)
    while True:
        now = time.time()
        try:
            if now - last_lp >= 3600:
                surges = launchpad_cycle(_get, now=now, path=LP_PATH, mult=mult, min_share=min_share, min_usd=min_usd,
                                         alerted=alerted)
                last_lp = now
                LOGGER.info("attention-watch: launchpads logged, %d surging", len(surges))
            themes = theme_cycle(_get, now=now, path=TOKENS_PATH, hours=hours, min_tokens=min_tokens, alerted=alerted)
            LOGGER.info("attention-watch: %d hot themes: %s", len(themes),
                        ", ".join(f"{w} ({len(m)})" for w, m in sorted(themes.items(), key=lambda kv: -len(kv[1]))[:8]))
        except Exception as exc:  # noqa: BLE001 - keep running; a missed reading does not matter
            LOGGER.info("attention-watch cycle skipped: %s", exc)
            if args.once:
                raise
        if args.once:
            return
        time.sleep(every)


if __name__ == "__main__":
    main()
