"""RugCheck's report on each fitting graduation, logged next to the entry (research only).

rugcheck.xyz has a free public API (no key). Its report for a token carries a normalised risk score
(score_normalised, higher is worse), named risks, insider networks found by following transfers
between wallets (graphInsidersDetected, insiderNetworks with what each still holds), the top holders
with their owner wallets, the creator's balance and each market's LP lock. The pool's own account is
the largest holder of a graduate, so this keeps only wallets that are not a market. A report for a token
a few seconds old can be empty; the lookup retries for a short while. The paper RC books use these summaries before entry.
"""
from __future__ import annotations

import json
import logging
import math
import queue
import ssl
import threading
import time
import urllib.request
from collections.abc import Callable
from typing import Any

LOGGER = logging.getLogger("solana_launch_guard.rugcheck")
URL = "https://api.rugcheck.xyz/v1/tokens/{mint}/report"


def fetch_report(mint: str, timeout: float = 10.0) -> dict[str, Any] | None:
    import certifi

    request = urllib.request.Request(URL.format(mint=mint), headers={
        "Accept": "application/json", "User-Agent": "launch-guard-rugcheck"})
    with urllib.request.urlopen(request, timeout=timeout, context=ssl.create_default_context(
            cafile=certifi.where())) as response:
        data = json.loads(response.read().decode("utf-8"))
    return data if isinstance(data, dict) else None


def summarise(report: dict[str, Any] | None) -> dict[str, Any]:
    """rc_* fields from a RugCheck report; empty when there is no usable report."""
    if not report or report.get("score_normalised") is None:
        return {}
    risks = report.get("risks")
    if not isinstance(risks, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("name"), str)
        or not item["name"].strip() for item in risks
    ):
        return {}
    holders = report.get("topHolders") or []
    markets = {str(m.get("pubkey")) for m in report.get("markets") or [] if m.get("pubkey")}
    supply = 0.0
    for holder in holders:
        pct = float(holder.get("pct") or 0)
        if pct > 0:
            supply = float(holder.get("uiAmount") or 0) / pct * 100
            break
    wallets = [h for h in holders if str(h.get("owner")) not in markets and not _is_pool(h, markets)]
    wallet_pcts = sorted((float(h.get("pct") or 0) for h in wallets), reverse=True)
    networks = report.get("insiderNetworks") or []
    held = sum(float(n.get("currentHolding") or 0) for n in networks)
    raw_supply = max((float(h.get("amount") or 0) / (float(h.get("pct") or 1) / 100) for h in holders if h.get("pct")), default=0.0)
    lp = [float((m.get("lp") or {}).get("lpLockedPct") or 0) for m in report.get("markets") or []
          if str(m.get("marketType") or "").startswith("pump")]
    return {
        "rc_score": report.get("score_normalised"),
        "rc_risks": [f"{r.get('name')}:{r.get('level')}" for r in report.get("risks") or []],
        "rc_rugged": report.get("rugged") if isinstance(report.get("rugged"), bool) else None,
        "rc_holdings_available": bool(holders),
        "rc_networks_available": isinstance(report.get("insiderNetworks"), list),
        "rc_holders": report.get("totalHolders"),
        "rc_insider_graph": report.get("graphInsidersDetected"),
        "rc_insider_networks": len(networks),
        "rc_insider_pct": round(held / raw_supply * 100, 1) if raw_supply else None,
        "rc_top1_wallet_pct": round(wallet_pcts[0], 1) if wallet_pcts else 0.0,
        "rc_top10_wallets_pct": round(sum(wallet_pcts[:10]), 1),
        "rc_creator_balance": report.get("creatorBalance"),
        "rc_lp_locked_pct": max(lp) if lp else None,
    }


def _is_pool(holder: dict[str, Any], markets: set[str]) -> bool:
    """The pool's token account is the one holder with over half the supply on a fresh graduate."""
    return float(holder.get("pct") or 0) > 50 and bool(markets)


def pretrade_risk(report: dict[str, Any], now: float) -> dict[str, Any]:
    """Experimental flags for forward scoring. A flag is not a fraud label."""
    flags = []
    missing = []
    received = report.get("rc_received_at")
    if not isinstance(received, (float, int)) or not 0 <= now - received <= 90:
        missing.append("missing or stale RugCheck response")
    else:
        if report.get("rc_rugged") is True:
            flags.append("already marked rugged")
        elif report.get("rc_rugged") is not False:
            missing.append("rugged status")
        for risk in report.get("rc_risks") or []:
            name, _, level = risk.partition(":")
            if (level.strip().lower() == "danger"
                    or name.strip().casefold() == "high market cap per holder"):
                flags.append(name)
        for field, available, threshold in (
            ("rc_insider_pct", "rc_networks_available", 10),
            ("rc_top1_wallet_pct", "rc_holdings_available", 10),
        ):
            value = report.get(field)
            if (not report.get(available) or not isinstance(value, (float, int))
                    or not math.isfinite(value) or not 0 <= value <= 100):
                missing.append(field)
            elif value >= threshold:
                flags.append(field)
    return {
        "version": 1, "assessed_at": now,
        "state": "flagged" if flags else "unknown" if missing else "unflagged",
        "flags": flags, "missing": missing,
    }


class RugCheckWorker:
    """Looks tokens up on a background thread (never blocks a book's exits); retries an empty report."""

    def __init__(self, fetch: Callable[[str], dict[str, Any] | None] = fetch_report,
                 tries: int = 4, wait: float = 5.0) -> None:
        self.results: dict[str, dict[str, Any]] = {}
        self._queue: queue.Queue[str] = queue.Queue()
        self._queued: set[str] = set()
        self._fetch, self._tries, self._wait = fetch, tries, wait
        threading.Thread(target=self._run, daemon=True, name="rugcheck").start()

    def request(self, mint: str) -> None:
        if mint not in self._queued:
            self._queued.add(mint)
            self._queue.put(mint)

    def get(self, mint: str) -> dict[str, Any]:
        return self.results.get(mint, {})

    def _run(self) -> None:
        while True:
            mint = self._queue.get()
            out: dict[str, Any] = {}
            for attempt in range(self._tries):
                try:
                    out = summarise(self._fetch(mint))
                except Exception as exc:  # noqa: BLE001 - research only
                    LOGGER.info("rugcheck %s failed: %s", mint[:8], exc)
                if out:
                    break
                time.sleep(self._wait)
            if out:
                out["rc_received_at"] = time.time()
            self.results[mint] = out
            if len(self.results) > 2000:
                for old in list(self.results)[:500]:
                    self.results.pop(old, None)
                    self._queued.discard(old)
